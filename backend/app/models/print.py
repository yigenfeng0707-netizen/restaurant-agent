"""云打印模型（spec 05 补充：小票打印与外设）。

- Printer：门店打印机（云打印 SN + 厂商回传地址；密钥 L4 密文）；
- PrintJob：打印任务（小票文本快照 + 状态/重试次数/最后错误），只增不改。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Identity,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.classification import DataLevel
from app.db.base import Base
from app.db.mixins import TenantScopedMixin, TimestampMixin


class Printer(Base, TimestampMixin, TenantScopedMixin):
    """门店打印机。L2（SN/回调地址），密钥 L4 密文。"""

    __tablename__ = "printers"
    __data_level_default__ = DataLevel.L2
    __data_level__ = {"secret_enc": DataLevel.L4, "sn": DataLevel.L3}

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    # mock：演示/联调（不发起外呼，任务直接置 printed）；custom：按 endpoint_url 回调真实云打印服务
    provider: Mapped[str] = mapped_column(String(32), nullable=False, default="mock")
    sn: Mapped[str | None] = mapped_column(String(64), nullable=True)
    endpoint_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    secret_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")

    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", "name", name="printers_tenant_store_name_key"),
        CheckConstraint("provider IN ('mock','custom')", "printers_provider_check"),
        CheckConstraint("status IN ('active','disabled')", "printers_status_check"),
    )


class PrintJob(Base, TimestampMixin, TenantScopedMixin):
    """打印任务：小票文本快照（不含手机号等 L3/L4）。"""

    __tablename__ = "print_jobs"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    order_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    printer_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="receipt")
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    printed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('queued','printed','failed')", "print_jobs_status_check"),
    )


__all__ = ["PrintJob", "Printer"]
