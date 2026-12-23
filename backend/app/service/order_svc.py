"""订单落库服务（评审债务：订单同步 + 顾客手机号 HMAC 写入链路）。

- upsert_order：UnifiedOrder → orders/order_items 幂等落库（冲突键 platform+platform_order_id）；
- 顾客归一：先按 customer_hash（渠道维度）匹配，再按 phone_mac（身份维度）跨渠道归一，
  都未命中则建档并写入 phone_mac HMAC 指纹；
- meituan_order_hook：order_pull 的默认适配器钩子（拉取 → 落库，返回落库条数）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.logging import get_logger
from app.core.tenant import TenantContext, set_tenant_context
from app.db.session import AsyncSessionFactory
from app.models.tenant import Customer
from app.models.trade import Order, OrderItem
from app.platforms.adapters.base import TenantContext as AdapterTenantContext
from app.platforms.creds import CredentialVault, platform_of
from app.platforms.models import Channel, DELIVERY_TYPE_TO_DB, UnifiedOrder, order_status_to_db

logger = get_logger("app.service.order_svc")


async def _resolve_customer_id(session, order: UnifiedOrder) -> int | None:  # type: ignore[no-untyped-def]
    """顾客归一：customer_hash → phone_mac → 新建档（写入 phone_mac 指纹）。"""
    if order.customer_hash:
        row = await session.scalar(
            select(Customer.id).where(
                Customer.tenant_id == order.tenant_id,
                Customer.store_id == order.store_id,
                Customer.customer_hash == order.customer_hash,
            )
        )
        if row is not None:
            # 已有档案补写手机号指纹（跨渠道归一识别，spec 04 §3）
            if order.customer_phone_mac:
                await session.execute(
                    Customer.__table__.update()
                    .where(Customer.id == row, Customer.phone_mac.is_(None))
                    .values(phone_mac=order.customer_phone_mac)
                )
            return row
    if order.customer_phone_mac:
        row = await session.scalar(
            select(Customer.id).where(
                Customer.tenant_id == order.tenant_id,
                Customer.store_id == order.store_id,
                Customer.phone_mac == order.customer_phone_mac,
            )
        )
        if row is not None:
            return row
    # 新客建档：customer_hash 为空时用 phone_mac 作档案键（external_id 留空）
    cust = Customer(
        tenant_id=order.tenant_id,
        store_id=order.store_id,
        customer_hash=order.customer_hash or f"pm:{order.customer_phone_mac}",
        phone_mac=order.customer_phone_mac,
    )
    session.add(cust)
    await session.flush()
    return cust.id


async def upsert_order(order: UnifiedOrder) -> int:
    """统一订单幂等落库，返回订单主键。"""
    set_tenant_context(TenantContext(tenant_id=order.tenant_id, store_id=order.store_id, role="owner"))
    delivery_type = order.delivery.type if order.delivery else order.order_type
    async with AsyncSessionFactory() as session:
        customer_id = await _resolve_customer_id(session, order)
        paid_at = order.paid_at
        finished_at = order.finished_at
        values = {
            "tenant_id": order.tenant_id,
            "store_id": order.store_id,
            "platform": platform_of(order.channel),
            "platform_order_id": order.platform_order_id,
            "order_no": order.platform_order_id,
            "customer_id": customer_id,
            "status": order_status_to_db(order.status),
            "pay_amount": order.amount.total_yuan,
            "refund_amount": 0,  # 统一模型暂无退款金额字段，落 0（退款以对账任务为准）
            "pickup_type": DELIVERY_TYPE_TO_DB.get(str(delivery_type), "delivery"),
            "placed_at": order.created_at,
            "paid_at": paid_at,
            "completed_at": finished_at,
            "raw": {
                "sync_source": order.sync_source,
                "customer_masked": order.customer_masked,
                "remark": order.remark,
            },
        }
        stmt = (
            pg_insert(Order)
            .values(**values)
            .on_conflict_do_update(
                index_elements=["platform", "platform_order_id"],
                set_={
                    "status": values["status"],
                    "customer_id": values["customer_id"],
                    "pay_amount": values["pay_amount"],
                    "pickup_type": values["pickup_type"],
                },
            )
            .returning(Order.id)
        )
        order_id = (await session.execute(stmt)).scalar_one()

        # 明细以订单为准全量重建（幂等）
        await session.execute(delete(OrderItem).where(OrderItem.order_id == order_id))
        for item in order.items:
            session.add(
                OrderItem(
                    tenant_id=order.tenant_id,
                    order_id=order_id,
                    platform_item_id=item.sku_id,
                    name=item.name,
                    quantity=item.quantity,
                    unit_price=item.unit_cent / 100,
                    subtotal=item.total_cent / 100,
                )
            )
        await session.commit()
    return order_id


async def meituan_order_hook(tenant_id: int, store_id: int, since: datetime) -> int:
    """order_pull 默认适配器钩子：拉取 since 以来订单并幂等落库，返回落库条数。"""
    from app.platforms.adapters.meituan import MeituanAdapter

    channel = Channel.MEITUAN
    adapter = MeituanAdapter()
    cred = await CredentialVault().get(tenant_id, store_id, channel)
    if cred is None and not adapter.mock:
        # 无凭证且非 mock：跳过（真实拉取需授权）
        logger.debug("订单拉取跳过：无平台凭证", tenant_id=tenant_id, store_id=store_id)
        return 0
    ctx = AdapterTenantContext(
        tenant_id=tenant_id, store_id=store_id, channel=channel, credential=cred
    )
    result = await adapter.fetch_order_list(ctx, since)
    count = 0
    for oid in result.get("order_ids") or []:
        try:
            unified = await adapter.fetch_order_detail(ctx, str(oid))
            await upsert_order(unified)
            count += 1
        except Exception as e:  # noqa: BLE001 - 单单失败不阻断本轮
            logger.warning("订单落库失败", tenant_id=tenant_id, store_id=store_id, order_id=oid, error=str(e))
    return count


__all__ = ["meituan_order_hook", "upsert_order"]
