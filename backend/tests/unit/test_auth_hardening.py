"""E1-01/E1-02 认证与权限硬化用例。

覆盖：首登强制改密、2FA 绑定 + 一次性恢复码、refresh 轮换/重放撤销、
登出即时失效（token_version）、账号维度登录锁定、平台/租户权限域隔离。
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pyotp
import pytest
import pytest_asyncio
from app.core.security import create_access_token, hash_password, new_jti
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

PASSWORD = "InitPassw0rd!"
NEW_PASSWORD = "ChangedPassw0rd!"


@pytest_asyncio.fixture
async def anon_client(db_session) -> AsyncIterator[AsyncClient]:  # type: ignore[no-untyped-def]
    """无认证头的客户端（登录/刷新/绑定等公开端点用）。"""
    from app.db.session import get_db
    from app.main import app

    async def _override_db() -> AsyncIterator:  # type: ignore[no-untyped-def]
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()


async def _make_user(db_session, tenants, **overrides):  # type: ignore[no-untyped-def]
    from app.models.tenant import User

    fields = {
        "tenant_id": tenants["t1"].id,
        "user_type": "admin",
        "name": "测试账号",
        "phone_mac": "authmac1",
        "password_hash": hash_password(PASSWORD),
        "status": "active",
        "must_change_password": False,
        "token_version": 1,
    }
    fields.update(overrides)
    user = User(**fields)
    db_session.add(user)
    await db_session.commit()
    return user


async def test_first_login_must_change_password(anon_client, db_session, tenants):  # type: ignore[no-untyped-def]
    user = await _make_user(db_session, tenants, must_change_password=True)

    r = await anon_client.post(
        "/api/v1/admin/auth/login", json={"phone_mac": user.phone_mac, "password": PASSWORD}
    )
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "password_change_required" and body["challenge"]

    # 弱密码（长度不足）被拒
    weak = await anon_client.post(
        "/api/v1/admin/auth/password/change",
        json={"challenge": body["challenge"], "new_password": "short"},
    )
    assert weak.status_code == 400

    ok = await anon_client.post(
        "/api/v1/admin/auth/password/change",
        json={"challenge": body["challenge"], "new_password": NEW_PASSWORD},
    )
    assert ok.status_code == 200 and ok.json()["status"] == "password_changed"

    old = await anon_client.post(
        "/api/v1/admin/auth/login", json={"phone_mac": user.phone_mac, "password": PASSWORD}
    )
    assert old.status_code == 401

    fresh = await anon_client.post(
        "/api/v1/admin/auth/login", json={"phone_mac": user.phone_mac, "password": NEW_PASSWORD}
    )
    assert fresh.status_code == 200 and fresh.json()["status"] == "bind_totp_required"


async def test_totp_bind_and_recovery_code_single_use(anon_client, db_session, tenants):  # type: ignore[no-untyped-def]
    user = await _make_user(db_session, tenants)

    first = await anon_client.post(
        "/api/v1/admin/auth/login", json={"phone_mac": user.phone_mac, "password": PASSWORD}
    )
    assert first.status_code == 200
    bind = first.json()
    assert bind["status"] == "bind_totp_required"

    # 绑定二维码：data URI + 含同一 secret 的 otpauth 配置；非法 challenge 被拒
    qr = await anon_client.post("/api/v1/admin/auth/2fa/qr", json={"challenge": bind["challenge"]})
    assert qr.status_code == 200
    assert qr.json()["qr_data_uri"].startswith("data:image/png;base64,")
    assert bind["totp_secret"] in qr.json()["otpauth_uri"]
    bad_qr = await anon_client.post("/api/v1/admin/auth/2fa/qr", json={"challenge": "not-a-token"})
    assert bad_qr.status_code == 401

    code = pyotp.TOTP(bind["totp_secret"]).now()
    bound = await anon_client.post(
        "/api/v1/admin/auth/2fa/bind", json={"challenge": bind["challenge"], "totp": code}
    )
    assert bound.status_code == 200
    recovery_codes = bound.json()["recovery_codes"]
    assert len(recovery_codes) == 10

    second = await anon_client.post(
        "/api/v1/admin/auth/login", json={"phone_mac": user.phone_mac, "password": PASSWORD}
    )
    assert second.status_code == 200 and second.json()["status"] == "2fa_required"
    challenge = second.json()["challenge"]

    used = await anon_client.post(
        "/api/v1/admin/auth/login",
        json={"challenge": challenge, "recovery_code": recovery_codes[0]},
    )
    assert used.status_code == 200 and used.json()["access_token"]
    # 登录同时下发 httpOnly 会话 Cookie（管理后台用，规避 WAF 对 Bearer 头的拦截）
    assert "ra_access" in used.cookies

    reused = await anon_client.post(
        "/api/v1/admin/auth/login",
        json={"challenge": challenge, "recovery_code": recovery_codes[0]},
    )
    assert reused.status_code == 401


async def test_refresh_rotation_and_replay_revokes_all(anon_client, db_session, tenants):  # type: ignore[no-untyped-def]
    from app.core.security import create_refresh_token
    from app.models.tenant import AuthRefreshToken

    user = await _make_user(db_session, tenants)
    jti = new_jti()
    db_session.add(
        AuthRefreshToken(
            jti=jti,
            user_id=user.id,
            tenant_id=user.tenant_id,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    )
    await db_session.commit()
    token = create_refresh_token(
        str(user.id),
        claims={
            "tenant_id": user.tenant_id,
            "role": "tenant_admin",
            "scope": "admin",
            "tv": 1,
            "jti": jti,
        },
    )

    rotated = await anon_client.post(
        "/api/v1/admin/auth/refresh", json={"refresh_token": token}
    )
    assert rotated.status_code == 200
    new_refresh = rotated.json()["refresh_token"]
    assert new_refresh != token

    # 新 refresh 可继续轮换
    again = await anon_client.post(
        "/api/v1/admin/auth/refresh", json={"refresh_token": new_refresh}
    )
    assert again.status_code == 200

    # 旧 refresh 重放：401，且该账号全部活跃 refresh 被撤销
    replay = await anon_client.post("/api/v1/admin/auth/refresh", json={"refresh_token": token})
    assert replay.status_code == 401
    active = (
        await db_session.execute(
            select(AuthRefreshToken).where(
                AuthRefreshToken.user_id == user.id,
                AuthRefreshToken.revoked_at.is_(None),
            )
        )
    ).scalars().all()
    assert active == []


async def test_logout_invalidates_access_immediately(anon_client, db_session, tenants):  # type: ignore[no-untyped-def]
    user = await _make_user(db_session, tenants)
    token = create_access_token(
        str(user.id),
        claims={"tenant_id": user.tenant_id, "role": "tenant_admin", "scope": "admin", "tv": 1},
    )
    headers = {"Authorization": f"Bearer {token}"}

    assert (await anon_client.get("/api/v1/admin/auth/me", headers=headers)).status_code == 200
    out = await anon_client.post("/api/v1/admin/auth/logout", headers=headers)
    assert out.status_code == 200
    assert (await anon_client.get("/api/v1/admin/auth/me", headers=headers)).status_code == 401


async def test_login_lockout_by_account(anon_client, db_session, tenants):  # type: ignore[no-untyped-def]
    user = await _make_user(db_session, tenants)

    for _ in range(5):
        r = await anon_client.post(
            "/api/v1/admin/auth/login", json={"phone_mac": user.phone_mac, "password": "wrong-pass"}
        )
        assert r.status_code == 401

    locked = await anon_client.post(
        "/api/v1/admin/auth/login", json={"phone_mac": user.phone_mac, "password": PASSWORD}
    )
    assert locked.status_code == 429


async def test_platform_and_tenant_permission_domains(anon_client, db_session, tenants):  # type: ignore[no-untyped-def]
    user = await _make_user(db_session, tenants)

    def _token(role: str) -> dict:
        return {
            "Authorization": "Bearer "
            + create_access_token(
                str(user.id),
                claims={"tenant_id": user.tenant_id, "role": role, "scope": "admin", "tv": 1},
            )
        }

    tenant_headers = _token("tenant_admin")
    platform_headers = _token("platform_ops")

    # 租户角色不可访问平台运维面
    assert (await anon_client.get("/api/v1/ops/metrics", headers=tenant_headers)).status_code == 403
    assert (await anon_client.get("/api/v1/ops/metrics", headers=platform_headers)).status_code == 200

    # 租户角色不可创建租户；列表仅返回自身
    denied = await anon_client.post(
        "/api/v1/admin/tenants", json={"name": "越权租户"}, headers=tenant_headers
    )
    assert denied.status_code == 403
    own = await anon_client.get("/api/v1/admin/tenants", headers=tenant_headers)
    assert own.status_code == 200 and own.json()["total"] == 1
    all_tenants = await anon_client.get("/api/v1/admin/tenants", headers=platform_headers)
    assert all_tenants.status_code == 200 and all_tenants.json()["total"] == 2


@pytest.mark.unit
async def test_cookie_session_can_access_resources(anon_client, db_session, tenants):  # type: ignore[no-untyped-def]
    user = await _make_user(db_session, tenants)
    token = create_access_token(
        str(user.id),
        claims={"tenant_id": user.tenant_id, "role": "tenant_admin", "scope": "admin", "tv": 1},
    )
    anon_client.cookies.set("ra_access", token)
    anon_client.cookies.set("ra_csrf", "csrf-token-1")
    ok = await anon_client.get("/api/v1/admin/auth/me")
    assert ok.status_code == 200 and ok.json()["user_id"] == user.id

    # Cookie 会话的写请求必须带 CSRF 双提交头（spec 07 §6.3）
    blocked = await anon_client.post("/api/v1/admin/auth/logout")
    assert blocked.status_code == 403 and blocked.json()["code"] == "CSRF_FAILED"

    # 登出下发清 Cookie，且旧 Cookie（即使仍被客户端保留）因 token_version 递增而失效
    out = await anon_client.post(
        "/api/v1/admin/auth/logout", headers={"X-CSRF-Token": "csrf-token-1"}
    )
    assert out.status_code == 200 and "ra_access" in out.headers.get("set-cookie", "")
    assert (await anon_client.get("/api/v1/admin/auth/me")).status_code == 401


@pytest.mark.unit
async def test_challenge_token_cannot_access_resources(anon_client, db_session, tenants):  # type: ignore[no-untyped-def]
    user = await _make_user(db_session, tenants, must_change_password=True)
    r = await anon_client.post(
        "/api/v1/admin/auth/login", json={"phone_mac": user.phone_mac, "password": PASSWORD}
    )
    challenge = r.json()["challenge"]
    headers = {"Authorization": f"Bearer {challenge}"}
    assert (await anon_client.get("/api/v1/admin/auth/me", headers=headers)).status_code == 401
