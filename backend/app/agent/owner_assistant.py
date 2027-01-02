"""店主侧经营助手（阶段 3：brief_query / stock_query / ops_query 纳入工具循环）。

入口：POST /api/v1/miniapp/assistant/chat（店长/设备演示令牌）。
流程：意图识别（ops_query → brief_query/stock_query）→ 上下文装配（历史 + 门店名 + RAG）
→ 有界工具循环（role=owner：get_daily_brief / get_forecast_suggestions /
propose_purchase_order）→ 工具循环不可用时回退既有技能 → 写会话历史。
"""

from __future__ import annotations

from typing import Any

from app.agent.context import assemble as assemble_context
from app.agent.intent import classify
from app.agent.router import pick
from app.agent.skills import get_skill
from app.agent.state import DialogContext, append_turn, load_state, save_tenant_ctx
from app.config import get_settings
from app.core.logging import get_logger
from app.core.tenant import TenantContext

logger = get_logger("app.agent.owner_assistant")

MAX_TEXT_LEN = 500


async def handle_owner(msg: dict[str, Any]) -> dict[str, Any]:
    """处理一条店主经营问答，返回 {reply, intent, skill, tool_loop, tools, steps, proposal_ids}。"""
    tenant_id = int(msg.get("tenant_id", 0) or 0)
    store_id = int(msg.get("store_id", 0) or 0)
    text = str(msg.get("text") or "").strip()
    if not text:
        return {"reply": "", "error": "empty_text"}
    text = text[:MAX_TEXT_LEN]
    user_id = str(msg.get("user_id") or "owner")
    session_key = str(msg.get("session_key") or f"owner:{store_id}:{user_id}")

    save_tenant_ctx(tenant_id, store_id, role="owner")
    tenant_ctx = TenantContext(tenant_id=tenant_id, store_id=store_id, role="owner")

    intent_result = await classify(text, tenant_id, store_id)
    skill_name = pick(intent_result.intent, slots=intent_result.slots, text=text)
    if skill_name not in ("brief_query", "stock_query"):
        skill_name = "kb_qa"

    state_key = DialogContext(
        tenant_id=tenant_id, store_id=store_id, session_key=session_key
    ).state_key()
    history = await load_state(state_key)
    ctx = DialogContext(
        tenant_id=tenant_id,
        store_id=store_id,
        session_key=session_key,
        channel=str(msg.get("channel") or "miniapp"),
        trace_id=str(msg.get("trace_id") or ""),
        role="owner",
        messages=history,
        user_msg=text,
        intent=intent_result.intent,
        intent_confidence=intent_result.confidence,
        slots=dict(intent_result.slots),
        kb_hits=[],
        fallback_mode=False,
    )
    await assemble_context(ctx)
    # 阶段 4 长期记忆：店主侧按 owner:{user_id} 读取（有界、可删）
    owner_subject = f"owner:{user_id}"
    try:
        from app.service.memory_svc import load_memories

        memories = await load_memories(
            tenant_id=tenant_id, store_id=store_id, scope="owner", subject_key=owner_subject
        )
        if memories:
            ctx.memories = memories
    except Exception as e:
        logger.warning("店主长期记忆读取失败（不影响主流程）", error=str(e))
    try:
        from app.rag.index import hybrid_search

        hits = await hybrid_search(tenant_id, store_id, text)
        ctx.kb_hits = [h.content for h in hits if getattr(h, "content", "")][:5]
    except Exception as e:
        logger.warning("店主助手 RAG 检索失败", error=str(e))

    reply = ""
    usage = 0
    used_loop = False
    tool_names: list[str] = []
    steps = 0
    proposal_ids: list[int] = []
    if get_settings().tool_loop_enabled:
        from app.agent.tool_loop import run_tool_loop

        try:
            loop_res = await run_tool_loop(ctx, tenant_ctx)
        except Exception as e:
            logger.warning("店主助手工具循环异常，回退技能", error=str(e))
            loop_res = None
        if loop_res is not None and not loop_res.fallback and loop_res.text:
            reply = loop_res.text
            usage = loop_res.usage_tokens
            tool_names = loop_res.tool_names
            steps = loop_res.steps
            proposal_ids = loop_res.proposal_ids
            used_loop = True

    if not reply:
        skill_fn = get_skill(skill_name) or get_skill("brief_query")
        res = await skill_fn(ctx, tenant_ctx)
        reply = res.text
        usage = res.usage_tokens

    await append_turn(state_key, "user", text)
    await append_turn(state_key, "assistant", reply)
    # 长期记忆写入：从店主消息抽取备注/偏好（「记住：…」等），失败不阻断
    try:
        from app.service.memory_svc import extract_and_remember

        await extract_and_remember(
            tenant_id=tenant_id,
            store_id=store_id,
            scope="owner",
            subject_key=owner_subject,
            text=text,
        )
    except Exception as e:
        logger.warning("店主长期记忆写入失败（不影响主流程）", error=str(e))
    logger.info(
        "店主助手完成",
        intent=intent_result.intent,
        skill=skill_name,
        tool_loop=used_loop,
        steps=steps,
        tools=tool_names,
    )
    return {
        "reply": reply,
        "intent": intent_result.intent,
        "skill": skill_name,
        "tool_loop": used_loop,
        "tools": tool_names,
        "steps": steps,
        "proposal_ids": proposal_ids,
        "usage": usage,
        "fallback": not used_loop,
    }


__all__ = ["handle_owner"]
