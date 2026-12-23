"""话术库直答兜底（spec 03 §8.2）：零模型终底路径。

模型全链路故障（AllProvidersDownError / QuotaExhaustedError）时按意图在
script 表取该门店该场景话术直答；查不到给内置兜底文案。
投诉/食安类由调用方负责推送店主。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.kb import Script

logger = get_logger("app.agent.fallback")

# 意图 → 话术库场景（spec 03 §8.2 FALLBACK_MAP 按本系统 script.scene 约束归类）
FALLBACK_MAP: dict[str, str] = {
    "urge_order": "complaint",  # 催单安抚归入投诉安抚类
    "complain": "complaint",
    "consult": "greeting",
    "reserve": "greeting",
    "escalate": "fallback",
    "chitchat": "greeting",
}

# 内置兜底文案（script 表查不到时使用）
_BUILTIN_FALLBACK: dict[str, str] = {
    "urge_order": "亲，非常抱歉让您久等了，已帮您加急催单，请稍等片刻~",
    "complain": "非常抱歉给您带来不好的体验，您的问题已记录并转交门店负责人妥善处理。",
    "consult": "亲，您好~ 您问的问题我帮您确认一下，请稍等。",
    "reserve": "亲，您好~ 预订请告诉我到店时间和人数，我帮您安排座位。",
    "escalate": "您的问题已为您转接门店负责人，请稍等。",
    "chitchat": "亲，您好~ 很高兴为您服务，请问有什么可以帮您？",
    "ops_query": "店主好，数据正在加载中，请稍后重试。",
}

# 投诉/食安类意图（调用方据此推送店主）
URGENT_INTENTS: frozenset[str] = frozenset({"complain", "escalate"})


async def script_bank_reply(store_id: int, tenant_id: int, intent: str) -> str:
    """按意图查 script 表当前租户门店场景话术（is_active）；查不到给内置兜底文案。

    Args:
        store_id: 门店 ID。
        tenant_id: 租户 ID。
        intent: 意图名称（task 述 FALLBACK_MAP 的 key）。

    Returns:
        兜底话术文本（永不抛错，永不返回空串）。
    """
    scene = FALLBACK_MAP.get(intent, "fallback")
    builtin = _BUILTIN_FALLBACK.get(intent, _BUILTIN_FALLBACK["escalate"])
    try:
        async with AsyncSessionFactory() as session:
            stmt = (
                select(Script)
                .where(
                    Script.tenant_id == tenant_id,
                    Script.store_id == store_id,
                    Script.scene == scene,
                    Script.is_active.is_(True),
                )
                .order_by(Script.version_no.desc())
                .limit(1)
            )
            row: Script | None = (await session.execute(stmt)).scalars().first()
        if row is not None and row.content:
            return row.content
    except Exception as e:  # noqa: BLE001
        logger.warning("话术库查询失败，使用内置兜底文案", intent=intent, error=str(e))
    return builtin


def is_urgent_intent(intent: str) -> bool:
    """投诉/食安类意图判定（调用方据此推送店主）。"""
    return intent in URGENT_INTENTS


def builtin_fallback(intent: str) -> str:
    """内置兜底文案（不查库，供极端故障与测试使用）。"""
    return _BUILTIN_FALLBACK.get(intent, _BUILTIN_FALLBACK["escalate"])


__all__: list[Any] = [
    "FALLBACK_MAP",
    "URGENT_INTENTS",
    "builtin_fallback",
    "is_urgent_intent",
    "script_bank_reply",
]
