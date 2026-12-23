"""交易模型：订单/明细/评价（spec 02 §3.5）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Computed,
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
from app.db.mixins import TimestampMixin, TenantScopedMixin


class Order(Base, TimestampMixin, TenantScopedMixin):
    """统一订单表（跨平台归一）。幂等键 (platform, platform_order_id)。"""

    __tablename__ = "orders"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"customer_id": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    platform_order_id: Mapped[str] = mapped_column(String(64), nullable=False)
    order_no: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 评审债务：订单归属顾客（顾客硬删除时订单保留、引用置空）
    customer_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True
    )
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="placed")
    pay_amount: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    refund_amount: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False, default=0, server_default="0")
    pickup_type: Mapped[str | None] = mapped_column(String(16), nullable=True)
    placed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    raw: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        UniqueConstraint("platform", "platform_order_id", name="orders_platform_order_key"),
        CheckConstraint(
            "status IN ('placed','paid','cooking','delivered','completed','canceled','refunded')",
            "orders_status_check",
        ),
        CheckConstraint("pickup_type IN ('dine_in','takeout','delivery')", "orders_pickup_check"),
    )


class OrderItem(Base, TimestampMixin, TenantScopedMixin):
    """订单明细。"""

    __tablename__ = "order_items"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # 评审债务：明细归属订单（订单删除级联清理明细）
    order_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("orders.id", ondelete="CASCADE"), nullable=False
    )
    platform_item_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 评审债务：明细关联菜单项（菜单项删除时置空）
    menu_item_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("menu_items.id", ondelete="SET NULL"), nullable=True
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    quantity: Mapped[int] = mapped_column(Integer, nullable=False)
    unit_price: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    subtotal: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)

    __table_args__ = (CheckConstraint("quantity > 0", "oi_quantity_check"),)


class Review(Base, TimestampMixin, TenantScopedMixin):
    """评价（差评增量同步来源）。L3。"""

    __tablename__ = "reviews"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"content": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    order_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    platform: Mapped[str] = mapped_column(String(32), nullable=False)
    platform_review_id: Mapped[str] = mapped_column(String(64), nullable=False)
    rating: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    is_bad: Mapped[bool] = mapped_column(Boolean, Computed("(rating <= 3)", persisted=True), nullable=False)
    reply_status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    reply_content: Mapped[str | None] = mapped_column(Text, nullable=True)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("platform", "platform_review_id", name="reviews_platform_review_key"),
        CheckConstraint("rating BETWEEN 1 AND 5", "reviews_rating_check"),
        CheckConstraint("reply_status IN ('pending','replied','ignored')", "reviews_reply_check"),
    )


__all__ = ["Order", "OrderItem", "Review"]
