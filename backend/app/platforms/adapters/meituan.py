"""美团外卖适配器（服务商模式，spec 04 §2.2）。

- 回调验签：HMAC-SHA256(app_secret, raw_body) -> Base64 比对 X-Sign，
  且 timestamp 偏差 < 300s 防重放。
- 请求签名：参数 ASCII 升序拼接 + body + app_secret -> SHA256 大写。
- 金额一律 *100 转分；时间按 Asia/Shanghai -> UTC。
- 无真实资质时（dev 且未配置 app_id/app_secret）所有出站请求返回种子数据。
"""

from __future__ import annotations

import hashlib
import hmac
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import httpx

from app.config import get_settings
from app.core.crypto import phone_mac
from app.core.logging import get_logger
from app.core.security import hmac_sha256_base64
from app.platforms.adapters.base import (
    TenantContext,
    customer_hash,
    header_get,
)
from app.platforms.creds import CredentialVault
from app.platforms.models import (
    Channel,
    CredentialData,
    Customer,
    DeliveryInfo,
    MessageContent,
    Money,
    OrderItem,
    OrderStatus,
    RawRef,
    TokenState,
    UnifiedMessage,
    UnifiedOrder,
)

logger = get_logger(__name__)
settings = get_settings()

BASE_URL = "https://open-erp.meituan.com"
SHANGHAI = ZoneInfo("Asia/Shanghai")
REPLAY_WINDOW_SEC = 300  # 回调时间戳允许偏差（秒）
_REPLY_MAX_AGE_HOURS = 72  # 评价回复时效


def _to_cent(amount) -> int:
    """元（float/str/Decimal）-> 分，避免浮点精度损失。"""
    return int((Decimal(str(amount)) * 100).to_integral_value())


def _shanghai_to_utc(value: str | datetime) -> datetime:
    """平台北京时间字符串/时间 -> UTC。"""
    dt = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SHANGHAI)
    return dt.astimezone(UTC)


_ORDER_STATUS_MAP = {
    0: OrderStatus.PENDING,     # 未确认
    1: OrderStatus.CONFIRMED,   # 已确认
    2: OrderStatus.CONFIRMED,   # 已确认（扩展态）
    3: OrderStatus.COOKING,     # 已入库/制作中
    4: OrderStatus.DELIVERING,  # 配送中
    5: OrderStatus.FINISHED,   # 已完成
    6: OrderStatus.CANCELED,    # 已取消
    7: OrderStatus.REFUNDED,    # 已退款
    8: OrderStatus.REFUNDED,    # 退款中/已退款
}


def _seed_orders() -> list[dict]:
    """种子订单数据（dev/mock 联调用，20 家种子门店的子集样本）。"""
    now = datetime.now(UTC)
    base = now - timedelta(minutes=12)
    return [
        {
            "order_id": f"MT{now:%Y%m%d}0001",
            "shop_id": "shop_seed_001",
            "status": 5,
            "total": 36.5,
            "original": 42.0,
            "discount": 5.5,
            "created": (base - timedelta(minutes=3)).isoformat(),
            "customer_id": "uid_seed_1001",
            "customer_phone": "13800001111",
            "items": [
                {"name": "酸菜鱼米线", "sku": "sku_001", "quantity": 1, "unit": 26.5, "specs": ["大份", "加辣"]},
                {"name": "卤蛋", "sku": "sku_002", "quantity": 1, "unit": 10.0, "specs": []},
            ],
            "delivery_type": "delivery",
            "courier_name": "张师傅",
            "eta_min": 25,
        },
        {
            "order_id": f"MT{now:%Y%m%d}0002",
            "shop_id": "shop_seed_002",
            "status": 1,
            "total": 18.0,
            "original": 18.0,
            "discount": 0.0,
            "created": (base - timedelta(minutes=1)).isoformat(),
            "customer_id": "uid_seed_1002",
            "customer_phone": "13800002222",
            "items": [
                {"name": "小笼包", "sku": "sku_010", "quantity": 2, "unit": 9.0, "specs": []},
            ],
            "delivery_type": "pickup",
            "courier_name": None,
            "eta_min": None,
        },
    ]


