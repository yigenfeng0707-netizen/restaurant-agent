"""编排主流程（spec 03 §8.1）：意图 → 技能 → 护栏 → 兜底 → 落库。

消费会话队列消息侧入口：
    msg = {msg_id, tenant_id, store_id, channel, content:{text},
           customer:{customer_hash}, trace_id, session_key?}

与 RAG 的衔接通过注入的 retriever 回调实现（默认 None 时 kb_hits=[]），
编排层不直接 import app.rag/app.service/app.platforms，避免循环依赖。
日志全程不输出顾客明文（content 字段名不进日志或打码）。
"""

from __future__ import annotations

import time
from typing import Any, Protocol

from app.agent.fallback import is_urgent_intent, script_bank_reply
from app.agent.guardrail import GuardResult
from app.agent.guardrail import engine as guardrail_engine
from app.agent.intent import classify
from app.agent.router import pick
from app.agent.skills import SkillResult, get_skill
from app.agent.state import DialogContext, append_turn, load_state, save_tenant_ctx
from app.core.logging import get_logger
from app.core.tenant import TenantContext
from app.db.session import AsyncSessionFactory
from app.llm.gateway.client import AllProvidersDownError, QuotaExhaustedError
from app.models.message import AgentReply

logger = get_logger("app.agent.orchestrator")

# 护栏命中时 AgentReply.guardrail_hit 取值
_GUARDRAIL_HIT_BLOCKED = "blocked"


class Retriever(Protocol):
    """RAG 检索协议（由 tasks/worker 注入；编排层不依赖 app.rag）。

    实现示例：
        async def retrieve(ctx: DialogContext, text: str) -> list[str]:
            hits = await rag_service.search(ctx.store_id, text)
            ctx.rag_top_score = hits[0].score if hits else 0.0
            return [h.content for h in hits]
    """

    async def __call__(self, ctx: DialogContext, text: str) -> list[str]: ...


def _build_ctx(
    msg: dict[str, Any],
    intent_result: Any,
    slots: dict[str, str],
    history: list[dict[str, Any]],
    kb_hits: list[str],
) -> DialogContext:
    """组装对话上下文。"""
    content = msg.get("content") or {}
    customer = msg.get("customer") or {}
    text = content.get("text", "") if isinstance(content, dict) else ""
    return DialogContext(
        tenant_id=int(msg.get("tenant_id", 0) or 0),
        store_id=int(msg.get("store_id", 0) or 0),
        session_key=str(msg.get("session_key") or msg.get("msg_id", "")),
        channel=str(msg.get("channel", "")),
        customer_hash=str(customer.get("customer_hash", "")),
        trace_id=str(msg.get("trace_id", "")),
        role="customer",
        messages=history,
        user_msg=text,
        intent=intent_result.intent,
        intent_confidence=intent_result.confidence,
        slots=slots,
        kb_hits=kb_hits,
        fallback_mode=False,
    )


async def _persist_reply(
    msg: dict[str, Any],
    draft_text: str,
    final_text: str,
    guard: GuardResult,
    skill_result: SkillResult | None,
    fallback_mode: bool,
) -> None:
    """写 AgentReply（draft_text/final_text/guardrail_rules/needs_handoff/handoff_reason）。

    评审 E2E：message_id 取队列消息的 message_id 字段（webhook 落库后的 DB 主键），
    不再用平台 msg_id（"wechat_mp:xxx" 非数值，导致 AgentReply 永不落库）。
    """
    try:
        message_id = int(msg.get("message_id") or 0)
        if message_id <= 0:
            logger.warning("队列消息缺 message_id，跳过 AgentReply 落库", trace_id=msg.get("trace_id", ""))
            return
        async with AsyncSessionFactory() as session:
            reply = AgentReply(
                tenant_id=int(msg.get("tenant_id", 0) or 0),
                store_id=int(msg.get("store_id", 0) or 0),
                message_id=message_id,
                draft_text=draft_text[:2000],
                final_text=final_text[:2000],
                guardrail_hit=_GUARDRAIL_HIT_BLOCKED if guard.blocked else "none",
                guardrail_rules=guard.hit_rules,
                needs_handoff=bool(guard.handoff_reason or (skill_result.need_handoff if skill_result else False)),
                handoff_reason=(guard.handoff_reason or (skill_result.handoff_reason if skill_result else ""))[:64] or None,
                tokens_used=(skill_result.usage_tokens if skill_result else 0),
            )
            session.add(reply)
            await session.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("AgentReply 落库失败（不影响主流程）", trace_id=msg.get("trace_id", ""), error=str(e))


