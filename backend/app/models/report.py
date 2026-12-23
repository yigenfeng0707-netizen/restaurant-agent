"""报表与任务产出模型（spec 02 §3.9）+ 计费（§3.10）。"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Computed,
    Date,
    DateTime,
    ForeignKey,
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


class DailyMetric(Base, TimestampMixin, TenantScopedMixin):
    """门店日指标（日粒度，简报/台账/看板唯一口径来源）。"""

    __tablename__ = "daily_metrics"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    stat_date: Mapped[date] = mapped_column(Date, nullable=False)
    revenue: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    order_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    avg_ticket: Mapped[float | None] = mapped_column(
        Numeric(10, 2), Computed("CASE WHEN order_count = 0 THEN 0 ELSE revenue / order_count END", persisted=True), nullable=True
    )
    refund_amount: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    bad_review_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    bad_review_rate: Mapped[float] = mapped_column(Numeric(6, 4), nullable=False, default=0, server_default="0")
    reply_rate: Mapped[float] = mapped_column(Numeric(6, 4), nullable=False, default=0, server_default="0")
    turns: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    tokens_used: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0)
    restock_suggested: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    restock_adopted: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    restock_hit_rate: Mapped[float] = mapped_column(Numeric(6, 4), nullable=False, default=0, server_default="0")
    stock_waste_value: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False, default=0, server_default="0")
    peak_hour: Mapped[int | None] = mapped_column(SmallInteger, nullable=True)
    metrics_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)

    __table_args__ = (UniqueConstraint("tenant_id", "store_id", "stat_date", name="dm_day_key"),)


class Briefing(Base, TimestampMixin, TenantScopedMixin):
    """每日经营简报（06:30 产出）。"""

    __tablename__ = "briefings"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    briefing_date: Mapped[date] = mapped_column(Date, nullable=False)
    content: Mapped[dict] = mapped_column(JSONB, nullable=False)
    content_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    channel: Mapped[str] = mapped_column(String(32), nullable=False, default="wechat")
    sent_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # 评审债务：产出归属任务运行（任务行删除时置空）
    job_run_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("scheduled_job_runs.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", "briefing_date", name="brief_day_key"),
        CheckConstraint("channel IN ('wechat','sms','web','none')", "brief_channel_check"),
    )


class RestockSuggestion(Base, TimestampMixin, TenantScopedMixin):
    """次日备货建议（15:00 产出）。"""

    __tablename__ = "restock_suggestions"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    suggest_date: Mapped[date] = mapped_column(Date, nullable=False)
    # 评审债务：建议归属菜单项/任务运行（删除时置空）
    menu_item_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("menu_items.id", ondelete="SET NULL"), nullable=True
    )
    item_name: Mapped[str] = mapped_column(String(128), nullable=False)
    suggested_qty: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    qty_low: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    qty_high: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    expected_sales: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    confidence: Mapped[float | None] = mapped_column(Numeric(5, 4), nullable=True)
    basis: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    adopted: Mapped[bool | None] = mapped_column(nullable=True)
    actual_sales: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    job_run_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("scheduled_job_runs.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", "suggest_date", "item_name", name="rs_day_item_key"),
    )


class ReconciliationDiff(Base, TimestampMixin, TenantScopedMixin):
    """多平台对账差异（09:00 产出）。"""

    __tablename__ = "reconciliation_diffs"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    reconcile_date: Mapped[date] = mapped_column(Date, nullable=False)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    order_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    platform_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    local_amount: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    platform_amount: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    diff_amount: Mapped[float | None] = mapped_column(
        Numeric(10, 2), Computed("local_amount - platform_amount", persisted=True), nullable=True
    )
    diff_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    resolved_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    job_run_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("scheduled_job_runs.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        CheckConstraint("diff_type IN ('amount','missing','status','duplicate')", "rd_type_check"),
        CheckConstraint("status IN ('pending','confirmed','resolved')", "rd_status_check"),
    )


class Subscription(Base, TimestampMixin, TenantScopedMixin):
    """订阅。"""

    __tablename__ = "subscriptions"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    plan_type: Mapped[str] = mapped_column(String(32), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    auto_renew: Mapped[bool] = mapped_column(nullable=False, default=True)
    canceled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("plan_type IN ('basic','standard','pro')", "sub_plan_check"),
        CheckConstraint("status IN ('trial','active','past_due','canceled')", "sub_status_check"),
    )


class Invoice(Base):
    """账单。"""

    __tablename__ = "invoices"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    tenant_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 评审债务：账单归属订阅（订阅行禁止删除，NO ACTION 兜底）；
    # 可空：加油包独立账单不关联订阅（buy_addon）
    subscription_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("subscriptions.id"), nullable=True
    )
    invoice_no: Mapped[str] = mapped_column(String(32), nullable=False, unique=True)
    period_start: Mapped[date] = mapped_column(Date, nullable=False)
    period_end: Mapped[date] = mapped_column(Date, nullable=False)
    amount: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    tax_amount: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="issued")
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    pdf_url: Mapped[str | None] = mapped_column(String(256), nullable=True)
    issued_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(UTC)
    )

    __table_args__ = (
        CheckConstraint("status IN ('issued','paid','void','refunded')", "inv_status_check"),
    )


__all__ = [
    "Briefing",
    "DailyMetric",
    "Invoice",
    "ReconciliationDiff",
    "RestockSuggestion",
    "Subscription",
]
