"""Redis 短时记忆与对话上下文（spec 03 §2/§3）。

会话状态以 list 存 Redis，key 形如 `ra:sess:{tenant_id}:{session_key}`，
保留最近 3 轮，TTL 24 小时。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from app.core.logging import get_logger
from app.core.redis import get_redis
from app.core.tenant import TenantContext, set_tenant_context

logger = get_logger("app.agent.state")

STATE_KEY_PREFIX = "ra:sess"
STATE_TTL_SEC = 24 * 3600
STATE_MAX_TURNS = 6  # 保留最近 6 轮对话（一问一答各算 1 条消息）
STATE_MAX_MESSAGES = STATE_MAX_TURNS * 2


def session_state_key(tenant_id: int, session_key: str) -> str:
    """拼接会话状态 Redis key：ra:sess:{tenant_id}:{session_key}。"""
    return f"{STATE_KEY_PREFIX}:{tenant_id}:{session_key}"


async def load_state(session_key: str) -> list[dict[str, Any]]:
    """读取最近 6 轮（12 条）对话历史（list 尾部为最新）。Redis 不可用时返回空列表。"""
    try:
        redis = get_redis()
        raw = await redis.lrange(session_key, -STATE_MAX_MESSAGES, -1)
    except Exception as e:
        logger.warning("读取会话状态失败，降级为空历史", key=session_key, error=str(e))
        return []
    if len(raw) > STATE_MAX_MESSAGES:
        raw = raw[-STATE_MAX_MESSAGES:]
    # 评审 A10：rpush 存 JSON 字符串（redis-py 不支持 dict），读取侧反序列化
    turns: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, dict):
            turns.append(item)
        elif isinstance(item, (str, bytes)):
            try:
                data = json.loads(item)
                if isinstance(data, dict):
                    turns.append(data)
            except (ValueError, TypeError):
                continue
    return turns


async def append_turn(session_key: str, role: str, content: str) -> None:
    """追加一条对话消息并裁剪到最近 6 轮（12 条）、续期 TTL。"""
    try:
        redis = get_redis()
        pipe = redis.pipeline()
        # 评审 A10：JSON 序列化后入列（dict 直接 rpush 会抛 DataError 被吞）
        pipe.rpush(session_key, json.dumps({"role": role, "content": content[:800]}, ensure_ascii=False))
        pipe.ltrim(session_key, -STATE_MAX_MESSAGES, -1)
        pipe.expire(session_key, STATE_TTL_SEC)
        await pipe.execute()
    except Exception as e:
        logger.warning("写入会话状态失败（不影响主流程）", key=session_key, error=str(e))


def save_tenant_ctx(tenant_id: int, store_id: int, role: str = "owner") -> TenantContext:
    """注入租户上下文（DB 租户过滤拦截器读取）。"""
    ctx = TenantContext(tenant_id=tenant_id, store_id=store_id, role=role)
    set_tenant_context(ctx)
    return ctx


@dataclass
class DialogContext:
    """单轮对话上下文：编排侧组装，供技能/护栏/注入回调读取。"""

    # 租户与门店
    tenant_id: int = 0
    store_id: int = 0
    session_key: str = ""
    channel: str = ""
    customer_hash: str = ""
    trace_id: str = ""
    role: str = "customer"

    # 门店画像
    store_name: str = "本店"
    store_open: bool = True
    is_night: bool = False
    staff_on_duty: bool = True
    next_open: str = ""
    open_hours: str = ""
    kb_version: int | None = None

    # 对话状态
    messages: list[dict[str, Any]] = field(default_factory=list)
    user_msg: str = ""

    # 意图与置信度
    intent: str = ""
    intent_confidence: float = 0.0
    slots: dict[str, str] = field(default_factory=dict)

    # 技能所需数据（编排侧注入，技能不直接查库）
    kb_hits: list[str] = field(default_factory=list)  # RAG 检索片段
    rag_top_score: float = 0.0
    order_info: dict[str, Any] = field(default_factory=dict)  # order_id/status/eta/queue_count
    order_snapshot: str = ""
    store_policy: str = ""
    complaint_count: int = 0
    table_types: str = ""
    reserve_policy: str = ""
    daily_metrics: dict[str, Any] = field(default_factory=dict)
    standard_answers: dict[str, str] = field(default_factory=dict)  # R4 价格标准答案
    escalate_reason: str = ""
    # 阶段 4 长期记忆：跨会话的顾客偏好/店主备注（有界、可删，由 context 装配注入）
    memories: list[str] = field(default_factory=list)

    # 运行标记
    fallback_mode: bool = False

    def state_key(self) -> str:
        """会话状态 Redis key。"""
        return session_state_key(self.tenant_id, self.session_key)

    def history_text(self) -> str:
        """渲染最近 3 轮历史为模板占位文本。"""
        if not self.messages:
            return "无"
        return " / ".join(f"{m.get('role', 'user')}:{m.get('content', '')}" for m in self.messages)


__all__ = [
    "STATE_MAX_MESSAGES",
    "STATE_MAX_TURNS",
    "STATE_TTL_SEC",
    "DialogContext",
    "append_turn",
    "load_state",
    "save_tenant_ctx",
    "session_state_key",
]
