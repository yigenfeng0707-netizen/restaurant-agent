"""人工转接技能 escalate_human（spec 03 §3.6）：转接安抚话术 + 夜间追加句。"""

from __future__ import annotations

from app.agent.prompts import TEMPLATES, render
from app.agent.skills import SkillResult, register_skill
from app.agent.state import DialogContext
from app.core.tenant import TenantContext
from app.llm.gateway.client import AllProvidersDownError, QuotaExhaustedError, gateway

# 夜间追加句（模板渲染失败时的兜底）
_NIGHT_SUFFIX = "店主目前不在店内，已为您留言，预计 {next_open} 会与您联系。"


@register_skill("escalate_human")
async def run(ctx: DialogContext, tenant_ctx: TenantContext | None = None) -> SkillResult:
    """生成转接安抚话术（≤60 字）+ 夜间追加句；模型不可用时纯模板兜底。"""
    reason = ctx.escalate_reason or "顾客需要人工服务"
    try:
        prompt = render(
            TEMPLATES["escalate_human"],
            escalate_reason=reason,
            is_night="是" if ctx.is_night else "否",
            next_open=ctx.next_open or "明日开店后",
        )
        resp = await gateway.chat(
            scene="customer_chat",
            tenant_id=ctx.tenant_id,
            store_id=ctx.store_id,
            messages=[
                {"role": "system", "content": prompt},
                {"role": "user", "content": ctx.user_msg},
            ],
            max_tokens=120,
            temperature=0.0,
        )
        text = resp.content.strip()
        if not text:
            raise ValueError("空回复")
        return SkillResult(
            text=text,
            need_handoff=True,
            handoff_reason=reason,
            usage_tokens=resp.usage.total_tokens,
            meta={"model": resp.model},
        )
    except (AllProvidersDownError, QuotaExhaustedError):
        raise  # 评审 P1：Provider 级异常交由编排层话术库兜底，不可吞掉
    except Exception as e:  # noqa: BLE001
        # 纯模板兜底（零模型路径）
        text = "您的问题已为您转接门店负责人，请稍等。"
        if ctx.is_night and not ctx.staff_on_duty:
            text += _NIGHT_SUFFIX.format(next_open=ctx.next_open or "明日开店后")
        return SkillResult(text=text, need_handoff=True, handoff_reason=reason, meta={"fallback": str(e)})
