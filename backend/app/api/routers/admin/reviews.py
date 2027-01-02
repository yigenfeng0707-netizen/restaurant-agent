"""管理后台：评价回复效果统计（差评回复率 / 平台拆分 / 趋势 / 最近差评）。"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query

from app.api.deps import Principal, require_perm, require_tenant_id

router = APIRouter(prefix="/admin/reviews", tags=["admin-reviews"])

_TENANT_READ = require_perm("tenant:read")


@router.get("/insights", summary="差评回复效果统计（回复率/平台拆分/每日趋势/最近差评）")
async def admin_review_insights(
    principal: Annotated[Principal, Depends(_TENANT_READ)],
    store_id: int | None = Query(None, ge=1, description="门店 ID；不填为全部门店"),
    days: int = Query(30, ge=1, le=180),
) -> dict[str, Any]:
    from app.service.review_svc import review_insights

    tenant_id = require_tenant_id(principal)
    return await review_insights(tenant_id=tenant_id, store_id=store_id, days=days)
