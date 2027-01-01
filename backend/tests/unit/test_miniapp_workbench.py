"""门店端工作台：订单流转 / 菜品售罄 / 营业开关（含审计与权限域）。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select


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


async def _mini_token(client) -> dict:  # type: ignore[no-untyped-def]
    r = await client.post("/api/v1/miniapp/auth/login", json={"code": "demo"})
    assert r.status_code == 200
    return {"X-Access-Token": r.json()["access_token"]}


async def _seed_store(session, tenant_id: int) -> None:  # type: ignore[no-untyped-def]
    # stores.id 是 Identity(always)，只能用原生 SQL 指定 id=1
    from sqlalchemy import text

    await session.execute(
        text(
            "INSERT INTO stores (id, tenant_id, name, status, timezone) "
            "OVERRIDING SYSTEM VALUE VALUES (1, :t, '中山路店', 'open', 'Asia/Shanghai') "
            "ON CONFLICT (id) DO NOTHING"
        ),
        {"t": tenant_id},
    )
    await session.commit()


async def _seed_order(session, tenant_id: int, order_no: str = "WM-20261228-001"):  # type: ignore[no-untyped-def]
    from app.models.trade import Order

    order = Order(
        tenant_id=tenant_id,
        store_id=1,
        platform="微信小程序",
        platform_order_id=order_no,
        status="placed",
        pay_amount=88,
        pickup_type="dine_in",
        placed_at=datetime.now(UTC),
    )
    session.add(order)
    await session.commit()
    return order


async def test_order_workbench_flow_with_audit(client, db_session, tenants):  # type: ignore[no-untyped-def]
    from app.models.audit import AuditLog

    await _seed_store(db_session, tenants["t1"].id)
    order = await _seed_order(db_session, tenants["t1"].id)
    headers = await _mini_token(client)

    listing = await client.get("/api/v1/miniapp/orders?store_id=1", headers=headers)
    assert listing.status_code == 200
    body = listing.json()
    assert body["pending_total"] >= 1
    assert any(i["id"] == order.id and i["status_label"] == "待接单" for i in body["items"])

    # 非法流转：placed 不能直接完成
    bad = await client.post(
        f"/api/v1/miniapp/orders/{order.id}/transition", json={"action": "complete"}, headers=headers
    )
    assert bad.status_code == 409

    accepted = await client.post(
        f"/api/v1/miniapp/orders/{order.id}/transition", json={"action": "accept"}, headers=headers
    )
    assert accepted.status_code == 200 and accepted.json()["status"] == "cooking"

    ready = await client.post(
        f"/api/v1/miniapp/orders/{order.id}/transition", json={"action": "ready"}, headers=headers
    )
    assert ready.json()["status"] == "delivered"
    done = await client.post(
        f"/api/v1/miniapp/orders/{order.id}/transition", json={"action": "complete"}, headers=headers
    )
    assert done.json()["status"] == "completed"

    audit = (
        await db_session.execute(
            select(AuditLog).where(AuditLog.action == "order.accept", AuditLog.resource_id == order.id)
        )
    ).scalars().all()
    assert audit, "订单流转必须落审计"


async def test_menu_availability_and_store_switch(client, db_session, tenants):  # type: ignore[no-untyped-def]
    from app.models.kb import MenuItem
    from app.models.tenant import Store

    tenant_id = tenants["t1"].id
    await _seed_store(db_session, tenant_id)
    item = MenuItem(
        tenant_id=tenant_id, store_id=1, name="招牌牛肉面", category="主食",
        price=28, cost=9, is_available=True,
    )
    db_session.add(item)
    await db_session.commit()
    headers = await _mini_token(client)

    menu = await client.get("/api/v1/miniapp/menu?store_id=1", headers=headers)
    assert any(m["id"] == item.id and m["is_available"] for m in menu.json()["items"])

    sold_out = await client.post(
        f"/api/v1/miniapp/menu/{item.id}/availability", json={"available": False}, headers=headers
    )
    assert sold_out.status_code == 200 and sold_out.json()["is_available"] is False

    status = await client.get("/api/v1/miniapp/store/status?store_id=1", headers=headers)
    assert status.json()["is_open"] is True

    closed = await client.post(
        "/api/v1/miniapp/store/status?store_id=1", json={"status": "closed"}, headers=headers
    )
    assert closed.status_code == 200 and closed.json()["status"] == "closed"
    store = await db_session.get(Store, 1)
    await db_session.refresh(store)
    assert store.status == "closed"

    # 敏感 scope 不得访问工作台
    from app.core.security import create_access_token

    sensitive = create_access_token("1", claims={"scope": "2fa", "purpose": "login"})
    denied = await client.get(
        "/api/v1/miniapp/orders?store_id=1", headers={"X-Access-Token": sensitive}
    )
    assert denied.status_code in (401, 403)


async def _seed_dish_order(session, tenant_id: int):  # type: ignore[no-untyped-def]
    from app.models.kb import MenuItem
    from app.models.trade import Order, OrderItem

    item = MenuItem(
        tenant_id=tenant_id, store_id=1, name="酸菜鱼", category="热菜", price=68, cost=24
    )
    session.add(item)
    await session.flush()
    order = Order(
        tenant_id=tenant_id, store_id=1, platform="美团", platform_order_id="MT-001",
        status="completed", pay_amount=120, pickup_type="delivery",
        placed_at=datetime.now(UTC),
    )
    session.add(order)
    await session.flush()
    session.add(
        OrderItem(
            tenant_id=tenant_id, order_id=order.id, menu_item_id=item.id,
            name="酸菜鱼", quantity=2, unit_price=68, subtotal=136,
        )
    )
    await session.commit()
    return order


async def test_insights_drilldown(client, db_session, tenants):  # type: ignore[no-untyped-def]
    await _seed_store(db_session, tenants["t1"].id)
    await _seed_dish_order(db_session, tenants["t1"].id)
    headers = await _mini_token(client)

    r = await client.get("/api/v1/miniapp/insights?store_id=1&days=7", headers=headers)
    assert r.status_code == 200
    body = r.json()
    assert body["hourly"], "时段分布不应为空"
    assert any(d["name"] == "酸菜鱼" and d["qty"] == 2 for d in body["top_dishes"])
    assert any(c["platform"] == "美团" for c in body["channels"])
    assert body["trend"]
    assert set(body["refunds"]) >= {"count", "amount", "recent"}


async def test_review_reply_and_ignore(client, db_session, tenants, monkeypatch):  # type: ignore[no-untyped-def]
    import app.platforms.mock as mock_mod
    import app.service.review_svc as review_svc_mod
    from app.models.trade import Review

    monkeypatch.setattr(review_svc_mod, "make_adapter", lambda channel, *a, **kw: mock_mod.MockMeituanAdapter())

    tenant_id = tenants["t1"].id
    await _seed_store(db_session, tenant_id)
    review = Review(
        tenant_id=tenant_id, store_id=1, platform="美团", platform_review_id="RV-1",
        rating=2, content="上菜太慢", reply_status="pending", synced_at=datetime.now(UTC),
    )
    db_session.add(review)
    await db_session.commit()
    headers = await _mini_token(client)

    listing = await client.get("/api/v1/miniapp/reviews?store_id=1&only_bad=true", headers=headers)
    assert listing.status_code == 200
    assert listing.json()["pending_bad"] >= 1
    assert any(i["id"] == review.id and i["is_bad"] for i in listing.json()["items"])

    short = await client.post(
        f"/api/v1/miniapp/reviews/{review.id}/reply", json={"action": "reply", "content": "嗯"}, headers=headers
    )
    assert short.status_code == 400

    replied = await client.post(
        f"/api/v1/miniapp/reviews/{review.id}/reply",
        json={"action": "reply", "content": "非常抱歉，已加派后厨人手"},
        headers=headers,
    )
    body = replied.json()
    assert body["reply_status"] == "replied"
    assert body["published"] is True
    assert body["platform_reply_id"] == "mock:reply:RV-1"
    await db_session.refresh(review)
    assert review.reply_content and "抱歉" in review.reply_content

    ignored = await client.post(
        f"/api/v1/miniapp/reviews/{review.id}/reply", json={"action": "ignore"}, headers=headers
    )
    assert ignored.json()["reply_status"] == "ignored"


async def test_review_reply_publish_failure_keeps_pending(client, db_session, tenants, monkeypatch):  # type: ignore[no-untyped-def]
    import app.service.review_svc as review_svc_mod
    from app.models.trade import Review

    class _FailingAdapter:
        mock = False

        async def publish_review_reply(self, ctx, review_id, text):  # type: ignore[no-untyped-def]
            raise RuntimeError("美团凭证缺失：app_id/app_secret 未配置")

    monkeypatch.setattr(review_svc_mod, "make_adapter", lambda channel, *a, **kw: _FailingAdapter())

    tenant_id = tenants["t1"].id
    await _seed_store(db_session, tenant_id)
    review = Review(
        tenant_id=tenant_id, store_id=1, platform="美团", platform_review_id="RV-FAIL",
        rating=1, content="菜是凉的", reply_status="pending", synced_at=datetime.now(UTC),
    )
    db_session.add(review)
    await db_session.commit()
    headers = await _mini_token(client)

    resp = await client.post(
        f"/api/v1/miniapp/reviews/{review.id}/reply",
        json={"action": "reply", "content": "非常抱歉，马上为您处理"},
        headers=headers,
    )
    assert resp.status_code == 502
    assert "平台发布失败" in resp.json()["detail"]
    await db_session.refresh(review)
    assert review.reply_status == "pending"
    assert review.reply_content is None


async def test_review_reply_unsupported_platform_saves_locally(client, db_session, tenants):  # type: ignore[no-untyped-def]
    from app.models.trade import Review

    tenant_id = tenants["t1"].id
    await _seed_store(db_session, tenant_id)
    review = Review(
        tenant_id=tenant_id, store_id=1, platform="微信小程序", platform_review_id="RV-WX",
        rating=5, content="味道不错", reply_status="pending", synced_at=datetime.now(UTC),
    )
    db_session.add(review)
    await db_session.commit()
    headers = await _mini_token(client)

    resp = await client.post(
        f"/api/v1/miniapp/reviews/{review.id}/reply",
        json={"action": "reply", "content": "感谢您的认可，欢迎再来"},
        headers=headers,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["reply_status"] == "replied"
    assert body["published"] is False
    assert "暂不支持接口回复" in body["note"]
    await db_session.refresh(review)
    assert review.reply_status == "replied"
