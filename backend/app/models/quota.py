"""配额与限流模型（spec 02 §3.7）。"""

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
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.classification import DataLevel
from app.db.base import Base
from app.db.mixins import TimestampMixin, TenantScopedMixin


class QuotaUsage(Base, TimestampMixin):
    """月度配额：每月 1 日新行即重置（period_year/period_month 唯一键自然滚月）。"""

    __tablename__ = "quota_usage"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    period_year: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    period_month: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    tokens_used: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    turns_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_hits: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    over_limit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", "period_year", "period_month", name="quota_period_key"),
        CheckConstraint("period_month BETWEEN 1 AND 12", "quota_month_check"),
    )


class QuotaUsageDaily(Base):
    """日粒度配额/成本（日成本报表来源）。"""

    __tablename__ = "quota_usage_daily"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    stat_date: Mapped[date] = mapped_column(Date, nullable=False)
    tokens_used: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    turns_used: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    cache_hits: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    est_cost: Mapped[float] = mapped_column(Numeric(10, 4), nullable=False, default=0, server_default="0")

    __table_args__ = (UniqueConstraint("tenant_id", "store_id", "stat_date", name="qud_day_key"),)


class RateLimitCounter(Base):
    """限流计数落盘（Redis 为主，跨实例兜底 + 审计）。"""

    __tablename__ = "rate_limit_counters"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    limit_key: Mapped[str] = mapped_column(String(128), nullable=False)
    bucket: Mapped[str] = mapped_column(String(32), nullable=False)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    counter: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    blocked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)

    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", "limit_key", "bucket", "window_start", name="rl_window_key"),
    )


__all__ = ["QuotaUsage", "QuotaUsageDaily", "RateLimitCounter"]
