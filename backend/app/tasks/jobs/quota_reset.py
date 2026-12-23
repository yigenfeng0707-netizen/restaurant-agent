"""配额重置（每月 1 日 00:05，spec 02 附录 B）。

quota_usage 的 period_year/period_month 唯一键自然滚月即重置，无需物理操作；
本任务负责：
- 超配额租户通知（写 alerts quota_over）；
- 清理 Redis 限流计数（ra:rl:*）；
- 月度起点的 quota_usage_daily 归档日志（写 ScheduledJobRun result，由调度 wrapper 落库）。
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import func, select

from app.core.logging import get_logger
from app.core.redis import get_redis
from app.db.session import AsyncSessionFactory
from app.models.audit import Alert
from app.models.quota import QuotaUsage, QuotaUsageDaily
from app.tasks.jobs.common import iter_active_stores

logger = get_logger("app.tasks.jobs.quota_reset")

RATE_LIMIT_KEY_PREFIX = "ra:rl:"
SCAN_COUNT = 500


async def _alert_over_quota(period_year: int, period_month: int) -> int:
    """对当月超配额的租户门店写 alerts(quota_over)，已存在则跳过。"""
    alerted = 0
    async for tenant, store in iter_active_stores():
        async with AsyncSessionFactory() as session:
            usage = await session.scalar(
                select(QuotaUsage).where(
                    QuotaUsage.store_id == store.id,
                    QuotaUsage.period_year == period_year,
                    QuotaUsage.period_month == period_month,
                )
            )
            if usage is None:
                continue
            over = usage.over_limit_at is not None or usage.tokens_used > tenant.quota_tokens_month
            if not over:
                continue
            exists = await session.scalar(
                select(Alert.id).where(
                    Alert.store_id == store.id,
                    Alert.alert_type == "quota_over",
                    Alert.status == "open",
                    Alert.payload["period"].as_string() == f"{period_year}-{period_month:02d}",
                )
            )
            if exists:
                continue
            session.add(
                Alert(
                    store_id=store.id,
                    level="warn",
                    alert_type="quota_over",
                    title=f"配额超限：{tenant.name}·{store.name}",
                    payload={
                        "period": f"{period_year}-{period_month:02d}",
                        "tokens_used": usage.tokens_used,
                        "quota": tenant.quota_tokens_month,
                    },
                    status="open",
                )
            )
            await session.commit()
            alerted += 1
    return alerted


async def _cleanup_rate_limit_keys() -> int:
    """清理 Redis 限流计数（ra:rl:*），返回删除键数。"""
    redis = get_redis()
    deleted = 0
    async for key in redis.scan_iter(match=f"{RATE_LIMIT_KEY_PREFIX}*", count=SCAN_COUNT):
        await redis.delete(key)
        deleted += 1
    return deleted


async def _daily_archive_summary(period_year: int, period_month: int) -> dict:
    """月度起点 quota_usage_daily 归档摘要（写入 ScheduledJobRun.result）。"""
    month_start = date(period_year, period_month, 1)
    async with AsyncSessionFactory() as session:
        row = await session.execute(
            select(
                func.count(),
                func.coalesce(func.sum(QuotaUsageDaily.tokens_used), 0),
                func.coalesce(func.sum(QuotaUsageDaily.turns_used), 0),
            ).where(QuotaUsageDaily.stat_date == month_start)
        )
        rows, tokens, turns = row.one()
    return {
        "quota_usage_daily": {
            "as_of": month_start.isoformat(),
            "rows": int(rows),
            "tokens_used": int(tokens),
            "turns_used": int(turns),
        }
    }


async def run_quota_reset() -> dict:
    """配额重置主入口：无需物理重置（唯一键自然滚月），负责通知/清理/归档日志。"""
    now = datetime.now(UTC)
    period_year, period_month = now.year, now.month
    alerts = await _alert_over_quota(period_year, period_month)
    deleted = await _cleanup_rate_limit_keys()
    archive = await _daily_archive_summary(period_year, period_month)
    result = {
        "period": f"{period_year}-{period_month:02d}",
        "over_quota_alerts": alerts,
        "rl_keys_deleted": deleted,
        "archive": archive,
        "rows_affected": alerts,
    }
    logger.info("配额重置完成", **result)
    return result
