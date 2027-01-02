"""反馈飞轮服务（阶段 4）：AI 回复赞踩 → 分维度满意度 → 难例回流评测集。

- record_feedback：记录一条赞/踩（含意图、技能、原始问答快照，L3 仅租户内可见）；
- summarize_feedback：按时间窗汇总满意度（整体 / 技能 / 意图），并导出点踩难例
  （可直接补进 evals/cases.yaml 成为回归基线，形成「反馈 → 评测 → 修复」闭环）。
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.db.tenant import without_tenant_filter
from app.models.ai import AgentFeedback

logger = get_logger("app.service.feedback")

ALLOWED_REASONS = ("wrong_data", "wrong_action", "not_helpful", "too_long", "other")
HARD_CASE_LIMIT = 20


def _rate(up: int, total: int) -> float | None:
    if total <= 0:
        return None
    return round(up / total, 4)


async def record_feedback(
    *,
    tenant_id: int,
    store_id: int,
    rating: int,
    scope: str = "owner",
    subject_key: str = "",
    session_key: str = "",
    intent: str = "",
    skill: str = "",
    reason: str = "",
    user_text: str = "",
    reply_text: str = "",
    tool_names: list[str] | None = None,
    meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """记录一条反馈；rating 仅接受 1（赞）或 -1（踩）。"""
    if rating not in (1, -1):
        raise ValueError("rating 需为 1（赞）或 -1（踩）")
    effective_reason = reason if reason in ALLOWED_REASONS else ("other" if reason else "")
    row = AgentFeedback(
        tenant_id=tenant_id,
        store_id=store_id,
        scope=scope if scope in ("customer", "owner") else "owner",
        subject_key=(subject_key or "")[:128],
        session_key=(session_key or "")[:128],
        intent=(intent or "")[:32],
        skill=(skill or "")[:32],
        rating=rating,
        reason=effective_reason,
        user_text=(user_text or "")[:500] or None,
        reply_text=(reply_text or "")[:1000] or None,
        tool_names=list(tool_names or [])[:10],
        meta=dict(meta or {}),
    )
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            session.add(row)
            await session.commit()
            feedback_id = row.id
    logger.info("助手反馈已记录", tenant_id=tenant_id, store_id=store_id, rating=rating, skill=skill)
    return {"ok": True, "id": feedback_id, "rating": rating}


async def summarize_feedback(
    *, tenant_id: int, store_id: int, days: int = 7
) -> dict[str, Any]:
    """汇总近 N 天反馈：整体满意度、按技能/意图拆分、点踩难例。"""
    since = datetime.now(UTC) - timedelta(days=max(1, days))
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            rows = (
                await session.execute(
                    select(AgentFeedback)
                    .where(
                        AgentFeedback.tenant_id == tenant_id,
                        AgentFeedback.store_id == store_id,
                        AgentFeedback.created_at >= since,
                    )
                    .order_by(AgentFeedback.created_at.desc())
                )
            ).scalars().all()

    total = len(rows)
    up = sum(1 for r in rows if r.rating == 1)
    down = total - up

    def _group(key_attr: str) -> list[dict[str, Any]]:
        groups: dict[str, dict[str, int]] = {}
        for r in rows:
            key = getattr(r, key_attr) or "unknown"
            bucket = groups.setdefault(key, {"total": 0, "up": 0, "down": 0})
            bucket["total"] += 1
            if r.rating == 1:
                bucket["up"] += 1
            else:
                bucket["down"] += 1
        return [
            {
                "key": key,
                "total": v["total"],
                "up": v["up"],
                "down": v["down"],
                "satisfaction_rate": _rate(v["up"], v["total"]),
            }
            for key, v in sorted(groups.items(), key=lambda kv: kv[1]["total"], reverse=True)
        ]

    hard_cases = [
        {
            "id": r.id,
            "text": r.user_text or "",
            "reply": r.reply_text or "",
            "intent": r.intent,
            "skill": r.skill,
            "reason": r.reason,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
        if r.rating == -1
    ][:HARD_CASE_LIMIT]

    return {
        "days": days,
        "total": total,
        "up": up,
        "down": down,
        "satisfaction_rate": _rate(up, total),
        "by_skill": _group("skill"),
        "by_intent": _group("intent"),
        "hard_cases": hard_cases,
    }


def _yaml_quote(value: str) -> str:
    """YAML 双引号字符串（复用 JSON 转义，保证任意文本可被 yaml.safe_load 解析）。"""
    return json.dumps(value or "", ensure_ascii=False)


def build_hard_cases_yaml(
    hard_cases: list[dict[str, Any]], *, store_id: int, days: int
) -> str:
    """把点踩难例渲染为待归因 YAML 草稿（人工补齐 expected_* 后并入 evals/cases.yaml）。"""
    today = datetime.now(UTC).strftime("%Y-%m-%d")
    lines = [
        f"# 助手反馈难例待归因清单（门店 {store_id}，近 {days} 天，导出于 {today}）",
        "# 用法：人工确认每条难例的 expected_intent / expected_skill 后，",
        "#       合并到 backend/evals/cases.yaml 的 cases 列表并运行 python -m scripts.run_eval。",
    ]
    if not hard_cases:
        lines.append("cases: []")
        return "\n".join(lines) + "\n"
    lines.append("cases:")
    for c in hard_cases:
        lines.append(f"  - id: FEEDBACK-{c['id']}")
        lines.append("    type: intent")
        lines.append(f"    text: {_yaml_quote(str(c.get('text') or ''))}")
        lines.append('    expected_intent: ""   # TODO 人工填写')
        lines.append('    expected_skill: ""    # TODO 人工填写')
        notes = (
            f"原因={c.get('reason') or 'other'}；记录意图={c.get('intent') or '-'}；"
            f"记录技能={c.get('skill') or '-'}；助手原回复={c.get('reply') or '-'}"
        )
        lines.append(f"    notes: {_yaml_quote(notes)}")
    return "\n".join(lines) + "\n"


async def export_hard_cases(
    *, tenant_id: int, store_id: int, days: int = 7
) -> dict[str, Any]:
    """导出近 N 天点踩难例为 YAML 草稿（待人工归因后回流评测集）。"""
    summary = await summarize_feedback(tenant_id=tenant_id, store_id=store_id, days=days)
    hard_cases = summary["hard_cases"]
    yaml_text = build_hard_cases_yaml(hard_cases, store_id=store_id, days=days)
    return {"days": days, "count": len(hard_cases), "yaml": yaml_text}


__all__ = [
    "ALLOWED_REASONS",
    "build_hard_cases_yaml",
    "export_hard_cases",
    "record_feedback",
    "summarize_feedback",
]
