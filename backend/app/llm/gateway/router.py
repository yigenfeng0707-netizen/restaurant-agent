"""场景路由表（spec 03-AI模块设计 §1.4）。

场景 → 首选模型 + 降级链 + 缓存 TTL + 并发池优先级。
默认值内置；生产环境对应 llm_route 表可运营后台改，Redis 热缓存 60s。
模型选择权完全归路由表：应用层禁止传入 model 名。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Literal

from sqlalchemy import select

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.ai import LlmRoute

logger = get_logger("app.llm.gateway.router")

SceneKey = Literal[
    "customer_chat",      # 顾客咨询应答（高频）
    "review_reply",       # 差评回复/话术生成
    "daily_brief",        # 每日简报/备货建议
    "ops_qa",             # 复杂经营问答
    "intent_classify",    # 意图分类（轻量）
    "embedding",          # 向量嵌入
    "marketing_copy",     # 营销素材（低优先级，可被挤占）
]

Priority = Literal["high", "medium", "low"]


@dataclass(frozen=True)
class Route:
    scene: SceneKey
    primary_model: str
    fallback_chain: list[str] = field(default_factory=list)
    cache_ttl_sec: int = 3600
    priority: Priority = "medium"
    enabled: bool = True


# 内置路由表（价格口径 2026-11；主模型已切换 SCNet-Max，原厂商降为 fallback）
DEFAULT_ROUTES: dict[SceneKey, Route] = {
    "customer_chat": Route("customer_chat", "scnet-max", ["glm-4.5-flash", "qwen-flash"], 7200, "high"),
    "review_reply": Route("review_reply", "scnet-max", ["qwen-flash", "glm-4.5-flash"], 86400, "medium"),
    "daily_brief": Route("daily_brief", "scnet-max", ["qwen-plus", "deepseek-chat"], 43200, "low"),
    "ops_qa": Route("ops_qa", "scnet-max", ["deepseek-chat", "qwen-plus"], 21600, "medium"),
    "intent_classify": Route("intent_classify", "scnet-max", ["qwen-flash", "glm-4.5-flash"], 3600, "high"),
    "embedding": Route("embedding", "text-embedding-v3", ["local-minilm"], 0, "medium"),
    "marketing_copy": Route("marketing_copy", "scnet-max", ["qwen-flash", "glm-4.5-flash"], 86400, "low"),
}

# 模型 → provider 名映射（模型 ID 落在配置层，改价只改配置）
MODEL_PROVIDER: dict[str, str] = {
    "scnet-max": "scnet",
    "glm-4.5-flash": "glm",
    "qwen-flash": "qwen",
    "qwen-plus": "qwen",
    "deepseek-chat": "deepseek",
    "doubao-lite": "doubao",
    "doubao-lite-4k": "doubao",
    "text-embedding-v3": "dashscope-embed",
    "local-minilm": "mock",
}


class Router:
    """场景路由：解析候选模型链（含配额水位联动）。"""

    # 评审债务：llm_route 表热加载 TTL（运营改路由 60s 内生效，失败/空表沿用当前路由）
    ROUTES_TTL_SEC = 60

    def __init__(self, routes: dict[SceneKey, Route] | None = None) -> None:
        self._routes = dict(routes or DEFAULT_ROUTES)
        self._loaded_at: float = 0.0

    async def refresh_if_stale(self) -> None:
        """TTL 到期时从 llm_route 表热加载启用路由（评审债务：两套真相源对齐）。"""
        now = time.monotonic()
        if now - self._loaded_at < self.ROUTES_TTL_SEC:
            return
        self._loaded_at = now  # 先冷却：DB 故障时不至每条消息打库
        try:
            async with AsyncSessionFactory() as session:
                rows = (
                    await session.execute(select(LlmRoute).where(LlmRoute.enabled.is_(True)))
                ).scalars().all()
            if rows:
                self._routes = {
                    r.scene: Route(
                        r.scene,  # type: ignore[arg-type]
                        r.primary_model,
                        list(r.fallback_chain or []),
                        r.cache_ttl_sec,
                        r.priority,  # type: ignore[arg-type]
                        r.enabled,
                    )
                    for r in rows
                }
                logger.info("路由表已从数据库加载", count=len(self._routes))
        except Exception as e:
            logger.warning("路由表 DB 加载失败，沿用当前路由", error=str(e))

    def get_route(self, scene: SceneKey) -> Route:
        route = self._routes.get(scene)
        if route is None or not route.enabled:
            raise ValueError(f"场景 {scene} 未配置路由或已禁用")
        return route

    def resolve_chain(self, scene: SceneKey, skip_circuit: set[str] | None = None) -> list[str]:
        """返回有序候选模型（已剔除熔断项）。全链路不可用时抛 RuntimeError。"""
        route = self.get_route(scene)
        skip = skip_circuit or set()
        candidates = [route.primary_model, *route.fallback_chain]
        available = [m for m in candidates if m not in skip]
        # 免费档限速时把 glm-4.5-flash 降级链顺序保留：此处不做业务排序
        if not available:
            raise RuntimeError(f"场景 {scene} 全链路模型不可用")
        return available

    def quota_downgrade_model(self, scene: SceneKey, chain: list[str]) -> list[str]:
        """配额联动：80% 水位以上时 customer_chat/marketing_copy 切最低价模型。"""
        if scene in ("customer_chat", "marketing_copy") and len(chain) > 1:
            return [chain[-1], *chain[:-1]]  # 把降级链末位（最低价）提至首位
        return chain


router = Router()
