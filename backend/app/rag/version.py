"""知识库版本管理（spec 03 §5.4）：快照、回滚、门店发布入口。

- 版本快照不可变：每次发布 = 新增 KbVersion 行（version_no 递增）+ 指针前移；
- 回滚 = 复制旧版本 content 生成新版本行（change_log 标注），不物理删除历史；
- 所有写入显式带 tenant_id（同时临时对齐租户上下文，兼容 ORM 租户门禁）。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import func, select

from app.core.logging import get_logger
from app.core.tenant import TenantContext, get_tenant_context, set_tenant_context
from app.db.session import AsyncSessionFactory
from app.models.kb import KbDocument, KbVersion

__all__ = [
    "get_or_create_document",
    "publish_store",
    "rollback_version",
    "snapshot_version",
    "use_tenant",
]

logger = get_logger("app.rag.version")


@contextmanager
def use_tenant(tenant_id: int, store_id: int | None = None) -> Iterator[None]:
    """临时对齐租户上下文（函数本身持有显式 tenant_id 参数，上下文仅为兼容 ORM 门禁）。"""
    previous = get_tenant_context()
    set_tenant_context(TenantContext(tenant_id=tenant_id, store_id=store_id))
    try:
        yield
    finally:
        set_tenant_context(previous)


def _default_title(doc_type: str, store_id: int) -> str:
    return f"{doc_type}-{store_id}"


async def get_or_create_document(
    store_id: int, doc_type: str, tenant_id: int, title: str | None = None
) -> int:
    """按 (tenant, store, doc_type) 找当前文档（archived 除外），找不到则新建草稿；返回文档 id。"""
    async with AsyncSessionFactory() as session:
        with use_tenant(tenant_id, store_id):
            stmt = (
                select(KbDocument)
                .where(
                    KbDocument.tenant_id == tenant_id,
                    KbDocument.store_id == store_id,
                    KbDocument.doc_type == doc_type,
                    KbDocument.status != "archived",
                )
                .order_by(KbDocument.id.desc())
                .limit(1)
            )
            doc = (await session.scalars(stmt)).first()
            if doc is None:
                doc = KbDocument(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    doc_type=doc_type,
                    title=title or _default_title(doc_type, store_id),
                    status="draft",
                )
                session.add(doc)
                await session.flush()
            doc_id = doc.id
            await session.commit()
            return doc_id


async def snapshot_version(
    document_id: int,
    tenant_id: int,
    content: dict,
    change_log: str,
    operator_id: int | None = None,
) -> int:
    """事务内生成版本快照：写 KbVersion（version_no=max+1，is_published）+ 指针前移。

    返回新版本 id。文档不存在或租户不匹配抛 ValueError。
    """
    async with AsyncSessionFactory() as session:
        with use_tenant(tenant_id):
            # 行锁文档，防并发发布抢号
            lock_stmt = (
                select(KbDocument)
                .where(KbDocument.id == document_id, KbDocument.tenant_id == tenant_id)
                .with_for_update()
            )
            doc = (await session.scalars(lock_stmt)).first()
            if doc is None:
                raise ValueError(f"文档不存在或租户不匹配: document_id={document_id}, tenant_id={tenant_id}")

            max_no_stmt = select(func.coalesce(func.max(KbVersion.version_no), 0)).where(
                KbVersion.document_id == document_id, KbVersion.tenant_id == tenant_id
            )
            max_no = int((await session.scalar(max_no_stmt)) or 0)

            version = KbVersion(
                tenant_id=tenant_id,
                document_id=document_id,
                version_no=max_no + 1,
                content=content,
                change_log=change_log[:512] if change_log else None,
                is_published=True,
                created_by=operator_id,
            )
            session.add(version)
            await session.flush()

            doc.current_version_id = version.id
            doc.status = "published"
            await session.commit()

            logger.info(
                "知识库版本快照已生成",
                tenant_id=tenant_id,
                document_id=document_id,
                version_no=version.version_no,
                version_id=version.id,
            )
            return version.id


async def rollback_version(
    document_id: int,
    to_version_no: int,
    tenant_id: int,
    operator_id: int | None = None,
) -> int:
    """回滚到指定历史版本：复制旧版本 content 生成新版本行，指针指向新行（不物理删除历史）。

    返回新生成的版本 id。目标版本不存在抛 ValueError。
    """
    async with AsyncSessionFactory() as session:
        with use_tenant(tenant_id):
            lock_stmt = (
                select(KbDocument)
                .where(KbDocument.id == document_id, KbDocument.tenant_id == tenant_id)
                .with_for_update()
            )
            doc = (await session.scalars(lock_stmt)).first()
            if doc is None:
                raise ValueError(f"文档不存在或租户不匹配: document_id={document_id}, tenant_id={tenant_id}")

            old_stmt = (
                select(KbVersion)
                .where(
                    KbVersion.document_id == document_id,
                    KbVersion.tenant_id == tenant_id,
                    KbVersion.version_no == to_version_no,
                )
                .limit(1)
            )
            old_version = (await session.scalars(old_stmt)).first()
            if old_version is None:
                raise ValueError(f"目标版本不存在: document_id={document_id}, version_no={to_version_no}")

            max_no_stmt = select(func.coalesce(func.max(KbVersion.version_no), 0)).where(
                KbVersion.document_id == document_id, KbVersion.tenant_id == tenant_id
            )
            max_no = int((await session.scalar(max_no_stmt)) or 0)

            new_version = KbVersion(
                tenant_id=tenant_id,
                document_id=document_id,
                version_no=max_no + 1,
                content=dict(old_version.content or {}),
                change_log=f"rollback to v{to_version_no}",
                is_published=True,
                created_by=operator_id,
            )
            session.add(new_version)
            await session.flush()

            doc.current_version_id = new_version.id
            doc.status = "published"
            await session.commit()

            logger.info(
                "知识库版本回滚完成",
                tenant_id=tenant_id,
                document_id=document_id,
                rollback_from=max_no,
                rollback_to=to_version_no,
                new_version_id=new_version.id,
            )
            return new_version.id


async def publish_store(store_id: int, doc_type: str, content: dict, tenant_id: int) -> int:
    """门店级发布入口：找/建 KbDocument 后生成快照，返回新版本 id。"""
    doc_id = await get_or_create_document(store_id, doc_type, tenant_id)
    return await snapshot_version(doc_id, tenant_id, content, change_log=f"发布 {doc_type} 文档")
