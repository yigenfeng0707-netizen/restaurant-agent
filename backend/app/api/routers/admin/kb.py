"""管理后台：知识库管理（文档/模板导入/版本回滚）。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import CurrentPrincipal, Principal, require_perm

router = APIRouter(prefix="/admin/kb", tags=["admin"])


@router.get("/docs", summary="知识库文档列表")
async def list_docs(
    principal: Annotated[Principal, Depends(require_perm("tenant:read"))],
    store_id: int | None = None, doc_type: str | None = None,
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.kb import KbDocument

    async with AsyncSessionFactory() as session:
        stmt = select(KbDocument)
        if principal.tenant_id is not None:
            stmt = stmt.where(KbDocument.tenant_id == principal.tenant_id)
        if store_id is not None:
            stmt = stmt.where(KbDocument.store_id == store_id)
        if doc_type:
            stmt = stmt.where(KbDocument.doc_type == doc_type)
        stmt = stmt.order_by(KbDocument.updated_at.desc())
        rows = await session.execute(stmt)
        items = [
            {
                "id": d.id, "store_id": d.store_id, "title": d.title, "doc_type": d.doc_type,
                "status": d.status, "current_version_id": d.current_version_id,
                "updated_at": d.updated_at.isoformat() if d.updated_at else None,
            }
            for d in rows.scalars().all()
        ]
    return {"items": items, "total": len(items)}


@router.post("/docs", summary="新增文档（草稿）")
async def create_doc(body: dict, principal: Annotated[Principal, Depends(require_perm("kb:write"))]) -> dict:
    from app.db.session import AsyncSessionFactory
    from app.models.kb import KbDocument

    tenant_id = principal.tenant_id or 1
    async with AsyncSessionFactory() as session:
        doc = KbDocument(
            tenant_id=tenant_id,
            store_id=int(body["store_id"]),
            doc_type=body["doc_type"],
            title=body["title"],
            scope="store",
            status="draft",
        )
        session.add(doc)
        await session.commit()
        return {"doc_id": doc.id}


@router.post("/import", summary="模板化导入（单店适配 10 分钟载体）")
async def import_template(body: dict, principal: Annotated[Principal, Depends(require_perm("kb:write"))]) -> dict:
    from app.rag.importer import import_store_template

    tenant_id = principal.tenant_id or 1
    result = await import_store_template(
        store_id=int(body["store_id"]),
        tenant_id=tenant_id,
        doc_type=body["doc_type"],
        content=body["content"],
        file_name=body.get("file_name"),
        operator_id=principal.user_id,
    )
    return result


@router.post("/docs/{doc_id}/rollback", summary="回滚到指定版本")
async def rollback(doc_id: int, body: dict, principal: Annotated[Principal, Depends(require_perm("kb:write"))]) -> dict:
    from app.rag.version import rollback_version
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.kb import KbDocument

    tenant_id = principal.tenant_id or 1
    to_version = int(body.get("to_version_no", 0)) or int(body.get("to_version", 0))
    if not to_version:
        raise HTTPException(400, "缺少 to_version_no")
    async with AsyncSessionFactory() as session:
        doc = await session.execute(
            select(KbDocument).where(
                KbDocument.id == doc_id, KbDocument.tenant_id == tenant_id
            )
        )
        doc_row = doc.scalar_one_or_none()
    if doc_row is None:
        raise HTTPException(404, "文档不存在")
    version_id = await rollback_version(doc_id, to_version, tenant_id, operator_id=principal.user_id)
    from app.service.audit_svc import write_audit

    await write_audit(
        action="data.update", resource="kb_doc", actor_id=principal.user_id, actor_type="user",
        tenant_id=tenant_id, resource_id=doc_id, detail={"rollback_to": to_version, "version": version_id},
    )
    return {"version_id": version_id}
