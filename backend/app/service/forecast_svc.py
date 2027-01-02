"""备货预测应用服务（spec 01 §2.3 forecast_svc）。

薄封装：次日备货建议主入口，供 api/routers/miniapp/forecast 与调度器调用；
阶段 2 新增「备货转采购单提案」：把某日备货建议聚合为 pending 提案，
店长确认后由提案账本的确定性执行器生成采购单。
"""

from __future__ import annotations

from datetime import date

from app.tasks.jobs.forecast_job import run_forecast

__all__ = ["build_purchase_order_proposal", "forecast_next_day"]


async def forecast_next_day(tomorrow: str | None = None) -> dict:
    """生成次日备货建议（默认明天），返回 {stores, items, rows_affected}。"""
    return await run_forecast(tomorrow)


async def build_purchase_order_proposal(
    *, tenant_id: int, store_id: int, suggest_date: date | None = None
) -> dict:
    """把备货建议聚合为采购单提案（仅提案，店长确认后执行）。

    - 指定 suggest_date 取该日建议；不指定则取最近一期有建议的日期；
    - 无建议或全部建议数量为 0 时返回 ok=False；
    - 同参数 10 分钟内幂等复用同一提案。
    """
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.report import RestockSuggestion
    from app.service.proposal_svc import create_proposal

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            base = select(RestockSuggestion).where(
                RestockSuggestion.tenant_id == tenant_id,
                RestockSuggestion.store_id == store_id,
                RestockSuggestion.suggested_qty > 0,
            )
            if suggest_date is None:
                latest = (
                    await session.execute(
                        base.order_by(RestockSuggestion.suggest_date.desc()).limit(1)
                    )
                ).scalars().first()
                if latest is None:
                    return {"ok": False, "error": "no_suggestions", "message": "暂无备货建议可转采购单"}
                target_date = latest.suggest_date
            else:
                target_date = suggest_date
            rows = (
                await session.execute(
                    base.where(RestockSuggestion.suggest_date == target_date).order_by(
                        RestockSuggestion.id
                    )
                )
            ).scalars().all()

    items = [
        {
            "suggestion_id": r.id,
            "item_name": r.item_name,
            "qty": round(float(r.suggested_qty), 2),
            "qty_low": float(r.qty_low) if r.qty_low is not None else None,
            "qty_high": float(r.qty_high) if r.qty_high is not None else None,
            "confidence": float(r.confidence) if r.confidence is not None else None,
        }
        for r in rows
    ]
    if not items:
        return {"ok": False, "error": "no_suggestions", "message": "该日暂无备货建议可转采购单"}

    proposal = await create_proposal(
        tenant_id=tenant_id,
        store_id=store_id,
        action_type="purchase_order",
        payload={"suggest_date": target_date.isoformat(), "items": items, "source": "forecast"},
    )
    return {
        "ok": True,
        "proposal": proposal,
        "suggest_date": target_date.isoformat(),
        "items_count": len(items),
    }
