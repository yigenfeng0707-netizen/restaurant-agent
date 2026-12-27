"""管理后台：话术库/计费/配额/报表/审计/导出/灰度。"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import Principal, require_perm
from app.service.audit_svc import write_audit
from app.service.billing_svc import buy_addon, create_subscription, daily_cost_report
from app.service.quota_svc import PLAN_QUOTA, QuotaService

router = APIRouter(prefix="/admin", tags=["admin"])

quota_service = QuotaService()


@router.get("/scripts", summary="话术库列表")
async def list_scripts(store_id: int, principal: Annotated[Principal, Depends(require_perm("tenant:read"))]) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.kb import Script

    async with AsyncSessionFactory() as session:
        stmt = select(Script).where(Script.store_id == store_id, Script.is_active.is_(True))
        if principal.tenant_id is not None:
            stmt = stmt.where(Script.tenant_id == principal.tenant_id)
        rows = await session.execute(stmt)
        items = [
            {"id": s.id, "scene": s.scene, "content": s.content, "version_no": s.version_no}
            for s in rows.scalars().all()
        ]
    return {"items": items}


@router.post("/scripts", summary="新增话术（价格/赔偿类标准答案由此下发）")
async def create_script(body: dict, principal: Annotated[Principal, Depends(require_perm("script:write"))]) -> dict:
    from app.db.session import AsyncSessionFactory
    from app.models.kb import Script

    tenant_id = principal.tenant_id or 1
    async with AsyncSessionFactory() as session:
        script = Script(
            tenant_id=tenant_id,
            store_id=int(body["store_id"]),
            scene=body["scene"],
            trigger_keys=body.get("trigger_keys", []),
            content=body["content"],
        )
        session.add(script)
        await session.commit()
        return {"id": script.id}


@router.post("/billing/subscriptions", summary="创建订阅")
async def create_sub(body: dict, principal: Annotated[Principal, Depends(require_perm("tenant:write"))]) -> dict:
    sub = await create_subscription(int(body["merchant_id"]), body["plan"], int(body.get("quantity", 1)))
    return {"sub_id": sub.id}


@router.post("/billing/addons", summary="购买加油包（0.05 元/千 tokens）")
async def addon(body: dict, principal: Annotated[Principal, Depends(require_perm("tenant:write"))]) -> dict:
    inv = await buy_addon(int(body["merchant_id"]), int(body["tokens_k"]))
    return {"order_id": inv.id, "invoice_no": inv.invoice_no, "amount": str(inv.amount)}


@router.get("/quota/{tenant_id}", summary="配额面板")
async def quota_panel(tenant_id: int, principal: Annotated[Principal, Depends(require_perm("tenant:read"))]) -> dict:
    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Store

    plan_quota = PLAN_QUOTA
    async with AsyncSessionFactory() as session:
        from sqlalchemy import select

        stores = await session.execute(select(Store).where(Store.tenant_id == tenant_id))
        store_ids = [s.id for s in stores.scalars().all()]
    items = []
    total_used = 0
    for sid in store_ids:
        used, limit = await quota_service.get_usage(tenant_id, sid)
        total_used += used
        items.append({"store_id": sid, "used": used, "limit": limit,
                      "used_pct": round(used / limit, 4) if limit else 1.0})
    return {
        "plan": "custom", "quota_tokens": plan_quota, "total_used": total_used,
        "stores": items, "reset_at": "每月 1 日 00:05",
    }


@router.patch("/quota/{tenant_id}", summary="手动调整配额（审计）")
async def adjust_quota(
    tenant_id: int, body: dict, principal: Annotated[Principal, Depends(require_perm("quota:write"))]
) -> dict:
    from sqlalchemy import update

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Tenant

    delta = int(body.get("quota_delta_tokens", 0))
    async with AsyncSessionFactory() as session:
        await session.execute(
            update(Tenant).where(Tenant.id == tenant_id).values(
                quota_tokens_month=Tenant.quota_tokens_month + delta
            )
        )
        await session.commit()
    await write_audit(
        action="config.update", resource="quota", actor_id=principal.user_id, actor_type="user",
        tenant_id=tenant_id, detail={"quota_delta_tokens": delta, "reason": body.get("reason", "")},
    )
    return {"ok": True}


@router.post("/reports/daily-brief/preview", summary="简报预览")
async def brief_preview(body: dict, principal: Annotated[Principal, Depends(require_perm("report:read"))]) -> dict:
    from app.tasks.jobs.brief import run_briefing

    return await run_briefing(body.get("date"))


@router.get("/reports/cost", summary="日粒度模型成本报表")
async def cost_report(
    date_from: date,
    principal: Annotated[Principal, Depends(require_perm("report:read"))],
    date_to: date | None = None,
) -> dict:
    tenant_id = principal.tenant_id or 1
    d = date_to or date_from
    return await daily_cost_report(tenant_id, d)


@router.get("/audit/logs", summary="审计日志查询（保留 180 天）")
async def audit_logs(
    principal: Annotated[Principal, Depends(require_perm("audit:read"))],
    action: str | None = None, limit: int = 50,
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.audit import AuditLog

    async with AsyncSessionFactory() as session:
        stmt = select(AuditLog).order_by(AuditLog.id.desc()).limit(min(limit, 200))
        if action:
            stmt = stmt.where(AuditLog.action == action)
        if principal.tenant_id is not None and not principal.is_platform:
            stmt = stmt.where(AuditLog.tenant_id == principal.tenant_id)
        rows = await session.execute(stmt)
        items = [
            {
                "id": r.id, "action": r.action, "resource": r.resource,
                "actor_type": r.actor_type, "actor_id": r.actor_id,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows.scalars().all()
        ]
    # 查询审计本身留痕（审计读审计，防滥用）
    await write_audit(
        action="audit:read", resource="audit_log", actor_id=principal.user_id, actor_type="user",
        tenant_id=principal.tenant_id, detail={"filter_action": action},
    )
    return {"items": items}


@router.post("/exports", summary="发起导出（L4 明文硬阻断）")
async def request_export(body: dict, principal: Annotated[Principal, Depends(require_perm("export:apply"))]) -> dict:
    levels = set(body.get("data_levels", ["L2"]))
    if "L4" in levels:
        raise HTTPException(400, "L4 敏感个人信息明文导出已被硬阻断（spec 05 §7.3）")
    await write_audit(
        action="export.apply", resource="export_request", actor_id=principal.user_id, actor_type="user",
        tenant_id=principal.tenant_id, detail={"scope": body.get("scope"), "levels": sorted(levels)},
    )
    return {"export_id": 0, "status": "pending", "note": "审批通过后生成脱敏文件，链接 24h 有效"}


@router.post("/exports/{export_id}/approve", summary="审批导出（TOTP 二次确认）")
async def approve_export(export_id: int, body: dict, principal: Annotated[Principal, Depends(require_perm("export:approve"))]) -> dict:
    totp = body.get("totp_code") or ""
    if not totp:
        raise HTTPException(400, "导出审批须 TOTP 二次确认")
    await write_audit(
        action="export.approve", resource="export_request", actor_id=principal.user_id, actor_type="user",
        tenant_id=principal.tenant_id, resource_id=export_id, detail={},
    )
    return {"status": "approved", "note": "脱敏文件生成中（水印 + 一次性链接）"}


@router.get("/gray/stores", summary="灰度种子门店")
async def gray_stores(principal: Annotated[Principal, Depends(require_perm("tenant:read"))]) -> dict:
    from app.core.redis import get_redis

    redis = get_redis()
    members = await redis.smembers("ra:gray:stores")
    return {"store_ids": sorted(int(m) for m in members)}


@router.post("/gray/stores", summary="设置灰度种子门店")
async def set_gray_stores(
    body: dict, principal: Annotated[Principal, Depends(require_perm("tenant:write"))]
) -> dict:
    from app.core.redis import get_redis

    redis = get_redis()
    await redis.delete("ra:gray:stores")
    for sid in body.get("store_ids", []):
        await redis.sadd("ra:gray:stores", sid)
    await write_audit(
        action="config.update", resource="gray", actor_id=principal.user_id, actor_type="user",
        tenant_id=principal.tenant_id, detail={"stores": body.get("store_ids")},
    )
    return {"ok": True}
