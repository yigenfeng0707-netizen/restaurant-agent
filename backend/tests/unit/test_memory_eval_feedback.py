"""阶段 4：长期记忆 + 反馈飞轮 + 评测集离线跑分。"""

from __future__ import annotations

from collections.abc import AsyncIterator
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


# ---------- 1. 长期记忆：规则抽取与隐私红线 ----------


def test_memory_extraction_rules_and_privacy() -> None:
    from app.service.memory_svc import extract_candidates

    contents = [c for _, c, _ in extract_candidates("我不吃辣，不要香菜，我对花生过敏")]
    assert "不吃辣" in contents
    assert "不要香菜" in contents
    assert "对花生过敏" in contents

    notes = extract_candidates("记住：周末不营业")
    assert notes == [("note", "周末不营业", 0.95)]

    # 隐私红线：手机号/银行卡/密码等整条丢弃，长数字串不进入候选
    assert extract_candidates("记住：我的手机13800138000") == []
    assert extract_candidates("记住：我的银行卡密码是123456") == []
    assert extract_candidates("") == []


async def test_memory_remember_dedupe_cap_and_forget(db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.service.memory_svc import (
        MAX_PER_SUBJECT,
        forget_memory,
        list_memories,
        load_memories,
        remember,
    )

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    r1 = await remember(
        tenant_id=t1, store_id=s1, scope="customer", subject_key="ch1", content="不吃辣"
    )
    assert r1["stored"] is True
    r2 = await remember(
        tenant_id=t1, store_id=s1, scope="customer", subject_key="ch1", content="不吃辣"
    )
    assert r2["stored"] is False and r2["reason"] == "duplicate"
    assert await load_memories(tenant_id=t1, store_id=s1, scope="customer", subject_key="ch1") == [
        "不吃辣"
    ]

    # 上限保护：超过 MAX_PER_SUBJECT 后拒绝写入
    stored = 0
    for i in range(MAX_PER_SUBJECT + 2):
        content = f"偏好菜品{chr(0x4E00 + i)}"
        res = await remember(
            tenant_id=t1, store_id=s1, scope="customer", subject_key="ch2", content=content
        )
        if res["stored"]:
            stored += 1
    assert stored == MAX_PER_SUBJECT

    listed = await list_memories(tenant_id=t1, store_id=s1, scope="customer", subject_key="ch1")
    assert len(listed) == 1 and listed[0]["content"] == "不吃辣"
    assert await forget_memory(tenant_id=t1, store_id=s1, memory_id=listed[0]["id"]) is True
    assert await load_memories(tenant_id=t1, store_id=s1, scope="customer", subject_key="ch1") == []


async def test_context_injects_memories_into_prompt(db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.agent import tool_loop
    from app.agent.context import assemble
    from app.agent.state import DialogContext
    from app.service.memory_svc import remember

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    await remember(
        tenant_id=t1, store_id=s1, scope="customer", subject_key="ch3", content="不吃辣"
    )
    ctx = DialogContext(
        tenant_id=t1, store_id=s1, customer_hash="ch3", role="customer", user_msg="有什么推荐"
    )
    await assemble(ctx)
    assert ctx.memories == ["不吃辣"]
    system_prompt = tool_loop._build_messages(ctx)[0]["content"]
    assert "不吃辣" in system_prompt and "长期记忆" in system_prompt


async def test_owner_assistant_stores_and_reuses_memory(
    monkeypatch: pytest.MonkeyPatch, db_session, tenants  # type: ignore[no-untyped-def]
) -> None:  # type: ignore[no-untyped-def]
    from app.agent import owner_assistant, tool_loop
    from app.llm.gateway.providers.base import ChatResponse, Usage
    from app.service.memory_svc import load_memories

    t1, s1 = tenants["t1"].id, tenants["s1"].id

    async def _classify(*a, **kw):  # type: ignore[no-untyped-def]
        return SimpleNamespace(intent="ops_query", confidence=0.9, slots={}, source="test")

    seen_system: list[str] = []

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        seen_system.append(kw["messages"][0]["content"])
        return ChatResponse(
            content="好的，已记下。", usage=Usage(total_tokens=5), model="m", provider="p"
        )

    fake_settings = SimpleNamespace(
        tool_loop_enabled=True,
        tool_loop_max_steps=4,
        tool_loop_timeout_sec=25.0,
        tool_loop_max_tokens=2500,
        tool_timeout_sec=5.0,
    )
    monkeypatch.setattr(owner_assistant, "classify", _classify)
    monkeypatch.setattr(tool_loop, "get_settings", lambda: fake_settings)
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)

    await owner_assistant.handle_owner(
        {"tenant_id": t1, "store_id": s1, "text": "记住：周末不营业", "user_id": 7}
    )
    assert await load_memories(
        tenant_id=t1, store_id=s1, scope="owner", subject_key="owner:7"
    ) == ["周末不营业"]

    await owner_assistant.handle_owner(
        {"tenant_id": t1, "store_id": s1, "text": "昨天营收怎么样", "user_id": 7}
    )
    assert len(seen_system) == 2
    assert "周末不营业" in seen_system[1] and "长期记忆" in seen_system[1]


async def test_orchestrator_remembers_customer_preference(
    monkeypatch: pytest.MonkeyPatch, redis_mock, db_session, tenants  # type: ignore[no-untyped-def]
) -> None:  # type: ignore[no-untyped-def]
    from app.agent import orchestrator, tool_loop
    from app.agent.guardrail import GuardResult
    from app.agent.tool_loop import ToolLoopResult
    from app.service.memory_svc import load_memories

    class _FakeGuard:
        async def check_in(self, text: str, ctx) -> GuardResult:  # type: ignore[no-untyped-def]
            return GuardResult(blocked=False, final_text="")

        async def check_out(self, text: str, ctx) -> GuardResult:  # type: ignore[no-untyped-def]
            return GuardResult(blocked=False, final_text=text)

    async def _classify(*a, **kw):  # type: ignore[no-untyped-def]
        return SimpleNamespace(intent="consult", confidence=0.95, slots={}, source="test")

    async def _noop(*a, **kw):  # type: ignore[no-untyped-def]
        return None

    async def _noop_search(*a, **kw):  # type: ignore[no-untyped-def]
        return []

    seen_memories: list[list[str]] = []

    async def _fake_loop(ctx, tenant_ctx=None):  # type: ignore[no-untyped-def]
        seen_memories.append(list(ctx.memories))
        return ToolLoopResult(text="好的，已记下您的偏好。", usage_tokens=3, steps=1)

    monkeypatch.setattr(orchestrator, "classify", _classify)
    monkeypatch.setattr(orchestrator, "pick", lambda *a, **kw: "kb_qa")
    monkeypatch.setattr(orchestrator, "guardrail_engine", _FakeGuard())
    monkeypatch.setattr(orchestrator, "_check_turn_limits", _noop)
    monkeypatch.setattr(orchestrator, "_persist_reply", _noop)
    monkeypatch.setattr(orchestrator, "_mark_session_handoff", _noop)
    monkeypatch.setattr("app.rag.index.hybrid_search", _noop_search)
    monkeypatch.setattr(tool_loop, "run_tool_loop", _fake_loop)

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    msg = {
        "tenant_id": t1,
        "store_id": s1,
        "session_id": 5,
        "msg_id": "m1",
        "customer": {"customer_hash": "ch9"},
        "content": {"text": "我不吃辣，不要香菜"},
    }
    out = await orchestrator.handle(msg)
    assert out["reply"] == "好的，已记下您的偏好。"
    memories = await load_memories(
        tenant_id=t1, store_id=s1, scope="customer", subject_key="ch9"
    )
    assert "不吃辣" in memories and "不要香菜" in memories

    msg["content"] = {"text": "有什么推荐"}
    await orchestrator.handle(msg)
    assert seen_memories[0] == []
    assert "不吃辣" in seen_memories[1]


# ---------- 2. 反馈飞轮：记录 / 汇总 / 难例 ----------


async def test_feedback_record_and_summary(db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.service.feedback_svc import record_feedback, summarize_feedback

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    await record_feedback(
        tenant_id=t1, store_id=s1, rating=1, skill="brief_query", intent="ops_query",
        user_text="昨天营收", reply_text="昨日营收 8800 元",
    )
    await record_feedback(
        tenant_id=t1, store_id=s1, rating=1, skill="stock_query", intent="ops_query",
        user_text="明天备货", reply_text="酸菜鱼 12 份",
    )
    await record_feedback(
        tenant_id=t1, store_id=s1, rating=-1, skill="brief_query", intent="ops_query",
        reason="wrong_data", user_text="差评几条", reply_text="2 条",
    )
    with pytest.raises(ValueError):
        await record_feedback(tenant_id=t1, store_id=s1, rating=0)

    summary = await summarize_feedback(tenant_id=t1, store_id=s1, days=7)
    assert summary["total"] == 3 and summary["up"] == 2 and summary["down"] == 1
    assert summary["satisfaction_rate"] == pytest.approx(0.6667, abs=1e-3)
    assert summary["hard_cases"][0]["reason"] == "wrong_data"
    assert summary["hard_cases"][0]["text"] == "差评几条"
    by_skill = {item["key"]: item for item in summary["by_skill"]}
    assert by_skill["brief_query"]["total"] == 2 and by_skill["brief_query"]["down"] == 1


async def test_assistant_memory_and_feedback_endpoints(client, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.service.memory_svc import remember

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    headers = await _mini_token(client)
    mem = await remember(
        tenant_id=t1, store_id=s1, scope="owner", subject_key="owner:device",
        content="周末不营业",
    )
    assert mem["stored"] is True

    listed = await client.get(
        "/api/v1/miniapp/assistant/memories",
        params={"store_id": s1, "scope": "owner"},
        headers=headers,
    )
    assert listed.status_code == 200
    items = listed.json()["items"]
    assert any(x["content"] == "周末不营业" for x in items)

    deleted = await client.delete(
        f"/api/v1/miniapp/assistant/memories/{items[0]['id']}",
        params={"store_id": s1},
        headers=headers,
    )
    assert deleted.status_code == 200 and deleted.json()["ok"] is True
    again = await client.delete(
        f"/api/v1/miniapp/assistant/memories/{items[0]['id']}",
        params={"store_id": s1},
        headers=headers,
    )
    assert again.status_code == 404

    ok_up = await client.post(
        "/api/v1/miniapp/assistant/feedback",
        json={"store_id": s1, "rating": "up", "skill": "brief_query", "intent": "ops_query",
              "user_text": "昨天营收", "reply_text": "8800 元"},
        headers=headers,
    )
    assert ok_up.status_code == 200 and ok_up.json()["rating"] == 1
    ok_down = await client.post(
        "/api/v1/miniapp/assistant/feedback",
        json={"store_id": s1, "rating": -1, "reason": "not_helpful", "skill": "brief_query",
              "intent": "ops_query", "user_text": "差评几条", "reply_text": "2 条"},
        headers=headers,
    )
    assert ok_down.status_code == 200
    bad = await client.post(
        "/api/v1/miniapp/assistant/feedback",
        json={"store_id": s1, "rating": 5},
        headers=headers,
    )
    assert bad.status_code == 400

    summary = await client.get(
        "/api/v1/miniapp/assistant/feedback/summary",
        params={"store_id": s1, "days": 7},
        headers=headers,
    )
    assert summary.status_code == 200
    data = summary.json()
    assert data["total"] == 2 and data["up"] == 1 and data["down"] == 1
    assert data["satisfaction_rate"] == 0.5
    assert data["hard_cases"][0]["reason"] == "not_helpful"


# ---------- 3. 评测集离线跑分 ----------


def test_eval_dataset_scores_full_marks() -> None:
    from scripts.run_eval import evaluate, load_cases

    report = evaluate(load_cases())
    assert report["total"] >= 25
    assert report["failed"] == 0, report["failures"]
    assert report["score"] == 1.0
    assert {"intent", "router", "tool_policy", "prompt"} <= set(report["by_type"])

    bad = evaluate(
        [{"id": "X", "type": "intent", "text": "这个多少钱", "expected_intent": "reserve"}]
    )
    assert bad["score"] == 0.0
    assert bad["failures"][0]["actual"]["intent"] == "consult"


def test_eval_cli_exit_code() -> None:
    from scripts.run_eval import main

    assert main(["--min-score", "0.95"]) == 0
    assert main(["--min-score", "1.01"]) == 1
