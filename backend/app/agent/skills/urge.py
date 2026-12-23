"""催单处理技能 urge_order_handle（spec 03 §3.2）：订单信息由编排侧注入。"""

from __future__ import annotations

from app.agent.prompts import TEMPLATES, render
from app.agent.skills import SkillResult, fallback_result, register_skill
from app.agent.state import DialogContext
from app.core.tenant import TenantContext
from app.llm.gateway.client import AllProvidersDownError, QuotaExhaustedError, gateway

# 无订单信息时的安抚模板（技能级降级，零模型依赖）
_SOOTHE_WITHOUT_ORDER = (
    "亲，非常抱歉让您久等了~ 我马上帮您催一下后厨，"
    "请稍等片刻，出餐后会第一时间为您安排配送。"
)


@register_skill("urge_order_handle")
async def run(ctx: DialogContext, tenant_ctx: TenantContext | None = None) -> SkillResult:
    """催单处理：ctx.order_info（order_id/status/eta/queue_count）进模板。"""
    order = ctx.order_info or {}
    if not order:
        # 无订单信息：走安抚模板，不调模型
        return SkillResult(text=_SOOTHE_WITHOUT_ORDER, need_handoff=False, meta={"no_order": True})

    try:
        eta = order.get("eta_minutes") or order.get("eta")
        prompt = render(
            TEMPLATES["urge_order_handle"],
            store_name=ctx.store_name,
            order_id=order.get("order_id", "未知"),
            order_status=order.get("status", "未知"),
            placed_at=order.get("placed_at", "未知"),
            queue_count=order.get("queue_count", "未知"),
            eta_minutes=eta if eta is not None else "未知",
            user_msg=ctx.user_msg,
        )
        resp = await gateway.chat(
            scene="customer_chat",
            tenant_id=ctx.tenant_id,
            store_id=ctx.store_id,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": ctx.user_msg},
            ],
            kb_version=ctx.kb_version,
            max_tokens=200,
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
        return fallback_result(f"催单技能异常:{e}")
