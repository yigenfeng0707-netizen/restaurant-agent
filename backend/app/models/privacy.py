"""顾客权利请求模型（spec 05 §8.2 privacy_request）。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Identity, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.classification import DataLevel
from app.db.base import Base
from app.db.mixins import TimestampMixin, TenantScopedMixin


class PrivacyRequest(Base, TimestampMixin, TenantScopedMixin):
    """顾客权利请求（门店代发起）：query/correct/delete/withdraw_consent。

    合规要求：响应记录保留 ≥ 3 年（独立于审计 180 天）。
    """

    __tablename__ = "privacy_requests"

    __data_level_default__ = DataLevel.L2
    __data_level__ = {
        "customer_phone_mac": DataLevel.L4,
        "identity_proof": DataLevel.L3,
        "fulfillment": DataLevel.L3,
    }

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    request_type: Mapped[str] = mapped_column(String(16), nullable=False)
    # 评审债务：请求归属顾客/操作人（顾客硬删时置空；操作人禁止删除）
    customer_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("customers.id", ondelete="SET NULL"), nullable=True
    )
    customer_phone_mac: Mapped[str | None] = mapped_column(String(128), nullable=True)
    identity_proof: Mapped[dict] = mapped_column(JSONB, nullable=False, default=dict, server_default="{}")
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="pending")
    operator_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("users.id"), nullable=False)
    fulfillment: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    deadline_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    purge_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)  # delete 软删后硬删时间

    __table_args__ = (
        CheckConstraint(
            "request_type IN ('query','correct','delete','withdraw_consent')",
            "pr_type_check",
        ),
        CheckConstraint(
            "status IN ('pending','processing','fulfilled','rejected')",
            "pr_status_check",
        ),
    )


__all__ = ["PrivacyRequest"]
