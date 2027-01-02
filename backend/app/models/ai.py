"""AI 域模型（spec 03 §1.4/1.6/2.2/3.2/4.4/5.5/6.4）：路由/计量/意图/护栏/提示词/预测。"""

from __future__ import annotations

from datetime import date, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Identity,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.classification import DataLevel
from app.db.base import Base
from app.db.mixins import TenantScopedMixin, TimestampMixin


class LlmRoute(Base, TimestampMixin):
    """场景路由表（运营可改，Redis 热缓存 60s）。"""

    __tablename__ = "llm_route"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    scene: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    primary_model: Mapped[str] = mapped_column(String(64), nullable=False)
    fallback_chain: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    cache_ttl_sec: Mapped[int] = mapped_column(Integer, nullable=False, default=3600)
    priority: Mapped[str] = mapped_column(String(16), nullable=False, default="medium")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    __table_args__ = (CheckConstraint("priority IN ('high','medium','low')", "route_priority_check"),)


class LlmModel(Base):
    """模型单价/分级配置（改价只改配置不改代码）。"""

    __tablename__ = "llm_model"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    model_id: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    price_in_per_1k: Mapped[float] = mapped_column(Integer, nullable=False, default=0)  # 单位：分/千token（整数）
    price_out_per_1k: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tier: Mapped[str] = mapped_column(String(16), nullable=False, default="free")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class LlmUsageLog(Base, TimestampMixin):
    """token 计量落库（缓存命中按原价 15% 记成本）。"""

    __tablename__ = "llm_usage_log"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    scene: Mapped[str] = mapped_column(String(64), nullable=False)
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    model: Mapped[str] = mapped_column(String(64), nullable=False)
    prompt_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    completion_tokens: Mapped[int] = mapped_column(Integer, nullable=False)
    cache_hit: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    cost_yuan: Mapped[float] = mapped_column(Numeric(10, 6), nullable=False, default=0, server_default="0")
    latency_ms: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="ok")

    __table_args__ = (
        CheckConstraint(
            "status IN ('ok','degraded','fallback_script','cache_hit','fail')", "lul_status_check"
        ),
    )


class IntentRule(Base, TimestampMixin):
    """意图识别规则（关键词/正则 + 槽位抽取，可热更新）。"""

    __tablename__ = "intent_rule"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    intent: Mapped[str] = mapped_column(String(32), nullable=False)
    pattern: Mapped[str] = mapped_column(Text, nullable=False)
    is_regex: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    weight: Mapped[float] = mapped_column(Numeric(4, 2), nullable=False, default=1.0, server_default="1.0")
    slot_extract: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    priority: Mapped[int] = mapped_column(Integer, nullable=False, default=100)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)


class GuardrailRule(Base, TimestampMixin):
    """六条护栏配置（CI 校验全部 enabled；规则可热更新）。"""

    __tablename__ = "guardrail_rule"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    code: Mapped[str] = mapped_column(String(8), nullable=False, unique=True)  # R1..R6
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    order_no: Mapped[int] = mapped_column(Integer, nullable=False)
    keywords: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    regexes: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    classifier: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    conditions: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    actions: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    hit_rate_threshold: Mapped[float | None] = mapped_column(Numeric(5, 2), nullable=True)


class GuardrailAudit(Base):
    """护栏命中审计（命中率日报与误报迭代来源）。"""

    __tablename__ = "guardrail_audit"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"original_text": DataLevel.L3, "final_text": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    store_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    rule_code: Mapped[str] = mapped_column(String(8), nullable=False)
    hit_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    matched_term: Mapped[str | None] = mapped_column(Text, nullable=True)
    action: Mapped[str] = mapped_column(String(32), nullable=False)
    original_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    final_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    scene: Mapped[str | None] = mapped_column(String(64), nullable=True)
    miss_reported: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


class PromptTemplate(Base, TimestampMixin):
    """提示词模板（版本化，变更触发护栏全量回归）。"""

    __tablename__ = "prompt_template"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    template_key: Mapped[str] = mapped_column(String(64), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    __table_args__ = (UniqueConstraint("template_key", "version", name="pt_key_version_key"),)


class ForecastAccuracy(Base):
    """备货预测命中率（连续 2 周 <60% 自动回退人工模式）。"""

    __tablename__ = "forecast_accuracy"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    week_start: Mapped[date] = mapped_column(Date, nullable=False)
    hit_rate: Mapped[float] = mapped_column(Numeric(6, 4), nullable=False, default=0, server_default="0")
    prepared: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="auto")

    __table_args__ = (
        UniqueConstraint("store_id", "week_start", name="fa_store_week_key"),
        CheckConstraint("mode IN ('auto','manual')", "fa_mode_check"),
    )


class ActionProposal(Base, TimestampMixin, TenantScopedMixin):
    """动作提案账本：模型只提案，店主确认后由确定性服务执行（阶段 1 分级自治）。

    模型不得直接写资金/预订数据；propose_* 工具仅创建 pending 提案，含参数快照、
    幂等键与过期时间；店主在小程序二次确认后执行并写审计。
    """

    __tablename__ = "action_proposals"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"payload": DataLevel.L3, "result": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    session_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    customer_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)  # reservation | refund
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    idempotency_key: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    decided_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    result: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="action_proposals_tenant_idem_key"),
        CheckConstraint(
            "status IN ('pending','approved','rejected','expired','failed')",
            "action_proposals_status_check",
        ),
    )


class AgentMemory(Base, TimestampMixin, TenantScopedMixin):
    """长期记忆（阶段 4）：跨会话保留的顾客偏好 / 店主备注，按主体有界存储。

    隐私约束：仅存结构化短句（≤60 字），抽取时剥离手机号/证件号等长数字串，
    含敏感词（密码/银行卡等）整条丢弃；每条记忆可按 id 删除；自动记忆默认 90 天过期。
    """

    __tablename__ = "agent_memories"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"content": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    scope: Mapped[str] = mapped_column(String(16), nullable=False)  # customer | owner
    subject_key: Mapped[str] = mapped_column(String(128), nullable=False)
    memory_type: Mapped[str] = mapped_column(String(16), nullable=False, default="preference")
    content: Mapped[str] = mapped_column(String(200), nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False, default="auto")
    confidence: Mapped[float] = mapped_column(
        Numeric(4, 3), nullable=False, default=0.8, server_default="0.8"
    )
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "store_id", "scope", "subject_key", "content_hash",
            name="agent_memories_key",
        ),
        CheckConstraint("scope IN ('customer','owner')", "agent_memories_scope_check"),
    )


class AgentFeedback(Base, TimestampMixin, TenantScopedMixin):
    """助手回复反馈（阶段 4 反馈飞轮）：店长/顾客对 AI 回复赞踩，沉淀为评测难例。"""

    __tablename__ = "agent_feedbacks"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"user_text": DataLevel.L3, "reply_text": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    scope: Mapped[str] = mapped_column(String(16), nullable=False, default="owner")
    subject_key: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    session_key: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    intent: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    skill: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)  # 1 赞 / -1 踩
    reason: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    user_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    reply_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    tool_names: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    meta: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        CheckConstraint("rating IN (-1, 1)", "agent_feedbacks_rating_check"),
    )


__all__ = [
    "ActionProposal",
    "AgentFeedback",
    "AgentMemory",
    "ForecastAccuracy",
    "GuardrailAudit",
    "GuardrailRule",
    "IntentRule",
    "LlmModel",
    "LlmRoute",
    "LlmUsageLog",
    "PromptTemplate",
]
