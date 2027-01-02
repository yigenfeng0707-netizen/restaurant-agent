"""投诉处理技能 complaint_handle（spec 03 §3.3）：JSON 输出 {reply,need_escalate,escalate_reason}。"""

from __future__ import annotations

from app.agent.prompts import TEMPLATES, render
from app.agent.skills import SkillResult, fallback_result, parse_json_output, register_skill
from app.agent.state import DialogContext
from app.core.tenant import TenantContext
from app.llm.gateway.client import AllProvidersDownError, QuotaExhaustedError, gateway

# 情绪激烈/食安信号关键词（规则 4：顾客情绪激烈主动转人工）
_ESCALATE_SIGNALS = ("辱骂", "报警", "工商", "315", "媒体", "拉肚子", "食物中毒", "吃坏")


@register_skill("complaint_handle")
async def run(ctx: DialogContext, tenant_ctx: TenantContext | None = None) -> SkillResult:
    """投诉处理：订单快照 + 门店政策进 prompt，模型输出 JSON。"""
    try:
        prompt = render(
            TEMPLATES["complaint_handle"],
            store_name=ctx.store_name,
            order_snapshot=ctx.order_snapshot or "无",
            store_policy=ctx.store_policy or "按门店标准政策处理",
            complaint_count=ctx.complaint_count,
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
            max_tokens=600,
            temperature=0.0,
        )
        raw = resp.content.strip()
        data = parse_json_output(raw)
        reply = str(data.get("reply", "")).strip() if data is not None else ""
        if not reply:
            # JSON 解析失败或 reply 为空：严禁把模型原文/JSON 残片直接发顾客，转固定话术+人工
            res = fallback_result("投诉输出JSON解析失败或空回复")
            res.usage_tokens = resp.usage.total_tokens
            res.meta = {"model": resp.model, "json_parse": False}
            return res
        need_escalate = bool(data.get("need_escalate", False))
        escalate_reason = str(data.get("escalate_reason", "")).strip()
        # 顾客消息含激烈/食安信号：强制转人工（规则 4 兜底）
        if any(sig in ctx.user_msg for sig in _ESCALATE_SIGNALS):
            need_escalate = True
            escalate_reason = escalate_reason or "顾客情绪激烈/食安信号"
        return SkillResult(
            text=reply,
            need_handoff=need_escalate,
            handoff_reason=escalate_reason[:64] if need_escalate else "",
            usage_tokens=resp.usage.total_tokens,
            meta={"model": resp.model, "json_parse": True},
        )
    except (AllProvidersDownError, QuotaExhaustedError):
        raise  # 评审 P1：Provider 级异常交由编排层话术库兜底，不可吞掉
    except Exception as e:
        return fallback_result(f"投诉技能异常:{e}")
