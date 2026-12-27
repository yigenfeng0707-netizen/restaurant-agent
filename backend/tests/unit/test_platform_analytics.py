"""演示超管免 2FA 登录 + 平台运营分析（登录行为 / 顾客画像）用例。"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.core.security import create_access_token, hash_password
from httpx import ASGITransport, AsyncClient

PASSWORD = "DemoSuperPassw0rd!"


@pytest_asyncio.fixture
async def anon_client(db_session) -> AsyncIterator[AsyncClient]:  # type: ignore[no-untyped-def]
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
        "name": "演示超级管理员",
        "phone_mac": "superdemo",
        "password_hash": hash_password(PASSWORD),
        "status": "active",
        "must_change_password": True,
        "token_version": 1,
    }
    fields.update(overrides)
    user = User(**fields)
    db_session.add(user)
    await db_session.commit()
    return user


async def test_demo_superadmin_login_skips_password_change_and_2fa(
    anon_client, db_session, tenants, monkeypatch
):  # type: ignore[no-untyped-def]
    from app.api.routers.admin import auth as auth_mod

    monkeypatch.setattr(auth_mod.settings, "demo_mode", True)
    monkeypatch.setattr(auth_mod.settings, "demo_superadmin_phone", "superdemo")

    user = await _make_user(db_session, tenants)

    r = await anon_client.post(
        "/api/v1/admin/auth/login", json={"phone_mac": user.phone_mac, "password": PASSWORD}
    )
    assert r.status_code == 200
    body = r.json()
    # 直接签发会话：无改密 challenge、无 2FA 绑定/登录步骤
    assert body["access_token"] and body["refresh_token"]

    me = await anon_client.get(
        "/api/v1/admin/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"}
    )
    assert me.status_code == 200
    assert me.json()["role"] == "platform_founder"

    # 关闭演示模式后恢复常规流程（首登改密）
    monkeypatch.setattr(auth_mod.settings, "demo_mode", False)
    again = await anon_client.post(
        "/api/v1/admin/auth/login", json={"phone_mac": user.phone_mac, "password": PASSWORD}
    )
    assert again.json()["status"] == "password_change_required"


async def test_demo_activity_seed_is_gated_by_demo_mode(db_session, monkeypatch):  # type: ignore[no-untyped-def]
    from app.config import get_settings
    from app.core import seeds as seeds_mod

    settings = get_settings()
    monkeypatch.setattr(settings, "demo_mode", False)
    assert await seeds_mod.seed_demo_activity(db_session) is False

    monkeypatch.setattr(settings, "demo_mode", True)
    assert await seeds_mod.seed_demo_activity(db_session) is True
    # 幂等：已有顾客则不再生成
    assert await seeds_mod.seed_demo_activity(db_session) is False


@pytest.mark.parametrize(
    "path",
    ["/api/v1/admin/analytics/login-behavior", "/api/v1/admin/analytics/customer-profile"],
)
async def test_analytics_shape_and_permission(anon_client, db_session, tenants, path):  # type: ignore[no-untyped-def]
    user = await _make_user(db_session, tenants, phone_mac="analyticsuser", must_change_password=False)

    def _headers(role: str) -> dict:
        return {
            "Authorization": "Bearer "
            + create_access_token(
                str(user.id),
                claims={"tenant_id": user.tenant_id, "role": role, "scope": "admin", "tv": 1},
            )
        }

    # 租户角色不可访问平台分析面
    denied = await anon_client.get(path, headers=_headers("tenant_admin"))
    assert denied.status_code == 403

    ok = await anon_client.get(path, headers=_headers("platform_founder"))
    assert ok.status_code == 200
    body = ok.json()
    if "login-behavior" in path:
        assert {"summary", "daily", "hourly", "accounts", "ips", "recent"} <= set(body)
        assert {"logins", "fails", "locked"} <= set(body["summary"])
    else:
        assert {"overview", "tags", "frequency", "channels", "top_customers"} <= set(body)
        assert {"total", "new_customers", "consented", "phone_consented"} <= set(body["overview"])
