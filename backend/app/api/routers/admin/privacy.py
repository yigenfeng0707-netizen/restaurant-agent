"""顾客权利请求 API（spec 05 §8.1）。权限：privacy:handle（tenant_admin）。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.deps import Principal, require_perm
from app.service import privacy_svc

router = APIRouter(prefix="/privacy", tags=["privacy"])


class PrivacyRequestIn(BaseModel):
    request_type: str = Field(description="query/correct/delete/withdraw_consent")
    store_id: int = Field(description="顾客归属门店")
    customer_id: int | None = None
    phone_hmac: str | None = Field(default=None, description="顾客手机号 HMAC（禁止明文）")
    identity_proof: dict = Field(description="核验方式与凭证引用（不存明文）")
    reason: str | None = None


class FulfillIn(BaseModel):
    fields: dict | None = Field(default=None, description="correct 时的修改字段 {nickname, tags}")


class ConsentIn(BaseModel):
    store_id: int = Field(description="顾客归属门店")
    customer_id: int | None = Field(default=None, description="顾客 ID（与 phone_hmac 二选一）")
    phone_hmac: str | None = Field(default=None, description="顾客手机号 HMAC（禁止明文）")
    privacy_policy: bool = Field(default=False, description="隐私政策同意勾选")
    phone_collection: bool = Field(default=False, description="手机号采集独立同意勾选")


class RejectIn(BaseModel):
    reason: str = Field(min_length=1, description="法定理由（必填）")


@router.post("/privacy/consent", summary="记录顾客同意勾选（隐私政策与手机号采集分开留痕，spec 05 §9）")
async def record_consent(
    body: ConsentIn, principal: Annotated[Principal, Depends(require_perm("privacy:handle"))]
) -> dict:
    try:
        return await privacy_svc.record_consent(
            tenant_id=int(principal.tenant_id),
            store_id=body.store_id,
            customer_id=body.customer_id,
            phone_hmac=body.phone_hmac,
            operator_id=principal.user_id,
            privacy_policy=body.privacy_policy,
            phone_collection=body.phone_collection,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/privacy/requests", summary="门店代顾客发起权利请求")
async def create_request(
    body: PrivacyRequestIn, principal: Annotated[Principal, Depends(require_perm("privacy:handle"))]
) -> dict:
    try:
        req = await privacy_svc.create_request(
            tenant_id=int(principal.tenant_id),
            store_id=body.store_id,
            request_type=body.request_type,
            operator_id=principal.user_id,
            customer_id=body.customer_id,
            phone_hmac=body.phone_hmac,
            identity_proof=body.identity_proof,
            reason=body.reason,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "id": req.id,
        "request_type": req.request_type,
        "status": req.status,
        "customer_id": req.customer_id,
        "deadline_at": req.deadline_at.isoformat(),
    }


@router.get("/privacy/requests/{request_id}", summary="查询请求状态与结果摘要")
async def get_request(
    request_id: int, principal: Annotated[Principal, Depends(require_perm("privacy:handle"))]
) -> dict:
    req = await privacy_svc.get_request(int(principal.tenant_id), request_id)
    if req is None:
        raise HTTPException(404, "请求不存在")
    return {
        "id": req.id,
        "request_type": req.request_type,
        "status": req.status,
        "customer_id": req.customer_id,
        "reason": req.reason,
        "fulfillment": req.fulfillment,
        "deadline_at": req.deadline_at.isoformat(),
        "created_at": req.created_at.isoformat() if req.created_at else None,
    }


@router.post("/privacy/requests/{request_id}/fulfill", summary="执行请求（query/correct/delete/withdraw）")
async def fulfill_request(
    request_id: int,
    body: FulfillIn | None = None,
    principal: Annotated[Principal, Depends(require_perm("privacy:handle"))] = None,
) -> dict:
    try:
        req = await privacy_svc.fulfill_request(
            int(principal.tenant_id),
            request_id,
            principal.user_id,
            body.model_dump() if body else {},
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"id": req.id, "status": req.status, "fulfillment": req.fulfillment}


@router.post("/privacy/requests/{request_id}/reject", summary="拒绝请求（须法定理由）")
async def reject_request(
    request_id: int,
    body: RejectIn,
    principal: Annotated[Principal, Depends(require_perm("privacy:handle"))],
) -> dict:
    try:
        req = await privacy_svc.reject_request(
            int(principal.tenant_id), request_id, principal.user_id, body.reason
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"id": req.id, "status": req.status, "reason": req.reason}
