"""管理后台：监控告警中心（阶段 4 增强，告警闭环）。

- 列表：平台级运维/质量告警（tenant_id=0）与本租户业务告警，支持状态/类型筛选、分页与状态计数；
- 趋势：近 N 天每日新增/恢复与按类型汇总；
- 配置：阈值覆盖（满意度/护栏拦截率/队列积压）、通知渠道开关（企微机器人/通用 Webhook）；
- 静默：维护窗口内告警仍落库计数但不推送，支持设置截止时间/时长与解除；
- 确认：open → ack（写审计 alert.ack）；已确认后再次触发会重新打开；
- 立即评估：手动触发一轮阈值评估（落库/推送/恢复闭环），用于演练与排障（写审计 alert.evaluate）。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.deps import Principal, require_perm, require_tenant_id

router = APIRouter(prefix="/admin/alerts", tags=["admin-alerts"])

_TENANT_READ = require_perm("tenant:read")
_TENANT_WRITE = require_perm("tenant:write")


class ThresholdsBody(BaseModel):
    satisfaction_min_samples: int | None = Field(None, ge=1, le=1000, description="满意度告警最小样本数")
    satisfaction_min_rate: float | None = Field(None, ge=0, le=1, description="满意度告警阈值（低于触发）")
    guardrail_block_min_samples: int | None = Field(None, ge=1, le=10000, description="护栏拦截率最小样本数")
    guardrail_block_rate: float | None = Field(None, ge=0, le=1, description="护栏拦截率告警阈值（高于触发）")
    queue_backlog_threshold: int | None = Field(None, ge=1, le=100000, description="会话队列积压阈值（条）")


class ChannelsBody(BaseModel):
    wecom_enabled: bool | None = Field(None, description="是否启用企业微信机器人推送")
    feishu_enabled: bool | None = Field(None, description="是否启用飞书机器人推送")
    webhook_enabled: bool | None = Field(None, description="是否启用通用 Webhook 推送")


class AlertSettingsBody(BaseModel):
    thresholds: ThresholdsBody | None = Field(None, description="阈值覆盖（只更新传入项）")
    channels: ChannelsBody | None = Field(None, description="通知渠道开关（只更新传入项）")


class MuteBody(BaseModel):
    minutes: int | None = Field(None, ge=1, le=10080, description="静默时长（分钟），未传 until 时生效，默认 60")
    until: datetime | None = Field(None, description="静默截止时间（ISO8601，优先于 minutes）")
    reason: str = Field("", max_length=200, description="静默原因（如：计划维护/演练）")


@router.get("", summary="告警列表（平台级 + 本租户，支持状态/类型筛选、分页与计数）")
async def admin_list_alerts(
    principal: Annotated[Principal, Depends(_TENANT_READ)],
    status: str | None = Query(None, pattern="^(open|ack|resolved)$"),
    alert_type: str | None = Query(None, max_length=64, description="按告警类型筛选"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0, description="分页偏移量"),
) -> dict[str, Any]:
    from app.service.alert_svc import list_alerts

    tenant_id = require_tenant_id(principal)
    return await list_alerts(
        tenant_id=tenant_id,
        status=status,
        alert_type=alert_type,
        limit=limit,
        offset=offset,
    )


@router.get("/settings", summary="告警配置（阈值/通知渠道/静默窗口）")
async def admin_get_alert_settings(
    principal: Annotated[Principal, Depends(_TENANT_READ)],
) -> dict[str, Any]:
    from app.service.alert_svc import get_alert_settings

    require_tenant_id(principal)
    return await get_alert_settings()


@router.put("/settings", summary="保存告警配置（阈值/通知渠道，写审计）")
async def admin_save_alert_settings(
    body: AlertSettingsBody,
    principal: Annotated[Principal, Depends(_TENANT_WRITE)],
) -> dict[str, Any]:
    from app.service.alert_svc import save_alert_settings
    from app.service.audit_svc import write_audit

    tenant_id = require_tenant_id(principal)
    thresholds = body.thresholds.model_dump(exclude_none=True) if body.thresholds else {}
    channels = body.channels.model_dump(exclude_none=True) if body.channels else {}
    if not thresholds and not channels:
        raise HTTPException(400, "至少提供 thresholds 或 channels 中的一项")
    try:
        cfg = await save_alert_settings(
            thresholds=thresholds, channels=channels, actor_id=principal.user_id
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await write_audit(
        action="alert.settings_update",
        resource="alert_setting",
        resource_id=0,
        actor_type="user",
        actor_id=principal.user_id,
        tenant_id=tenant_id,
        detail={"thresholds": thresholds, "channels": channels},
    )
    return cfg


@router.post("/mute", summary="设置告警静默/维护窗口（期间不推送，仍落库计数；写审计）")
async def admin_mute_alerts(
    body: MuteBody,
    principal: Annotated[Principal, Depends(_TENANT_WRITE)],
) -> dict[str, Any]:
    from app.service.alert_svc import mute_alerts
    from app.service.audit_svc import write_audit

    tenant_id = require_tenant_id(principal)
    if body.until is not None:
        until = body.until if body.until.tzinfo else body.until.replace(tzinfo=UTC)
    else:
        until = datetime.now(UTC) + timedelta(minutes=body.minutes or 60)
    try:
        cfg = await mute_alerts(until=until, reason=body.reason, actor_id=principal.user_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    await write_audit(
        action="alert.mute",
        resource="alert_setting",
        resource_id=0,
        actor_type="user",
        actor_id=principal.user_id,
        tenant_id=tenant_id,
        detail={"mute_until": cfg.get("mute_until"), "reason": body.reason},
    )
    return cfg


@router.delete("/mute", summary="解除告警静默窗口（写审计）")
async def admin_unmute_alerts(
    principal: Annotated[Principal, Depends(_TENANT_WRITE)],
) -> dict[str, Any]:
    from app.service.alert_svc import unmute_alerts
    from app.service.audit_svc import write_audit

    tenant_id = require_tenant_id(principal)
    cfg = await unmute_alerts(actor_id=principal.user_id)
    await write_audit(
        action="alert.unmute",
        resource="alert_setting",
        resource_id=0,
        actor_type="user",
        actor_id=principal.user_id,
        tenant_id=tenant_id,
        detail={},
    )
    return cfg


@router.get("/stats", summary="告警趋势统计（近 N 天每日新增/恢复 + 按类型汇总）")
async def admin_alert_stats(
    principal: Annotated[Principal, Depends(_TENANT_READ)],
    days: int = Query(14, ge=1, le=90),
) -> dict[str, Any]:
    from app.service.alert_svc import alert_stats

    tenant_id = require_tenant_id(principal)
    return await alert_stats(tenant_id=tenant_id, days=days)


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
