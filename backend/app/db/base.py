"""SQLAlchemy 声明性基类：统一 id/timestamps/租户列与 to_keyset 序列化约定。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, func
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


class Base(DeclarativeBase):
    """所有模型的基类。"""

    def __repr__(self) -> str:  # pragma: no cover - 调试用
        ident = getattr(self, "id", None)
        return f"<{self.__class__.__name__} id={ident}>"


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


class PkMixin:
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
