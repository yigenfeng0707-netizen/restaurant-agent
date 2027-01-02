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
from datetime import UTC, datetime
from typing import Any, Protocol

from app.agent.fallback import is_urgent_intent, script_bank_reply
from app.agent.guardrail import GuardResult
from app.agent.guardrail import engine as guardrail_engine
from app.agent.intent import classify
from app.agent.router import pick
from app.agent.skills import SkillResult, get_skill
from app.agent.state import DialogContext, append_turn, load_state, save_tenant_ctx
from app.config import get_settings
from app.core.exceptions import RateLimitedError
from app.core.logging import get_logger
from app.core.ratelimit import RateLimiter
from app.core.redis import get_redis
from app.core.tenant import TenantContext
from app.db.session import AsyncSessionFactory
from app.llm.gateway.client import AllProvidersDownError, QuotaExhaustedError
from app.models.message import AgentReply, Message, Session

logger = get_logger("app.agent.orchestrator")

# 护栏命中时 AgentReply.guardrail_hit 取值
_GUARDRAIL_HIT_BLOCKED = "blocked"

# 阶段 1/3：启用有界工具循环的技能（consult/chitchat→kb_qa，reserve→reservation，
# complain→complaint_handle）；urge/escalate 保持既有确定性技能路径，逐步灰度。
# 店主侧经营问答（brief_query/stock_query/ops_query）走 owner_assistant 独立入口。
TOOL_LOOP_SKILLS = frozenset({"kb_qa", "reservation", "complaint_handle"})


class Retriever(Protocol):
    """RAG 检索协议（由 tasks/worker 注入；编排层不依赖 app.rag）。

    实现示例：
        async def retrieve(ctx: DialogContext, text: str) -> list[str]:
            hits = await rag_service.search(ctx.store_id, text)
            ctx.rag_top_score = hits[0].score if hits else 0.0
            return [h.content for h in hits]
    """

    async def __call__(self, ctx: DialogContext, text: str) -> list[str]: ...


# handoff 且模型文本不宜直接外发时，仅向顾客发送的固定人工受理提示（非模型生成）
HANDOFF_HOLD_REPLY = (
    "亲，您的问题已记录，已为您转接门店负责人人工处理，店长会尽快回复您～"
)


def _resolve_session_key(msg: dict[str, Any]) -> str:
    """会话键优先级：显式 session_key → session_id → customer_hash → msg_id（最后兜底）。"""
    explicit = str(msg.get("session_key") or "").strip()
    if explicit:
        return explicit
    store_id = int(msg.get("store_id", 0) or 0)
    if msg.get("session_id"):
        return f"sess-{msg['session_id']}"
    customer_hash = str((msg.get("customer") or {}).get("customer_hash", "") or "").strip()
    if customer_hash:
        return f"cust-{store_id}-{customer_hash}"
    return f"msg-{msg.get('msg_id', '')}"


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
        session_key=_resolve_session_key(msg),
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


# 限流命中时的回复（spec C5：超限不调用大模型，转人工并通知店主）
_CUSTOMER_LIMIT_REPLY = (
    "亲，您今天的消息有点多啦，小店回复不过来了～已为您转接人工客服，店主会尽快回复您。"
)
_STORE_LIMIT_REPLY = (
    "亲，本店今日咨询量已达上限，已为您记录并转人工客服，店主会尽快回复您。"
)


