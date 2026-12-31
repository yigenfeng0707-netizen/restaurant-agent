"""越权专项：A 租户（tenant_admin）访问 B 租户门店/订单/菜品/评价 → 404 或空集，绝不泄露 B 数据。"""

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


async def _admin_token(db_session, tenant_id: int, phone_mac: str) -> dict:  # type: ignore[no-untyped-def]
    from app.core.security import create_access_token, hash_password
    from app.models.tenant import User

    user = User(
        tenant_id=tenant_id, user_type="admin", name=f"店长-{tenant_id}",
        phone_mac=phone_mac, password_hash=hash_password("BossPass2026!"),
        status="active", token_version=1,
    )
    db_session.add(user)
    await db_session.commit()
    token = create_access_token(
        str(user.id),
        claims={"tenant_id": tenant_id, "role": "tenant_admin", "scope": "admin", "tv": 1},
    )
    return {"X-Access-Token": token}


async def test_tenant_admin_cannot_access_other_tenant_store(client, db_session, tenants):  # type: ignore[no-untyped-def]
    from app.models.kb import MenuItem
    from app.models.trade import Order, Review

    t1, t2, _s1, s2 = tenants["t1"], tenants["t2"], tenants["s1"], tenants["s2"]
    # B 租户的门店数据
    menu_b = MenuItem(tenant_id=t2.id, store_id=s2.id, name="B-招牌菜", category="热菜", price=66)
    order_b = Order(
        tenant_id=t2.id, store_id=s2.id, platform="扫码点餐",
        platform_order_id="B-ORDER-1", status="placed", pay_amount=66,
        pickup_type="dine_in", placed_at=datetime.now(UTC), raw={"table_no": "B1"},
    )
    db_session.add_all([menu_b, order_b])
    await db_session.flush()
    review_b = Review(
        tenant_id=t2.id, store_id=s2.id, platform="meituan", platform_review_id="B-REV-1",
        rating=1, content="B-差评", synced_at=datetime.now(UTC),
    )
    db_session.add(review_b)
    await db_session.commit()

    headers_a = await _admin_token(db_session, t1.id, "boss-a")
    headers_b = await _admin_token(db_session, t2.id, "boss-b")

    # A 租户读/写 B 的门店：一律 404
    assert (
        await client.get(f"/api/v1/miniapp/store/status?store_id={s2.id}", headers=headers_a)
    ).status_code == 404
    assert (
        await client.post(
            f"/api/v1/miniapp/store/status?store_id={s2.id}",
            json={"status": "closed"},
            headers=headers_a,
        )
    ).status_code == 404

    # A 租户读 B 的菜品 / 订单 / 评价 / 经营下钻：空集（绝不出现 B 的数据）
    menu = await client.get(f"/api/v1/miniapp/menu?store_id={s2.id}", headers=headers_a)
    assert menu.status_code == 200 and menu.json()["items"] == []

    orders = await client.get(f"/api/v1/miniapp/orders?store_id={s2.id}", headers=headers_a)
    assert orders.status_code == 200 and orders.json()["items"] == []

    reviews = await client.get(f"/api/v1/miniapp/reviews?store_id={s2.id}", headers=headers_a)
    assert reviews.status_code == 200
    assert all("B-差评" not in str(r) for r in reviews.json().get("items", []))

    insights = await client.get(f"/api/v1/miniapp/insights?store_id={s2.id}", headers=headers_a)
    assert insights.status_code == 200
    body = insights.json()
    assert body.get("hourly", []) == [] and body.get("top_dishes", []) == []
    assert body.get("refunds", {}).get("count", 0) == 0

    # A 租户流转 B 的订单：404（且状态不被修改）
    transition = await client.post(
        f"/api/v1/miniapp/orders/{order_b.id}/transition",
        json={"action": "accept"},
        headers=headers_a,
    )
    assert transition.status_code == 404

    # 对照组：B 租户自己能看到自己的数据（证明上面的空集是租户隔离而不是数据没建）
    assert (
        await client.get(f"/api/v1/miniapp/store/status?store_id={s2.id}", headers=headers_b)
    ).status_code == 200
    menu_b_resp = await client.get(f"/api/v1/miniapp/menu?store_id={s2.id}", headers=headers_b)
    assert any(i["name"] == "B-招牌菜" for i in menu_b_resp.json()["items"])
    orders_b_resp = await client.get(f"/api/v1/miniapp/orders?store_id={s2.id}", headers=headers_b)
    assert len(orders_b_resp.json()["items"]) == 1

    # B 的订单状态未被 A 改动
    from app.db.tenant import without_tenant_filter
    from sqlalchemy import select

    with without_tenant_filter():
        row = (
            await db_session.execute(select(Order).where(Order.id == order_b.id))
        ).scalar_one()
    assert row.status == "placed"
