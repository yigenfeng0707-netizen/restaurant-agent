"""次日备货建议（15:00，spec 03 §6 + spec 02 附录 B）。

- 对每店每个在售 MenuItem 取近 4 个同星期销量（order_items join orders 按日落店聚合）；
- `predict_qty`（节假日系数 + 天气 1.0，无外部天气 API 时在 basis 标注）；
- 样本 < 4 或开业 < 4 周 → 品类级低置信建议；
- 写 restock_suggestions（UNIQUE 店+日期+品名，UPSERT）；
- 命中率统计：连续 2 周 hit_rate < 0.6 → 该店 mode=manual（forecast_accuracy 表）并写 Alert 通知店主；
  连续 4 周恢复 ≥ 0.6 自动切回 auto（spec 03 §6.4）。
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from sqlalchemy import Date, and_, cast, func, or_, select

from app.core.logging import get_logger
from app.core.tenant import TenantContext, set_tenant_context
from app.db.session import AsyncSessionFactory
from app.forecast.restock import DayQty, category_advice, guess_holiday_factor, predict_qty
from app.models.ai import ForecastAccuracy
from app.models.audit import Alert
from app.models.kb import MenuItem
from app.models.report import RestockSuggestion
from app.models.tenant import Store
from app.models.trade import Order, OrderItem
from app.tasks.jobs.common import iter_active_stores, pg_upsert, to_float, validate_date

logger = get_logger("app.tasks.jobs.forecast")

HISTORY_WEEKS = 8
SAMPLE_MIN = 4
NEW_STORE_DAYS = 28
HIT_RATE_THRESHOLD = 0.6
HIT_TOLERANCE = 0.2
WEATHER_FACTOR = 1.0  # 无外部天气 API：恒取 1.0，basis 标注


def _week_start(d: date) -> date:
    """ISO 周一。"""
    return d - timedelta(days=d.weekday())


async def _item_history(
    tenant_id: int, store_id: int, item: MenuItem, target: date, category_mode: bool = False
) -> list[DayQty]:
    """单品（或品类）的近 8 周日销量序列（仅同星期日期由 predict_qty 内部筛选）。"""
    set_tenant_context(TenantContext(tenant_id=tenant_id, store_id=store_id, role="owner"))
    async with AsyncSessionFactory() as session:
        match = or_(OrderItem.menu_item_id == item.id, OrderItem.name == item.name)
        if category_mode and item.category:
            match = OrderItem.name.in_(
                select(MenuItem.name).where(MenuItem.category == item.category, MenuItem.store_id == store_id)
            )
        rows = await session.execute(
            select(cast(Order.placed_at, Date).label("d"), func.sum(OrderItem.quantity).label("qty"))
            .join(Order, OrderItem.order_id == Order.id)
            .where(
                and_(
                    match,
                    cast(Order.placed_at, Date) >= target - timedelta(weeks=HISTORY_WEEKS),
                    cast(Order.placed_at, Date) < target,
                )
            )
            .group_by("d")
        )
        return [DayQty(date=d, qty=float(qty or 0)) for d, qty in rows.all()]


async def _per_store(store: Store, tenant_id: int, tomorrow: date) -> int:
    """单店备货建议落库，返回写入条数。"""
    new_store = (datetime.now(UTC) - store.created_at).days < NEW_STORE_DAYS if store.created_at else True
    async with AsyncSessionFactory() as session:
        items = (
            await session.scalars(
                select(MenuItem).where(MenuItem.store_id == store.id, MenuItem.is_available.is_(True))
            )
        ).all()

        history_cache: dict[int, list[DayQty]] = {}
        category_cache: dict[str, list[DayQty]] = {}
        written = 0
        for item in items:
            history = history_cache.setdefault(
                item.id, await _item_history(tenant_id, store.id, item, tomorrow)
            )
            samples = [h for h in history if h.date.weekday() == tomorrow.weekday()]

            if new_store or len(samples) < SAMPLE_MIN or not history:
                # 冷启动：品类级低置信
                if item.category and item.category not in category_cache:
                    category_cache[item.category] = await _item_history(
                        tenant_id, store.id, item, tomorrow, category_mode=True
                    )
                suggestion = category_advice(
                    category_cache.get(item.category) or history,
                    target_date=tomorrow,
                )
                source = "category"
            else:
                suggestion = predict_qty(
                    history,
                    tomorrow,
                    guess_holiday_factor(tomorrow),
                    WEATHER_FACTOR,
                )
                source = "item"

            basis_json = {
                "source": source,
                "text": suggestion.basis,
                "holiday_factor": guess_holiday_factor(tomorrow),
                "weather_factor": WEATHER_FACTOR,
                "weather_note": "无外部天气 API，天气系数恒 1.0",
                **suggestion.extra,
            }
            values = {
                "tenant_id": tenant_id,
                "store_id": store.id,
                "suggest_date": tomorrow,
                "menu_item_id": item.id,
                "item_name": item.name,
                "suggested_qty": suggestion.point,
                "qty_low": suggestion.low,
                "qty_high": suggestion.high,
                "expected_sales": suggestion.point,
                "confidence": suggestion.confidence,
                "basis": basis_json,
                "adopted": None,
                "actual_sales": None,
                "job_run_id": None,
            }
            set_ = {k: v for k, v in values.items() if k != "tenant_id"}
            await session.execute(
                pg_upsert(
                    RestockSuggestion, values, ["tenant_id", "store_id", "suggest_date", "item_name"], set_
                )
            )
            written += 1
        await session.commit()
        return written


async def _update_forecast_accuracy(store: Store, tenant_id: int) -> dict:
    """近 4 周命中率统计与 mode 自动回退（spec 03 §6.4，落 forecast_accuracy 表）。"""
    today = date.today()
    weeks = [_week_start(today - timedelta(weeks=i)) for i in range(4)][::-1]
    set_tenant_context(TenantContext(tenant_id=tenant_id, store_id=store.id, role="owner"))
    async with AsyncSessionFactory() as session:
        hit_rates: list[float | None] = []
        for week in weeks:
            rows = (
                await session.scalars(
                    select(RestockSuggestion).where(
                        RestockSuggestion.store_id == store.id,
                        RestockSuggestion.suggest_date >= week,
                        RestockSuggestion.suggest_date < week + timedelta(days=7),
                        RestockSuggestion.adopted.is_(True),
                    )
                )
            ).all()
            judged = [r for r in rows if r.actual_sales is not None and r.expected_sales]
            if not judged:
                hit_rates.append(None)
                continue
            hits = sum(
                1
                for r in judged
                if abs(to_float(r.actual_sales) - to_float(r.expected_sales)) / to_float(r.expected_sales)
                <= HIT_TOLERANCE
            )
            hit_rates.append(hits / len(judged))

        # 当前 mode 取该店最近一条命中率记录
        latest = (
            await session.scalars(
                select(ForecastAccuracy)
                .where(ForecastAccuracy.store_id == store.id)
                .order_by(ForecastAccuracy.week_start.desc())
                .limit(1)
            )
        ).first()
        mode = latest.mode if latest is not None else "auto"
        last_two = hit_rates[-2:]
        last_four = hit_rates
        switched = None
        if all(r is not None and r < HIT_RATE_THRESHOLD for r in last_two) and mode == "auto":
            mode = "manual"
            switched = "manual"
        elif all(r is not None and r >= HIT_RATE_THRESHOLD for r in last_four) and mode == "manual":
            mode = "auto"
            switched = "auto"

        # 每周一行 UPSERT（store_id + week_start 唯一），mode 随最新状态落库
        for week, rate in zip(weeks, hit_rates, strict=True):
            if rate is None:
                continue
            values = {
                "tenant_id": tenant_id,
                "store_id": store.id,
                "week_start": week,
                "hit_rate": round(rate, 4),
                "mode": mode,
            }
            await session.execute(
                pg_upsert(
                    ForecastAccuracy, values, ["store_id", "week_start"],
                    {"hit_rate": values["hit_rate"], "mode": values["mode"]},
                )
            )
        await session.commit()

        if switched == "manual":
            await session.execute(
                Alert.__table__.insert().values(
                    tenant_id=tenant_id,
                    store_id=store.id,
                    level="warn",
                    alert_type="forecast_manual",
                    title="备货预测已转人工建议模式",
                    payload={"hit_rate": [r for r in last_two if r is not None]},
                    status="open",
                    due_at=None,
                )
            )
            await session.commit()
        if switched:
            logger.info("备货预测模式切换", tenant_id=tenant_id, store_id=store.id, mode=mode)

        return {
            "weeks": [
                {"week_start": w.isoformat(), "hit_rate": r} for w, r in zip(weeks, hit_rates, strict=True)
            ],
            "mode": mode,
        }


async def run_forecast(tomorrow: str | None = None) -> dict:
    """次日备货建议主入口：返回 {stores, items}。"""
    target = validate_date(tomorrow, date.today() + timedelta(days=1))
    stores = 0
    items_total = 0
    async for tenant, store in iter_active_stores():
        written = await _per_store(store, tenant.id, target)
        accuracy = await _update_forecast_accuracy(store, tenant.id)
        items_total += written
        if written:
            stores += 1
        logger.debug(
            "门店备货建议完成", tenant_id=tenant.id, store_id=store.id, items=written, mode=accuracy["mode"]
        )

    logger.info("次日备货建议完成", date=target.isoformat(), stores=stores, items=items_total)
    return {"stores": stores, "items": items_total, "rows_affected": items_total}
