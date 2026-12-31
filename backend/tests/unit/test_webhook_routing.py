"""webhook 平台账号路由：platform_accounts.app_id → (tenant_id, store_id)。

- 命中已登记账号 → 返回该账号归属租户/门店；
- 未登记：非生产回退 dev 默认 (1,1)；生产 fail-closed 返回 None（webhook 返回 404）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient


async def _seed_account(db_session, *, tenant_id: int, store_id: int, platform: str, app_id: str) -> None:
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import EncryptionKey, PlatformAccount

    with without_tenant_filter():
        key = await db_session.get(EncryptionKey, "dek-default")
        if key is None:
            db_session.add(
                EncryptionKey(
                    key_id="dek-default",
                    tenant_id=None,
                    key_purpose="credential",
                    wrapped_key="test-wrapped",
                    master_key_ref="kms://test",
                    version=1,
                    status="active",
                )
            )
            await db_session.flush()
        db_session.add(
            PlatformAccount(
                tenant_id=tenant_id,
                store_id=store_id,
                platform=platform,
                app_id=app_id,
                app_secret_enc=b"cipher",
                status="active",
                key_id="dek-default",
            )
        )
        await db_session.commit()


async def test_resolve_store_by_app_id_hits_platform_account(db_session, tenants):  # type: ignore[no-untyped-def]
    from app.platforms.route import resolve_store_by_app_id, resolve_webhook_store

    await _seed_account(
        db_session,
        tenant_id=tenants["t1"].id,
        store_id=tenants["s1"].id,
        platform="meituan",
        app_id="mt-app-001",
    )
    hit = await resolve_store_by_app_id("meituan", "mt-app-001")
    assert hit == (tenants["t1"].id, tenants["s1"].id)

    # 平台不匹配 / app_id 不匹配 → None
    assert await resolve_store_by_app_id("douyin_wm", "mt-app-001") is None
    assert await resolve_store_by_app_id("meituan", "unknown-app") is None
    assert await resolve_store_by_app_id("meituan", "") is None

    # 未命中：非生产回退 dev 默认 (1,1)
    assert await resolve_webhook_store("meituan", "unknown-app") == (1, 1)
    # 命中时不受环境回退影响
    assert await resolve_webhook_store("meituan", "mt-app-001") == (tenants["t1"].id, tenants["s1"].id)


async def test_resolve_webhook_store_prod_fail_closed(db_session, tenants, monkeypatch):  # type: ignore[no-untyped-def]
    from app.platforms import route

    monkeypatch.setattr(route, "get_settings", lambda: SimpleNamespace(is_prod=True))
    assert await route.resolve_webhook_store("meituan", "unknown-app") is None

    await _seed_account(
        db_session,
        tenant_id=tenants["t1"].id,
        store_id=tenants["s1"].id,
        platform="meituan",
        app_id="mt-prod-app",
    )
    assert await route.resolve_webhook_store("meituan", "mt-prod-app") == (
        tenants["t1"].id,
        tenants["s1"].id,
    )


async def test_wechat_route_store_uses_platform_account(db_session, tenants):  # type: ignore[no-untyped-def]
    from app.api.routers.webhook.wechat import _route_store

    await _seed_account(
        db_session,
        tenant_id=tenants["t2"].id,
        store_id=tenants["s2"].id,
        platform="wechat_mp",
        app_id="gh_test_0001",
    )
    assert await _route_store("gh_test_0001") == (tenants["t2"].id, tenants["s2"].id)
    # 未登记账号：非生产回退默认门店
    assert await _route_store("gh_unregistered") == (1, 1)


async def test_douyin_and_meituan_webhook_route_by_app_id(db_session, tenants, monkeypatch):  # type: ignore[no-untyped-def]
    """端到端：回调按 app_id 路由到账号归属租户（验证入队消息的 tenant_id/store_id）。"""
    import hashlib
    import json
    import time
    from collections.abc import AsyncIterator

    from app.config import get_settings
    from app.db.session import get_db
    from app.main import app

    async def _override_db() -> AsyncIterator:  # type: ignore[no-untyped-def]
        yield db_session

    app.dependency_overrides[get_db] = _override_db

    await _seed_account(
        db_session,
        tenant_id=tenants["t1"].id,
        store_id=tenants["s1"].id,
        platform="douyin_wm",
        app_id="dy-app-001",
    )
    settings = get_settings()
    monkeypatch.setattr(settings, "douyin_app_secret", "dy-secret")
    captured: list[dict] = []

    async def _fake_enqueue(_redis, payload: dict) -> str:  # type: ignore[no-untyped-def]
        captured.append(payload)
        return "1-0"

    monkeypatch.setattr("app.tasks.queue.enqueue_session_message", _fake_enqueue)

    body = json.dumps(
        {"event_type": "review", "app_id": "dy-app-001", "data": {"review_id": "r-1", "comment": "不错"}}
    )
    ts = str(int(time.time()))
    nonce = "n1"
    sign = hashlib.sha256((ts + nonce + body + "dy-secret").encode()).hexdigest()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            "/api/v1/webhook/douyin",
            content=body.encode(),
            params={"nonce": nonce, "timestamp": ts},
            headers={"X-Signature": sign},
        )
    assert resp.status_code == 200, resp.text
    assert captured and captured[0]["tenant_id"] == tenants["t1"].id
    assert captured[0]["store_id"] == tenants["s1"].id
    app.dependency_overrides.clear()


@pytest.mark.parametrize("platform,app_id", [("wechat_mp", "gh_x"), ("meituan", "mt_x"), ("douyin_wm", "dy_x")])
async def test_resolve_rejects_blank_app_id(platform: str, app_id: str):  # type: ignore[no-untyped-def]
    from app.platforms.route import resolve_store_by_app_id

    assert await resolve_store_by_app_id(platform, "") is None
    assert await resolve_store_by_app_id(platform, "   ") is None
    assert app_id  # 占位参数
