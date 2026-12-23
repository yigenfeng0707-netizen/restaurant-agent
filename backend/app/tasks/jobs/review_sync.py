"""差评增量同步（每 30 分钟，分片错峰，spec 02 附录 B）。

- 按门店哈希分片错峰选本槽门店（scheduler.time_slot 同口径）；
- 无真实平台时为空操作（返回 {stores:0, reviews:0}）；
- 真实拉取由 platforms 适配器注入钩子：`adapter_hook(tenant_id, store_id, since) -> int`
  （返回本次新增评价数）；同步成功后更新 sync_cursors。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.config import get_settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.audit import SyncCursor
from app.tasks.jobs.common import iter_active_stores
from app.tasks.scheduler import SHARD_COUNT, current_shard, shard_index

logger = get_logger("app.tasks.jobs.review_sync")

AdapterHook = Callable[[int, int, datetime], Awaitable[int]]
CHANNEL = "meituan"


async def run_review_sync(shard_only: bool = True, adapter_hook: AdapterHook | None = None) -> dict:
    """差评增量同步主入口。默认空操作；注入 adapter_hook 后按分片拉取。"""
    if adapter_hook is None:
        logger.debug("差评同步：未注入平台适配器，空操作")
        return {"stores": 0, "reviews": 0, "rows_affected": 0}

    period_sec = get_settings().review_poll_sec
    shard = current_shard(period_sec, SHARD_COUNT)
    stores = 0
    reviews = 0
    async for tenant, store in iter_active_stores():
        if shard_only and shard_index(store.id, SHARD_COUNT) != shard:
            continue
        since = await _last_synced(store.id, "review")
        try:
            pulled = await adapter_hook(tenant.id, store.id, since)
        except Exception as exc:  # 单店失败不阻断分片
            logger.warning("差评同步钩子失败", tenant_id=tenant.id, store_id=store.id, error=str(exc))
            await _record_channel_health(CHANNEL, False)
            continue
        # 评审债务：轮询结果计入渠道健康统计（连续失败/高错误率触发降级）
        await _record_channel_health(CHANNEL, True)
        if pulled:
            reviews += int(pulled)
            # 评审 P1：spec 04 §4.3「成功且本次有数据才推进游标」
            await _mark_synced(store.id, "review", tenant.id)
        stores += 1
    logger.info("差评增量同步完成", shard=shard, stores=stores, reviews=reviews)
    return {"stores": stores, "reviews": reviews, "rows_affected": reviews}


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


async def _last_synced(store_id: int, data_type: str) -> datetime:
    """读取该店评价同步游标。"""
    async with AsyncSessionFactory() as session:
        row = await session.scalar(
            select(SyncCursor).where(
                SyncCursor.store_id == store_id,
                SyncCursor.channel == CHANNEL,
                SyncCursor.data_type == data_type,
            )
        )
        # 评审 P1：游标缺省回退 now-24h（spec 04 §4.3），防止新店首轮拉一年历史
        return row.last_synced_at if row and row.last_synced_at else datetime.now(UTC) - timedelta(hours=24)


async def _mark_synced(store_id: int, data_type: str, tenant_id: int | None = None) -> None:
    """更新该店评价同步游标（upsert 由唯一键冲突时直接覆写）。"""
    async with AsyncSessionFactory() as session:
        row = await session.scalar(
            select(SyncCursor).where(
                SyncCursor.store_id == store_id,
                SyncCursor.channel == CHANNEL,
                SyncCursor.data_type == data_type,
            )
        )
        now = datetime.now(UTC)
        if row is None:
            session.add(
                SyncCursor(
                    store_id=store_id,
                    tenant_id=tenant_id,  # 评审 A6：NOT NULL 列必须传真实租户
                    channel=CHANNEL,
                    data_type=data_type,
                    last_synced_at=now,
                    sync_fail_count=0,
                )
            )
        else:
            row.last_synced_at = now
        await session.commit()
