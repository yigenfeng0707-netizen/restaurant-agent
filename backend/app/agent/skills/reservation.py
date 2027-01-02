"""预订技能 reservation（spec 03 §3.4）：JSON 输出 ask/confirm/book。"""

from __future__ import annotations

from typing import Any

from app.agent.prompts import TEMPLATES, render
from app.agent.skills import SkillResult, fallback_result, parse_json_output, register_skill
from app.agent.state import DialogContext
from app.core.tenant import TenantContext
from app.llm.gateway.client import AllProvidersDownError, QuotaExhaustedError, gateway


@register_skill("reservation")
async def run(ctx: DialogContext, tenant_ctx: TenantContext | None = None) -> SkillResult:
    """预订助手：时间/人数不齐时一次问齐，齐备后复述信息待确认。"""
    try:
        prompt = render(
            TEMPLATES["reservation"],
            store_name=ctx.store_name,
            open_hours=ctx.open_hours or "未知",
            table_types=ctx.table_types or "未知",
            reserve_policy=ctx.reserve_policy or "无",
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
            max_tokens=600,
            temperature=0.0,
        )
        raw = resp.content.strip()
        data: dict[str, Any] | None = parse_json_output(raw)
        reply = str(data.get("reply", "")).strip() if data is not None else ""
        if not reply:
            # JSON 解析失败或 reply 为空：严禁把模型原文/JSON 残片直接发顾客
            res = fallback_result("预订输出JSON解析失败或空回复")
            res.usage_tokens = resp.usage.total_tokens
            res.meta = {"model": resp.model, "json_parse": False}
            return res
        action = str(data.get("action", "ask"))
        if action not in ("ask", "confirm", "book"):
            res = fallback_result(f"预订动作枚举非法:{action[:20]}")
            res.usage_tokens = resp.usage.total_tokens
            res.meta = {"model": resp.model, "json_parse": False}
            return res
        reservation = data.get("reservation") or {}
        meta: dict[str, Any] = {"model": resp.model, "json_parse": True, "action": action}
        if isinstance(reservation, dict):
            meta["reservation"] = reservation
        # 当前尚无预订表与建单工具：book 仅代表信息收集齐备，必须转店长人工确认席位，防虚假承诺
        is_book = action == "book"
        if is_book:
            meta["pending_confirm"] = True
        return SkillResult(
            text=reply,
            need_handoff=is_book,
            handoff_reason="预订信息已收集,待店长确认" if is_book else "",
            usage_tokens=resp.usage.total_tokens,
            meta=meta,
        )
    except (AllProvidersDownError, QuotaExhaustedError):
        raise  # 评审 P1：Provider 级异常交由编排层话术库兜底，不可吞掉
    except Exception as e:
        return fallback_result(f"预订技能异常:{e}")
