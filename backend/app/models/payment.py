"""支付单（微信支付 V3 / 支付宝当面付 / mock 演示）。

一张支付单对应一笔订单的一个渠道；out_trade_no 全局唯一，回调按它幂等落库。
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Identity,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.classification import DataLevel
from app.db.base import Base
from app.db.mixins import TenantScopedMixin, TimestampMixin


class Payment(Base, TimestampMixin, TenantScopedMixin):
    __tablename__ = "payments"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"payer_openid": DataLevel.L3, "transaction_id": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    order_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    out_trade_no: Mapped[str] = mapped_column(String(64), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(10, 2), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="created")
    transaction_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    payer_openid: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("out_trade_no", name="payments_out_trade_no_key"),
        CheckConstraint("channel IN ('wechat','alipay','mock')", "payments_channel_check"),
        CheckConstraint(
            "status IN ('created','paid','failed','closed')", "payments_status_check"
        ),
    )


__all__ = ["Payment"]
