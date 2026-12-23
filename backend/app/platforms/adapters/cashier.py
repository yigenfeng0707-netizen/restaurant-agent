"""收银数据导入适配器（POS 辅助渠道，spec 04 §2.4）。

CSV 首行表头：order_no/occurred_at/shop_no/total_amount/item_name/item_qty/
pay_type/order_type/operator。
校验规则：金额 > 0 且 <= 100000；数量为正整数且与品名个数一致；
occurred_at 不早于 7 天前、不晚于当前 +5 分钟。
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from app.core.logging import get_logger
from app.platforms.adapters.base import TenantContext
from app.platforms.models import (
    Channel,
    Customer,
    DeliveryInfo,
    MessageContent,
    Money,
    OrderItem,
    OrderStatus,
    UnifiedMessage,
    UnifiedOrder,
)

logger = get_logger(__name__)

SHANGHAI = ZoneInfo("Asia/Shanghai")

# 表头约定（首行必须包含全部必填列）
REQUIRED_COLUMNS = ("order_no", "occurred_at", "shop_no", "total_amount", "item_name", "item_qty")
OPTIONAL_COLUMNS = ("pay_type", "order_type", "operator")

ALLOWED_PAY_TYPES = ("cash", "wechat", "alipay", "card", "other")
ALLOWED_ORDER_TYPES = ("dinein", "takeout")

AMOUNT_MAX = Decimal("100000")
MAX_AGE = timedelta(days=7)
CLOCK_SKEW = timedelta(minutes=5)

_FIELD_MAX_LEN = {"order_no": 32, "shop_no": 16, "item_name": 64, "operator": 32}


class PosImportResult(BaseModel):
    """导入结果回执：{total, success, failed, errors:[{row_no, reason}]} + 成功订单列表。"""

    total: int = Field(description="数据行总数（不含表头）")
    success: int = 0
    failed: int = 0
    errors: list[dict] = Field(default_factory=list, description="失败明细 [{row_no, reason}]")
    orders: list[UnifiedOrder] = Field(default_factory=list, description="校验通过的统一订单")


class PosImportAdapter:
    """POS 收银数据导入适配器。channel=pos_import（辅助渠道，非实时消息源）。"""

    channel = Channel.POS_IMPORT

    def validate_row(self, row: dict, row_no: int) -> list[str]:
        """单行校验，返回错误原因清单（空列表表示通过）。"""
        errors: list[str] = []

        # 必填项为空整单跳过
        for col in REQUIRED_COLUMNS:
            value = (row.get(col) or "").strip() if isinstance(row.get(col), str) else row.get(col)
            if value in (None, ""):
                errors.append(f"必填项 {col} 为空")

        # 字段长度
        for col, max_len in _FIELD_MAX_LEN.items():
            value = row.get(col)
            if isinstance(value, str) and len(value) > max_len:
                errors.append(f"{col} 超长（>{max_len} 字符）")

        # 金额：> 0 且 <= 100000
        try:
            amount = Decimal(str(row.get("total_amount", "")).strip())
            if amount <= 0:
                errors.append("total_amount 必须大于 0")
            elif amount > AMOUNT_MAX:
                errors.append(f"total_amount 超过上限 {AMOUNT_MAX}")
        except (InvalidOperation, ValueError):
            errors.append("total_amount 非合法金额")

        # 数量：正整数，与品名个数一致
        item_names = [s for s in str(row.get("item_name", "")).split(";") if s.strip()]
        raw_qty = str(row.get("item_qty", "")).strip()
        try:
            quantities = [int(q) for q in raw_qty.split(";") if q.strip()] if raw_qty else []
            if not quantities or any(q <= 0 for q in quantities):
                errors.append("item_qty 必须为正整数")
            elif len(quantities) != len(item_names):
                errors.append(
                    f"item_qty 数量({len(quantities)})与 item_name 品名数({len(item_names)})不一致"
                )
        except ValueError:
            errors.append("item_qty 含非整数值")

        # 枚举（可选字段给值才校验）
        pay_type = (row.get("pay_type") or "").strip().lower()
        if pay_type and pay_type not in ALLOWED_PAY_TYPES:
            errors.append(f"pay_type 非法取值 {pay_type}")
        order_type = (row.get("order_type") or "").strip().lower()
        if order_type and order_type not in ALLOWED_ORDER_TYPES:
            errors.append(f"order_type 非法取值 {order_type}")

        # 时间：不早于 7 天前，不晚于当前 +5 分钟（容许时钟偏差）
        raw_time = str(row.get("occurred_at", "")).strip()
        if raw_time:
            try:
                naive = datetime.strptime(raw_time, "%Y-%m-%d %H:%M:%S")
                occurred = naive.replace(tzinfo=SHANGHAI).astimezone(timezone.utc)
                now = datetime.now(timezone.utc)
                if occurred < now - MAX_AGE:
                    errors.append("occurred_at 早于 7 天前，超出导入窗口")
                elif occurred > now + CLOCK_SKEW:
                    errors.append("occurred_at 晚于当前时间 +5 分钟（时钟偏差超限）")
            except ValueError:
                errors.append("occurred_at 格式非法（应为 %Y-%m-%d %H:%M:%S）")

        if errors:
            logger.warning("POS 导入行校验失败", row_no=row_no, reasons=errors)
        return errors

    def parse_import_file(
        self,
        path: str,
        tenant_id: int,
        shop_id: int,
        shop_no_map: dict[str, int] | None = None,
    ) -> PosImportResult:
        """解析 CSV 导入文件，返回导入回执与成功订单列表。

        - shop_no_map: 平台门店编号 -> 我方 store_id 映射表；为 None 时跳过门店存在性校验。
        - 表头缺失或行内任意必填项为空，整单跳过并记错。
        """
        result = PosImportResult(total=0)
        now = datetime.now(timezone.utc)

        with open(path, newline="", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            header = reader.fieldnames or []
            missing = [c for c in REQUIRED_COLUMNS if c not in header]
            if missing:
                raise ValueError(f"CSV 表头缺少必填列: {', '.join(missing)}")

            for row_no, row in enumerate(reader, start=2):
                row = {(k or "").strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items()}
                result.total += 1
                reasons = self.validate_row(row, row_no)
                if reasons:
                    result.failed += 1
                    result.errors.append({"row_no": row_no, "reason": ";".join(reasons)})
                    continue

                shop_no = str(row["shop_no"])
                if shop_no_map is not None and shop_no not in shop_no_map:
                    result.failed += 1
                    result.errors.append({"row_no": row_no, "reason": f"shop_no {shop_no} 未注册"})
                    continue

                try:
                    order = self._row_to_order(row, tenant_id, shop_id, now)
                except Exception as exc:  # noqa: BLE001
                    result.failed += 1
                    result.errors.append({"row_no": row_no, "reason": f"转换失败: {exc}"})
                    continue

                result.orders.append(order)
                result.success += 1

        logger.info(
            "POS 导入完成",
            path=path,
            tenant_id=tenant_id,
            total=result.total,
            success=result.success,
            failed=result.failed,
        )
        return result

    def _row_to_order(self, row: dict, tenant_id: int, shop_id: int, now: datetime) -> UnifiedOrder:
        """单行 -> UnifiedOrder（不含明细价格的收银流水，金额只在总额级）。"""
        total_amount = Decimal(str(row["total_amount"]).strip())
        total_cent = int((total_amount * 100).to_integral_value())
        item_names = [s.strip() for s in str(row["item_name"]).split(";") if s.strip()]
        quantities = [int(q) for q in str(row["item_qty"]).split(";") if q.strip()]
        order_type = (row.get("order_type") or "dinein").strip().lower()

        occurred = (
            datetime.strptime(str(row["occurred_at"]).strip(), "%Y-%m-%d %H:%M:%S")
            .replace(tzinfo=SHANGHAI)
            .astimezone(timezone.utc)
        )

        items = [
            {
                "name": name,
                "quantity": qty,
            }
            for name, qty in zip(item_names, quantities, strict=True)
        ]
        # POS 导入无单价维度，unit_cent/total_cent 以总额按数量均摊
        avg_cent = total_cent // max(sum(quantities), 1)
        order_items = [
            OrderItem(
                name=it["name"],
                sku_id=None,
                quantity=it["quantity"],
                unit_cent=avg_cent,
                total_cent=avg_cent * it["quantity"],
                specs=[],
            )
            for it in items
        ]

        return UnifiedOrder(
            order_id=f"{self.channel.value}:{row['order_no']}",
            platform_order_id=str(row["order_no"]),
            tenant_id=tenant_id,
            store_id=shop_id,
            channel=self.channel,
            order_type="dine_in" if order_type == "dinein" else "takeout",
            status=OrderStatus.FINISHED,  # 收银流水为已结算记录
            amount=Money(total_cent=total_cent, original_cent=total_cent, discount_cent=0),
            items=order_items,
            created_at=occurred,
            paid_at=occurred,
            delivery=DeliveryInfo(type="dinein" if order_type == "dinein" else "pickup"),
            customer_hash=None,
            remark=str(row.get("operator") or ""),
            sync_source="poll",
            synced_at=now,
        )

    # ---- PlatformAdapter 协议兼容方法（非实时消息源，仅占位） ----

    async def verify_callback(self, ctx: TenantContext, body: bytes, headers: dict) -> bool:
        """POS 导入为离线文件渠道，无回调。"""
        return False

    async def parse(
        self, ctx: TenantContext, body: bytes, headers: dict
    ) -> list[UnifiedMessage] | list[UnifiedOrder]:
        raise NotImplementedError("POS 渠道请使用 parse_import_file 解析本地文件")

    async def send(self, ctx: TenantContext, target: Customer, content: MessageContent) -> str:
        raise NotImplementedError("POS 渠道不支持主动下发")

    async def health_probe(self, ctx: TenantContext) -> bool:
        return True