async def handle(msg: dict[str, Any], retriever: Retriever | None = None) -> dict[str, Any]:
    """编排主入口：消费会话队列消息并返回 {reply, handoff, usage}。

    流程：set_tenant_context → 意图 classify → router.pick → RAG 检索（注入回调）
    → 技能 run → check_in/check_out 护栏 → 模型故障时话术库兜底 → 写 AgentReply。
    """
    trace_id = str(msg.get("trace_id", ""))
    started = time.monotonic()
    tenant_id = int(msg.get("tenant_id", 0) or 0)
    store_id = int(msg.get("store_id", 0) or 0)
    content = msg.get("content") or {}
    text = content.get("text", "") if isinstance(content, dict) else ""
    session_key = str(msg.get("session_key") or msg.get("msg_id", ""))

    # 顾客明文不进日志：仅记长度与指纹前 4 位
    logger.info(
        "编排收到消息",
        trace_id=trace_id,
        tenant_id=tenant_id,
        store_id=store_id,
        channel=msg.get("channel"),
        text_len=len(text),
        text_digest=abs(hash(text)) % 10000,
    )

    # 1. 注入租户上下文
    save_tenant_ctx(tenant_id, store_id, role="owner")
    tenant_ctx: TenantContext | None = TenantContext(tenant_id=tenant_id, store_id=store_id)

    # 2. 意图识别（规则优先，模型兜底，异常降级）
    intent_result = await classify(text, tenant_id, store_id)
    skill_name = pick(intent_result.intent, slots=intent_result.slots, text=text)

    # 评审 P1：ops_query 限店主身份（spec 03 §2.2）——顾客消息线不允许触发经营查询。
    # 队列消息来自顾客侧 webhook（role=customer）；店主小程序查报走的独立接口。
    if intent_result.intent == "ops_query":
        logger.info(
            "顾客消息触发经营查询，拒绝并转闲聊处理",
            trace_id=trace_id, tenant_id=tenant_id,
        )
        return {
            "reply": "经营数据仅对店主开放，请在店主小程序中查看。",
            "handoff": False,
            "usage": 0,
            "trace_id": trace_id,
            "intent": intent_result.intent,
            "skill": "ops_query",
            "guardrail_rules": [],
            "notify_owner": False,
            "fallback": False,
        }

    logger.info(
        "意图识别完成",
        trace_id=trace_id,
        intent=intent_result.intent,
        confidence=intent_result.confidence,
        source=intent_result.source,
        skill=skill_name,
    )

    # 3. 组装上下文（历史 + RAG 检索，由注入回调提供）
    state_key = DialogContext(
        tenant_id=tenant_id, store_id=store_id, session_key=session_key
    ).state_key()
    history = await load_state(state_key)
    kb_hits: list[str] = []
    ctx = _build_ctx(msg, intent_result, dict(intent_result.slots), history, kb_hits)
    if retriever is not None:
        try:
            kb_hits = await retriever(ctx, text)
            ctx.kb_hits = kb_hits
        except Exception as e:  # noqa: BLE001
            logger.warning("RAG 检索回调失败，kb_hits 为空", trace_id=trace_id, error=str(e))

    # 评审 A9：R6 的知识库覆盖判定用原始相关性分数（余弦相似度 0..1），
    # 不能用 RRF 融合分（量级 ~0.03，与 RAG_MIN_SCORE=0.55 不可比）
    try:
        from app.rag.index import hybrid_search

        hits = await hybrid_search(tenant_id, store_id, text)
        if hits:
            ctx.rag_top_score = float(hits[0].raw_score or 0.0)
    except Exception as e:  # noqa: BLE001 - 检索不可用时保持 0（R6 按"未覆盖"兜底）
        logger.warning("rag_top_score 计算失败，保持 0", trace_id=trace_id, error=str(e))

    # 评审债务：技能/护栏数据装配（store_name/order_info/order_snapshot/standard_answers），
    # 内部全量降级，失败不阻断
    from app.agent.context import assemble as assemble_context

    await assemble_context(ctx)

    # 4. 入口护栏（R1 食安 / R2 医疗 / R3 平台规则 / R5 夜间纠纷）
    guard_in = await guardrail_engine.check_in(text, ctx)
    if guard_in.blocked:
        logger.info("入口护栏命中，短路返回", trace_id=trace_id, rules=guard_in.hit_rules)
        await append_turn(state_key, "assistant", guard_in.final_text)
        await _persist_reply(msg, draft_text="", final_text=guard_in.final_text, guard=guard_in, skill_result=None, fallback_mode=False)
        return {
            "reply": guard_in.final_text,
            "handoff": bool(guard_in.handoff_reason),
            "usage": 0,
            "trace_id": trace_id,
            "intent": intent_result.intent,
            "skill": skill_name,
            "guardrail_rules": guard_in.hit_rules,
            "notify_owner": guard_in.notify_owner,
            "fallback": False,
        }

    # 5. 技能执行（模型故障降级话术库直答）
    skill_fn = get_skill(skill_name) or get_skill("kb_qa")
    skill_result: SkillResult | None = None
    fallback_mode = False
    try:
        skill_result = await skill_fn(ctx, tenant_ctx)
    except (AllProvidersDownError, QuotaExhaustedError) as e:
        logger.warning("模型全链路故障，降级话术库直答", trace_id=trace_id, error=str(e))
        fallback_text = await script_bank_reply(store_id, tenant_id, intent_result.intent)
        skill_result = SkillResult(
            text=fallback_text,
            need_handoff=is_urgent_intent(intent_result.intent),
            handoff_reason="模型故障,话术库直答" if is_urgent_intent(intent_result.intent) else "",
            meta={"fallback": str(e)},
        )
        fallback_mode = True

    draft_text = skill_result.text

    # 6. 出口护栏（R1 预设话术 / R2 / R3 / R4 价格承诺 / R6 低置信）
    guard_out = await guardrail_engine.check_out(draft_text, ctx)
    final_text = guard_out.final_text if guard_out.blocked else draft_text
    need_handoff = bool(
        guard_out.handoff_reason or guard_in.handoff_reason or skill_result.need_handoff
    )

    # 7. 写会话历史与 AgentReply
    await append_turn(state_key, "user", text)
    await append_turn(state_key, "assistant", final_text)
    await _persist_reply(msg, draft_text, final_text, guard_out, skill_result, fallback_mode)

    latency_ms = int((time.monotonic() - started) * 1000)
    logger.info(
        "编排完成",
        trace_id=trace_id,
        intent=intent_result.intent,
        skill=skill_name,
        fallback=fallback_mode,
        handoff=need_handoff,
        guardrails=guard_out.hit_rules,
        latency_ms=latency_ms,
        tokens=skill_result.usage_tokens,
    )
    return {
        "reply": final_text,
        "handoff": need_handoff,
        "usage": skill_result.usage_tokens,
        "trace_id": trace_id,
        "intent": intent_result.intent,
        "skill": skill_name,
        "guardrail_rules": guard_out.hit_rules,
        "notify_owner": guard_out.notify_owner,
        "fallback": fallback_mode,
    }


__all__ = ["Retriever", "handle"]