async def _check_turn_limits(
    tenant_id: int, store_id: int, customer_hash: str
) -> dict[str, str] | None:
    """C5 限流闸口：顾客 10 分钟 30 轮、单店单日 500 轮、租户咨询 2 QPS。

    - 顾客/单店轮次超限：返回 {reason, reply}，编排层发限流话术转人工；
    - 租户 QPS 超限：抛出 RateLimitedError，由队列消费侧退避重投（瞬时拥塞不给顾客发话术）；
    - 计数失败（Redis 故障）：fail-open 放行，避免基础设施抖动阻断顾客消息。
    """
    limiter = RateLimiter(get_redis())
    if customer_hash:
        try:
            await limiter.check_customer_session(store_id, customer_hash)
        except RateLimitedError:
            return {"reason": "customer_burst", "reply": _CUSTOMER_LIMIT_REPLY}
        except Exception as e:  # Redis 异常：fail-open
            logger.warning("顾客会话限流计数失败，放行", store_id=store_id, error=str(e))
    try:
        await limiter.check_store_daily_turn(store_id)
    except RateLimitedError:
        return {"reason": "store_daily_limit", "reply": _STORE_LIMIT_REPLY}
    except Exception as e:  # Redis 异常：fail-open
        logger.warning("单店日轮次限流计数失败，放行", store_id=store_id, error=str(e))
    try:
        await limiter.check_tenant_consult(tenant_id)
    except RateLimitedError:
        raise  # 瞬时拥塞：交由队列退避重投
    except Exception as e:  # Redis 异常：fail-open
        logger.warning("租户 QPS 限流计数失败，放行", tenant_id=tenant_id, error=str(e))
    return None


