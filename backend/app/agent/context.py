"""技能上下文数据装配（评审债务：order_info/standard_answers 空壳）。

编排层在技能执行前调用 :func:`assemble` 填充技能/护栏所需数据；
全部查询失败均不阻断主流程（技能与护栏侧已有各自的空值降级）。

数据口径：
- ``store_name``：stores.name（技能模板展示用）。
- ``order_info``：顾客（customer_hash）在本店最近一单在途订单
  （status IN placed/paid/cooking/delivered），含 order_id/status/placed_at/queue_count。
- ``order_snapshot``：该订单明细渲染为文本（投诉技能模板）。
- ``standard_answers``：话术库 scripts 中 trigger_keys 命中标准答案键
  （price/food_safety）的最新激活版本内容；护栏 R1/R4 的 replace_std 直接取用，
  键与 trigger_keys 对齐，运营改话术即改标准答案，无需新增表。
"""

from __future__ import annotations

from datetime import UTC

from sqlalchemy import func, select

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.kb import Script
from app.models.tenant import Customer, Store
from app.models.trade import Order, OrderItem

logger = get_logger("app.agent.context")

# 在途订单状态（催单/投诉上下文关心的口径）
ACTIVE_ORDER_STATUSES = ("placed", "paid", "cooking", "delivered")
# 标准答案键 → scripts.trigger_keys 匹配（与护栏 replace_std 的 std_key 对齐）
STD_ANSWER_KEYS = ("price", "food_safety")


async def _load_store_name(tenant_id: int, store_id: int) -> str:
    async with AsyncSessionFactory() as session:
        row = await session.execute(
            select(Store.name).where(Store.tenant_id == tenant_id, Store.id == store_id)
        )
        return row.scalar_one_or_none() or ""


async def _load_customer_id(tenant_id: int, store_id: int, customer_hash: str) -> int | None:
    if not customer_hash:
        return None
    async with AsyncSessionFactory() as session:
        row = await session.execute(
            select(Customer.id).where(
                Customer.tenant_id == tenant_id,
                Customer.store_id == store_id,
                Customer.customer_hash == customer_hash,
            )
        )
        return row.scalar_one_or_none()


async def _load_active_order(tenant_id: int, store_id: int, customer_id: int) -> Order | None:
    async with AsyncSessionFactory() as session:
        stmt = (
            select(Order)
            .where(
                Order.tenant_id == tenant_id,
                Order.store_id == store_id,
                Order.customer_id == customer_id,
                Order.status.in_(ACTIVE_ORDER_STATUSES),
            )
            .order_by(Order.placed_at.desc())
            .limit(1)
        )
        return (await session.execute(stmt)).scalars().first()


async def _load_order_snapshot(tenant_id: int, order_id: int) -> str:
    async with AsyncSessionFactory() as session:
        rows = (
            await session.execute(
                select(OrderItem.name, OrderItem.quantity, OrderItem.subtotal)
                .where(OrderItem.tenant_id == tenant_id, OrderItem.order_id == order_id)
                .order_by(OrderItem.id)
            )
        ).all()
    if not rows:
        return ""
    return "；".join(f"{name}×{qty}（{subtotal}元）" for name, qty, subtotal in rows)


async def _load_queue_count(tenant_id: int, store_id: int) -> int:
    async with AsyncSessionFactory() as session:
        row = await session.execute(
            select(func.count())
            .select_from(Order)
            .where(
                Order.tenant_id == tenant_id,
                Order.store_id == store_id,
                Order.status.in_(ACTIVE_ORDER_STATUSES),
            )
        )
        return int(row.scalar_one_or_none() or 0)


async def _load_standard_answers(tenant_id: int, store_id: int) -> dict[str, str]:
    """scripts.trigger_keys 与标准答案键求交集，取各键最新激活版本的 content。"""
    answers: dict[str, str] = {}
    async with AsyncSessionFactory() as session:
        rows = (
            await session.execute(
                select(Script)
                .where(
                    Script.tenant_id == tenant_id,
                    Script.store_id == store_id,
                    Script.is_active.is_(True),
                    Script.trigger_keys.overlap(STD_ANSWER_KEYS),
                )
                .order_by(Script.version_no.desc())
            )
        ).scalars().all()
    for row in rows:
        for key in STD_ANSWER_KEYS:
            if key in (row.trigger_keys or []) and key not in answers and row.content:
                answers[key] = row.content
    return answers


async def assemble(ctx) -> None:
    """填充技能/护栏所需数据；任何失败仅记日志，不阻断编排主流程。"""
    tenant_id, store_id = ctx.tenant_id, ctx.store_id
    if not tenant_id or not store_id:
        return
    try:
        store_name = await _load_store_name(tenant_id, store_id)
        if store_name:
            ctx.store_name = store_name
    except Exception as e:
        logger.warning("store_name 装配失败", tenant_id=tenant_id, store_id=store_id, error=str(e))

    try:
        customer_id = await _load_customer_id(tenant_id, store_id, ctx.customer_hash)
        order = (
            await _load_active_order(tenant_id, store_id, customer_id)
            if customer_id is not None
            else None
        )
        if order is not None:
            placed_at = order.placed_at
            if placed_at is not None and placed_at.tzinfo is None:
                placed_at = placed_at.replace(tzinfo=UTC)
            ctx.order_info = {
                "order_id": order.platform_order_id or order.id,
                "status": order.status,
                "placed_at": placed_at.isoformat() if placed_at else "",
                "pickup_type": order.pickup_type or "",
                "pay_amount": float(order.pay_amount or 0),
                "queue_count": await _load_queue_count(tenant_id, store_id),
            }
            ctx.order_snapshot = await _load_order_snapshot(tenant_id, order.id) or "无"
    except Exception as e:
        logger.warning("order_info 装配失败", tenant_id=tenant_id, store_id=store_id, error=str(e))

    try:
        answers = await _load_standard_answers(tenant_id, store_id)
        if answers:
            ctx.standard_answers = {**answers, **(ctx.standard_answers or {})}
    except Exception as e:
        logger.warning("standard_answers 装配失败", tenant_id=tenant_id, store_id=store_id, error=str(e))

    # 阶段 4 长期记忆：顾客侧按 customer_hash 读取未过期偏好（有界 5 条）
    if ctx.role == "customer" and ctx.customer_hash:
        try:
            from app.service.memory_svc import load_memories

            memories = await load_memories(
                tenant_id=tenant_id,
                store_id=store_id,
                scope="customer",
                subject_key=ctx.customer_hash,
            )
            if memories:
                ctx.memories = memories
        except Exception as e:
            logger.warning("长期记忆装配失败", tenant_id=tenant_id, store_id=store_id, error=str(e))


__all__ = ["assemble"]
