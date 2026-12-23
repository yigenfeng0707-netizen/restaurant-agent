"""报表应用服务（spec 01 §2.3 report_svc）。

薄封装：日简报与月度台账生成，供 api/routers/admin 与 miniapp 调用。
"""

from __future__ import annotations

from app.tasks.jobs.brief import run_briefing
from app.tasks.jobs.ledger import run_monthly_ledger

__all__ = ["build_daily_brief", "build_monthly_ledger"]


async def build_daily_brief(date_str: str | None = None) -> dict:
    """生成每日经营简报（默认昨日），返回 {stores, briefs}。"""
    return await run_briefing(date_str)


async def build_monthly_ledger(year: int | None = None, month: int | None = None) -> dict:
    """生成月度台账（默认上月），返回汇总。"""
    return await run_monthly_ledger(year, month)