async def _mark_session_handoff(msg: dict[str, Any]) -> None:
    """转人工时把 Session.status 置为 handoff 并写 handoff_at（失败仅告警，不阻断回复）。"""
    try:
        from sqlalchemy import select

        async with AsyncSessionFactory() as session:
            sid = msg.get("session_id")
            if not sid and msg.get("message_id"):
                row = (
                    await session.execute(
                        select(Message.session_id).where(Message.id == int(msg["message_id"]))
                    )
                ).first()
                sid = row[0] if row else None
            if not sid:
                return
            sess = (
                await session.execute(select(Session).where(Session.id == int(sid)))
            ).scalar_one_or_none()
            if sess is not None and sess.status != "handoff":
                sess.status = "handoff"
                sess.handoff_at = datetime.now(UTC)
                await session.commit()
    except Exception as e:
        logger.warning("会话转人工状态落库失败（不影响主流程）", error=str(e))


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
    except Exception as e:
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
    session_key = _resolve_session_key(msg)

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

    # 1.5 限流（C5）：同一顾客 10 分钟 30 轮 / 单店单日 500 轮，超限不调模型转人工
    customer_hash = str((msg.get("customer") or {}).get("customer_hash", ""))
    rate_limited = await _check_turn_limits(tenant_id, store_id, customer_hash)
    if rate_limited is not None:
        logger.info("到达限流上限，转人工处理", trace_id=trace_id, reason=rate_limited["reason"])
        await append_turn(
            DialogContext(tenant_id=tenant_id, store_id=store_id, session_key=session_key).state_key(),
            "assistant",
            rate_limited["reply"],
        )
        await _persist_reply(
            msg, draft_text="", final_text=rate_limited["reply"],
            guard=GuardResult(blocked=False, final_text="", hit_rules=[], handoff_reason="rate_limited"),
            skill_result=None, fallback_mode=False,
        )
        await _mark_session_handoff(msg)
        return {
            "reply": rate_limited["reply"],
            "handoff": True,
            "auto_send": True,
            "usage": 0,
            "trace_id": trace_id,
            "intent": "rate_limited",
            "skill": "rate_limited",
            "guardrail_rules": [],
            "notify_owner": True,
            "fallback": False,
            "rate_limited": rate_limited["reason"],
        }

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

    # 3. 组装上下文（历史 + RAG 检索）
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
        except Exception as e:
            logger.warning("RAG 检索回调失败，kb_hits 为空", trace_id=trace_id, error=str(e))

        # 评审 A9：R6 用原始相关性分数（余弦 0..1）而非 RRF 融合分（~0.03）
        try:
            from app.rag.index import hybrid_search

            hits = await hybrid_search(tenant_id, store_id, text)
            if hits:
                ctx.rag_top_score = float(hits[0].raw_score or 0.0)
        except Exception as e:
            logger.warning("rag_top_score 计算失败，保持 0", trace_id=trace_id, error=str(e))
    else:
        # 默认生产路径（worker 未注入回调时）：单次 hybrid_search 同时回填模型片段与 R6 原始分。
        # 修复此前仅取 raw_score 却漏填 kb_hits，导致线上 RAG 注入恒空且重复检索的问题。
        try:
            from app.rag.index import hybrid_search

            hits = await hybrid_search(tenant_id, store_id, text)
            ctx.kb_hits = [h.content for h in hits if getattr(h, "content", "")][:5]
            if hits:
                ctx.rag_top_score = float(hits[0].raw_score or 0.0)
        except Exception as e:
            logger.warning("默认 RAG 检索失败，kb_hits 为空", trace_id=trace_id, error=str(e))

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
        if guard_in.handoff_reason:
            await _mark_session_handoff(msg)
        return {
            "reply": guard_in.final_text,
            "handoff": bool(guard_in.handoff_reason),
            "auto_send": True,
            "usage": 0,
            "trace_id": trace_id,
            "intent": intent_result.intent,
            "skill": skill_name,
            "guardrail_rules": guard_in.hit_rules,
            "notify_owner": guard_in.notify_owner,
            "fallback": False,
        }

    # 5. 技能执行（阶段 1：优先有界工具循环；不可用/超时回退既有技能；模型故障降级话术库）
    settings = get_settings()
    skill_fn = get_skill(skill_name) or get_skill("kb_qa")
    skill_result: SkillResult | None = None
    fallback_mode = False
    tool_loop_used = False
    try:
        if settings.tool_loop_enabled and skill_name in TOOL_LOOP_SKILLS:
            from app.agent.tool_loop import run_tool_loop

            try:
                loop_res = await run_tool_loop(ctx, tenant_ctx)
            except (AllProvidersDownError, QuotaExhaustedError):
                raise
            except Exception as e:
                logger.warning(
                    "工具循环异常，回退既有技能", trace_id=trace_id, skill=skill_name, error=str(e)
                )
                loop_res = None
            if loop_res is not None and not loop_res.fallback and loop_res.text:
                skill_result = SkillResult(
                    text=loop_res.text,
                    usage_tokens=loop_res.usage_tokens,
                    need_handoff=loop_res.handoff,
                    handoff_reason=loop_res.handoff_reason,
                    meta={
                        "tool_loop": True,
                        "tools": loop_res.tool_names,
                        "steps": loop_res.steps,
                        "proposal_ids": loop_res.proposal_ids,
                        "notify_owner": loop_res.notify_owner,
                    },
                )
                tool_loop_used = True
        if skill_result is None:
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
    # 仅「护栏改写/固定兜底」属于安全预设话术可直接外发；纯技能自由文本触发 handoff 时只发固定受理语
    auto_send = not (need_handoff and not guard_out.blocked and not fallback_mode)
    if need_handoff:
        await _mark_session_handoff(msg)

    # 7. 写会话历史与 AgentReply
    await append_turn(state_key, "user", text)
    await append_turn(state_key, "assistant", final_text)
    await _persist_reply(msg, draft_text, final_text, guard_out, skill_result, fallback_mode)

    # 7.5 长期记忆（阶段 4）：从顾客消息抽取忌口/偏好等结构化短句（有界、去重、失败不阻断）
    if customer_hash:
        try:
            from app.service.memory_svc import extract_and_remember

            await extract_and_remember(
                tenant_id=tenant_id,
                store_id=store_id,
                scope="customer",
                subject_key=customer_hash,
                text=text,
            )
        except Exception as e:
            logger.warning("顾客长期记忆写入失败（不影响主流程）", trace_id=trace_id, error=str(e))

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
        "auto_send": auto_send,
        "usage": skill_result.usage_tokens,
        "trace_id": trace_id,
        "intent": intent_result.intent,
        "skill": skill_name,
        "guardrail_rules": guard_out.hit_rules,
        "notify_owner": bool(guard_out.notify_owner or skill_result.meta.get("notify_owner")),
        "fallback": fallback_mode,
        "tool_loop": tool_loop_used,
    }


__all__ = ["Retriever", "handle"]
