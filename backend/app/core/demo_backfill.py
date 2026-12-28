"""演示环境数据回填：聚合近 N 天指标 + 生成简报/备货，让门店端开箱即有数据。

仅在 RA_DEMO_MODE=true 时执行；生产环境（含 staging）不会运行。单个任务失败只记录日志，
不影响空间启动。
"""

from __future__ import annotations

import asyncio


async def run(days: int = 14) -> None:
    from datetime import date, timedelta

    from app.config import get_settings
    from app.core.logging import get_logger
    from app.tasks.jobs.brief import run_briefing
    from app.tasks.jobs.forecast_job import run_forecast
    from app.tasks.jobs.metrics_daily import run_metrics_daily

    logger = get_logger("app.core.demo_backfill")
    if not get_settings().demo_mode:
        print("[backfill] 非演示模式，跳过")
        return

    today = date.today()
    ok = 0
    for offset in range(days, -1, -1):
        d = today - timedelta(days=offset)
        try:
            await run_metrics_daily(d.isoformat())
            ok += 1
        except Exception as exc:
            logger.warning("指标回填失败", date=d.isoformat(), error=str(exc))

    for name, job in (("简报", run_briefing), ("备货", run_forecast)):
        try:
            await job()
        except Exception as exc:
            print(f"[backfill] {name}生成失败：{exc}")

    await _humanize_brief_text()
    await _seed_demo_printer()
    print(f"[backfill] 指标回填 {ok}/{days + 1} 天，简报与备货已生成")


async def _seed_demo_printer() -> None:
    """演示环境预置一台 mock 打印机，让订单页「打印」开箱可用。"""
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.print import Printer
    from app.models.tenant import Store

    try:
        with without_tenant_filter():
            async with AsyncSessionFactory() as session:
                store = (
                    await session.scalars(select(Store).order_by(Store.id).limit(1))
                ).first()
                if store is None:
                    return
                exists = (
                    await session.scalars(
                        select(Printer.id).where(
                            Printer.tenant_id == store.tenant_id,
                            Printer.store_id == store.id,
                        )
                    )
                ).first()
                if exists is not None:
                    return
                session.add(
                    Printer(
                        tenant_id=store.tenant_id,
                        store_id=store.id,
                        name="前台小票机",
                        provider="mock",
                        sn="MOCK-DEMO",
                        is_default=True,
                        status="active",
                    )
                )
                await session.commit()
                print("[backfill] 已创建演示 mock 打印机")
    except Exception as exc:  # 打印预置失败不影响空间启动
        print(f"[backfill] 演示打印机创建失败：{exc}")


async def _humanize_brief_text(limit: int = 5) -> None:
    """mock 模型会把提示词原样回显：演示环境用结构化模板重写简报正文。"""
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.report import Briefing

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            rows = (
                await session.scalars(select(Briefing).order_by(Briefing.id.desc()).limit(limit))
            ).all()
            for row in rows:
                if not row.content_text or "（mock）" not in row.content_text:
                    continue
                content = row.content or {}
                metrics = content.get("metrics") or {}
                top = content.get("top5") or []
                top_text = "、".join(
                    f"{t.get('name')} {t.get('qty')} 份" for t in top[:3] if isinstance(t, dict)
                ) or "暂无销量数据"
                anomalies = content.get("anomalies") or []
                anomaly_lines = []
                for a in anomalies:
                    text = (a.get("text") or a.get("detail") or "") if isinstance(a, dict) else str(a)
                    if text:
                        anomaly_lines.append("- " + str(text))
                row.content_text = "\n".join(
                    [
                        "【结论】",
                        f"1. 昨日营收 {float(metrics.get('revenue') or 0):.0f} 元，"
                        f"订单 {int(metrics.get('order_count') or 0)} 单，"
                        f"客单价 {float(metrics.get('avg_ticket') or 0):.1f} 元。",
                        f"2. 热销前三：{top_text}。",
                        f"3. 环比上周同日 {float(content.get('wow_pct') or 0):+.1f}%。",
                        "【异常】",
                        *(anomaly_lines or ["- 无"]),
                    ]
                )
            await session.commit()


if __name__ == "__main__":
    asyncio.run(run())
