"""阶段 3：店主经营助手（工具循环覆盖 brief_query / stock_query / ops_query）与投诉工具循环。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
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


async def _mini_token(client) -> dict:  # type: ignore[no-untyped-def]
    r = await client.post("/api/v1/miniapp/auth/login", json={"code": "demo"})
    assert r.status_code == 200
    return {"X-Access-Token": r.json()["access_token"]}


def _fake_settings(**overrides):  # type: ignore[no-untyped-def]
    base = {
        "tool_loop_enabled": True,
        "tool_loop_max_steps": 4,
        "tool_loop_timeout_sec": 25.0,
        "tool_loop_max_tokens": 2500,
        "tool_timeout_sec": 5.0,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


async def _seed_store_data(db_session, tenant_id: int, store_id: int) -> dict:  # type: ignore[no-untyped-def]
    from app.models.report import DailyMetric, RestockSuggestion

    yesterday = date.today() - timedelta(days=1)
    tomorrow = date.today() + timedelta(days=1)
    db_session.add(DailyMetric(
        tenant_id=tenant_id, store_id=store_id, stat_date=yesterday,
        revenue=8800.0, order_count=80, bad_review_count=2,
    ))
    db_session.add(RestockSuggestion(
        tenant_id=tenant_id, store_id=store_id, suggest_date=tomorrow,
        item_name="酸菜鱼", suggested_qty=12.0, expected_sales=12.0,
    ))
    await db_session.commit()
    return {"yesterday": yesterday, "tomorrow": tomorrow}


def test_tool_schemas_role_split() -> None:
    from app.agent.tools import list_tool_schemas

    customer_names = {s["function"]["name"] for s in list_tool_schemas("customer")}
    owner_names = {s["function"]["name"] for s in list_tool_schemas("owner")}
    assert {"search_knowledge", "get_order_status", "propose_refund"} <= customer_names
    assert not ({"get_daily_brief", "get_forecast_suggestions", "propose_purchase_order"} & customer_names)
    assert {"get_daily_brief", "get_forecast_suggestions", "propose_purchase_order"} <= owner_names
    assert "propose_refund" not in owner_names


async def test_owner_tools_read_brief_and_forecast(db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.agent.tools import OWNER, ToolContext, execute_tool

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    await _seed_store_data(db_session, t1, s1)
    ctx = ToolContext(tenant_id=t1, store_id=s1, role=OWNER)

    brief = await execute_tool("get_daily_brief", {}, ctx)
    assert brief["found"] is True
    assert brief["revenue"] == 8800.0 and brief["order_count"] == 80
    assert brief["bad_review_count"] == 2

    forecast = await execute_tool("get_forecast_suggestions", {}, ctx)
    assert forecast["found"] is True and forecast["items_count"] == 1
    assert forecast["items"][0]["item_name"] == "酸菜鱼"

    denied = await execute_tool("get_daily_brief", {}, ToolContext(tenant_id=t1, store_id=s1, role="customer"))
    assert denied["error"] == "permission_denied"


async def test_owner_tool_propose_purchase_order(db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.agent.tools import OWNER, ToolContext, execute_tool
    from app.service.proposal_svc import list_proposals

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    await _seed_store_data(db_session, t1, s1)
    ctx = ToolContext(tenant_id=t1, store_id=s1, role=OWNER)

    res = await execute_tool("propose_purchase_order", {}, ctx)
    assert res["status"] == "pending_owner_confirm" and res["proposal_id"]
    pending = await list_proposals(tenant_id=t1, store_id=s1, status="pending")
    assert any(p["id"] == res["proposal_id"] and p["action_type"] == "purchase_order" for p in pending)


async def test_owner_assistant_runs_tool_loop(
    monkeypatch: pytest.MonkeyPatch, db_session, tenants  # type: ignore[no-untyped-def]
) -> None:
    from app.agent import owner_assistant, tool_loop
    from app.llm.gateway.providers.base import ChatResponse, ToolCall, Usage

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    await _seed_store_data(db_session, t1, s1)

    async def _classify(*a, **kw):  # type: ignore[no-untyped-def]
        return SimpleNamespace(intent="ops_query", confidence=0.92, slots={}, source="test")

    script = [
        ChatResponse(
            content="", usage=Usage(total_tokens=8), model="m", provider="p",
            tool_calls=[ToolCall(id="c1", name="get_daily_brief", arguments="{}")],
        ),
        ChatResponse(
            content="昨日营收 8800 元，80 单，差评 2 条。", usage=Usage(total_tokens=8), model="m", provider="p",
        ),
    ]

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        return script.pop(0)

    monkeypatch.setattr(owner_assistant, "classify", _classify)
    monkeypatch.setattr(tool_loop, "get_settings", lambda: _fake_settings())
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)

    out = await owner_assistant.handle_owner(
        {"tenant_id": t1, "store_id": s1, "text": "昨天营收怎么样？", "user_id": 7}
    )
    assert out["reply"] == "昨日营收 8800 元，80 单，差评 2 条。"
    assert out["tool_loop"] is True and out["tools"] == ["get_daily_brief"]
    assert out["steps"] == 2 and out["fallback"] is False
    assert out["intent"] == "ops_query"


async def test_assistant_chat_endpoint(
    monkeypatch: pytest.MonkeyPatch, client, tenants  # type: ignore[no-untyped-def]
) -> None:
    from app.agent import owner_assistant

    async def _fake_handle(msg: dict) -> dict:  # type: ignore[no-untyped-def]
        return {"reply": "明天备货建议：酸菜鱼 12 份", "tool_loop": True, "proposal_ids": []}

    monkeypatch.setattr(owner_assistant, "handle_owner", _fake_handle)
    headers = await _mini_token(client)
    ok = await client.post(
        "/api/v1/miniapp/assistant/chat",
        json={"store_id": tenants["s1"].id, "text": "明天备货多少"},
        headers=headers,
    )
    assert ok.status_code == 200
    assert ok.json()["reply"] == "明天备货建议：酸菜鱼 12 份"

    bad = await client.post(
        "/api/v1/miniapp/assistant/chat",
        json={"store_id": tenants["s1"].id, "text": "   "},
        headers=headers,
    )
    assert bad.status_code == 400


def test_complaint_skill_routed_through_tool_loop() -> None:
    from app.agent.orchestrator import TOOL_LOOP_SKILLS
    from app.agent.router import pick

    assert pick("complain") == "complaint_handle"
    assert "complaint_handle" in TOOL_LOOP_SKILLS
