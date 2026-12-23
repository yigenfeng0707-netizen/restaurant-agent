"""技能路由（spec 03 §3）：意图 → 技能名映射。"""

from __future__ import annotations

from app.agent.intent import INTENTS

# 意图 → 技能名映射表
_SKILL_MAP: dict[str, str] = {
    INTENTS.CONSULT.value: "kb_qa",
    INTENTS.CHITCHAT.value: "kb_qa",
    INTENTS.URGE_ORDER.value: "urge_order_handle",
    INTENTS.RESERVE.value: "reservation",
    INTENTS.COMPLAIN.value: "complaint_handle",
    INTENTS.ESCALATE.value: "escalate_human",
}

# ops_query 按槽位细分：简报 / 备货
_OPS_SLOTS: dict[str, str] = {
    "brief": "brief_query",
    "stock": "stock_query",
}
_OPS_KEYWORDS: dict[str, tuple[str, ...]] = {
    "brief": ("营收", "日报", "简报", "营业额", "客单价", "差评"),
    "stock": ("备货", "库存", "缺货", "进货", "食材"),
}


def pick(intent: str, slots: dict[str, str] | None = None, text: str = "") -> str:
    """根据意图挑选技能名；ops_query 按槽位/关键词细分为简报或备货查询。

    Args:
        intent: 意图名称（INTENTS 枚举值）。
        slots: 意图识别抽取的槽位（保留参数，兼容扩展）。
        text: 原始文本（ops_query 细分时用于关键词判别）。
    """
    if intent == INTENTS.OPS_QUERY.value:
        slots = slots or {}
        if slots.get("ops_sub"):
            return _OPS_SLOTS.get(slots["ops_sub"], "brief_query")
        for sub, keywords in _OPS_KEYWORDS.items():
            if any(kw in text for kw in keywords):
                return _OPS_SLOTS[sub]
        return "brief_query"
    return _SKILL_MAP.get(intent, "kb_qa")


__all__ = ["pick"]
