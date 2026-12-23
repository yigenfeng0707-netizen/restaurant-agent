"""简报查询技能 brief_query（spec 03 §3.5，店主侧）：ctx.daily_metrics 进模板。"""

from __future__ import annotations

from app.agent.prompts import TEMPLATES, render
from app.agent.skills import SkillResult, fallback_result, register_skill
from app.agent.state import DialogContext
from app.core.tenant import TenantContext
from app.llm.gateway.client import AllProvidersDownError, QuotaExhaustedError, gateway


@register_skill("brief_query")
async def run(ctx: DialogContext, tenant_ctx: TenantContext | None = None) -> SkillResult:
    """简报查询：当日营业数据进模板，走 ops_qa/daily_brief 场景。"""
    try:
        metrics = ctx.daily_metrics or {}
        prompt = render(
            TEMPLATES["brief_query"],
            store_name=ctx.store_name,
            revenue=metrics.get("revenue", "未知"),
            orders=metrics.get("orders", "未知"),
            avg_ticket=metrics.get("avg_ticket", "未知"),
            top5=metrics.get("top5", "未知"),
            bad_reviews=metrics.get("bad_reviews", "未知"),
            stock_alerts=metrics.get("stock_alerts", "无"),
            user_msg=ctx.user_msg,
        )
        resp = await gateway.chat(
            scene="ops_qa",
            tenant_id=ctx.tenant_id,
            store_id=ctx.store_id,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": ctx.user_msg},
            ],
            max_tokens=400,
            temperature=0.0,
        )
        return SkillResult(
            text=resp.content.strip(),
            usage_tokens=resp.usage.total_tokens,
            meta={"model": resp.model, "provider": resp.provider},
        )
    except (AllProvidersDownError, QuotaExhaustedError):
        raise  # 评审 P1：Provider 级异常交由编排层话术库兜底，不可吞掉
    except Exception as e:  # noqa: BLE001
        return fallback_result(f"简报技能异常:{e}")


# 备货查询（ops_query 槽位细分的 stock_query 技能；预测数据由编排侧注入）
@register_skill("stock_query")
async def run_stock(ctx: DialogContext, tenant_ctx: TenantContext | None = None) -> SkillResult:
    """备货查询：复述编排侧注入的备货预测结果，不额外调模型。"""
    try:
        metrics = ctx.daily_metrics or {}
        stock_alerts = metrics.get("stock_alerts") or metrics.get("stock_suggestion")
        if not stock_alerts:
            return SkillResult(
                text="今日暂无备货预警，建议按常规备货量准备。",
                meta={"source": "no_data"},
            )
        text = stock_alerts if isinstance(stock_alerts, str) else str(stock_alerts)
        return SkillResult(text=text[:500], meta={"source": "forecast"})
    except Exception as e:  # noqa: BLE001
        return fallback_result(f"备货技能异常:{e}")
