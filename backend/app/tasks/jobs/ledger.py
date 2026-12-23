"""月度台账（每月 1 日 00:30，spec 02 §11 + 附录 B）。

- 每店 daily_metrics 月 SUM/AVG（revenue/order_count/bad_review_rate/restock_hit_rate/turns/tokens_used）；
- quota_usage 月度汇总；
- 调 gateway.chat("daily_brief") 生成月度摘要（缓存命中优先）；
- 指标存 briefings（channel='none' 不推送），UNIQUE 每店每天（briefing_date=月首日）。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import func, select

from app.core.logging import get_logger
from app.core.tenant import TenantContext, set_tenant_context
from app.db.session import AsyncSessionFactory
from app.llm.gateway.client import AllProvidersDownError, gateway
from app.models.quota import QuotaUsage
from app.models.report import Briefing, DailyMetric
from app.tasks.jobs.common import iter_active_stores, pg_upsert, to_float

logger = get_logger("app.tasks.jobs.ledger")

SCENE = "daily_brief"


def _month_window(year: int, month: int) -> tuple[date, date]:
    """月首日与次月首日（左闭右开）。"""
    start = date(year, month, 1)
    end = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    return start, end


def _prev_month(ref: date) -> tuple[int, int]:
    """默认统计上一个自然月。"""
    first = ref.replace(day=1)
    prev = first - timedelta(days=1)
    return prev.year, prev.month


async def _store_monthly(tenant_id: int, store_id: int, start: date, end: date) -> dict:
    """单店月度指标聚合（daily_metrics + quota_usage）。"""
    set_tenant_context(TenantContext(tenant_id=tenant_id, store_id=store_id, role="owner"))
    async with AsyncSessionFactory() as session:
        metric = await session.execute(
            select(
                func.sum(DailyMetric.revenue),
                func.sum(DailyMetric.order_count),
                func.avg(DailyMetric.bad_review_rate),
                func.avg(DailyMetric.restock_hit_rate),
                func.sum(DailyMetric.turns),
                func.sum(DailyMetric.tokens_used),
            ).where(
                DailyMetric.store_id == store_id, DailyMetric.stat_date >= start, DailyMetric.stat_date < end
            )
        )
        revenue, orders, bad_rate, hit_rate, turns, tokens = metric.one()
        quota = await session.execute(
            select(
                func.sum(QuotaUsage.tokens_used),
                func.sum(QuotaUsage.turns_used),
                func.sum(QuotaUsage.cache_hits),
            ).where(
                QuotaUsage.store_id == store_id,
                QuotaUsage.period_year == start.year,
                QuotaUsage.period_month == start.month,
            )
        )
        q_tokens, q_turns, q_hits = quota.one()
    return {
        "month": start.isoformat(),
        "revenue": to_float(revenue),
        "order_count": int(orders or 0),
        "bad_review_rate": round(to_float(bad_rate), 4),
        "restock_hit_rate": round(to_float(hit_rate), 4),
        "turns": int(turns or 0),
        "tokens_used": int(tokens or 0),
        "quota": {
            "tokens_used": int(q_tokens or 0),
            "turns_used": int(q_turns or 0),
            "cache_hits": int(q_hits or 0),
        },
    }


async def _monthly_summary_text(tenant_id: int, store_id: int, store_name: str, stats: dict) -> str | None:
    """调 gateway 生成月度摘要（缓存命中优先；不可用时返回 None）。"""
    system = (
        f"你是「{store_name}」的经营分析助手，为店主生成月度经营台账摘要。\n"
        "输出要求：3 条结论（每条不超 30 字，先判断后数字）+ 1 条可执行建议；"
        "全文不超 200 字，中文，数字带单位；结论只来自给定数据。"
    )
    user = (
        f"统计月份：{stats['month']}\n"
        f"营收 {stats['revenue']:.0f} 元，订单 {stats['order_count']} 单；"
        f"差评率 {stats['bad_review_rate']:.2%}，备货命中率 {stats['restock_hit_rate']:.0%}；"
        f"互动轮次 {stats['turns']}，token 用量 {stats['tokens_used']}。"
    )
    try:
        resp = await gateway.chat(
            SCENE,
            tenant_id,
            store_id,
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=384,
            temperature=0.0,
        )
        return resp.content
    except AllProvidersDownError:
        logger.warning("台账摘要模型不可用，仅落数据", month=stats["month"])
        return None


async def run_monthly_ledger(year: int | None = None, month: int | None = None) -> dict:
    """月度台账主入口：rows_affected = 产出台账的门店数。"""
    y, m = (year, month) if year and month else _prev_month(date.today())
    start, end = _month_window(y, m)
    generated = 0
    async for tenant, store in iter_active_stores():
        stats = await _store_monthly(tenant.id, store.id, start, end)
        content: dict = {"type": "monthly_ledger", "metrics": stats}
        text = await _monthly_summary_text(tenant.id, store.id, store.name, stats)
        content["generated_by"] = "llm" if text else "fallback"

        values = {
            "tenant_id": tenant.id,
            "store_id": store.id,
            "briefing_date": start,
            "content": content,
            "content_text": text,
            "channel": "none",
            "sent_at": datetime.now(UTC),
            "job_run_id": None,
        }
        set_ = {k: v for k, v in values.items() if k != "tenant_id"}
        async with AsyncSessionFactory() as session:
            await session.execute(
                pg_upsert(Briefing, values, ["tenant_id", "store_id", "briefing_date"], set_)
            )
            await session.commit()
        generated += 1

    logger.info("月度台账完成", month=start.isoformat(), stores=generated)
    return {"year": y, "month": m, "stores": generated, "rows_affected": generated}
