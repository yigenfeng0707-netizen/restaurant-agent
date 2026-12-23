"""知识库问答技能 kb_qa（spec 03 §3.1）：RAG 片段由编排侧注入，技能不直接查库。"""

from __future__ import annotations

from app.agent.prompts import TEMPLATES, render
from app.agent.skills import SkillResult, fallback_result, register_skill
from app.agent.state import DialogContext
from app.core.tenant import TenantContext
from app.llm.gateway.client import AllProvidersDownError, QuotaExhaustedError, gateway


@register_skill("kb_qa")
async def run(ctx: DialogContext, tenant_ctx: TenantContext | None = None) -> SkillResult:
    """知识库问答：ctx.kb_hits 检索片段进 prompt，走 gateway customer_chat 场景。"""
    try:
        prompt = render(
            TEMPLATES["kb_qa"],
            store_name=ctx.store_name,
            kb_version=ctx.kb_version if ctx.kb_version is not None else "最新",
            kb_hits="\n".join(f"- {h}" for h in ctx.kb_hits) if ctx.kb_hits else "无",
            history=ctx.history_text(),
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
            max_tokens=256,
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
        return fallback_result(f"kb_qa 技能异常:{e}")
