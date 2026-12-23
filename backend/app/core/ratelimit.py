"""限流与熔断（方案 9.4）：租户级 QPS、顾客会话突发、全局并发池、租户熔断。

规则：
- 咨询应答每租户 2 QPS、数据查询每租户 1 QPS；超出进入排队并返回稍后重试。
- 同一顾客会话 10 分钟内超过 30 轮触发限流（方案 9.2）。
- 单店单日 500 轮上限（方案 9.2）：超过后编排层转人工，不再调用大模型。
- webhook 回调按顾客滑动窗口 60 秒 N 条限流（spec 06 Q1：超限 429 + Retry-After）。
- 全局并发池起步期 32；池满时低优先级任务让位核心链路。
- 单租户调用错误率超过 30% 自动熔断 10 分钟并告警。
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime

from redis.asyncio import Redis

from app.config import get_settings
from app.core.exceptions import RateLimitedError

settings = get_settings()


class RateLimiter:
    """基于 Redis 的固定窗口计数器（键过期即窗口）。"""

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def hit(self, key: str, limit: int, window_sec: int) -> bool:
        """计数一次，返回是否放行。使用 INCR + 首次设置 TTL，保证原子近似。"""
        count = await self.redis.incr(key)
        if count == 1:
            await self.redis.expire(key, window_sec)
        return count <= limit

    async def check(self, key: str, limit: int, window_sec: int) -> None:
        """检查并计数，超限抛 RateLimitedError。"""
        if not await self.hit(key, limit, window_sec):
            raise RateLimitedError(
                f"请求频率超限（limit={limit}/{window_sec}s）",
                details={"retry_after_sec": window_sec},
            )

    # ---- 封装业务键 ----
    def tenant_consult_key(self, tenant_id: int) -> str:
        return f"rl:consult:tenant:{tenant_id}"

    def tenant_data_key(self, tenant_id: int) -> str:
        return f"rl:data:tenant:{tenant_id}"

    def customer_session_key(self, store_id: int, customer_hash: str) -> str:
        return f"rl:sess:{store_id}:{customer_hash}"

    def store_daily_turn_key(self, store_id: int) -> str:
        """单店单日轮次计数键（自然日 TTL，跨日自动归零）。"""
        return f"rl:turn:store:{store_id}:{datetime.now(UTC).strftime('%Y%m%d')}"

    async def check_tenant_consult(self, tenant_id: int) -> None:
        await self.check(
            self.tenant_consult_key(tenant_id),
            settings.tenant_qps_consult,
            1,
        )

    async def check_tenant_data(self, tenant_id: int) -> None:
        await self.check(
            self.tenant_data_key(tenant_id),
            settings.tenant_qps_data,
            1,
        )

    async def check_customer_session(self, store_id: int, customer_hash: str) -> None:
        """同一顾客 10 分钟内会话轮数上限。"""
        await self.check(
            self.customer_session_key(store_id, customer_hash),
            settings.customer_session_burst,
            settings.customer_session_window_min * 60,
        )

    async def check_store_daily_turn(self, store_id: int) -> None:
        """单店单日交互轮数上限（方案 9.2：默认 500 轮）。"""
        await self.check(
            self.store_daily_turn_key(store_id),
            settings.store_daily_turn_limit,
            86400,
        )


class SlidingWindowLimiter:
    """精确滑动窗口限流器（spec 06 Q1）：Redis 有序集合按时间戳记条目。

    与固定窗口（RateLimiter.hit）的区别：窗口边界平滑滑动，不存在
    「窗口切换瞬间双倍流量」问题，适合 webhook 消息流控。
    """

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def hit(self, key: str, limit: int, window_sec: int) -> bool:
        """记录一条并返回是否放行（窗口内已记录条数 <= limit）。"""
        now = time.time()
        member = f"{now}:{uuid.uuid4().hex}"
        pipe = self.redis.pipeline()
        pipe.zremrangebyscore(key, 0, now - window_sec)
        pipe.zadd(key, {member: now})
        pipe.zcard(key)
        pipe.expire(key, window_sec)
        _, _, count, _ = await pipe.execute()
        return count <= limit

    async def retry_after(self, key: str, window_sec: int) -> int:
        """最早一条出窗口还需多少秒（无记录返回 0）。"""
        now = time.time()
        oldest = await self.redis.zrange(key, 0, 0, withscores=True)
        if not oldest:
            return 0
        return max(1, int(oldest[0][1] + window_sec - now))


class GlobalConcurrencyPool:
    """全局并发池：优先级信号量。核心链路（顾客咨询）优先于营销素材等低优先级任务。"""

    def __init__(self, capacity: int | None = None) -> None:
        capacity = capacity or settings.global_concurrency
        self._capacity = capacity
        # 简单优先级实现：两条信号量——核心池占 3/4，共享池全量，低优先级仅剩 1/4 时可用。
        self._core = asyncio.Semaphore(max(1, capacity * 3 // 4))
        self._shared = asyncio.Semaphore(capacity)

    async def acquire_core(self) -> None:
        await self._core.acquire()
        await self._shared.acquire()

    async def acquire_low_priority(self) -> None:
        await self._shared.acquire()

    def release_core(self) -> None:
        self._core.release()
        self._shared.release()

    def release_low_priority(self) -> None:
        self._shared.release()

    @property
    def capacity(self) -> int:
        return self._capacity


class CircuitBreaker:
    """租户熔断器：错误率超阈值熔断 10 分钟（滑窗统计）。"""

    KEY_PREFIX = "cb:error"

    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    def _key(self, scope: str, tenant_id: int) -> str:
        return f"{self.KEY_PREFIX}:{scope}:{tenant_id}"

    async def record(self, scope: str, tenant_id: int, success: bool, window_sec: int = 120) -> None:
        key = self._key(scope, tenant_id)
        # 使用列表 + 过期时间近似滑窗；规模小，足够简单可靠。
        now = time.time()
        pipe = self.redis.pipeline()
        pipe.zadd(key, {f"{now}:{int(success)}": now})
        pipe.zremrangebyscore(key, 0, now - window_sec)
        pipe.expire(key, window_sec)
        await pipe.execute()

    async def is_tripped(self, scope: str, tenant_id: int) -> bool:
        """错误率超过阈值且熔断窗口未过则返回 True。"""
        trip_key = f"{self._key(scope, tenant_id)}:trip"
        if await self.redis.exists(trip_key):
            return True
        members = await self.redis.zrange(self._key(scope, tenant_id), 0, -1)
        if len(members) < 10:  # 样本不足，不熔断
            return False
        errors = sum(1 for m in members if m.endswith(":0"))
        if errors / len(members) > settings.tenant_circuit_breaker_threshold:
            await self.redis.setex(trip_key, settings.tenant_circuit_breaker_sec, "1")
            return True
        return False
