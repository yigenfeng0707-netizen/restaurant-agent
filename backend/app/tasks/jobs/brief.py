"""每日经营简报（06:30，spec 03 §7.1 + spec 02 附录 B）。

- 遍历活跃租户门店；读 daily_metrics 昨日行；
- 组装简报数据并调 `gateway.chat("daily_brief")`（输出【结论】3 条 + 【异常】段）；
- 异常项 = 与近 7 日均值偏离 > 20%；
- 写 briefings（UNIQUE 每店每天，UPSERT）；
- gateway 全链路不可用时降级为纯数据模板；
- 阶段 2 行动卡：把异常/差评/备货/热销转成结构化可执行卡片（content.action_cards）。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Date, cast, desc, func, select

from app.core.logging import get_logger
from app.core.tenant import TenantContext, set_tenant_context
from app.db.session import AsyncSessionFactory
from app.forecast.restock import guess_holiday_factor
from app.llm.gateway.client import AllProvidersDownError, gateway
from app.models.report import Briefing, DailyMetric, RestockSuggestion
from app.models.trade import Order, OrderItem
from app.tasks.jobs.common import iter_active_stores, pg_upsert, to_float, validate_date

logger = get_logger("app.tasks.jobs.brief")

SCENE = "daily_brief"
ANOMALY_THRESHOLD = 0.2
PRIORITY_ORDER = {"high": 0, "medium": 1, "low": 2}
ANOMALY_KEYS = {"营收": "revenue", "订单量": "orders", "差评数": "bad_reviews"}


async def top5_items(tenant_id: int, store_id: int, d: date) -> list[dict]:
    """昨日销量 TOP5 菜品（order_items join orders 聚合）。"""
    set_tenant_context(TenantContext(tenant_id=tenant_id, store_id=store_id, role="owner"))
    async with AsyncSessionFactory() as session:
        rows = await session.execute(
            select(OrderItem.name, func.sum(OrderItem.quantity).label("qty"))
            .join(Order, OrderItem.order_id == Order.id)
            .where(cast(Order.placed_at, Date) == d)
            .group_by(OrderItem.name)
            .order_by(desc("qty"))
            .limit(5)
        )
        return [{"name": name, "qty": int(qty or 0)} for name, qty in rows.all()]


def _anomalies(yesterday: DailyMetric, baseline: dict[str, float]) -> list[dict]:
    """与近 7 日均值偏离 > 20% 的指标。"""
    anomalies: list[dict] = []
    checks: list[tuple[str, float, float]] = [
        ("营收", to_float(yesterday.revenue), baseline.get("revenue", 0.0)),
        ("订单量", float(yesterday.order_count), baseline.get("order_count", 0.0)),
        ("差评数", float(yesterday.bad_review_count), baseline.get("bad_review_count", 0.0)),
    ]
    for label, value, base in checks:
        if base > 0:
            deviation = (value - base) / base
            if abs(deviation) > ANOMALY_THRESHOLD:
                anomalies.append(
                    {
                        "metric": label,
                        "value": round(value, 2),
                        "baseline": round(base, 2),
                        "deviation": round(deviation, 3),
                    }
                )
    return anomalies


async def _baseline(tenant_id: int, store_id: int, d: date) -> dict[str, float]:
    """近 7 日均值（不含昨日，即 d-8 .. d-2）。"""
    set_tenant_context(TenantContext(tenant_id=tenant_id, store_id=store_id, role="owner"))
    async with AsyncSessionFactory() as session:
        row = await session.execute(
            select(
                func.avg(DailyMetric.revenue),
                func.avg(DailyMetric.order_count),
                func.avg(DailyMetric.bad_review_count),
            ).where(
                DailyMetric.store_id == store_id,
                DailyMetric.stat_date >= d - timedelta(days=7),
                DailyMetric.stat_date < d,
            )
        )
        revenue, order_count, bad = row.one()
        return {
            "revenue": to_float(revenue),
            "order_count": to_float(order_count),
            "bad_review_count": to_float(bad),
        }


def _fallback_text(metric: DailyMetric) -> str:
    """gateway 不可用时的纯数据降级模板。"""
    return (
        f"昨日营收 {to_float(metric.revenue):.0f} 元，"
        f"订单 {metric.order_count} 单，"
        f"差评 {metric.bad_review_count} 条"
    )


def _build_prompt(
    store_name: str, d: date, metric: DailyMetric, wow_pct: float, top5: list[dict], anomalies: list[dict]
) -> list[dict]:
    """spec 03 §7.1 简报 prompt（系统提示 + 数据）。"""
    top5_text = "；".join(f"{i['name']} {i['qty']} 份" for i in top5) or "无"
    anomaly_text = (
        "\n".join(
            f"- {a['metric']} 偏离均值 {a['deviation']:+.0%}（近7日均值 {a['baseline']:.0f}）"
            for a in anomalies
        )
        or "无异常项"
    )
    factor = guess_holiday_factor(date.today())
    system = (
        f"你是「{store_name}」的经营分析助手，为店主生成今日早间简报。\n"
        f"数据时段：昨日 {d.isoformat()}\n"
        f"输出要求（严格遵守）：\n"
        "1. 结构固定：① 3 条结论（每条不超 25 字，先判断后数字）"
        "② 异常项单独列出，仅列与均值偏离 >20% 的指标并标【异常】，无异常写“无异常项”\n"
        "2. 结论全部来自给定数据，禁止编造或推测原因；可给 1 条可执行的待确认建议。\n"
        "3. 全文不超 300 字，中文，数字带单位。\n"
        "【输出格式】\n【结论】\n1. ...\n2. ...\n3. ...\n【异常】\n- ..."
    )
    user = (
        f"数据：营收 {to_float(metric.revenue):.0f} 元（环比上周同日 {wow_pct:+.1f}%）；"
        f"订单 {metric.order_count} 单，客单价 "
        f"{(to_float(metric.revenue) / metric.order_count) if metric.order_count else 0:.1f} 元；\n"
        f"热销 TOP5：{top5_text}；差评 {metric.bad_review_count} 条；\n"
        f"今日特殊因素：节假日系数 {factor}；天气未知。\n"
        f"【异常】\n{anomaly_text}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


async def restock_summary(tenant_id: int, store_id: int, suggest_date: date) -> dict:
    """某日备货建议汇总（供简报行动卡「备货转采购单」）。"""
    set_tenant_context(TenantContext(tenant_id=tenant_id, store_id=store_id, role="owner"))
    async with AsyncSessionFactory() as session:
        row = await session.execute(
            select(func.count(), func.coalesce(func.sum(RestockSuggestion.suggested_qty), 0)).where(
                RestockSuggestion.store_id == store_id,
                RestockSuggestion.suggest_date == suggest_date,
                RestockSuggestion.suggested_qty > 0,
            )
        )
        count, qty = row.one()
        return {
            "date": suggest_date.isoformat(),
            "items_count": int(count or 0),
            "total_qty": float(qty or 0),
        }


def _build_action_cards(
    metric: DailyMetric, anomalies: list[dict], top5: list[dict], restock: dict
) -> list[dict]:
    """把简报数据转成可执行行动卡（结论 → 动作，带优先级与前端跳转目标）。"""
    cards: list[dict] = []
    for a in anomalies[:2]:
        key = ANOMALY_KEYS.get(a["metric"], "metric")
        down_bad = (a["metric"] in ("营收", "订单量") and a["deviation"] < 0) or (
            a["metric"] == "差评数" and a["deviation"] > 0
        )
        cards.append(
            {
                "id": f"anomaly_{key}",
                "type": "anomaly",
                "priority": "high" if down_bad else "medium",
                "title": f"{a['metric']}异常{'下滑' if a['deviation'] < 0 else '上升'}",
                "reason": (
                    f"昨日{a['metric']} {a['value']:g}，较近7日均值 {a['baseline']:g} "
                    f"偏离 {a['deviation']:+.0%}"
                ),
                "action_label": "查看看板",
                "target": "insights",
                "payload": {"metric": a["metric"], "deviation": a["deviation"]},
            }
        )
    if metric.bad_review_count > 0:
        cards.append(
            {
                "id": "review_reply",
                "type": "review_reply",
                "priority": "high" if metric.bad_review_count >= 3 else "medium",
                "title": "处理昨日差评",
                "reason": f"昨日新增差评 {metric.bad_review_count} 条，建议尽快回复",
                "action_label": "去回复差评",
                "target": "reviews",
                "payload": {"bad_review_count": metric.bad_review_count},
            }
        )
    if restock.get("items_count", 0) > 0:
        cards.append(
            {
                "id": "restock_purchase",
                "type": "restock_purchase",
                "priority": "medium",
                "title": "今日备货转采购单",
                "reason": (
                    f"今日 {restock['items_count']} 个菜品有备货建议，"
                    f"合计 {restock['total_qty']:g} 份"
                ),
                "action_label": "生成采购单提案",
                "target": "forecast",
                "payload": {"date": restock["date"], "items_count": restock["items_count"]},
            }
        )
    if top5:
        top = top5[0]
        cards.append(
            {
                "id": "top_dish",
                "type": "top_dish",
                "priority": "low",
                "title": f"热销第一：{top['name']}",
                "reason": f"昨日售出 {top['qty']} 份",
                "action_label": "查看备货建议",
                "target": "forecast",
                "payload": {"item_name": top["name"], "qty": top["qty"]},
            }
        )
    cards.sort(key=lambda c: PRIORITY_ORDER.get(c["priority"], 9))
    return cards[:4]


async def run_briefing(date_str: str | None = None) -> dict:
    """每日经营简报主入口：rows_affected = 产出简报的门店数。"""
    yesterday = validate_date(date_str, date.today() - timedelta(days=1))
    generated = 0
    async for tenant, store in iter_active_stores():
        async with AsyncSessionFactory() as session:
            metric = await session.scalar(
                select(DailyMetric).where(
                    DailyMetric.store_id == store.id, DailyMetric.stat_date == yesterday
                )
            )
            if metric is None:
                continue
            top5 = await top5_items(tenant.id, store.id, yesterday)
            baseline = await _baseline(tenant.id, store.id, yesterday)
            anomalies = _anomalies(metric, baseline)
            restock = await restock_summary(tenant.id, store.id, yesterday + timedelta(days=1))
            base_revenue = baseline["revenue"]
            wow_pct = (
                ((to_float(metric.revenue) - base_revenue) / base_revenue * 100) if base_revenue > 0 else 0.0
            )

            content: dict = {
                "stat_date": yesterday.isoformat(),
                "metrics": {
                    "revenue": to_float(metric.revenue),
                    "order_count": metric.order_count,
                    "avg_ticket": round(to_float(metric.revenue) / metric.order_count, 2)
                    if metric.order_count
                    else 0.0,
                    "bad_review_count": metric.bad_review_count,
                    "turns": metric.turns,
                    "tokens_used": metric.tokens_used,
                },
                "top5": top5,
                "anomalies": anomalies,
                "action_cards": _build_action_cards(metric, anomalies, top5, restock),
                "wow_pct": round(wow_pct, 2),
            }

            text: str | None = None
            try:
                resp = await gateway.chat(
                    SCENE,
                    tenant.id,
                    store.id,
                    _build_prompt(store.name, yesterday, metric, wow_pct, top5, anomalies),
                    max_tokens=512,
                    temperature=0.0,
                )
                text = resp.content
                content["generated_by"] = "llm"
                content["model"] = resp.model
            except AllProvidersDownError:
                logger.warning("简报模型不可用，降级纯数据模板", tenant_id=tenant.id, store_id=store.id)
                text = _fallback_text(metric)
                content["generated_by"] = "fallback"

            now = datetime.now(UTC)
            values = {
                "tenant_id": tenant.id,
                "store_id": store.id,
                "briefing_date": yesterday,
                "content": content,
                "content_text": text,
                "channel": "wechat",
                "sent_at": now,
                "job_run_id": None,
            }
            set_ = {k: v for k, v in values.items() if k != "tenant_id"}
            await session.execute(
                pg_upsert(Briefing, values, ["tenant_id", "store_id", "briefing_date"], set_)
            )
            await session.commit()
            generated += 1

    logger.info("每日简报完成", date=yesterday.isoformat(), stores=generated)
    return {"stores": generated, "rows_affected": generated}
