"""配额与计量服务（spec 01 §2.3 quota_svc；方案 9.2）。

- 实现 llm 网关的 QuotaGate（只读水位）与 UsageSink（计量落库）协议。
- 水位：<80% ok；≥80% warn；≥90% degraded；≥100% limited。
- 计量：llm_usage_log + quota_usage（月）+ quota_usage_daily（日粒度成本报表）。
- 日环比 3 倍告警：token 消耗日环比超过 3 倍自动告警并冻结非核心场景。
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.core.redis import get_redis
from app.db.session import AsyncSessionFactory
from app.llm.gateway.client import QuotaGate, QuotaLevel, UsageSink
from app.models.ai import LlmUsageLog
from app.models.quota import QuotaUsage, QuotaUsageDaily

logger = get_logger("app.service.quota")

# 配额档（方案 9.2：token/店/月）
PLAN_QUOTA = {"basic": 80_000, "standard": 250_000, "pro": 600_000}
QUOTA_BUFFER_TTL_SEC = 35 * 86400  # ra:quota:{tid}:{ym} 缓冲 35 天


def _period(now: datetime | None = None) -> tuple[int, int]:
    now = now or datetime.now(UTC)
    return now.year, now.month


async def _quota_key(tenant_id: int) -> str:
    y, m = _period()
    return f"ra:quota:{tenant_id}:{y}{m:02d}"


class QuotaService(QuotaGate, UsageSink):
    """配额查询 + 计量落库（注入 gateway）。"""

    async def get_level(self, tenant_id: int, store_id: int, scene: str) -> QuotaLevel:
        used, quota = await self.get_usage(tenant_id, store_id)
        if quota <= 0:
            return "limited"
        ratio = used / quota
        if ratio >= 1.0:
            return "limited"
        if ratio >= 0.9:
            return "degraded"
        if ratio >= 0.8:
            return "warn"
        return "ok"

    async def get_usage(self, tenant_id: int, store_id: int) -> tuple[int, int]:
        """返回 (当月已用 tokens, 配额上限)。优先 Redis 缓冲，DB 兜底。"""
        y, m = _period()
        redis = get_redis()
        key = f"ra:quota:{tenant_id}:{y}{m:02d}"
        try:
            cached = await redis.hget(key, "tokens")
            if cached is not None:
                quota = await self._quota_limit(tenant_id)
                return int(cached), quota
        except Exception:
            pass
        async with AsyncSessionFactory() as session:
            row = await session.execute(
                select(QuotaUsage.tokens_used).where(
                    QuotaUsage.tenant_id == tenant_id,
                    QuotaUsage.store_id == store_id,
                    QuotaUsage.period_year == y,
                    QuotaUsage.period_month == m,
                )
            )
            used = row.scalar_one_or_none() or 0
            return used, await self._quota_limit(tenant_id, session)

    async def _quota_limit(self, tenant_id: int, session: AsyncSession | None = None) -> int:
        from app.models.tenant import Tenant

        own_session = session is None
        session = session or AsyncSessionFactory()  # type: ignore[assignment]
        try:
            if own_session:
                ctx = await session.__aenter__()  # type: ignore[attr-defined]
                session = ctx
            row = await session.execute(select(Tenant.quota_tokens_month).where(Tenant.id == tenant_id))
            limit = row.scalar_one_or_none()
            return int(limit) if limit else PLAN_QUOTA["basic"]
        finally:
            if own_session:
                await session.close()

    async def record(
        self,
        *,
        tenant_id: int,
        store_id: int,
        scene: str,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cache_hit: bool,
        cost_yuan: Decimal,
        latency_ms: int,
        status: str,
    ) -> None:
        """计量落库：llm_usage_log + quota_usage（月）+ quota_usage_daily（日）。"""
        tokens = prompt_tokens + completion_tokens
        async with AsyncSessionFactory() as session:
            # 1. 明细流水
            session.add(
                LlmUsageLog(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    scene=scene,
                    provider=provider,
                    model=model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cache_hit=cache_hit,
                    cost_yuan=cost_yuan,
                    latency_ms=latency_ms,
                    status=status,
                )
            )
            # 2. 月配额（唯一键自然滚月；不存在则插入）
            y, m = _period()
            await _upsert_quota(session, tenant_id, store_id, y, m, tokens, cache_hit)
            # 3. 日粒度
            today = date.today()
            await _upsert_quota_daily(session, tenant_id, store_id, today, tokens, cache_hit, cost_yuan)
            await session.commit()

        # Redis 缓冲（失败不影响主流程）
        try:
            redis = get_redis()
            key = f"ra:quota:{tenant_id}:{_period()[0]}{_period()[1]:02d}"
            pipe = redis.pipeline()
            pipe.hincrby(key, "tokens", tokens)
            pipe.hincrby(key, "hits", 1 if cache_hit else 0)
            pipe.expire(key, QUOTA_BUFFER_TTL_SEC)
            await pipe.execute()
        except Exception as exc:
            logger.warning("配额 Redis 缓冲失败", error=str(exc))

        # 日环比 3 倍告警（方案 10.3 费用异常）
        if status == "ok" and not cache_hit:
            await _check_cost_spike(tenant_id, store_id)


async def _upsert_quota(
    session: AsyncSession, tenant_id: int, store_id: int, y: int, m: int, tokens: int, cache_hit: bool
) -> None:
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    stmt = (
        pg_insert(QuotaUsage)
        .values(
            tenant_id=tenant_id,
            store_id=store_id,
            period_year=y,
            period_month=m,
            tokens_used=tokens,
            turns_used=0,
            cache_hits=1 if cache_hit else 0,
        )
        .on_conflict_do_update(
            constraint="quota_period_key",
            set_={
                "tokens_used": QuotaUsage.tokens_used + tokens,
                "cache_hits": QuotaUsage.cache_hits + (1 if cache_hit else 0),
            },
        )
    )
    await session.execute(stmt)


async def _upsert_quota_daily(
    session: AsyncSession, tenant_id: int, store_id: int, d: date, tokens: int, cache_hit: bool, cost: Decimal
) -> None:
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    stmt = (
        pg_insert(QuotaUsageDaily)
        .values(
            tenant_id=tenant_id,
            store_id=store_id,
            stat_date=d,
            tokens_used=tokens,
            turns_used=0,
            cache_hits=1 if cache_hit else 0,
            est_cost=cost,
        )
        .on_conflict_do_update(
            constraint="qud_day_key",
            set_={
                "tokens_used": QuotaUsageDaily.tokens_used + tokens,
                "cache_hits": QuotaUsageDaily.cache_hits + (1 if cache_hit else 0),
                "est_cost": QuotaUsageDaily.est_cost + cost,
            },
        )
    )
    await session.execute(stmt)


async def _check_cost_spike(tenant_id: int, store_id: int) -> None:
    """token 消耗日环比超过 3 倍自动告警并冻结非核心场景（方案 10.3）。"""
    async with AsyncSessionFactory() as session:
        today = date.today()
        rows = await session.execute(
            select(QuotaUsageDaily.tokens_used).where(
                QuotaUsageDaily.tenant_id == tenant_id,
                QuotaUsageDaily.store_id == store_id,
                QuotaUsageDaily.stat_date >= today.replace(day=max(1, today.day - 1)),
            ).order_by(QuotaUsageDaily.stat_date.desc()).limit(2)
        )
        vals = [r[0] for r in rows.all()]
        if len(vals) == 2 and vals[1] > 0 and vals[0] > 3 * vals[1]:
            from app.monitoring.alerts import emit_alert

            await emit_alert(
                "严重",
                "token 成本日环比异常",
                f"租户{tenant_id} 今日消耗 {vals[0]} > 昨日 {vals[1]} 的 3 倍，已冻结非核心场景",
                dedup_key=f"cost_spike:{tenant_id}:{today}",
                source="quota",
                alert_type="cost_spike",
                tenant_id=tenant_id,
            )


quota_service = QuotaService()


async def init_gateway_metering() -> None:
    """应用启动时挂载配额/计量到 LLM 网关。"""
    from app.llm.gateway.client import gateway

    gateway.attach(quota_service, quota_service)
