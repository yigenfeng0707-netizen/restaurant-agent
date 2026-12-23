"""指标聚合（01:00，spec 02 §11）：昨日 orders/reviews/messages/quota 聚合写 daily_metrics。

口径（metrics_version=1）：
- revenue = SUM(pay_amount - refund_amount)，status ∈ (paid, cooking, delivered, completed)；
- order_count 同口径计数；refund_amount 同口径 SUM(refund_amount)；
- review_count/bad_review_count 取 reviews 当日落店（差评 = rating ≤ 3）；
- reply_rate = 差评中 reply_status='replied' 占比；
- turns = messages(direction='in') 当日计数；tokens_used = quota_usage_daily 当日值；
- peak_hour = 按小时聚合订单数最大小时；restock_* 当日不重算（备货任务自维护）。
UPSERT (tenant, store, stat_date)。
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import Date, cast, func, select

from app.core.logging import get_logger
from app.core.tenant import TenantContext, set_tenant_context
from app.db.session import AsyncSessionFactory
from app.models.message import Message
from app.models.quota import QuotaUsageDaily
from app.models.report import DailyMetric
from app.models.trade import Order, Review
from app.tasks.jobs.common import iter_active_stores, pg_upsert, to_float, validate_date

logger = get_logger("app.tasks.jobs.metrics_daily")

REVENUE_STATUS: tuple[str, ...] = ("paid", "cooking", "delivered", "completed")
METRICS_VERSION = 1


async def _store_daily(tenant_id: int, store_id: int, d: date) -> dict:
    """单店昨日指标聚合。"""
    set_tenant_context(TenantContext(tenant_id=tenant_id, store_id=store_id, role="owner"))
    async with AsyncSessionFactory() as session:
        rev_row = await session.execute(
            select(
                func.coalesce(func.sum(Order.pay_amount - Order.refund_amount), 0),
                func.count(),
                func.coalesce(func.sum(Order.refund_amount), 0),
            ).where(
                Order.store_id == store_id,
                cast(Order.placed_at, Date) == d,
                Order.status.in_(REVENUE_STATUS),
            )
        )
        revenue, order_count, refund = rev_row.one()

        review_row = await session.execute(
            select(
                func.count(),
                func.coalesce(func.count(Review.id).filter(Review.rating <= 3), 0),
                func.coalesce(
                    func.count(Review.id).filter(Review.rating <= 3, Review.reply_status == "replied"), 0
                ),
            ).where(Review.store_id == store_id, cast(Review.created_at, Date) == d)
        )
        review_count, bad_review_count, bad_replied = review_row.one()

        turns = await session.scalar(
            select(func.count())
            .select_from(Message)
            .where(
                Message.store_id == store_id,
                Message.direction == "in",
                cast(Message.created_at, Date) == d,
            )
        )
        tokens = await session.scalar(
            select(func.coalesce(QuotaUsageDaily.tokens_used, 0)).where(
                QuotaUsageDaily.store_id == store_id, QuotaUsageDaily.stat_date == d
            )
        )
        peak_hour = await session.scalar(
            select(func.extract("hour", Order.placed_at))
            .where(
                Order.store_id == store_id,
                cast(Order.placed_at, Date) == d,
                Order.status.in_(REVENUE_STATUS),
            )
            .group_by(func.extract("hour", Order.placed_at))
            .order_by(func.count().desc())
            .limit(1)
        )

    order_count = int(order_count or 0)
    review_count = int(review_count or 0)
    bad_review_count = int(bad_review_count or 0)
    return {
        "revenue": round(to_float(revenue), 2),
        "order_count": order_count,
        "refund_amount": round(to_float(refund), 2),
        "review_count": review_count,
        "bad_review_count": bad_review_count,
        "bad_review_rate": round(bad_review_count / review_count, 4) if review_count else 0.0,
        "reply_rate": round(int(bad_replied or 0) / bad_review_count, 4) if bad_review_count else 0.0,
        "turns": int(turns or 0),
        "tokens_used": int(tokens or 0),
        "peak_hour": int(peak_hour) if peak_hour is not None else None,
        "metrics_version": METRICS_VERSION,
    }


async def run_metrics_daily(date_str: str | None = None) -> dict:
    """指标聚合主入口：rows_affected = 写入门店数。"""
    yesterday = validate_date(date_str, date.today() - timedelta(days=1))
    written = 0
    async for tenant, store in iter_active_stores():
        metrics = await _store_daily(tenant.id, store.id, yesterday)
        values = {
            "tenant_id": tenant.id,
            "store_id": store.id,
            "stat_date": yesterday,
            **metrics,
        }
        set_ = {k: v for k, v in values.items() if k != "tenant_id"}
        async with AsyncSessionFactory() as session:
            await session.execute(
                pg_upsert(DailyMetric, values, ["tenant_id", "store_id", "stat_date"], set_)
            )
            await session.commit()
        written += 1

    logger.info("日指标聚合完成", date=yesterday.isoformat(), stores=written)
    return {"stores": written, "rows_affected": written, "version": METRICS_VERSION}
