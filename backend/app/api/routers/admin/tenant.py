"""管理后台：租户与门店管理。

E1-02：创建租户/跨租户运营仅平台角色；租户管理员只能管理本租户。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import (
    Principal,
    ensure_tenant_scope,
    require_any_perm,
    require_perm,
    require_platform_perm,
    require_tenant_id,
)
from app.service.audit_svc import write_audit
from app.service.tenant_svc import create_tenant, get_store, list_stores, register_store

router = APIRouter(prefix="/admin", tags=["admin"])


@router.get("/tenants", summary="租户列表（平台看全部；租户仅看自己）")
async def tenants(
    principal: Annotated[
        Principal, Depends(require_any_perm("platform:tenant:read", "tenant:read"))
    ],
) -> dict:
    from sqlalchemy import func, select

    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import Store, Tenant

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            if principal.is_platform:
                rows = await session.execute(select(Tenant).order_by(Tenant.id.desc()))
                tenant_rows = list(rows.scalars().all())
            elif principal.tenant_id is not None:
                tenant = await session.get(Tenant, int(principal.tenant_id))
                tenant_rows = [tenant] if tenant is not None else []
            else:
                tenant_rows = []
            items = []
            for t in tenant_rows:
                count = (
                    await session.execute(
                        select(func.count()).select_from(Store).where(Store.tenant_id == t.id)
                    )
                ).scalar_one()
                items.append(
                    {
                        "id": t.id,
                        "name": t.name,
                        "plan": t.plan_type,
                        "status": t.status,
                        "quota_tokens_month": t.quota_tokens_month,
                        "store_count": int(count),
                    }
                )
    return {"items": items, "total": len(items)}


@router.post("/tenants", summary="创建租户（商户，仅平台角色）")
async def create(
    body: dict,
    principal: Annotated[Principal, Depends(require_platform_perm("platform:tenant:write"))],
) -> dict:
    tenant = await create_tenant(body["name"], body.get("plan", "basic"))
    await write_audit(
        action="data.create",
        resource="tenant",
        actor_id=principal.user_id,
        actor_type="user",
        tenant_id=tenant.id,
        resource_id=tenant.id,
        detail={"plan": tenant.plan_type, "target_tenant": tenant.id},
    )
    return {"tenant_id": tenant.id}


@router.post("/tenants/{tenant_id}/stores", summary="注册门店")
async def add_store(
    tenant_id: int,
    body: dict,
    principal: Annotated[
        Principal, Depends(require_any_perm("platform:tenant:write", "tenant:write"))
    ],
) -> dict:
    ensure_tenant_scope(principal, tenant_id)
    store = await register_store(tenant_id, body["name"])
    await write_audit(
        action="data.create",
        resource="store",
        actor_id=principal.user_id,
        actor_type="user",
        tenant_id=tenant_id,
        resource_id=store.id,
        detail={"target_tenant": tenant_id, "target_store": store.id},
    )
    return {"store_id": store.id, "adapt_steps": ["导入知识库模板", "配置话术", "绑定平台账号"]}


@router.get("/stores", summary="当前租户门店列表（管理后台门店下拉选择）")
async def current_tenant_stores(
    principal: Annotated[Principal, Depends(require_perm("tenant:read"))],
) -> dict:
    tenant_id = require_tenant_id(principal)
    rows = await list_stores(tenant_id)
    return {"items": [{"id": s.id, "name": s.name, "status": s.status} for s in rows]}


@router.get("/tenants/{tenant_id}/stores", summary="租户门店列表")
async def stores(
    tenant_id: int,
    principal: Annotated[
        Principal, Depends(require_any_perm("platform:tenant:read", "tenant:read"))
    ],
) -> dict:
    if not principal.is_platform and principal.tenant_id is None:
        raise HTTPException(403, "缺少租户上下文")
    ensure_tenant_scope(principal, tenant_id)
    rows = await list_stores(tenant_id)
    return {"items": [{"id": s.id, "name": s.name, "status": s.status} for s in rows]}


@router.patch("/stores/{store_id}", summary="更新门店状态/证照")
async def update_store(
    store_id: int,
    body: dict,
    principal: Annotated[
        Principal, Depends(require_any_perm("platform:tenant:write", "tenant:write"))
    ],
) -> dict:
    from sqlalchemy import update

    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import Store

    if principal.is_platform:
        target_tenant_id = body.get("tenant_id")
        if target_tenant_id is None:
            # 平台角色需明确租户；先按 store 反查（受控显式 bypass）
            with without_tenant_filter():
                async with AsyncSessionFactory() as session:
                    store = await session.get(Store, store_id)
                    if store is None:
                        raise HTTPException(404, "门店不存在")
                    target_tenant_id = store.tenant_id
        ensure_tenant_scope(principal, int(target_tenant_id))
        store = await get_store(int(target_tenant_id), store_id)
    else:
        if principal.tenant_id is None:
            raise HTTPException(403, "缺少租户上下文")
        target_tenant_id = int(principal.tenant_id)
        store = await get_store(target_tenant_id, store_id)
    if store is None:
        raise HTTPException(404, "门店不存在")

    fields = {k: v for k, v in body.items() if k in {"status", "license_no", "license_expiry"}}
    if fields:
        async with AsyncSessionFactory() as session:
            await session.execute(
                update(Store)
                .where(Store.id == store_id, Store.tenant_id == target_tenant_id)
                .values(**fields)
            )
            await session.commit()
        await write_audit(
            action="data.update",
            resource="store",
            actor_id=principal.user_id,
            actor_type="user",
            tenant_id=target_tenant_id,
            resource_id=store_id,
            detail={"field": sorted(fields.keys()), "after": {k: str(v) for k, v in fields.items()}},
        )
    return {"ok": True}
