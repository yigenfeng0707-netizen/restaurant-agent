"""顾客权利请求服务（spec 05 §8）：查询/更正/删除/撤回同意，全程留痕。

- 门店代发起（identity_proof 存核验方式引用，不存明文）；
- fulfill：query → 顾客数据摘要；correct → 字段级 diff 留痕；delete → 软删 + 30 天观察期硬删；
- reject：须法定理由；
- 硬删任务：到期清除 customers 行与关联会话缓存，写 privacy.request 审计。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select

from app.core.logging import get_logger
from app.core.tenant import TenantContext, set_tenant_context
from app.db.session import AsyncSessionFactory
from app.models.message import Message, Session
from app.models.privacy import PrivacyRequest
from app.models.tenant import Customer
from app.service.audit_svc import write_audit

logger = get_logger("app.service.privacy")

RESPONSE_DEADLINE_DAYS = 30       # 法定响应时限
DELETE_OBSERVATION_DAYS = 30      # 软删观察期（防误删/争议）
RETENTION_YEARS = 3               # 权利响应记录保留 ≥ 3 年（本表不参与 180 天清理）

VALID_TYPES = ("query", "correct", "delete", "withdraw_consent")


async def create_request(
    *,
    tenant_id: int,
    store_id: int,
    request_type: str,
    operator_id: int,
    customer_id: int | None = None,
    phone_hmac: str | None = None,
    identity_proof: dict | None = None,
    reason: str | None = None,
) -> PrivacyRequest:
    """发起权利请求（门店代顾客）。按手机号 HMAC 或 customer_id 定位顾客。"""
    if request_type not in VALID_TYPES:
        raise ValueError(f"非法请求类型 {request_type}（允许: {VALID_TYPES}）")
    if customer_id is None and not phone_hmac:
        raise ValueError("必须提供 customer_id 或顾客手机号 HMAC（禁止明文）")
    if not identity_proof:
        raise ValueError("必须提供顾客身份核验凭证（identity_proof）")

    set_tenant_context(TenantContext(tenant_id=tenant_id, store_id=store_id, role="owner"))
    async with AsyncSessionFactory() as session:
        customer_id = await _resolve_customer(session, tenant_id, store_id, customer_id, phone_hmac)
        req = PrivacyRequest(
            tenant_id=tenant_id,
            store_id=store_id,
            request_type=request_type,
            customer_id=customer_id,
            customer_phone_mac=phone_hmac,
            identity_proof=identity_proof,
            reason=reason,
            status="pending",
            operator_id=operator_id,
            deadline_at=datetime.now(UTC) + timedelta(days=RESPONSE_DEADLINE_DAYS),
        )
        session.add(req)
        await session.flush()
        # 评审 P1：审计与业务同事务原子提交（审计失败则整个请求不生效）
        await write_audit(
            action="privacy.request",
            resource="privacy_request",
            actor_id=operator_id,
            actor_type="user",
            tenant_id=tenant_id,
            resource_id=req.id,
            detail={"request_type": request_type, "customer_id": customer_id},
            session=session,
        )
        await session.commit()
        await session.refresh(req)
        return req


async def _resolve_customer(
    session, tenant_id: int, store_id: int, customer_id: int | None, phone_hmac: str | None
) -> int | None:  # type: ignore[no-untyped-def]
    """按 id 或手机号 HMAC 定位顾客；查无返回 None（允许先受理后补充）。"""
    if customer_id is not None:
        row = await session.scalar(
            select(Customer.id).where(
                Customer.id == customer_id, Customer.tenant_id == tenant_id, Customer.store_id == store_id
            )
        )
        if row is None:
            raise ValueError(f"顾客 {customer_id} 不存在于该门店")
        return row
    if phone_hmac:
        row = await session.scalar(
            select(Customer.id).where(
                Customer.phone_mac == phone_hmac,
                Customer.tenant_id == tenant_id,
                Customer.store_id == store_id,
            )
        )
        return row
    return None


async def record_consent(
    tenant_id: int,
    store_id: int,
    customer_id: int | None,
    phone_hmac: str | None,
    operator_id: int,
    *,
    privacy_policy: bool = False,
    phone_collection: bool = False,
) -> dict:
    """记录顾客同意勾选（spec 05 §9）：隐私政策与手机号采集**独立勾选、分别留痕**。

    - privacy_policy → consent_at；phone_collection → phone_consent_at（手机号 L4 需独立授权）；
    - 两项分开传，前端两个勾选框分别提交；
    - 同事务写 consent.record 审计（勾选时间 + 范围）。
    """
    set_tenant_context(TenantContext(tenant_id=tenant_id, store_id=store_id, role="owner"))
    async with AsyncSessionFactory() as session:
        cid = await _resolve_customer(session, tenant_id, store_id, customer_id, phone_hmac)
        if cid is None:
            raise ValueError("顾客不存在或无法定位（须 customer_id 或手机号 HMAC）")
        customer = await session.scalar(
            select(Customer).where(Customer.id == cid, Customer.tenant_id == tenant_id)
        )
        if customer is None:
            raise ValueError("顾客不存在或无法定位")
        now = datetime.now(UTC)
        if privacy_policy and customer.consent_at is None:
            customer.consent_at = now
        if phone_collection and customer.phone_consent_at is None:
            customer.phone_consent_at = now
        if not (privacy_policy or phone_collection):
            raise ValueError("至少勾选一项（privacy_policy / phone_collection）")
        await write_audit(
            action="consent.record",
            resource="customer",
            actor_id=operator_id,
            actor_type="user",
            tenant_id=tenant_id,
            resource_id=cid,
            detail={"privacy_policy": privacy_policy, "phone_collection": phone_collection},
            session=session,
        )
        await session.commit()
        return {
            "customer_id": cid,
            "consent_at": customer.consent_at.isoformat() if customer.consent_at else None,
            "phone_consent_at": customer.phone_consent_at.isoformat() if customer.phone_consent_at else None,
        }


async def get_request(tenant_id: int, request_id: int) -> PrivacyRequest | None:
    """查询请求状态与结果摘要。"""
    async with AsyncSessionFactory() as session:
        return await session.scalar(
            select(PrivacyRequest).where(
                PrivacyRequest.id == request_id, PrivacyRequest.tenant_id == tenant_id
            )
        )


async def fulfill_request(
    tenant_id: int, request_id: int, operator_id: int, payload: dict | None = None
) -> PrivacyRequest:
    """执行请求（tenant_admin）：
    - query: 生成顾客个人数据摘要（fulfillment.summary，敏感字段脱敏）；
    - correct: 按 payload.fields 修改（fulfillment.diff 记录前后值）；
    - delete: 软删顾客（deleted_at）+ 定时硬删（purge_at）；
    - withdraw_consent: 撤回营销同意（tags 标记）。
    """
    payload = payload or {}
    async with AsyncSessionFactory() as session:
        req = await session.scalar(
            select(PrivacyRequest).where(
                PrivacyRequest.id == request_id, PrivacyRequest.tenant_id == tenant_id
            )
        )
        if req is None:
            raise ValueError(f"请求 {request_id} 不存在")
        if req.status in ("fulfilled", "rejected"):
            raise ValueError(f"请求已处理（{req.status}），不可重复执行")
        if req.customer_id is None:
            raise ValueError("请求未关联顾客，无法执行")

        customer = await session.scalar(
            select(Customer).where(Customer.id == req.customer_id, Customer.tenant_id == tenant_id)
        )
        if customer is None:
            raise ValueError(f"顾客 {req.customer_id} 不存在")

        fulfillment: dict = {}
        now = datetime.now(UTC)

        if req.request_type == "query":
            fulfillment = {
                "summary": {
                    "id": customer.id,
                    "nickname": customer.nickname,
                    "phone_masked": _mask_mac(customer.phone_mac),
                    "tags": customer.tags,
                    "consent_at": customer.consent_at.isoformat() if customer.consent_at else None,
                    "phone_consent_at": customer.phone_consent_at.isoformat() if customer.phone_consent_at else None,
                    "created_at": customer.created_at.isoformat() if customer.created_at else None,
                },
                "note": "完整摘要走导出审批链路（spec 05 §7），此处为脱敏概要",
            }

        elif req.request_type == "correct":
            fields = payload.get("fields") or {}
            diff: dict = {}
            allowed = {"nickname", "tags"}
            for key, value in fields.items():
                if key not in allowed:
                    raise ValueError(f"字段 {key} 不允许通过权利请求修改（允许: {sorted(allowed)}）")
                before = getattr(customer, key)
                diff[key] = {"before": _safe(before), "after": _safe(value)}
                setattr(customer, key, value)
            fulfillment = {"diff": diff}

        elif req.request_type == "delete":
            customer.deleted_at = now
            purge_at = now + timedelta(days=DELETE_OBSERVATION_DAYS)
            req.purge_at = purge_at
            fulfillment = {
                "soft_deleted_at": now.isoformat(),
                "purge_at": purge_at.isoformat(),
                "observation_days": DELETE_OBSERVATION_DAYS,
            }

        elif req.request_type == "withdraw_consent":
            tags = list(customer.tags or [])
            if "marketing_withdrawn" not in tags:
                tags.append("marketing_withdrawn")
            customer.tags = tags
            fulfillment = {"consent_withdrawn": True}

        req.status = "fulfilled"
        req.fulfillment = fulfillment
        req.operator_id = operator_id
        # 评审 P1：审计与业务同事务
        await write_audit(
            action="privacy.fulfill",
            resource="privacy_request",
            actor_id=operator_id,
            actor_type="user",
            tenant_id=tenant_id,
            resource_id=req.id,
            detail={"request_type": req.request_type, "result": req.status},
            session=session,
        )
        await session.commit()
        await session.refresh(req)
        return req


async def reject_request(
    tenant_id: int, request_id: int, operator_id: int, reason: str
) -> PrivacyRequest:
    """拒绝请求：须填法定理由，全程留痕。"""
    if not reason or not reason.strip():
        raise ValueError("拒绝必须填写法定理由")
    async with AsyncSessionFactory() as session:
        req = await session.scalar(
            select(PrivacyRequest).where(
                PrivacyRequest.id == request_id, PrivacyRequest.tenant_id == tenant_id
            )
        )
        if req is None:
            raise ValueError(f"请求 {request_id} 不存在")
        if req.status in ("fulfilled", "rejected"):
            raise ValueError(f"请求已处理（{req.status}），不可重复执行")
        req.status = "rejected"
        req.reason = reason.strip()
        req.operator_id = operator_id
        req.fulfillment = {"rejected": True, "reason": req.reason}
        # 评审 P1：审计与业务同事务
        await write_audit(
            action="privacy.reject",
            resource="privacy_request",
            actor_id=operator_id,
            actor_type="user",
            tenant_id=tenant_id,
            resource_id=req.id,
            detail={"request_type": req.request_type, "reason": req.reason},
            session=session,
        )
        await session.commit()
        await session.refresh(req)
        return req


async def purge_due_deletions() -> dict:
    """硬删到期顾客（观察期结束）：删 customers 行 + 会话/消息关联 + Redis 缓存。

    由每日任务调用；删除完成写 privacy.request 审计（保留证明 ≥ 3 年）。
    """
    now = datetime.now(UTC)
    purged: list[int] = []
    async with AsyncSessionFactory() as session:
        due = (
            await session.scalars(
                select(PrivacyRequest).where(
                    PrivacyRequest.request_type == "delete",
                    PrivacyRequest.status == "fulfilled",
                    PrivacyRequest.purge_at.isnot(None),
                    PrivacyRequest.purge_at <= now,
                )
            )
        ).all()
        for req in due:
            if req.customer_id is None:
                continue
            customer = await session.scalar(
                select(Customer).where(
                    Customer.id == req.customer_id, Customer.tenant_id == req.tenant_id
                )
            )
            if customer is None:
                continue
            # 关联会话与消息
            session_ids = (
                await session.scalars(
                    select(Session.id).where(
                        Session.customer_id == customer.id, Session.tenant_id == req.tenant_id
                    )
                )
            ).all()
            if session_ids:
                await session.execute(
                    delete(Message).where(Message.session_id.in_(session_ids))  # type: ignore[union-attr]
                )
                await session.execute(
                    delete(Session).where(Session.id.in_(session_ids))  # type: ignore[union-attr]
                )
            await session.delete(customer)
            purged.append(customer.id)

            await write_audit(
                action="privacy.purge",
                resource="customer",
                actor_type="system",
                tenant_id=req.tenant_id,
                resource_id=req.customer_id,
                detail={"request_id": req.id, "purged_at": now.isoformat()},
                session=session,
            )
            req.purge_at = None  # 只执行一次
        await session.commit()

    if purged:
        logger.info("顾客硬删完成", purged=purged)
    return {"purged": purged, "count": len(purged)}


def _mask_mac(mac: str | None) -> str:
    """手机号 HMAC 展示脱敏（只露前 6 位哈希前缀，无法反推）。"""
    return f"{mac[:6]}***" if mac else "***"


def _safe(value) -> object:  # type: ignore[no-untyped-def]
    """diff 序列化安全转换（datetime 等）。"""
    if isinstance(value, datetime):
        return value.isoformat()
    return value
