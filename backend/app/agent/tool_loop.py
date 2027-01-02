"""有界 ReAct 工具循环（阶段 1）：tool_calls → 工具执行 → 结果回填 → 再决策。

边界（Bounded Autonomy）：
- 最多 tool_loop_max_steps 步、整轮 tool_loop_timeout_sec 秒、累计 token 预算；
- 写操作只能通过 propose_* 工具生成 pending 提案，店主确认后才执行；
- 工具参数校验/角色白名单/超时由 tools.execute_tool 统一兜底，失败以结构化
  error 回填给模型继续推理，不抛异常中断；
- 超时/预算耗尽且无提案时返回 fallback=True，由编排层回退到既有技能路径。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

from app.agent.prompts import TEMPLATES, render
from app.agent.state import DialogContext
from app.agent.tools import OWNER, ToolContext, execute_tool, list_tool_schemas
from app.config import get_settings
from app.core.logging import get_logger
from app.core.tenant import TenantContext
from app.llm.gateway.client import gateway

logger = get_logger("app.agent.tool_loop")

# 提案已生成但步数/预算耗尽时的固定告知（非模型自由发挥，避免重复承诺）
PROPOSAL_PENDING_REPLY = "已为您记录需求，店长确认后会尽快回复您～"
OWNER_PROPOSAL_PENDING_REPLY = "已生成采购单提案，请在「提案」页确认后执行。"

# 幻觉守卫：模型口头声称已提交/完成写操作（退款/预订/预约/采购单）但本轮未生成提案时回落
_WRITE_CLAIM_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"已(为您|帮您|给您)?(提交|发起|申请|生成|创建|办理|登记)[^，。！？\n]{0,12}(退款|预订|预约|采购单)"
    ),
    re.compile(
        r"(退款|预订|预约|采购单)[^，。！？\n]{0,8}已(提交|生成|创建|成功|确认|记录|办理|发起|申请|登记)"
    ),
    re.compile(r"已(为您|帮您|给您)?(退款|退款成功|到账|原路退回)"),
    re.compile(r"(已|已经)成功(退款|预订|预约|下单|发券)"),
    re.compile(
        r"已(为您|帮您|给您)?(提交|发起|申请|生成|创建|发放)[^，。！？\n]{0,12}(优惠|优惠券|折扣|补偿)"
    ),
    re.compile(r"(优惠券|优惠|折扣|补偿)[^，。！？\n]{0,8}已(提交|生成|创建|成功|确认|发放|到账)"),
)


def _claims_unbacked_write_action(text: str) -> bool:
    """检测回复是否声称已完成写操作（仅在 proposal_ids 为空时调用，防口头幻觉）。"""
    return any(pattern.search(text) for pattern in _WRITE_CLAIM_PATTERNS)


@dataclass
class ToolLoopResult:
    text: str = ""
    usage_tokens: int = 0
    steps: int = 0
    tool_names: list[str] = field(default_factory=list)
    proposal_ids: list[int] = field(default_factory=list)
    notify_owner: bool = False
    handoff: bool = False
    handoff_reason: str = ""
    fallback: bool = False


def _parse_arguments(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _build_messages(ctx: DialogContext) -> list[dict[str, Any]]:
    template_key = "tool_agent_owner" if ctx.role == OWNER else "tool_agent"
    prompt = render(
        TEMPLATES[template_key],
        store_name=ctx.store_name,
        role=ctx.role or "customer",
        kb_hits="\n".join(f"- {h}" for h in ctx.kb_hits) if ctx.kb_hits else "无",
        order_snapshot=ctx.order_snapshot or "无",
        memories="\n".join(f"- {m}" for m in ctx.memories) if ctx.memories else "无",
        history=ctx.history_text(),
        user_msg=ctx.user_msg,
    )
    messages: list[dict[str, Any]] = [{"role": "system", "content": prompt}]
    for m in (ctx.messages or [])[-12:]:
        role = m.get("role")
        content = m.get("content")
        if role in ("user", "assistant") and content:
            messages.append({"role": role, "content": content})
    messages.append({"role": "user", "content": ctx.user_msg})
    return messages


async def run_tool_loop(
    ctx: DialogContext, tenant_ctx: TenantContext | None = None
) -> ToolLoopResult:
    """执行有界工具循环；模型全链路故障异常向上抛出由编排层话术库兜底。"""
    settings = get_settings()
    if not settings.tool_loop_enabled:
        return ToolLoopResult(fallback=True)

    tool_ctx = ToolContext(
        tenant_id=ctx.tenant_id,
        store_id=ctx.store_id,
        role=ctx.role or "customer",
        customer_hash=ctx.customer_hash,
        trace_id=ctx.trace_id,
        session_key=ctx.session_key,
        channel=ctx.channel,
    )
    schemas = list_tool_schemas(tool_ctx.role)
    if not schemas:
        return ToolLoopResult(fallback=True)

    messages = _build_messages(ctx)
    started = time.monotonic()
    usage = 0
    steps = 0
    tool_names: list[str] = []
    proposal_ids: list[int] = []
    notify_owner = False

    pending_reply = (
        OWNER_PROPOSAL_PENDING_REPLY if tool_ctx.role == OWNER else PROPOSAL_PENDING_REPLY
    )
    scene = "ops_qa" if tool_ctx.role == OWNER else "customer_chat"

    def _proposal_result() -> ToolLoopResult:
        return ToolLoopResult(
            text=pending_reply,
            usage_tokens=usage,
            steps=steps,
            tool_names=tool_names,
            proposal_ids=proposal_ids,
            notify_owner=True,
        )

    while steps < settings.tool_loop_max_steps:
        if time.monotonic() - started > settings.tool_loop_timeout_sec:
            logger.warning(
                "工具循环超时", trace_id=ctx.trace_id, steps=steps, tool_names=tool_names
            )
            return _proposal_result() if proposal_ids else ToolLoopResult(
                usage_tokens=usage, steps=steps, tool_names=tool_names, fallback=True
            )
        if usage >= settings.tool_loop_max_tokens:
            logger.warning(
                "工具循环 token 预算耗尽", trace_id=ctx.trace_id, usage=usage, steps=steps
            )
            return _proposal_result() if proposal_ids else ToolLoopResult(
                usage_tokens=usage, steps=steps, tool_names=tool_names, fallback=True
            )

        resp = await gateway.chat(
            scene=scene,
            tenant_id=ctx.tenant_id,
            store_id=ctx.store_id,
            messages=messages,
            kb_version=ctx.kb_version,
            # 推理模型含 thinking 块：300/600 可能被思考耗尽或截断成 <tool_call> 残文
            # （真实模型抽样评测发现），提高到 1000 让思考与工具调用完整生成
            max_tokens=1000,
            temperature=0.0,
            no_cache=True,
            tools=schemas,
        )
        usage += resp.usage.total_tokens
        steps += 1

        if not resp.tool_calls:
            text = (resp.content or "").strip()
            if not text:
                return _proposal_result() if proposal_ids else ToolLoopResult(
                    usage_tokens=usage, steps=steps, tool_names=tool_names, fallback=True
                )
            if not proposal_ids and _claims_unbacked_write_action(text):
                logger.warning(
                    "幻觉守卫：模型声称已提交写操作但未生成提案，回落确定性技能",
                    trace_id=ctx.trace_id,
                    steps=steps,
                    tool_names=tool_names,
                )
                return ToolLoopResult(
                    usage_tokens=usage, steps=steps, tool_names=tool_names, fallback=True
                )
            return ToolLoopResult(
                text=text,
                usage_tokens=usage,
                steps=steps,
                tool_names=tool_names,
                proposal_ids=proposal_ids,
                notify_owner=notify_owner,
            )

        messages.append(
            {
                "role": "assistant",
                "content": resp.content or "",
                "tool_calls": [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {"name": tc.name, "arguments": tc.arguments},
                    }
                    for tc in resp.tool_calls
                ],
            }
        )
        for tc in resp.tool_calls:
            result = await execute_tool(tc.name, _parse_arguments(tc.arguments), tool_ctx)
            tool_names.append(tc.name)
            if isinstance(result, dict):
                if result.get("proposal_id"):
                    proposal_ids.append(int(result["proposal_id"]))
                    notify_owner = True
                if result.get("status") == "pending_owner_confirm":
                    notify_owner = True
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result, ensure_ascii=False, default=str)[:2000],
                }
            )

    logger.info(
        "工具循环达到最大步数",
        trace_id=ctx.trace_id,
        steps=steps,
        tool_names=tool_names,
        proposal_ids=proposal_ids,
    )
    return _proposal_result() if proposal_ids else ToolLoopResult(
        usage_tokens=usage, steps=steps, tool_names=tool_names, fallback=True
    )


__all__ = ["PROPOSAL_PENDING_REPLY", "ToolLoopResult", "run_tool_loop"]