def _seed_reviews() -> list[dict]:
    """种子评价数据（含一条差评用于实时推送演练）。"""
    now = datetime.now(UTC)
    return [
        {
            "review_id": "r_seed_001",
            "order_id": f"MT{now:%Y%m%d}0001",
            "shop_id": "shop_seed_001",
            "rating": 2,
            "content": "出餐太慢了，等了四十分钟。",
            "reply_state": "pending",
            "tags": ["出餐慢"],
            "created": (now - timedelta(minutes=8)).isoformat(),
            "customer_id": "uid_seed_1001",
        },
        {
            "review_id": "r_seed_002",
            "order_id": f"MT{now:%Y%m%d}0002",
            "shop_id": "shop_seed_002",
            "rating": 5,
            "content": "小笼包很不错，会给好评。",
            "reply_state": "pending",
            "tags": [],
            "created": (now - timedelta(minutes=25)).isoformat(),
            "customer_id": "uid_seed_1002",
        },
    ]


class MeituanAdapter:
    """美团外卖适配器。channel=meituan。"""

    channel = Channel.MEITUAN

    def __init__(self, vault: CredentialVault | None = None, mock: bool | None = None) -> None:
        self._vault = vault
        if mock is None:
            # 无真实资质（dev 且未配置 app_id/app_secret）时进入 mock 模式
            mock = settings.env == "dev" and not (settings.meituan_app_id and settings.meituan_app_secret)
        self.mock = mock
        self._http_timeout = settings.platform_http_timeout_sec

    # ---- 验签 ----

    def verify_signature(self, app_secret: str, raw_body: bytes, sign: str, timestamp: str | int) -> bool:
        """HMAC-SHA256(app_secret, raw_body) -> Base64，与 X-Sign 比对，并校验时间戳偏差。"""
        try:
            ts = int(timestamp)
        except (TypeError, ValueError):
            return False
        if abs(time.time() - ts) >= REPLAY_WINDOW_SEC:
            return False
        expected = hmac_sha256_base64(app_secret, raw_body)
        return hmac.compare_digest(expected, sign)

    async def verify_callback(self, ctx: TenantContext, body: bytes, headers: dict) -> bool:
        sign = header_get(headers, "x-sign", "x-signature") or ""
        timestamp = header_get(headers, "timestamp", "x-request-timestamp") or ""
        if not sign:
            return False
        secret = (ctx.credential.app_secret if ctx.credential else None) or settings.meituan_app_secret
        if not secret:
            return False
        return self.verify_signature(secret, body, sign, timestamp)

    # ---- 请求签名 ----

    def sign_request(self, app_id: str, app_secret: str, ts: int, params: dict, body: str) -> str:
        """签名规则：参数按 ASCII 升序拼接 -> 追加 body -> 末尾拼 app_secret -> SHA256 大写。

        每次请求必带 app_id/timestamp/sign；timestamp 与服务端偏差 > 5min 拒绝。
        """
        sorted_items = sorted((k, v) for k, v in params.items() if k != "sign")
        param_str = "&".join(f"{k}={v}" for k, v in sorted_items)
        raw = f"{param_str}{body}{app_secret}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest().upper()

    def _signed_params(self, ctx: TenantContext, biz: dict) -> dict:
        """组装带签名的公共请求参数。"""
        cred = ctx.credential or CredentialData(
            app_id=settings.meituan_app_id, app_secret=settings.meituan_app_secret
        )
        ts = int(time.time())
        params = {"app_id": cred.app_id, "timestamp": ts, **biz}
        params["sign"] = self.sign_request(cred.app_id, cred.app_secret or "", ts, params, "")
        return params

    # ---- 订单 ----

    async def fetch_order_list(
        self, ctx: TenantContext, since: datetime, page: int = 1, size: int = 50
    ) -> dict:
        """订单列表增量拉取，返回 {order_ids, has_more}。"""
        if self.mock:
            since_utc = since if since.tzinfo else since.replace(tzinfo=UTC)
            orders = [o for o in _seed_orders() if _shanghai_to_utc(o["created"]) >= since_utc]
            start = (page - 1) * size
            window = orders[start : start + size]
            return {"order_ids": [o["order_id"] for o in window], "has_more": start + size < len(orders)}

        params = self._signed_params(ctx, {"since": int(since.timestamp()), "page": page, "size": size})
        async with httpx.AsyncClient(timeout=self._http_timeout) as client:
            resp = await client.get(f"{BASE_URL}/api/v1-order/list", params=params)
            resp.raise_for_status()
            data = resp.json()
        return {"order_ids": data.get("order_ids", []), "has_more": bool(data.get("has_more"))}

    async def fetch_order_detail(self, ctx: TenantContext, order_id: str) -> UnifiedOrder:
        """订单详情 -> UnifiedOrder。金额字段一律 *100 转分。"""
        raw = self._seed_order(order_id) if self.mock else await self._request_order_detail(ctx, order_id)
        now = datetime.now(UTC)
        items = [
            OrderItem(
                name=it["name"],
                sku_id=it.get("sku"),
                quantity=int(it["quantity"]),
                unit_cent=_to_cent(it["unit"]),
                total_cent=_to_cent(Decimal(str(it["unit"])) * int(it["quantity"])),
                specs=list(it.get("specs", [])),
            )
            for it in raw.get("items", [])
        ]
        delivery_type = raw.get("delivery_type", "delivery")
        delivery = DeliveryInfo(
            type="pickup" if delivery_type == "pickup" else "delivery",
            status=str(raw.get("delivery_status") or None),
            courier_name=raw.get("courier_name"),
            courier_phone_hash=None,
            eta_min=raw.get("eta_min"),
            distance_m=raw.get("distance_m"),
        )
        phone = raw.get("customer_phone")
        customer_hash_value = (
            customer_hash(ctx.tenant_id, self.channel, str(raw.get("customer_id") or order_id))
            if raw.get("customer_id")
            else None
        )
        # 评审债务：手机号在适配器内即转 HMAC 指纹（明文不出适配器），落 customers.phone_mac
        phone_mac_value = (
            phone_mac(ctx.tenant_id, str(phone), settings.jwt_secret) if phone else None
        )
        return UnifiedOrder(
            order_id=f"{self.channel.value}:{order_id}",
            platform_order_id=order_id,
            tenant_id=ctx.tenant_id,
            store_id=ctx.store_id,
            channel=self.channel,
            order_type="takeout" if delivery_type == "delivery" else "dine_in",
            status=_ORDER_STATUS_MAP.get(int(raw.get("status", 0)), OrderStatus.PENDING),
            amount=Money(
                total_cent=_to_cent(raw["total"]),
                original_cent=_to_cent(raw.get("original", raw["total"])),
                discount_cent=_to_cent(raw.get("discount", 0)),
            ),
            items=items,
            created_at=_shanghai_to_utc(raw["created"]),
            delivery=delivery,
            customer_hash=customer_hash_value,
            customer_masked=_mask_phone_local(phone) if phone else None,
            customer_phone_mac=phone_mac_value,
            remark=raw.get("remark"),
            sync_source="poll",
            synced_at=now,
        )

    def _seed_order(self, order_id: str) -> dict:
        for order in _seed_orders():
            if order["order_id"] == order_id:
                return order
        raise ValueError(f"种子数据无订单 {order_id}")

    async def _request_order_detail(self, ctx: TenantContext, order_id: str) -> dict:
        params = self._signed_params(ctx, {"order_id": order_id})
        async with httpx.AsyncClient(timeout=self._http_timeout) as client:
            resp = await client.get(f"{BASE_URL}/api/v1-order/detail", params=params)
            resp.raise_for_status()
            return resp.json()["data"]

    # ---- 评价 ----

    async def fetch_reviews(self, ctx: TenantContext, since: datetime) -> list[UnifiedMessage]:
        """评价列表拉取 -> event_type=REVIEW 的 UnifiedMessage 列表。"""
        if self.mock:
            since_utc = since if since.tzinfo else since.replace(tzinfo=UTC)
            # mock 模式不按门店过滤：种子数据供所有 dev 门店联调，真实模式由平台侧过滤
            reviews = [r for r in _seed_reviews() if _shanghai_to_utc(r["created"]) >= since_utc]
        else:
            params = self._signed_params(ctx, {"since": int(since.timestamp()), "page": 1, "size": 50})
            async with httpx.AsyncClient(timeout=self._http_timeout) as client:
                resp = await client.get(f"{BASE_URL}/api/v1-review/list", params=params)
                resp.raise_for_status()
                reviews = resp.json().get("data", [])

        messages: list[UnifiedMessage] = []
        now = datetime.now(UTC)
        for rv in reviews:
            messages.append(
                UnifiedMessage(
                    msg_id=f"{self.channel.value}:{rv['review_id']}",
                    tenant_id=ctx.tenant_id,
                    store_id=ctx.store_id,
                    channel=self.channel,
                    event_type="review",
                    platform_msg_id=str(rv["review_id"]),
                    platform_shop_id=rv.get("shop_id") or ctx.platform_shop_id,
                    customer=Customer(
                        customer_hash=customer_hash(
                            ctx.tenant_id, self.channel, str(rv.get("customer_id") or rv["review_id"])
                        ),
                        platform_customer_id=str(rv.get("customer_id") or ""),
                    ),
                    content=MessageContent(
                        msg_type="text",
                        text=rv.get("content"),
                        ext={
                            "rating": int(rv["rating"]),
                            "review_id": str(rv["review_id"]),
                            "order_ref": rv.get("order_id"),
                            "reply_state": rv.get("reply_state", "pending"),
                            "tags": rv.get("tags", []),
                        },
                    ),
                    occurred_at=_shanghai_to_utc(rv["created"]),
                    received_at=now,
                    raw_ref=RawRef(storage="db", key=str(rv["review_id"]), signature=""),
                )
            )
        return messages

    async def reply_review(self, ctx: TenantContext, review_id: str, text: str) -> str:
        """评价回复。合规：仅回复顾客主动咨询或已确认内容，不诱导好评。"""
        if self.mock:
            return f"mock:{review_id}"
        cred = ctx.credential or CredentialData(
            app_id=settings.meituan_app_id, app_secret=settings.meituan_app_secret
        )
        if not (cred.app_id and cred.app_secret):
            raise ValueError("美团凭证缺失：app_id/app_secret 未配置")
        params = self._signed_params(ctx, {"review_id": review_id})
        async with httpx.AsyncClient(timeout=self._http_timeout) as client:
            resp = await client.post(
                f"{BASE_URL}/api/v1-review/reply", params=params, json={"content": text}
            )
            resp.raise_for_status()
            data = resp.json()
        if str(data.get("code", "0")) != "0":
            raise RuntimeError(f"美团评价回复失败: {data}")
        return str(data.get("data", {}).get("reply_id") or review_id)

    async def publish_review_reply(self, ctx: TenantContext, review_id: str, text: str) -> str:
        """店长人工确认后的评价回复发布（不受自动回复策略限制）。"""
        return await self.reply_review(ctx, review_id, text)

    # ---- 消息代发 ----

    async def send(self, ctx: TenantContext, target: Customer, content: MessageContent) -> str:
        """商家给顾客发消息（客服会话内），频率遵守服务商协议。"""
        if self.mock:
            return f"mock:send:{int(time.time() * 1000)}"
        if not target.platform_customer_id:
            raise ValueError("美团代发缺少顾客 uid")
        params = self._signed_params(ctx, {"uid": target.platform_customer_id})
        async with httpx.AsyncClient(timeout=self._http_timeout) as client:
            resp = await client.post(
                f"{BASE_URL}/api/v1-customer/message",
                params=params,
                json={"msg_type": content.msg_type, "text": content.text or ""},
            )
            resp.raise_for_status()
            data = resp.json()
        if str(data.get("code", "0")) != "0":
            raise RuntimeError(f"美团消息代发失败: {data}")
        return str(data.get("data", {}).get("msg_id") or "")

    # ---- token ----

    async def refresh_token(self, ctx: TenantContext) -> str:
        """refresh_token 换 app_token，响应落 DB 凭证表。"""
        if self.mock:
            return "mock_app_token"
        cred = ctx.credential
        if cred is None or not cred.refresh_token:
            raise ValueError("美团缺少 refresh_token，请重新走授权流程")
        params = self._signed_params(ctx, {"refresh_token": cred.refresh_token, "app_id": cred.app_id})
        async with httpx.AsyncClient(timeout=self._http_timeout) as client:
            resp = await client.post(f"{BASE_URL}/api/v1-app/refresh-token", params=params)
            resp.raise_for_status()
            data = resp.json()["data"]

        cred.access_token = data["app_token"]
        cred.refresh_token = data.get("refresh_token") or cred.refresh_token
        cred.expires_at = datetime.fromtimestamp(int(data["expires_at"]), tz=UTC)
        cred.refresh_expires_at = (
            datetime.fromtimestamp(int(data["refresh_expires_at"]), tz=UTC)
            if data.get("refresh_expires_at")
            else None
        )
        if self._vault is not None:
            await self._vault.put(ctx.tenant_id, ctx.store_id, self.channel, cred)
        return cred.access_token

    def get_token_state(self, ctx: TenantContext) -> TokenState:
        """返回凭证状态（有效期、距过期天数），供凭证预警任务（spec 04 §5.3）。"""
        cred = ctx.credential
        if cred is None or not cred.access_token:
            return TokenState.PENDING
        if cred.expires_at is None:
            return TokenState.ACTIVE
        now = datetime.now(UTC)
        if cred.expires_at <= now:
            return TokenState.INVALID
        if cred.expires_at - now <= timedelta(days=7):
            return TokenState.EXPIRING_SOON
        return TokenState.ACTIVE

    # ---- 探针 ----

    async def health_probe(self, ctx: TenantContext) -> bool:
        """轻量探针：拉取近 1 分钟订单数。"""
        try:
            result = await self.fetch_order_list(
                ctx, datetime.now(UTC) - timedelta(minutes=1), page=1, size=1
            )
            return isinstance(result, dict) and "order_ids" in result
        except Exception as exc:
            logger.warning("美团健康探针失败", tenant_id=ctx.tenant_id, error=str(exc))
            return False

    async def parse(
        self, ctx: TenantContext, body: bytes, headers: dict
    ) -> list[UnifiedMessage] | list[UnifiedOrder]:
        """回调解析：订单/状态变更/评价推送统一归一。"""
        import json

        try:
            payload = json.loads(body.decode("utf-8"))
        except ValueError as exc:
            raise ValueError("美团回调报文非合法 JSON") from exc
        now = datetime.now(UTC)
        orders: list[UnifiedOrder] = []
        messages: list[UnifiedMessage] = []
        data = payload.get("data")
        # data 兼容列表（批量推送）/ 单对象 / 缺省（字段在顶层）
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            items = [data]
        else:
            items = [payload]
        for item in items:
            etype = str(item.get("type") or item.get("event_type") or "order")
            if etype.startswith("order"):
                raw = item.get("order") or item
                order = UnifiedOrder(
                    order_id=f"{self.channel.value}:{raw['order_id']}",
                    platform_order_id=str(raw["order_id"]),
                    tenant_id=ctx.tenant_id,
                    store_id=ctx.store_id,
                    channel=self.channel,
                    order_type="takeout",
                    status=_ORDER_STATUS_MAP.get(int(raw.get("status", 0)), OrderStatus.PENDING),
                    amount=Money(total_cent=_to_cent(raw.get("total", 0))),
                    items=[],
                    created_at=_shanghai_to_utc(raw.get("ctime") or now.isoformat()),
                    delivery=DeliveryInfo(type="delivery"),
                    sync_source="callback",
                    synced_at=now,
                )
                orders.append(order)
            elif etype.startswith("review") or etype == "new_review":
                review = item.get("review") or item
                messages.append(
                    UnifiedMessage(
                        msg_id=f"{self.channel.value}:{review['review_id']}",
                        tenant_id=ctx.tenant_id,
                        store_id=ctx.store_id,
                        channel=self.channel,
                        event_type="review",
                        platform_msg_id=str(review["review_id"]),
                        platform_shop_id=ctx.platform_shop_id,
                        customer=Customer(
                            customer_hash=customer_hash(
                                ctx.tenant_id, self.channel, str(review.get("uid") or review["review_id"])
                            )
                        ),
                        content=MessageContent(
                            msg_type="text",
                            text=review.get("content"),
                            ext={
                                "rating": int(review.get("rating", 5)),
                                "review_id": str(review["review_id"]),
                                "order_ref": review.get("order_id"),
                                "reply_state": "pending",
                                "tags": review.get("tags", []),
                            },
                        ),
                        occurred_at=_shanghai_to_utc(review.get("ctime") or now.isoformat()),
                        received_at=now,
                        raw_ref=RawRef(storage="db", key=str(review["review_id"]), signature=""),
                    )
                )
        return orders or messages


def _mask_phone_local(phone: str) -> str:
    """展示层脱敏（复用 core.crypto 行为，避免明文入统一模型）。"""
    from app.core.crypto import mask_phone

    return mask_phone(phone)
