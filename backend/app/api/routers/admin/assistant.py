"""管理后台：AI 助手反馈汇总与长期记忆管理（阶段 4）。

- 反馈汇总：整体/技能/意图满意度 + 点踩难例；难例可导出为 YAML 草稿（人工归因后并入 evals/cases.yaml）；
- 长期记忆：按门店/作用域查看店主备注与顾客偏好（L3 租户内可见），支持手动新增/编辑/删除并写审计。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.deps import Principal, require_perm, require_tenant_id

router = APIRouter(prefix="/admin/assistant", tags=["admin-assistant"])

_TENANT_READ = require_perm("tenant:read")
_TENANT_WRITE = require_perm("tenant:write")


class MemoryCreateBody(BaseModel):
    store_id: int = Field(..., ge=1, description="门店 ID")
    scope: str = Field("owner", pattern="^(owner|customer)$", description="作用域：owner/customer")
    subject_key: str = Field(..., min_length=1, max_length=128, description="主体标识，如 owner:7")
    content: str = Field(..., min_length=1, max_length=120, description="记忆内容（≤60 字）")
    memory_type: str = Field("note", pattern="^(preference|fact|note)$", description="类型")
    ttl_days: int | None = Field(None, ge=1, le=3650, description="有效天数，不填为长期")


class MemoryUpdateBody(BaseModel):
    store_id: int = Field(..., ge=1, description="门店 ID")
    content: str | None = Field(None, min_length=1, max_length=120, description="新内容")
    memory_type: str | None = Field(
        None, pattern="^(preference|fact|note)$", description="新类型"
    )


@router.get("/feedback/summary", summary="助手反馈汇总（满意度 + 技能/意图拆分 + 点踩难例）")
async def assistant_feedback_summary(
    store_id: int,
    principal: Annotated[Principal, Depends(_TENANT_READ)],
    days: int = Query(7, ge=1, le=90),
) -> dict[str, Any]:
    from app.service.feedback_svc import summarize_feedback

    tenant_id = require_tenant_id(principal)
    return await summarize_feedback(tenant_id=tenant_id, store_id=store_id, days=days)


@router.get("/feedback/hard-cases/export", summary="导出点踩难例 YAML 草稿（待归因回流评测集）")
async def assistant_feedback_export(
    store_id: int,
    principal: Annotated[Principal, Depends(_TENANT_READ)],
    days: int = Query(7, ge=1, le=90),
) -> dict[str, Any]:
    from app.service.feedback_svc import export_hard_cases

    tenant_id = require_tenant_id(principal)
    return await export_hard_cases(tenant_id=tenant_id, store_id=store_id, days=days)


@router.get("/memories", summary="长期记忆列表（店主备注 / 顾客偏好）")
async def assistant_memories(
    store_id: int,
    principal: Annotated[Principal, Depends(_TENANT_READ)],
    scope: str = "owner",
    subject_key: str | None = None,
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    from app.service.memory_svc import list_memories

    tenant_id = require_tenant_id(principal)
    if scope not in ("owner", "customer"):
        raise HTTPException(400, "scope 需为 owner 或 customer")
    items = await list_memories(
        tenant_id=tenant_id, store_id=store_id, scope=scope, subject_key=subject_key, limit=limit
    )
    return {"items": items, "total": len(items)}


@router.post("/memories", status_code=201, summary="手动新增一条长期记忆（写审计）")
async def assistant_memory_create(
    body: MemoryCreateBody,
    principal: Annotated[Principal, Depends(_TENANT_WRITE)],
) -> dict[str, Any]:
    from app.service.audit_svc import write_audit
    from app.service.memory_svc import remember

    tenant_id = require_tenant_id(principal)
    res = await remember(
        tenant_id=tenant_id,
        store_id=body.store_id,
        scope=body.scope,
        subject_key=body.subject_key,
        content=body.content,
        memory_type=body.memory_type,
        source="manual",
        confidence=1.0,
        ttl_days=body.ttl_days,
    )
    if not res.get("stored"):
        reason = res.get("reason", "rejected")
        if reason == "duplicate":
            raise HTTPException(409, "相同记忆已存在")
        if reason == "limit":
            raise HTTPException(400, "该主体记忆已达上限（20 条），请先删除旧记忆")
        raise HTTPException(400, "记忆内容不合法（为空、超长或含敏感信息）")
    await write_audit(
        action="assistant.memory_add",
        resource="agent_memory",
        resource_id=int(res["id"]),
        actor_type="user",
        actor_id=principal.user_id,
        tenant_id=tenant_id,
        detail={
            "store_id": body.store_id,
            "scope": body.scope,
            "subject_key": body.subject_key,
        },
    )
    return {"ok": True, "id": res["id"]}


@router.patch("/memories/{memory_id}", summary="编辑一条长期记忆（写审计）")
async def assistant_memory_update(
    memory_id: int,
    body: MemoryUpdateBody,
    principal: Annotated[Principal, Depends(_TENANT_WRITE)],
) -> dict[str, Any]:
    from app.service.audit_svc import write_audit
    from app.service.memory_svc import update_memory

    tenant_id = require_tenant_id(principal)
    if body.content is None and body.memory_type is None:
        raise HTTPException(400, "至少提供 content 或 memory_type 之一")
    res = await update_memory(
        tenant_id=tenant_id,
        store_id=body.store_id,
        memory_id=memory_id,
        content=body.content,
        memory_type=body.memory_type,
    )
    if not res.get("ok"):
        reason = res.get("reason")
        if reason == "not_found":
            raise HTTPException(404, "记忆不存在")
        if reason == "duplicate":
            raise HTTPException(409, "相同内容记忆已存在")
        if reason == "invalid_type":
            raise HTTPException(400, "memory_type 仅支持 preference/fact/note")
        raise HTTPException(400, "记忆内容不合法（为空、超长或含敏感信息）")
    await write_audit(
        action="assistant.memory_update",
        resource="agent_memory",
        resource_id=memory_id,
        actor_type="user",
        actor_id=principal.user_id,
        tenant_id=tenant_id,
        detail={
            "store_id": body.store_id,
            "content": res.get("content"),
            "memory_type": res.get("memory_type"),
        },
    )
    return {
        "ok": True,
        "id": memory_id,
        "content": res.get("content"),
        "memory_type": res.get("memory_type"),
    }


@router.delete("/memories/{memory_id}", summary="删除一条长期记忆（写审计）")
async def assistant_memory_delete(
    memory_id: int,
    store_id: int,
    principal: Annotated[Principal, Depends(_TENANT_WRITE)],
) -> dict[str, Any]:
    from app.service.audit_svc import write_audit
    from app.service.memory_svc import forget_memory

    tenant_id = require_tenant_id(principal)
    ok = await forget_memory(tenant_id=tenant_id, store_id=store_id, memory_id=memory_id)
    if not ok:
        raise HTTPException(404, "记忆不存在")
    await write_audit(
        action="assistant.memory_delete",
        resource="agent_memory",
        resource_id=memory_id,
        actor_type="user",
        actor_id=principal.user_id,
        tenant_id=tenant_id,
        detail={"store_id": store_id, "memory_id": memory_id},
    )
    return {"ok": True, "id": memory_id}
