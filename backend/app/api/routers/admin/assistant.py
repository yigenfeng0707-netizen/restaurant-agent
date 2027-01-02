"""管理后台：AI 助手反馈汇总与长期记忆管理（阶段 4）。

- 反馈汇总：整体/技能/意图满意度 + 点踩难例（难例可人工归因后补入 evals/cases.yaml）；
- 长期记忆：按门店/作用域查看店主备注与顾客偏好（L3 租户内可见），支持按 id 删除并写审计。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import Principal, require_perm, require_tenant_id

router = APIRouter(prefix="/admin/assistant", tags=["admin-assistant"])

_TENANT_READ = require_perm("tenant:read")
_TENANT_WRITE = require_perm("tenant:write")


@router.get("/feedback/summary", summary="助手反馈汇总（满意度 + 技能/意图拆分 + 点踩难例）")
async def assistant_feedback_summary(
    store_id: int,
    principal: Annotated[Principal, Depends(_TENANT_READ)],
    days: int = Query(7, ge=1, le=90),
) -> dict[str, Any]:
    from app.service.feedback_svc import summarize_feedback

    tenant_id = require_tenant_id(principal)
    return await summarize_feedback(tenant_id=tenant_id, store_id=store_id, days=days)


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
