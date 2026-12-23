"""知识库模型（spec 02 §3.6 + spec 03 §5）。

向量维度 1024；HNSW 全局索引 + 租户过滤检索；版本快照不可变。
"""

from __future__ import annotations

from datetime import date

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.classification import DataLevel
from app.db.base import Base
from app.db.mixins import TimestampMixin, TenantScopedMixin

try:
    from pgvector.sqlalchemy import Vector

    VECTOR_TYPE = Vector(1024)
except ImportError:  # pragma: no cover - pgvector 为硬依赖
    VECTOR_TYPE = None


class KbDocument(Base, TimestampMixin, TenantScopedMixin):
    """知识库文档（四类：menu_price/script/faq/policy）。"""

    __tablename__ = "kb_documents"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    doc_type: Mapped[str] = mapped_column(String(32), nullable=False)
    title: Mapped[str] = mapped_column(String(128), nullable=False)
    scope: Mapped[str] = mapped_column(String(16), nullable=False, default="store")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="draft")
    current_version_id: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    effective_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    effective_to: Mapped[date | None] = mapped_column(Date, nullable=True)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        CheckConstraint("doc_type IN ('menu_price','script','faq','policy')", "kbd_doctype_check"),
        CheckConstraint("scope IN ('store','tenant')", "kbd_scope_check"),
        CheckConstraint("status IN ('draft','published','archived')", "kbd_status_check"),
    )


class KbVersion(Base, TimestampMixin, TenantScopedMixin):
    """知识库版本（不可变快照；回滚=复制旧版本生成新版本行）。"""

    __tablename__ = "kb_versions"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    # 评审债务：版本归属文档（文档删除级联清理版本）
    document_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("kb_documents.id", ondelete="CASCADE"), nullable=False
    )
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[dict] = mapped_column(JSONB, nullable=False)
    change_log: Mapped[str | None] = mapped_column(String(512), nullable=True)
    is_published: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_by: Mapped[int | None] = mapped_column(BigInteger, nullable=True)

    __table_args__ = (
        UniqueConstraint("document_id", "version_no", name="kbv_doc_version_key"),
    )


class KbChunk(Base, TimestampMixin, TenantScopedMixin):
    """向量块：携带 tenant_id，检索强制租户过滤（HNSW + GIN 全文）。"""

    __tablename__ = "kb_chunks"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # 评审债务：块归属文档/版本（文档删除级联清理块）
    document_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("kb_documents.id", ondelete="CASCADE"), nullable=False
    )
    version_id: Mapped[int] = mapped_column(
        BigInteger, ForeignKey("kb_versions.id", ondelete="CASCADE"), nullable=False
    )
    doc_type: Mapped[str] = mapped_column(String(32), nullable=False)
    chunk_index: Mapped[int] = mapped_column(Integer, nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    embedding = mapped_column(VECTOR_TYPE, nullable=True) if VECTOR_TYPE else mapped_column(nullable=True)
    embed_model: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    metadata_: Mapped[dict] = mapped_column("metadata", JSONB, nullable=False, default=dict, server_default="{}")

    __table_args__ = (
        UniqueConstraint("document_id", "version_id", "chunk_index", name="kbc_doc_version_chunk_key"),
        Index("ix_kbchunks_tenant", "tenant_id", "store_id", "doc_type"),
    )


class KbImportBatch(Base, TimestampMixin, TenantScopedMixin):
    """导入批次（门店模板化导入落点，单店适配 10 分钟载体）。"""

    __tablename__ = "kb_import_batches"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    doc_type: Mapped[str] = mapped_column(String(32), nullable=False)
    file_name: Mapped[str] = mapped_column(String(256), nullable=False)
    template: Mapped[str | None] = mapped_column(String(64), nullable=True)
    total_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ok_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failed_rows: Mapped[int | None] = mapped_column(Integer, nullable=True)
    failed_detail: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    # 评审债务：导入操作人（用户删除时置空）
    operator_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        CheckConstraint("status IN ('pending','success','partial','failed')", "kib_status_check"),
    )


class Script(Base, TimestampMixin, TenantScopedMixin):
    """话术库（按场景；价格/赔偿类标准答案由护栏复述）。L2。"""

    __tablename__ = "scripts"
    __data_level_default__ = DataLevel.L2

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    scene: Mapped[str] = mapped_column(String(32), nullable=False)
    trigger_keys: Mapped[list] = mapped_column(ARRAY(Text), nullable=False, default=list, server_default="{}")
    content: Mapped[str] = mapped_column(Text, nullable=False)
    variables: Mapped[list] = mapped_column(JSONB, nullable=False, default=list, server_default="[]")
    version_no: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", "scene", "version_no", name="scripts_tenant_scene_version_key"),
        CheckConstraint(
            "scene IN ('greeting','recommend','order_confirm','complaint','refund','delivery','closing','promo','fallback')",
            "scripts_scene_check",
        ),
        Index("ix_scripts_keys", "trigger_keys", postgresql_using="gin"),
    )


class MenuItem(Base, TimestampMixin, TenantScopedMixin):
    """结构化菜单（菜单价格文档结构化落点）。L1。"""

    __tablename__ = "menu_items"
    __data_level_default__ = DataLevel.L1

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    store_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    category: Mapped[str | None] = mapped_column(String(64), nullable=True)
    price: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False)
    cost: Mapped[float | None] = mapped_column(Numeric(10, 2), nullable=True)
    is_available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    shelf_life_days: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # 评审债务：菜单项溯源文档（文档删除时置空）
    kb_document_id: Mapped[int | None] = mapped_column(
        BigInteger, ForeignKey("kb_documents.id", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        UniqueConstraint("tenant_id", "store_id", "name", name="menu_tenant_store_name_key"),
    )


__all__ = ["KbChunk", "KbDocument", "KbImportBatch", "KbVersion", "MenuItem", "Script"]
