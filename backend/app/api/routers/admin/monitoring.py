"""管理后台：监控告警中心（阶段 4 增强，告警闭环）。

- 列表：平台级运维/质量告警（tenant_id=0）与本租户业务告警，支持状态筛选与状态计数；
- 确认：open → ack（写审计 alert.ack）；已确认后再次触发会重新打开；
- 立即评估：手动触发一轮阈值评估（落库/推送/恢复闭环），用于演练与排障（写审计 alert.evaluate）。
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from app.api.deps import Principal, require_perm, require_tenant_id

router = APIRouter(prefix="/admin/alerts", tags=["admin-alerts"])

_TENANT_READ = require_perm("tenant:read")
_TENANT_WRITE = require_perm("tenant:write")


@router.get("", summary="告警列表（平台级 + 本租户，支持状态筛选与计数）")
async def admin_list_alerts(
    principal: Annotated[Principal, Depends(_TENANT_READ)],
    status: str | None = Query(None, pattern="^(open|ack|resolved)$"),
    limit: int = Query(50, ge=1, le=200),
) -> dict[str, Any]:
    from app.service.alert_svc import list_alerts

    tenant_id = require_tenant_id(principal)
    return await list_alerts(tenant_id=tenant_id, status=status, limit=limit)


@router.post("/evaluate", summary="立即执行一轮告警阈值评估（触发/恢复闭环）")
async def admin_evaluate_alerts(
    principal: Annotated[Principal, Depends(_TENANT_WRITE)],
) -> dict[str, Any]:
    from app.monitoring.alerts import evaluate_and_alert
    from app.service.audit_svc import write_audit

    tenant_id = require_tenant_id(principal)
    result = await evaluate_and_alert()
    await write_audit(
        action="alert.evaluate",
        resource="alert",
        resource_id=0,
        actor_type="user",
        actor_id=principal.user_id,
        tenant_id=tenant_id,
        detail=result,
    )
    return result


@router.post("/{alert_id}/ack", summary="确认告警（open → ack，写审计）")
async def admin_ack_alert(
    alert_id: int,
    principal: Annotated[Principal, Depends(_TENANT_WRITE)],
) -> dict[str, Any]:
    from app.service.alert_svc import ack_alert
    from app.service.audit_svc import write_audit

    tenant_id = require_tenant_id(principal)
    row = await ack_alert(alert_id, actor_id=principal.user_id, tenant_id=tenant_id)
    if row is None:
        raise HTTPException(404, "告警不存在")
    await write_audit(
        action="alert.ack",
        resource="alert",
        resource_id=alert_id,
        actor_type="user",
        actor_id=principal.user_id,
        tenant_id=tenant_id,
        detail={"alert_type": row.get("alert_type"), "status": row.get("status")},
    )
    return {"ok": True, "alert": row}
