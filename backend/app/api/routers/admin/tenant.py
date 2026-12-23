"""管理后台：租户与门店管理。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import CurrentPrincipal, Principal, require_perm
from app.service.audit_svc import write_audit
from app.service.tenant_svc import create_tenant, get_store, get_tenant, list_stores, register_store

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/tenants", summary="租户列表（平台视角）")
async def tenants(principal: Annotated[Principal, Depends(require_perm("tenant:read"))]) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Store, Tenant

    async with AsyncSessionFactory() as session:
        rows = await session.execute(select(Tenant).order_by(Tenant.id.desc()))
        tenant_rows = rows.scalars().all()
        items = []
        for t in tenant_rows:
            store_count = await session.execute(
                select(Store).where(Store.tenant_id == t.id)
            )
            items.append({
                "id": t.id, "name": t.name, "plan": t.plan_type, "status": t.status,
                "quota_tokens_month": t.quota_tokens_month,
                "store_count": len(list(store_count.scalars().all())),
            })
    return {"items": items, "total": len(items)}


@router.post("/tenants", summary="创建租户（商户）")
async def create(body: dict, principal: Annotated[Principal, Depends(require_perm("tenant:write"))]) -> dict:
    tenant = await create_tenant(body["name"], body.get("plan", "basic"))
    return {"tenant_id": tenant.id}


@router.post("/tenants/{tenant_id}/stores", summary="注册门店")
async def add_store(
    tenant_id: int, body: dict, principal: Annotated[Principal, Depends(require_perm("tenant:write"))]
) -> dict:
    if principal.tenant_id is not None and principal.tenant_id != tenant_id:
        raise HTTPException(403, "无权操作其他租户")
    store = await register_store(tenant_id, body["name"])
    return {"store_id": store.id, "adapt_steps": ["导入知识库模板", "配置话术", "绑定平台账号"]}


@router.get("/tenants/{tenant_id}/stores", summary="租户门店列表")
async def stores(tenant_id: int, principal: Annotated[Principal, Depends(require_perm("tenant:read"))]) -> dict:
    rows = await list_stores(tenant_id)
    return {"items": [{"id": s.id, "name": s.name, "status": s.status} for s in rows]}


@router.patch("/stores/{store_id}", summary="更新门店状态/证照")
async def update_store(store_id: int, body: dict, principal: Annotated[Principal, Depends(require_perm("tenant:write"))]) -> dict:
    tenant_id = principal.tenant_id or 1
    store = await get_store(tenant_id, store_id)
    if store is None:
        raise HTTPException(404, "门店不存在")
    from sqlalchemy import update

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Store

    async with AsyncSessionFactory() as session:
        fields = {k: v for k, v in body.items() if k in {"status", "license_no", "license_expiry"}}
        if fields:
            await session.execute(update(Store).where(Store.id == store_id).values(**fields))
            await session.commit()
    await write_audit(
        action="data.update", resource="store", actor_id=principal.user_id, actor_type="user",
        tenant_id=tenant_id, resource_id=store_id, detail=body,
    )
    return {"ok": True}
