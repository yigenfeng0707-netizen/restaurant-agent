"""美团订单轮询（每 5 分钟，分片错峰，仅回调缺失门店，spec 01 §5.5）。

- 默认空操作（无平台适配器时返回 {stores:0, orders:0}）；
- 注入 `adapter_hook(tenant_id, store_id, since) -> int` 后：仅对本槽分片、且
  近一轮周期无新订单（回调缺失）的门店调用钩子拉取。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import Select, select

from app.config import get_settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.audit import SyncCursor
from app.models.trade import Order
from app.tasks.jobs.common import iter_active_stores
from app.tasks.scheduler import SHARD_COUNT, current_shard, shard_index

logger = get_logger("app.tasks.jobs.order_pull")

AdapterHook = Callable[[int, int, datetime], Awaitable[int]]


async def run_order_pull(adapter_hook: AdapterHook | None = None) -> dict:
    """美团订单轮询主入口：默认空操作。"""
    if adapter_hook is None:
        logger.debug("订单轮询：未注入平台适配器，空操作")
        return {"stores": 0, "orders": 0, "rows_affected": 0}

    settings = get_settings()
    period_sec = settings.meituan_order_poll_sec
    shard = current_shard(period_sec, SHARD_COUNT)
    stores = 0
    orders = 0
    async for tenant, store in iter_active_stores():
        if shard_index(store.id, SHARD_COUNT) != shard:
            continue
        if not await _is_lagging(store.id, period_sec):
            continue  # 仅回调缺失门店
        since = await _last_synced(store.id, "order")
        try:
            pulled = await adapter_hook(tenant.id, store.id, since)
        except Exception as exc:  # 单店失败不阻断分片
            logger.warning("订单拉取钩子失败", tenant_id=tenant.id, store_id=store.id, error=str(exc))
            await _record_channel_health("meituan", False)
            continue
        # 评审债务：轮询结果计入渠道健康统计（连续失败/高错误率触发降级）
        await _record_channel_health("meituan", True)
        if pulled:
            orders += int(pulled)
            # 评审 P1：spec 04 §4.3「成功且本次有数据才推进游标」——空拉不推进，
            # 避免分页截断/部分成功时跳过墙钟漏单
            await _mark_synced(store.id, "order", tenant.id)
        stores += 1
    logger.info("订单轮询完成", shard=shard, stores=stores, orders=orders)
    return {"stores": stores, "orders": orders, "rows_affected": orders}


async def _record_channel_health(channel: str, success: bool) -> None:
    """轮询调用计入渠道健康（失败不抛错：健康统计不影响主流程）。"""
    try:
        from app.platforms.degrade import ChannelHealth

        health = ChannelHealth()
        await health.record_call(channel, success)
        if not success and await health.should_degrade(channel):
            await health.mark_degraded(channel)
    except Exception as e:  # noqa: BLE001
        logger.debug("渠道健康记录失败", channel=channel, error=str(e))


async def _is_lagging(store_id: int, period_sec: int) -> bool:
    """近一轮周期内无新订单（回调缺失门店）。"""
    threshold = datetime.now(UTC) - timedelta(seconds=period_sec * 2)
    async with AsyncSessionFactory() as session:
        latest = await session.scalar(_latest_order_stmt(store_id))
    return latest is None or latest < threshold


def _latest_order_stmt(store_id: int) -> Select:
    return select(Order.placed_at).where(Order.store_id == store_id).order_by(Order.placed_at.desc()).limit(1)


async def _last_synced(store_id: int, data_type: str) -> datetime:
    async with AsyncSessionFactory() as session:
        row = await session.scalar(
            select(SyncCursor).where(
                SyncCursor.store_id == store_id,
                SyncCursor.channel == "meituan",
                SyncCursor.data_type == data_type,
            )
        )
        # 评审 P1：游标缺省回退 now-24h（spec 04 §4.3），防止新店首轮拉一年历史
        return row.last_synced_at if row and row.last_synced_at else datetime.now(UTC) - timedelta(hours=24)


async def _mark_synced(store_id: int, data_type: str, tenant_id: int | None = None) -> None:
    async with AsyncSessionFactory() as session:
        row = await session.scalar(
            select(SyncCursor).where(
                SyncCursor.store_id == store_id,
                SyncCursor.channel == "meituan",
                SyncCursor.data_type == data_type,
            )
        )
        now = datetime.now(UTC)
        if row is None:
            session.add(
                SyncCursor(
                    store_id=store_id,
                    tenant_id=tenant_id,  # 评审 A6：NOT NULL 列必须传真实租户
                    channel="meituan",
                    data_type=data_type,
                    last_synced_at=now,
                    sync_fail_count=0,
                )
            )
        else:
            row.last_synced_at = now
        await session.commit()
