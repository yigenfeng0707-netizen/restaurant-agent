"""门店端员工分权：建号 / 首登改密 / 口令登录 / 重置 / 停用 / 敏感操作二次确认。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest_asyncio
from httpx import ASGITransport, AsyncClient


@pytest_asyncio.fixture
async def client(db_session) -> AsyncIterator[AsyncClient]:  # type: ignore[no-untyped-def]
    from app.db.session import get_db
    from app.main import app

    async def _override_db() -> AsyncIterator:  # type: ignore[no-untyped-def]
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


async def _admin_headers(db_session, tenants, phone: str = "boss"):  # type: ignore[no-untyped-def]
    """店长账号（tenant_admin）：建号/重置/停用需要 staff:write。"""
    from app.core.security import create_access_token, hash_password
    from app.models.tenant import User

    user = User(
        tenant_id=tenants["t1"].id,
        user_type="admin",
        name="店长老王",
        phone_mac=phone,
        password_hash=hash_password("BossPass2026!"),
        status="active",
        token_version=1,
    )
    db_session.add(user)
    await db_session.commit()
    token = create_access_token(
        str(user.id),
        claims={
            "tenant_id": tenants["t1"].id,
            "role": "tenant_admin",
            "scope": "admin",
            "tv": 1,
        },
    )
    return {"X-Access-Token": token}, user


async def _device_headers(client) -> dict:  # type: ignore[no-untyped-def]
    r = await client.post("/api/v1/miniapp/auth/login", json={"code": "demo"})
    assert r.status_code == 200
    return {"X-Access-Token": r.json()["access_token"]}


async def test_device_token_cannot_manage_staff(client, db_session, tenants):  # type: ignore[no-untyped-def]
    device = await _device_headers(client)
    assert (await client.get("/api/v1/miniapp/staff", headers=device)).status_code == 403
    denied = await client.post(
        "/api/v1/miniapp/staff",
        json={"name": "小王", "phone": "13800001111", "role": "staff"},
        headers=device,
    )
    assert denied.status_code == 403

    headers, admin = await _admin_headers(db_session, tenants)
    created = await client.post(
        "/api/v1/miniapp/staff",
        json={"name": "小王", "phone": "13800001111", "role": "staff"},
        headers=headers,
    )
    assert created.status_code == 200
    body = created.json()
    assert body["must_change_password"] is True
    assert len(body["initial_password"]) >= 12

    dup = await client.post(
        "/api/v1/miniapp/staff",
        json={"name": "小王2", "phone": "13800001111", "role": "staff"},
        headers=headers,
    )
    assert dup.status_code == 409

    listing = await client.get("/api/v1/miniapp/staff", headers=headers)
    assert listing.status_code == 200
    data = listing.json()
    assert data["current_user_id"] == admin.id
    assert any(i["phone_masked"] == "138****1111" for i in data["items"])

    # 审计留痕（不含口令明文）
    from app.models.audit import AuditLog
    from sqlalchemy import select

    rows = (
        await db_session.execute(select(AuditLog).where(AuditLog.action == "staff.create"))
    ).scalars().all()
    assert rows and "initial_password" not in (rows[0].detail or {})


async def test_first_login_forced_password_change(client, db_session, tenants):  # type: ignore[no-untyped-def]
    headers, _ = await _admin_headers(db_session, tenants)
    created = (
        await client.post(
            "/api/v1/miniapp/staff",
            json={"name": "小李", "phone": "13900002222", "role": "staff"},
            headers=headers,
        )
    ).json()
    phone, initial = created["login_account"], created["initial_password"]

    # 首登未带新口令 → 要求改密，且不下发令牌
    need = await client.post(
        "/api/v1/miniapp/auth/password-login", json={"phone": phone, "password": initial}
    )
    assert need.status_code == 200
    assert need.json()["status"] == "password_change_required"
    assert "access_token" not in need.json()

    weak = await client.post(
        "/api/v1/miniapp/auth/password-login",
        json={"phone": phone, "password": initial, "new_password": "short"},
    )
    assert weak.status_code == 400

    same = await client.post(
        "/api/v1/miniapp/auth/password-login",
        json={"phone": phone, "password": initial, "new_password": initial},
    )
    assert same.status_code == 400

    ok = await client.post(
        "/api/v1/miniapp/auth/password-login",
        json={"phone": phone, "password": initial, "new_password": "StaffPass2026!"},
    )
    assert ok.status_code == 200
    data = ok.json()
    assert data["role"] == "tenant_staff"
    assert data["stores"] and data["stores"][0]["store_id"] == 1
    staff_headers = {"X-Access-Token": data["access_token"]}

    # 店员可干门店活，但不能管员工
    assert (
        await client.get("/api/v1/miniapp/orders?store_id=1", headers=staff_headers)
    ).status_code == 200
    assert (
        await client.get("/api/v1/miniapp/staff", headers=staff_headers)
    ).status_code == 403

    # 初始口令已作废，新口令可再次登录
    used = await client.post(
        "/api/v1/miniapp/auth/password-login", json={"phone": phone, "password": initial}
    )
    assert used.status_code == 401
    again = await client.post(
        "/api/v1/miniapp/auth/password-login", json={"phone": phone, "password": "StaffPass2026!"}
    )
    assert again.status_code == 200


async def test_reset_and_disable_staff(client, db_session, tenants):  # type: ignore[no-untyped-def]
    headers, admin = await _admin_headers(db_session, tenants)
    created = (
        await client.post(
            "/api/v1/miniapp/staff",
            json={"name": "小张", "phone": "13700003333", "role": "staff"},
            headers=headers,
        )
    ).json()
    staff_id, phone, old_init = created["id"], created["login_account"], created["initial_password"]

    reset = await client.post(
        f"/api/v1/miniapp/staff/{staff_id}/reset-password", headers=headers
    )
    assert reset.status_code == 200
    new_init = reset.json()["initial_password"]
    assert new_init != old_init

    stale = await client.post(
        "/api/v1/miniapp/auth/password-login", json={"phone": phone, "password": old_init}
    )
    assert stale.status_code == 401

    login = await client.post(
        "/api/v1/miniapp/auth/password-login",
        json={"phone": phone, "password": new_init, "new_password": "StaffPass2026!"},
    )
    assert login.status_code == 200
    staff_headers = {"X-Access-Token": login.json()["access_token"]}

    disabled = await client.post(
        f"/api/v1/miniapp/staff/{staff_id}/status", json={"status": "disabled"}, headers=headers
    )
    assert disabled.status_code == 200
    # 停用后旧令牌立即失效
    assert (
        await client.get("/api/v1/miniapp/orders?store_id=1", headers=staff_headers)
    ).status_code == 401
    blocked = await client.post(
        "/api/v1/miniapp/auth/password-login",
        json={"phone": phone, "password": "StaffPass2026!"},
    )
    assert blocked.status_code == 401

    # 不能停用自己
    me = await client.post(
        f"/api/v1/miniapp/staff/{admin.id}/status", json={"status": "disabled"}, headers=headers
    )
    assert me.status_code == 400

    # 非法角色被拒绝
    bad_role = await client.post(
        "/api/v1/miniapp/staff",
        json={"name": "小赵", "phone": "13600004444", "role": "owner"},
        headers=headers,
    )
    assert bad_role.status_code == 400


async def test_cancel_requires_confirm(client, db_session, tenants):  # type: ignore[no-untyped-def]
    from app.models.trade import Order

    order = Order(
        tenant_id=tenants["t1"].id,
        store_id=1,
        platform="微信小程序",
        platform_order_id="WM-CANCEL-001",
        status="placed",
        pay_amount=68,
        pickup_type="dine_in",
        placed_at=datetime.now(UTC),
    )
    db_session.add(order)
    await db_session.commit()
    device = await _device_headers(client)

    no_confirm = await client.post(
        f"/api/v1/miniapp/orders/{order.id}/transition",
        json={"action": "cancel"},
        headers=device,
    )
    assert no_confirm.status_code == 400
    assert "二次确认" in no_confirm.json()["detail"]

    confirmed = await client.post(
        f"/api/v1/miniapp/orders/{order.id}/transition",
        json={"action": "cancel", "confirm": True},
        headers=device,
    )
    assert confirmed.status_code == 200 and confirmed.json()["status"] == "canceled"
