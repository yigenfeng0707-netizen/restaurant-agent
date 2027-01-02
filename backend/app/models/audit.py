"""审计与运维模型（spec 02 §3.8）：审计（月分区）、幂等、任务运行、预警。"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Identity,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import INET, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.classification import DataLevel
from app.db.base import Base
from app.db.mixins import TenantScopedMixin, TimestampMixin


class AuditLog(Base):
    """操作审计日志：保留 180 天，按月分区，只增不改，链式哈希防篡改。

    评审债务：PostgreSQL 声明式月分区（PARTITION BY RANGE (created_at)）——
    分区键必须包含在主键中，故主键为 (id, created_at)；分区 DDL 与月度维护见
    gen_initial_migration.py 的 extra 与 jobs/audit_retention.ensure_audit_partitions。
    """

    __tablename__ = "audit_logs"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"ip": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True))
    tenant_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    actor_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    actor_type: Mapped[str] = mapped_column(String(16), nullable=False)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    resource: Mapped[str] = mapped_column(String(64), nullable=False)
    resource_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    detail: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ip: Mapped[str | None] = mapped_column(INET, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False,
        default=lambda: datetime.now(UTC), server_default=func.now(),
    )

    __table_args__ = (
        PrimaryKeyConstraint("id", "created_at", name="audit_logs_pkey"),
        CheckConstraint("actor_type IN ('user','system','scheduler')", "audit_actor_check"),
        Index("ix_audit_tenant", "tenant_id", "created_at"),
        Index("ix_audit_action", "action", "created_at"),
    )


class IdempotencyKey(Base):
    """幂等去重：所有平台回调与拉取按平台消息 ID 落库。"""

    __tablename__ = "idempotency_keys"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    idem_key: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    tenant_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    handler: Mapped[str] = mapped_column(String(64), nullable=False)
    payload_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="done")
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True,
        server_default=func.now(),
    )

    __table_args__ = (CheckConstraint("status IN ('processing','done','failed')", "idem_status_check"),)


class ScheduledJobRun(Base):
    """定时任务运行记录（APScheduler 每次执行落一条）。"""

    __tablename__ = "scheduled_job_runs"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    job_name: Mapped[str] = mapped_column(String(64), nullable=False)
    tenant_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    store_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    rows_affected: Mapped[int | None] = mapped_column(Integer, nullable=True)
    result: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)

    __table_args__ = (
        UniqueConstraint("job_name", "started_at", name="sjr_job_started_key"),
        CheckConstraint("status IN ('running','success','failed','skipped')", "sjr_status_check"),
    )


class Alert(Base, TimestampMixin, TenantScopedMixin):
    """异常预警（证照/效期/差评/凭证失效/配额超限统一表）。"""

    __tablename__ = "alerts"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    alert_type: Mapped[str] = mapped_column(String(64), nullable=False)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="open")
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("level IN ('info','warn','critical')", "alerts_level_check"),
        CheckConstraint("status IN ('open','ack','resolved')", "alerts_status_check"),
    )


class AlertSetting(Base, TimestampMixin):
    """告警配置（平台级单行）：阈值覆盖、通知渠道开关、静默/维护窗口。"""

    __tablename__ = "alert_settings"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    scope_key: Mapped[str] = mapped_column(String(32), nullable=False, unique=True, default="global")
    thresholds: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    channels: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    mute_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    mute_reason: Mapped[str] = mapped_column(String(200), nullable=False, default="", server_default="")
    updated_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)


class SyncCursor(Base):
    """平台同步游标（spec 04 §4.3）。"""

    __tablename__ = "sync_cursors"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    data_type: Mapped[str] = mapped_column(String(20), nullable=False)
    last_synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    sync_fail_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)

    __table_args__ = (
        UniqueConstraint("store_id", "channel", "data_type", name="sc_store_channel_data_key"),
    )


class PendingAction(Base, TimestampMixin, TenantScopedMixin):
    """仅记录模式的暂存动作（平台故障期），恢复后补同步回放。"""

    __tablename__ = "pending_actions"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"content": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    channel: Mapped[str] = mapped_column(String(20), nullable=False)
    action_type: Mapped[str] = mapped_column(String(32), nullable=False)
    target_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")

    __table_args__ = (
        CheckConstraint("status IN ('pending','done','expired','failed')", "pa_status_check"),
    )


__all__ = [
    "Alert",
    "AlertSetting",
    "AuditLog",
    "IdempotencyKey",
    "PendingAction",
    "ScheduledJobRun",
    "SyncCursor",
]
