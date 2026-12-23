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
            max_tokens=256,
            temperature=0.0,
        )
        raw = resp.content.strip()
        data: dict[str, Any] | None = parse_json_output(raw)
        if data is None:
            return SkillResult(
                text=raw[:500],
                usage_tokens=resp.usage.total_tokens,
                meta={"model": resp.model, "json_parse": False},
            )
        reply = str(data.get("reply", "")).strip()
        action = str(data.get("action", "ask"))
        reservation = data.get("reservation") or {}
        meta: dict[str, Any] = {"model": resp.model, "json_parse": True, "action": action}
        if isinstance(reservation, dict):
            meta["reservation"] = reservation
        # 槽位齐备且 action=book：交由编排侧执行建单（本技能不直接写库）
        return SkillResult(
            text=reply,
            usage_tokens=resp.usage.total_tokens,
            meta=meta,
        )
    except (AllProvidersDownError, QuotaExhaustedError):
        raise  # 评审 P1：Provider 级异常交由编排层话术库兜底，不可吞掉
    except Exception as e:  # noqa: BLE001
        return fallback_result(f"预订技能异常:{e}")
