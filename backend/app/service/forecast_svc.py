"""备货预测应用服务（spec 01 §2.3 forecast_svc）。

薄封装：次日备货建议主入口，供 api/routers/miniapp/forecast 与调度器调用。
"""

from __future__ import annotations

from app.tasks.jobs.forecast_job import run_forecast

__all__ = ["forecast_next_day"]


async def forecast_next_day(tomorrow: str | None = None) -> dict:
    """生成次日备货建议（默认明天），返回 {stores, items, rows_affected}。"""
    return await run_forecast(tomorrow)
