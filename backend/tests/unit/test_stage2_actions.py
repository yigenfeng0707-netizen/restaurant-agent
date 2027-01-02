"""阶段 2 业务闭环：简报行动卡 + 备货转采购单提案。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, timedelta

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


async def test_briefing_action_cards(client, db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.models.report import Briefing, DailyMetric, RestockSuggestion
    from app.tasks.jobs.brief import run_briefing

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    assert (t1, s1) == (1, 1)  # 演示登录令牌固定 tenant_id=1 / store_id=1
    yesterday = date.today() - timedelta(days=1)
    for i in range(2, 8):
        db_session.add(DailyMetric(
            tenant_id=t1, store_id=s1, stat_date=yesterday - timedelta(days=i),
            revenue=10000.0, order_count=100, bad_review_count=1,
        ))
    db_session.add(DailyMetric(
        tenant_id=t1, store_id=s1, stat_date=yesterday,
        revenue=5000.0, order_count=100, bad_review_count=3,
    ))
    db_session.add(RestockSuggestion(
        tenant_id=t1, store_id=s1, suggest_date=yesterday + timedelta(days=1),
        item_name="酸菜鱼", suggested_qty=20, expected_sales=20,
    ))
    await db_session.commit()

    out = await run_briefing(yesterday.isoformat())
    assert out["rows_affected"] >= 1
    row = (
        await db_session.execute(
            select(Briefing).where(Briefing.store_id == s1, Briefing.briefing_date == yesterday)
        )
    ).scalars().first()
    assert row is not None
    cards = row.content["action_cards"]
    types = [c["type"] for c in cards]
    assert "anomaly" in types and "review_reply" in types and "restock_purchase" in types
    order = {"high": 0, "medium": 1, "low": 2}
    prios = [order[c["priority"]] for c in cards]
    assert prios == sorted(prios)
    restock_card = next(c for c in cards if c["type"] == "restock_purchase")
    assert restock_card["payload"]["items_count"] == 1
    assert restock_card["payload"]["date"] == (yesterday + timedelta(days=1)).isoformat()

    headers = await _mini_token(client)
    api_res = await client.get("/api/v1/miniapp/brief", params={"store_id": s1}, headers=headers)
    assert api_res.status_code == 200
    body = api_res.json()
    assert any(c["type"] == "restock_purchase" for c in body["action_cards"])


async def test_forecast_purchase_order_api(client, db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.models.report import RestockSuggestion

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    target = date.today() + timedelta(days=1)
    rows = [
        RestockSuggestion(
            tenant_id=t1, store_id=s1, suggest_date=target, item_name=name,
            suggested_qty=qty, expected_sales=qty,
        )
        for name, qty in (("酸菜鱼", 12.0), ("招牌牛肉面", 8.0))
    ]
    db_session.add_all(rows)
    await db_session.commit()
    headers = await _mini_token(client)

    created = await client.post(
        "/api/v1/miniapp/forecast/purchase-order",
        json={"store_id": s1, "date": target.isoformat()},
        headers=headers,
    )
    assert created.status_code == 200
    body = created.json()
    proposal = body["proposal"]
    assert proposal["status"] == "pending" and proposal["action_type"] == "purchase_order"
    assert body["items_count"] == 2

    again = await client.post(
        "/api/v1/miniapp/forecast/purchase-order",
        json={"store_id": s1, "date": target.isoformat()},
        headers=headers,
    )
    assert again.json()["proposal"]["id"] == proposal["id"]

    decided = await client.post(
        f"/api/v1/miniapp/proposals/{proposal['id']}/decide",
        json={"approve": True, "confirm": True, "store_id": s1},
        headers=headers,
    )
    assert decided.status_code == 200
    result = decided.json()["proposal"]
    assert result["status"] == "approved"
    assert result["result"]["po_no"].startswith(f"PO-{s1}-")
    assert result["result"]["total_qty"] == 20.0

    for row in rows:
        await db_session.refresh(row)
        assert row.adopted is True


async def test_forecast_purchase_order_without_suggestions(client, tenants) -> None:  # type: ignore[no-untyped-def]
    headers = await _mini_token(client)
    r = await client.post(
        "/api/v1/miniapp/forecast/purchase-order",
        json={"store_id": tenants["s1"].id},
        headers=headers,
    )
    assert r.status_code == 400
    assert "备货建议" in r.json()["detail"]
