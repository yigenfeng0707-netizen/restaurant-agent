"""平台降级状态机（spec 04 §6）。

- 探针统计与错误率按渠道全局统计（非单门店），滑动窗口 5 分钟。
- 触发降级：探针连续 2 次失败 或 错误率 > 50%。
- 恢复：探针（业务调用）连续 3 次成功 且 错误率 < 10%，且无 manual_hold。
- degraded 状态下出站调用不发出，改写 pending_actions 表；恢复后按 FIFO 回放，
  超过平台回复时效（默认 72h）的记录标记 expired 并跳过。
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.redis import get_redis
from app.db.session import AsyncSessionFactory
from app.models.audit import PendingAction
from app.platforms.models import Channel

logger = get_logger(__name__)

STATE_KEY = "ch:{channel}:state"
DEGRADED_SINCE_KEY = "ch:{channel}:degraded_since"
PROBE_FAIL_KEY = "ch:{channel}:probe_fails"   # 连续探针失败次数
STREAK_OK_KEY = "ch:{channel}:streak_ok"      # 连续成功次数（恢复判定）
CALLS_KEY = "ch:{channel}:calls"              # zset: score=epoch, member='{ns}:{0|1}'
MANUAL_HOLD_KEY = "ch:{channel}:manual_hold"

WINDOW_SEC = 300          # 滑动窗口 5 分钟
PROBE_FAIL_THRESHOLD = 2  # 连续探针失败 2 次触发降级
ERROR_RATE_THRESHOLD = 0.5
RECOVER_STREAK = 3        # 连续成功 3 次
RECOVER_ERROR_RATE = 0.10
REPLY_MAX_AGE = timedelta(hours=72)  # 回放时效（美团 72h，抖音视评价时效可调）


def _channel_value(channel: Channel | str) -> str:
    return channel.value if isinstance(channel, Channel) else str(channel)


class ChannelHealth:
    """渠道健康状态机：Redis 存 state/degraded_since 与探针统计。"""

    def __init__(self, redis=None) -> None:
        self._redis = redis

    def _redis_client(self):
        return self._redis or get_redis()

    def _key(self, template: str, channel: Channel | str) -> str:
        return template.format(channel=_channel_value(channel))

    # ---- 状态读写 ----

    async def get_state(self, channel: Channel | str) -> str:
        redis = self._redis_client()
        state = await redis.get(self._key(STATE_KEY, channel))
        return state or "normal"

    async def is_degraded(self, channel: Channel | str) -> bool:
        return await self.get_state(channel) == "degraded"

    async def get_degraded_since(self, channel: Channel | str) -> datetime | None:
        redis = self._redis_client()
        raw = await redis.get(self._key(DEGRADED_SINCE_KEY, channel))
        return datetime.fromtimestamp(float(raw), tz=timezone.utc) if raw else None

    async def set_manual_hold(self, channel: Channel | str, hold: bool = True) -> None:
        """人工保持降级（防抖动），manual_hold 期间不自动恢复。"""
        redis = self._redis_client()
        if hold:
            await redis.set(self._key(MANUAL_HOLD_KEY, channel), "1")
        else:
            await redis.delete(self._key(MANUAL_HOLD_KEY, channel))

    async def _manual_hold(self, channel: Channel | str) -> bool:
        redis = self._redis_client()
        return bool(await redis.exists(self._key(MANUAL_HOLD_KEY, channel)))

    # ---- 探针与调用统计 ----

    async def record_call(self, channel: Channel | str, success: bool) -> None:
        """记录一次出站调用结果（滑动窗口 + 连续成功计数）。"""
        redis = self._redis_client()
        now = time.time()
        member = f"{now}:{1 if success else 0}"
        pipe = redis.pipeline()
        pipe.zadd(self._key(CALLS_KEY, channel), {member: now})
        pipe.zremrangebyscore(self._key(CALLS_KEY, channel), 0, now - WINDOW_SEC)
        pipe.expire(self._key(CALLS_KEY, channel), WINDOW_SEC * 2)
        pipe.set(self._key(STREAK_OK_KEY, channel), str(now if success else 0))
        await pipe.execute()

    async def record_probe(self, channel: Channel | str, success: bool) -> None:
        """记录探针结果：成功清零连续失败，失败自增。"""
        redis = self._redis_client()
        fail_key = self._key(PROBE_FAIL_KEY, channel)
        if success:
            await redis.set(fail_key, "0")
        else:
            await redis.incr(fail_key)

    async def error_rate(self, channel: Channel | str) -> float:
        """5 分钟滑动窗口错误率：failed_calls / total_calls。"""
        redis = self._redis_client()
        now = time.time()
        members = await redis.zrangebyscore(
            self._key(CALLS_KEY, channel), now - WINDOW_SEC, now
        )
        if not members:
            return 0.0
        total = len(members)
        failed = sum(1 for m in members if m.endswith(":0"))
        return failed / total

    async def _probe_fails(self, channel: Channel | str) -> int:
        redis = self._redis_client()
        raw = await redis.get(self._key(PROBE_FAIL_KEY, channel))
        return int(raw or 0)

    async def _streak_ok(self, channel: Channel | str) -> int:
        """连续成功次数：通过调用记录尾部连续 :1 计数。"""
        redis = self._redis_client()
        now = time.time()
        members = await redis.zrangebyscore(
            self._key(CALLS_KEY, channel), now - WINDOW_SEC, now
        )
        streak = 0
        for member in reversed(members):
            if member.endswith(":1"):
                streak += 1
            else:
                break
        return streak

    # ---- 状态机跃迁 ----

    async def should_degrade(self, channel: Channel | str) -> bool:
        """是否应触发降级：连续 2 次探针失败 或 错误率 > 50%。已在降级中返回 False。"""
        if await self.is_degraded(channel):
            return False
        if await self._probe_fails(channel) >= PROBE_FAIL_THRESHOLD:
            return True
        return await self.error_rate(channel) > ERROR_RATE_THRESHOLD

    async def mark_degraded(self, channel: Channel | str) -> None:
        """置为 degraded，记录 degraded_since。"""
        redis = self._redis_client()
        pipe = redis.pipeline()
        pipe.set(self._key(STATE_KEY, channel), "degraded")
        pipe.set(self._key(DEGRADED_SINCE_KEY, channel), str(time.time()))
        await pipe.execute()
        logger.warning(
            "渠道进入降级（仅记录模式）",
            channel=_channel_value(channel),
            degraded_since=datetime.now(timezone.utc).isoformat(),
        )

    async def record_recovery(self, channel: Channel | str) -> bool:
        """恢复判定：连续 3 次成功 且 错误率 < 10% 且无 manual_hold。命中则恢复为 normal。"""
        if not await self.is_degraded(channel):
            return False
        if await self._manual_hold(channel):
            return False
        streak = await self._streak_ok(channel)
        rate = await self.error_rate(channel)
        if streak >= RECOVER_STREAK and rate < RECOVER_ERROR_RATE:
            await self.mark_recovered(channel)
            return True
        return False

    async def mark_recovered(self, channel: Channel | str) -> None:
        """置为 normal，清理降级标记。"""
        redis = self._redis_client()
        pipe = redis.pipeline()
        pipe.set(self._key(STATE_KEY, channel), "normal")
        pipe.delete(self._key(DEGRADED_SINCE_KEY, channel))
        pipe.set(self._key(PROBE_FAIL_KEY, channel), "0")
        await pipe.execute()
        logger.info("渠道恢复正常", channel=_channel_value(channel))


# ---- 暂存动作与回放 ----


async def append_pending_action(
    channel: Channel | str,
    tenant_id: int,
    store_id: int,
    action_type: str,
    target_ref: str,
    content: str,
    session: AsyncSession | None = None,
) -> PendingAction:
    """降级期间出站动作落入 pending_actions 表（spec 04 §6.3）。

    session 由调用方持有（便于与业务同事务）；不传则独立开一会话并提交。
    """
    action = PendingAction(
        tenant_id=tenant_id,
        store_id=store_id,
        channel=_channel_value(channel),
        action_type=action_type,
        target_ref=target_ref,
        content=content,
        retry_count=0,
        status="pending",
    )
    if session is not None:
        session.add(action)
        await session.flush()
        return action

    async with AsyncSessionFactory() as own_session:
        own_session.add(action)
        await own_session.commit()
        await own_session.refresh(action)
        return action


async def replay_pending_actions(
    channel: Channel | str,
    send_fn: Callable[[PendingAction], Awaitable[bool]],
    session: AsyncSession | None = None,
    max_age: timedelta = REPLY_MAX_AGE,
) -> dict:
    """恢复后补同步回放（spec 04 §6.4）。

    - 按 created_at FIFO 回放 pending 记录，send_fn 返回 True 视为成功 -> done；
    - 失败：retry_count +1，仍保持 pending（达到 3 次置 failed）；
    - 超过回放时效（默认 72h）的记录标记 expired 并跳过；
    - 返回 {replayed, expired, failed, skipped} 汇总。
    """
    own_session = session
    if own_session is None:
        async with AsyncSessionFactory() as s:
            return await replay_pending_actions(channel, send_fn, session=s, max_age=max_age)

    stmt = (
        select(PendingAction)
        .where(PendingAction.channel == _channel_value(channel), PendingAction.status == "pending")
        .order_by(PendingAction.created_at.asc())
    )
    actions = (await own_session.execute(stmt)).scalars().all()

    now = datetime.now(timezone.utc)
    summary = {"replayed": 0, "expired": 0, "failed": 0, "skipped": 0}
    for action in actions:
        if action.created_at and now - action.created_at > max_age:
            action.status = "expired"
            summary["expired"] += 1
            logger.info("回放跳过：超时效标记 expired", action_id=action.id, channel=action.channel)
            continue
        try:
            ok = await send_fn(action)
        except Exception as exc:  # noqa: BLE001
            logger.warning("回放执行异常", action_id=action.id, error=str(exc))
            ok = False

        if ok:
            action.status = "done"
            summary["replayed"] += 1
        else:
            action.retry_count += 1
            if action.retry_count >= 3:
                action.status = "failed"
                summary["failed"] += 1
            else:
                summary["skipped"] += 1

    if session is None:
        await own_session.commit()
    logger.info("渠道补同步回放完成", channel=_channel_value(channel), summary=summary)
    return summary


async def rewind_cursor_for_recovery(channel: Channel | str) -> datetime | None:
    """回推游标至降级开始时间（订单游标可由调用方再前推 1 小时冗余）。

    返回 degraded_since；未降级或无记录返回 None。
    """
    health = ChannelHealth()
    return await health.get_degraded_since(channel)
