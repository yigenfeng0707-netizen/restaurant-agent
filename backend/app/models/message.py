"""会话与消息模型（spec 02 §3.4）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.classification import DataLevel
from app.db.base import Base
from app.db.mixins import TimestampMixin, TenantScopedMixin


class Session(Base, TimestampMixin, TenantScopedMixin):
    """会话。"""

    __tablename__ = "sessions"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"context": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 评审债务：核心链外键（顾客删除时会话保留、顾客引用置空）
    customer_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True
    )
    channel: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="open")
    handoff_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    context: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("channel IN ('wechat_mp','wechat_mini','meituan','eleme','douyin_wm','web','api')", "sess_channel_check"),
        CheckConstraint("status IN ('open','handoff','closed')", "sess_status_check"),
    )


class Message(Base, TimestampMixin, TenantScopedMixin):
    """统一消息表：所有平台出入站消息归一；平台消息 ID 幂等。L3。"""

    __tablename__ = "messages"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"content": DataLevel.L3, "payload": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 评审债务：消息挂在会话下（会话删除级联清理消息）、顾客引用置空
    session_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True
    )
    customer_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True
    )
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    platform_message_id: Mapped[str] = mapped_column(String(64), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    sender_type: Mapped[str] = mapped_column(String(16), nullable=False, default="customer")
    content_type: Mapped[str] = mapped_column(String(16), nullable=False, default="text")
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    tokens_in: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_out: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint("platform", "platform_message_id", name="messages_platform_msg_key"),
        CheckConstraint("direction IN ('in','out')", "msg_direction_check"),
        CheckConstraint("sender_type IN ('customer','agent','human')", "msg_sender_check"),
        CheckConstraint("content_type IN ('text','image','voice','card','system')", "msg_ctype_check"),
    )


class DialogLog(Base, TimestampMixin, TenantScopedMixin):
    """对话日志（NLU 归因，与消息分离）。"""

    __tablename__ = "dialog_logs"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"entities": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 评审债务：NLU 归因链外键
    session_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("sessions.id", ondelete="SET NULL"), nullable=True
    )
    message_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("messages.id", ondelete="SET NULL"), nullable=True
    )
    # 评审债务：归因意图（意图删除时置空）
    intent_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("intents.id", ondelete="SET NULL"), nullable=True
    )
    intent_name: Mapped[str | None] = mapped_column(String(64), nullable=True)
    intent_conf: Mapped[float | None] = mapped_column(Numeric(5, 4), nullable=True)
    entities: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    model: Mapped[str | None] = mapped_column(String(64), nullable=True)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)


class Intent(Base, TimestampMixin):
    """意图（平台预置项 tenant_id 可空，租户可定制）。"""

    __tablename__ = "intents"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    tenant_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str | None] = mapped_column(String(256), nullable=True)
    handler: Mapped[str | None] = mapped_column(String(128), nullable=True)
    is_active: Mapped[bool] = mapped_column(nullable=False, default=True)

    __table_args__ = (UniqueConstraint("tenant_id", "name", name="intents_tenant_name_key"),)


class AgentReply(Base, TimestampMixin, TenantScopedMixin):
    """Agent 回复（护栏命中与转人工标记）。"""

    __tablename__ = "agent_replies"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"draft_text": DataLevel.L3, "final_text": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 评审债务：回复归属消息（消息删除时级联清理回复）
    message_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("messages.id", ondelete="CASCADE"), nullable=False
    )
    draft_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    final_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    guardrail_hit: Mapped[str] = mapped_column(String(32), nullable=False, default="none")
    guardrail_rules: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    needs_handoff: Mapped[bool] = mapped_column(nullable=False, default=False)
    handoff_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)
    tokens_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        CheckConstraint("guardrail_hit IN ('none','blocked','masked','rewritten')", "ar_guardrail_check"),
    )


__all__ = ["AgentReply", "DialogLog", "Intent", "Message", "Session"]
