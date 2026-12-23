"""顾客权利请求测试（spec 05 §8）：发起/查询/执行/拒绝/硬删，全程留痕。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.core.security import hash_password
from app.models.privacy import PrivacyRequest
from app.models.tenant import Customer, User
from app.service import privacy_svc


@pytest.fixture(autouse=True)
async def operator(db_session, tenants):  # type: ignore[no-untyped-def]
    """评审债务：privacy_requests.operator_id 有 FK → users，先建操作人（id=1）。"""
    u = User(
        tenant_id=tenants["t1"].id, user_type="admin", name="隐私操作员",
        phone_mac="13800009999", password_hash=hash_password("x"),
    )
    db_session.add(u)
    await db_session.commit()
    return u


@pytest.fixture
async def customer(db_session, tenants):  # type: ignore[no-untyped-def]
    c = Customer(
        tenant_id=tenants["t1"].id, store_id=tenants["s1"].id,
        customer_hash="h" * 64, nickname="测试顾客",
        phone_mac="mac_abc123", tags=["vip"],
    )
    db_session.add(c)
    await db_session.commit()
    return c


async def _create(db_session, tenants, customer, rtype="query", **kw):  # type: ignore[no-untyped-def]
    return await privacy_svc.create_request(
        tenant_id=tenants["t1"].id, store_id=tenants["s1"].id,
        request_type=rtype, operator_id=1,
        customer_id=customer.id,
        identity_proof={"method": "miniprogram_confirm", "ref": "proof_001"},
        **kw,
    )


async def test_create_request(db_session, tenants, customer):  # type: ignore[no-untyped-def]
    req = await _create(db_session, tenants, customer)
    assert req.id is not None
    assert req.status == "pending"
    assert req.request_type == "query"
    assert req.customer_id == customer.id
    # 法定时限 30 天
    assert req.deadline_at > datetime.now(UTC) + timedelta(days=29)


async def test_create_requires_identity_proof(db_session, tenants, customer):  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError, match="身份核验"):
        await privacy_svc.create_request(
            tenant_id=tenants["t1"].id, store_id=tenants["s1"].id,
            request_type="query", operator_id=1, customer_id=customer.id,
        )


async def test_create_requires_type(db_session, tenants, customer):  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError, match="非法请求类型"):
        await _create(db_session, tenants, customer, rtype="export_all")


async def test_fulfill_query_returns_masked_summary(db_session, tenants, customer):  # type: ignore[no-untyped-def]
    req = await _create(db_session, tenants, customer, "query")
    done = await privacy_svc.fulfill_request(tenants["t1"].id, req.id, 1)
    assert done.status == "fulfilled"
    summary = done.fulfillment["summary"]
    assert summary["nickname"] == "测试顾客"
    assert summary["phone_masked"].endswith("***")  # HMAC 脱敏展示
    assert "vip" in summary["tags"]


async def test_fulfill_correct_records_diff(db_session, tenants, customer):  # type: ignore[no-untyped-def]
    req = await _create(db_session, tenants, customer, "correct")
    done = await privacy_svc.fulfill_request(
        tenants["t1"].id, req.id, 1, {"fields": {"nickname": "新昵称"}}
    )
    diff = done.fulfillment["diff"]
    assert diff["nickname"]["before"] == "测试顾客"
    assert diff["nickname"]["after"] == "新昵称"
    await db_session.refresh(customer)
    assert customer.nickname == "新昵称"


async def test_fulfill_correct_rejects_disallowed_field(db_session, tenants, customer):  # type: ignore[no-untyped-def]
    req = await _create(db_session, tenants, customer, "correct")
    with pytest.raises(ValueError, match="不允许"):
        await privacy_svc.fulfill_request(
            tenants["t1"].id, req.id, 1, {"fields": {"phone_enc": "x"}}
        )


async def test_fulfill_delete_soft_with_observation(db_session, tenants, customer):  # type: ignore[no-untyped-def]
    req = await _create(db_session, tenants, customer, "delete")
    done = await privacy_svc.fulfill_request(tenants["t1"].id, req.id, 1)
    assert done.status == "fulfilled"
    assert done.purge_at is not None
    assert done.purge_at > datetime.now(UTC) + timedelta(days=29)  # 30 天观察期
    await db_session.refresh(customer)
    assert customer.deleted_at is not None  # 软删


async def test_purge_due_deletions(db_session, tenants, customer):  # type: ignore[no-untyped-def]
    req = await _create(db_session, tenants, customer, "delete")
    await privacy_svc.fulfill_request(tenants["t1"].id, req.id, 1)
    # 未到期：不删
    out = await privacy_svc.purge_due_deletions()
    assert out["count"] == 0
    # 模拟到期
    from sqlalchemy import select

    async with __import__("app.db.session", fromlist=["AsyncSessionFactory"]).AsyncSessionFactory() as s:
        row = await s.scalar(select(PrivacyRequest).where(PrivacyRequest.id == req.id))
        row.purge_at = datetime.now(UTC) - timedelta(minutes=1)
        await s.commit()
    out = await privacy_svc.purge_due_deletions()
    assert out["count"] == 1
    # 顾客已硬删
    gone = await db_session.scalar(select(Customer).where(Customer.id == customer.id))
    assert gone is None


async def test_reject_requires_reason(db_session, tenants, customer):  # type: ignore[no-untyped-def]
    req = await _create(db_session, tenants, customer)
    with pytest.raises(ValueError, match="法定理由"):
        await privacy_svc.reject_request(tenants["t1"].id, req.id, 1, "  ")
    done = await privacy_svc.reject_request(tenants["t1"].id, req.id, 1, "依法不属于查询范围")
    assert done.status == "rejected"
    assert done.reason == "依法不属于查询范围"


async def test_cannot_fulfill_twice(db_session, tenants, customer):  # type: ignore[no-untyped-def]
    req = await _create(db_session, tenants, customer, "query")
    await privacy_svc.fulfill_request(tenants["t1"].id, req.id, 1)
    with pytest.raises(ValueError, match="不可重复"):
        await privacy_svc.fulfill_request(tenants["t1"].id, req.id, 1)
