"""阶段 1 专项测试：tool_calls 协议适配、工具注册表、有界工具循环与提案审批账本。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.agent import tool_loop
from app.agent.state import DialogContext
from app.agent.tools import CUSTOMER, OWNER, ToolContext, execute_tool, list_tool_schemas
from app.llm.gateway import client as llm_client
from app.llm.gateway.providers.base import (
    AnthropicCompatProvider,
    ChatMessage,
    ChatRequest,
    ChatResponse,
    OpenAICompatProvider,
    ProviderProfile,
    ToolCall,
    Usage,
)
from app.llm.gateway.providers.registry import MockProvider

# ---------- 1. 双协议 tools / tool_calls 适配 ----------


def _profile(protocol: str = "openai") -> ProviderProfile:
    return ProviderProfile(
        name="testprov",
        base_url="http://provider.test",
        api_key="k",
        default_model="test-model",
        protocol=protocol,
    )


async def test_openai_provider_serializes_tools_and_parses_tool_calls(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = OpenAICompatProvider(_profile())
    captured: dict = {}

    async def _fake_post(path: str, payload: dict, timeout: float) -> dict:
        captured.update(payload)
        return {
            "model": "test-model",
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "search_knowledge",
                                    "arguments": '{"query":"牛肉面"}',
                                },
                            }
                        ],
                    },
                    "finish_reason": "tool_calls",
                }
            ],
            "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
        }

    monkeypatch.setattr(provider, "_post", _fake_post)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "search_knowledge",
                "description": "查知识库",
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
            },
        }
    ]
    resp = await provider.chat(
        ChatRequest(
            messages=[ChatMessage(role="user", content="牛肉面多少钱")],
            tools=tools,
            tool_choice="auto",
        )
    )
    assert captured["tools"] == tools and captured["tool_choice"] == "auto"
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].id == "call_1"
    assert resp.tool_calls[0].name == "search_knowledge"
    assert resp.tool_calls[0].arguments == '{"query":"牛肉面"}'
    assert resp.finish_reason == "tool_calls"


async def test_openai_provider_resends_tool_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = OpenAICompatProvider(_profile())
    captured: dict = {}

    async def _fake_post(path: str, payload: dict, timeout: float) -> dict:
        captured.update(payload)
        return {
            "model": "test-model",
            "choices": [{"message": {"role": "assistant", "content": "好的"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }

    monkeypatch.setattr(provider, "_post", _fake_post)
    await provider.chat(
        ChatRequest(
            messages=[
                ChatMessage(role="user", content="查订单"),
                ChatMessage(
                    role="assistant",
                    content="",
                    tool_calls=[
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "get_order_status", "arguments": "{}"},
                        }
                    ],
                ),
                ChatMessage(role="tool", tool_call_id="c1", content='{"has_order": true}'),
            ]
        )
    )
    msgs = captured["messages"]
    assert msgs[1]["tool_calls"][0]["function"]["name"] == "get_order_status"
    assert msgs[2]["role"] == "tool" and msgs[2]["tool_call_id"] == "c1"
    assert "tool_call_id" not in msgs[0]  # 无关键不序列化


async def test_anthropic_provider_maps_tools_and_tool_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = AnthropicCompatProvider(_profile("anthropic"))
    captured: dict = {}

    async def _fake_post(path: str, payload: dict, timeout: float) -> dict:
        captured.update(payload)
        return {
            "model": "claude-test",
            "content": [
                {"type": "text", "text": "我来查一下。"},
                {"type": "tool_use", "id": "toolu_1", "name": "search_knowledge", "input": {"query": "营业时间"}},
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 12, "output_tokens": 6},
        }

    monkeypatch.setattr(provider, "_post", _fake_post)
    tools = [
        {
            "type": "function",
            "function": {
                "name": "search_knowledge",
                "description": "查知识库",
                "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
            },
        }
    ]
    resp = await provider.chat(
        ChatRequest(
            messages=[
                ChatMessage(role="system", content="你是门店助理"),
                ChatMessage(role="user", content="几点开门"),
                ChatMessage(
                    role="assistant",
                    content="",
                    tool_calls=[
                        {
                            "id": "call_1",
                            "type": "function",
                            "function": {"name": "search_knowledge", "arguments": '{"query":"营业时间"}'},
                        }
                    ],
                ),
                ChatMessage(role="tool", tool_call_id="call_1", content='{"hits":[]}'),
            ],
            tools=tools,
            tool_choice="required",
        )
    )
    assert captured["tools"][0]["name"] == "search_knowledge"
    assert captured["tools"][0]["input_schema"]["required"] == ["query"]
    assert captured["tool_choice"] == {"type": "any"}
    assistant_msg = captured["messages"][1]
    assert assistant_msg["role"] == "assistant"
    assert assistant_msg["content"][0] == {
        "type": "tool_use",
        "id": "call_1",
        "name": "search_knowledge",
        "input": {"query": "营业时间"},
    }
    tool_msg = captured["messages"][2]
    assert tool_msg["role"] == "user"
    assert tool_msg["content"][0]["type"] == "tool_result"
    assert tool_msg["content"][0]["tool_use_id"] == "call_1"

    assert resp.content == "我来查一下。"
    assert len(resp.tool_calls) == 1
    assert resp.tool_calls[0].id == "toolu_1"
    assert resp.tool_calls[0].name == "search_knowledge"
    assert resp.tool_calls[0].arguments == '{"query": "营业时间"}'


async def test_gateway_passes_tools_and_bypasses_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[ChatRequest] = []

    class _P:
        async def chat(self, req: ChatRequest) -> ChatResponse:
            seen.append(req)
            return ChatResponse(
                content="", usage=Usage(total_tokens=3), model=req.model or "m", provider="p",
                tool_calls=[ToolCall(id="c1", name="search_knowledge", arguments="{}")],
            )

    class _Router:
        async def refresh_if_stale(self) -> None:
            return None

        def get_route(self, scene: str):  # type: ignore[no-untyped-def]
            return SimpleNamespace(priority="high", cache_ttl_sec=60)

        def resolve_chain(self, scene: str, skip_circuit: set):  # type: ignore[no-untyped-def]
            return ["m1"]

        def quota_downgrade_model(self, scene: str, chain: list):  # type: ignore[no-untyped-def]
            return chain

    async def _no_meter(*a, **kw):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(llm_client, "router", _Router())
    monkeypatch.setattr(llm_client, "MODEL_PROVIDER", {"m1": "p"})
    monkeypatch.setattr(llm_client, "get_provider", lambda name: _P())

    gw = llm_client.LLMGateway()
    monkeypatch.setattr(gw, "_meter", _no_meter)
    tools = [{"type": "function", "function": {"name": "search_knowledge", "parameters": {"type": "object"}}}]
    msgs = [{"role": "user", "content": "牛肉面多少钱"}]
    r1 = await gw.chat("customer_chat", 1, 1, msgs, tools=tools, temperature=0.0)
    r2 = await gw.chat("customer_chat", 1, 1, msgs, tools=tools, temperature=0.0)
    assert len(seen) == 2, "带 tools 的调用不得命中响应缓存"
    assert seen[0].tools == tools and seen[1].tools == tools
    assert r1.tool_calls[0].name == "search_knowledge"
    assert r2.tool_calls[0].name == "search_knowledge"


async def test_mock_provider_emits_tool_call_then_final_text() -> None:
    provider = MockProvider()
    tools = [
        {
            "type": "function",
            "function": {
                "name": "search_knowledge",
                "description": "查知识库",
                "parameters": {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
            },
        }
    ]
    r1 = await provider.chat(
        ChatRequest(messages=[ChatMessage(role="user", content="牛肉面多少钱")], tools=tools)
    )
    assert len(r1.tool_calls) == 1 and r1.tool_calls[0].name == "search_knowledge"
    assert '"query"' in r1.tool_calls[0].arguments
    r2 = await provider.chat(
        ChatRequest(
            messages=[
                ChatMessage(role="user", content="牛肉面多少钱"),
                ChatMessage(
                    role="assistant",
                    content="",
                    tool_calls=[
                        {
                            "id": "call_mock_1",
                            "type": "function",
                            "function": {"name": "search_knowledge", "arguments": '{"query":"牛肉面"}'},
                        }
                    ],
                ),
                ChatMessage(role="tool", tool_call_id="call_mock_1", content='{"hits":[]}'),
            ],
            tools=tools,
        )
    )
    assert r2.tool_calls == [] and r2.content


# ---------- 2. 工具注册表：角色白名单 / 参数校验 / 错误处理 ----------


def test_tool_schemas_role_filter() -> None:
    customer_tools = {s["function"]["name"] for s in list_tool_schemas(CUSTOMER)}
    owner_tools = {s["function"]["name"] for s in list_tool_schemas(OWNER)}
    assert {
        "search_knowledge",
        "get_order_status",
        "get_store_info",
        "propose_reservation",
        "propose_refund",
    } <= customer_tools
    assert "get_order_status" not in owner_tools and "propose_refund" not in owner_tools
    assert "search_knowledge" in owner_tools


async def test_execute_tool_permission_and_validation() -> None:
    owner_ctx = ToolContext(tenant_id=1, store_id=1, role=OWNER)
    denied = await execute_tool("get_order_status", {}, owner_ctx)
    assert denied["error"] == "permission_denied"

    customer_ctx = ToolContext(tenant_id=1, store_id=1, role=CUSTOMER)
    assert (await execute_tool("no_such_tool", {}, customer_ctx))["error"] == "unknown_tool"
    bad_json = await execute_tool("search_knowledge", "not-json", customer_ctx)
    assert bad_json["error"] == "invalid_arguments"
    empty_query = await execute_tool("search_knowledge", {"query": ""}, customer_ctx)
    assert empty_query["error"] == "invalid_arguments"


# ---------- 3. 有界工具循环 ----------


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


async def test_tool_loop_executes_tool_and_returns_text(monkeypatch: pytest.MonkeyPatch) -> None:
    executed: list[tuple[str, dict]] = []

    async def _fake_execute(name: str, args: dict, ctx: ToolContext) -> dict:
        executed.append((name, args))
        return {"hits": [{"content": "招牌牛肉面28元", "score": 0.9}]}

    script = [
        ChatResponse(
            content="",
            usage=Usage(total_tokens=5),
            model="m",
            provider="p",
            tool_calls=[ToolCall(id="c1", name="search_knowledge", arguments='{"query":"牛肉面"}')],
        ),
        ChatResponse(content="招牌牛肉面28元，欢迎品尝。", usage=Usage(total_tokens=5), model="m", provider="p"),
    ]

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        return script.pop(0)

    monkeypatch.setattr(tool_loop, "get_settings", lambda: _fake_settings())
    monkeypatch.setattr(tool_loop, "execute_tool", _fake_execute)
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)

    ctx = DialogContext(tenant_id=1, store_id=1, session_key="s1", user_msg="牛肉面多少钱", role="customer")
    res = await tool_loop.run_tool_loop(ctx)
    assert res.fallback is False and res.text == "招牌牛肉面28元，欢迎品尝。"
    assert res.steps == 2 and res.tool_names == ["search_knowledge"]
    assert res.usage_tokens == 10
    assert executed == [("search_knowledge", {"query": "牛肉面"})]


async def test_tool_loop_stops_at_max_steps_and_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = {"n": 0}

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        return ChatResponse(
            content="",
            usage=Usage(total_tokens=10),
            model="m",
            provider="p",
            tool_calls=[ToolCall(id=f"c{calls['n']}", name="no_such_tool", arguments="{}")],
        )

    monkeypatch.setattr(tool_loop, "get_settings", lambda: _fake_settings(tool_loop_max_steps=2))
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)

    ctx = DialogContext(tenant_id=1, store_id=1, session_key="s1", user_msg="你好", role="customer")
    res = await tool_loop.run_tool_loop(ctx)
    assert calls["n"] == 2 and res.steps == 2
    assert res.fallback is True and res.text == ""
    assert res.tool_names == ["no_such_tool", "no_such_tool"]


async def test_tool_loop_token_budget_exhausted_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        return ChatResponse(
            content="",
            usage=Usage(total_tokens=300),
            model="m",
            provider="p",
            tool_calls=[ToolCall(id="c1", name="no_such_tool", arguments="{}")],
        )

    monkeypatch.setattr(
        tool_loop, "get_settings", lambda: _fake_settings(tool_loop_max_tokens=100, tool_loop_max_steps=5)
    )
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)
    ctx = DialogContext(tenant_id=1, store_id=1, session_key="s1", user_msg="你好", role="customer")
    res = await tool_loop.run_tool_loop(ctx)
    assert res.fallback is True and res.steps == 1


async def test_tool_loop_proposal_sets_notify_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _fake_execute(name: str, args: dict, ctx: ToolContext) -> dict:
        return {"proposal_id": 42, "status": "pending_owner_confirm"}

    script = [
        ChatResponse(
            content="",
            usage=Usage(total_tokens=8),
            model="m",
            provider="p",
            tool_calls=[
                ToolCall(id="c1", name="propose_reservation", arguments='{"time":"18:00","party_size":2}')
            ],
        ),
        ChatResponse(
            content="信息已记录，店长确认席位后回复您。",
            usage=Usage(total_tokens=6),
            model="m",
            provider="p",
        ),
    ]

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        return script.pop(0)

    monkeypatch.setattr(tool_loop, "get_settings", lambda: _fake_settings())
    monkeypatch.setattr(tool_loop, "execute_tool", _fake_execute)
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)
    ctx = DialogContext(tenant_id=1, store_id=1, session_key="s1", user_msg="订今晚6点2位", role="customer")
    res = await tool_loop.run_tool_loop(ctx)
    assert res.proposal_ids == [42] and res.notify_owner is True
    assert res.fallback is False


async def test_tool_loop_hallucination_guard_falls_back_when_no_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """模型口头声称已提交退款但未调用 propose_refund → 幻觉守卫回落确定性技能。"""

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        return ChatResponse(
            content="真不好意思给您添麻烦了！已为您提交退款申请，需店长审核确认后执行。",
            usage=Usage(total_tokens=10),
            model="m",
            provider="p",
        )

    monkeypatch.setattr(tool_loop, "get_settings", lambda: _fake_settings())
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)
    ctx = DialogContext(
        tenant_id=1, store_id=1, session_key="s1", user_msg="上错菜了，我要退款", role="customer"
    )
    res = await tool_loop.run_tool_loop(ctx)
    assert res.fallback is True and res.text == "" and res.proposal_ids == []


async def test_tool_loop_hallucination_guard_owner_purchase_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """店主侧同样生效：声称已生成采购单但无提案 → 回落。"""

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        return ChatResponse(
            content="已为您生成采购单，请在提案页确认后执行。",
            usage=Usage(total_tokens=10),
            model="m",
            provider="p",
        )

    monkeypatch.setattr(tool_loop, "get_settings", lambda: _fake_settings())
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)
    ctx = DialogContext(
        tenant_id=1, store_id=1, session_key="s1", user_msg="把备货建议转成采购单", role=OWNER
    )
    res = await tool_loop.run_tool_loop(ctx)
    assert res.fallback is True and res.text == ""


async def test_tool_loop_hallucination_guard_allows_backed_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """已调用 propose_refund 生成提案后，同款话术正常放行。"""

    async def _fake_execute(name: str, args: dict, ctx: ToolContext) -> dict:
        return {"proposal_id": 7, "status": "pending_owner_confirm"}

    script = [
        ChatResponse(
            content="",
            usage=Usage(total_tokens=8),
            model="m",
            provider="p",
            tool_calls=[
                ToolCall(id="c1", name="propose_refund", arguments='{"reason":"上错菜"}')
            ],
        ),
        ChatResponse(
            content="已为您提交退款申请，需店长审核确认后执行。",
            usage=Usage(total_tokens=6),
            model="m",
            provider="p",
        ),
    ]

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        return script.pop(0)

    monkeypatch.setattr(tool_loop, "get_settings", lambda: _fake_settings())
    monkeypatch.setattr(tool_loop, "execute_tool", _fake_execute)
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)
    ctx = DialogContext(
        tenant_id=1, store_id=1, session_key="s1", user_msg="上错菜了，我要退款", role="customer"
    )
    res = await tool_loop.run_tool_loop(ctx)
    assert res.fallback is False and res.proposal_ids == [7]
    assert "已为您提交退款申请" in res.text


async def test_tool_loop_hallucination_guard_allows_normal_reply(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """正常咨询话术不误伤（无“已提交/已完成”式写操作声明）。"""

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        return ChatResponse(
            content="如需退款，请告诉我具体原因，我帮您登记处理。",
            usage=Usage(total_tokens=8),
            model="m",
            provider="p",
        )

    monkeypatch.setattr(tool_loop, "get_settings", lambda: _fake_settings())
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)
    ctx = DialogContext(
        tenant_id=1, store_id=1, session_key="s1", user_msg="我想退款", role="customer"
    )
    res = await tool_loop.run_tool_loop(ctx)
    assert res.fallback is False and "如需退款" in res.text


async def test_tool_loop_timeout_without_proposal_falls_back(monkeypatch: pytest.MonkeyPatch) -> None:
    ticks = iter([0.0, 0.0, 100.0, 100.0])

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        return ChatResponse(
            content="",
            usage=Usage(total_tokens=1),
            model="m",
            provider="p",
            tool_calls=[ToolCall(id="c1", name="no_such_tool", arguments="{}")],
        )

    monkeypatch.setattr(tool_loop, "time", SimpleNamespace(monotonic=lambda: next(ticks, 100.0)))
    monkeypatch.setattr(tool_loop, "get_settings", lambda: _fake_settings(tool_loop_timeout_sec=5.0))
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)
    ctx = DialogContext(tenant_id=1, store_id=1, session_key="s1", user_msg="你好", role="customer")
    res = await tool_loop.run_tool_loop(ctx)
    assert res.fallback is True and res.steps == 1


# ---------- 4. 提案账本：创建/幂等/审批/执行/审计 ----------


async def test_proposal_reservation_lifecycle(db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.service.proposal_svc import create_proposal, decide_proposal, list_proposals

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    p = await create_proposal(
        tenant_id=t1, store_id=s1, action_type="reservation",
        payload={"time": "明天18:00", "party_size": 2}, customer_hash="ch1",
    )
    assert p["status"] == "pending"
    # 同参数 10 分钟内幂等复用
    p2 = await create_proposal(
        tenant_id=t1, store_id=s1, action_type="reservation",
        payload={"time": "明天18:00", "party_size": 2}, customer_hash="ch1",
    )
    assert p2["id"] == p["id"]
    pending = await list_proposals(tenant_id=t1, store_id=s1, status="pending")
    assert [x["id"] for x in pending] == [p["id"]]

    no_confirm = await decide_proposal(p["id"], tenant_id=t1, store_id=s1, approve=True, actor_id=1)
    assert no_confirm["ok"] is False and no_confirm["error"] == "confirm_required"

    ok = await decide_proposal(
        p["id"], tenant_id=t1, store_id=s1, approve=True, actor_id=1, confirm=True
    )
    assert ok["ok"] is True and ok["proposal"]["status"] == "approved"
    assert ok["proposal"]["result"]["status"] == "approved"

    again = await decide_proposal(
        p["id"], tenant_id=t1, store_id=s1, approve=True, actor_id=1, confirm=True
    )
    assert again["ok"] is False and again["error"] == "invalid_status"


async def test_proposal_reject_and_expire(db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.service.proposal_svc import create_proposal, decide_proposal

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    p = await create_proposal(
        tenant_id=t1, store_id=s1, action_type="reservation",
        payload={"time": "明天19:00", "party_size": 3}, customer_hash="ch2",
    )
    rejected = await decide_proposal(p["id"], tenant_id=t1, store_id=s1, approve=False, actor_id=2)
    assert rejected["ok"] is True and rejected["proposal"]["status"] == "rejected"

    expired_p = await create_proposal(
        tenant_id=t1, store_id=s1, action_type="reservation",
        payload={"time": "明天20:00", "party_size": 4}, customer_hash="ch3", ttl_sec=-10,
    )
    expired = await decide_proposal(
        expired_p["id"], tenant_id=t1, store_id=s1, approve=True, actor_id=2, confirm=True
    )
    assert expired["ok"] is False and expired["error"] == "expired"


async def test_proposal_refund_executes_alipay(monkeypatch: pytest.MonkeyPatch, db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    import app.service.pay_svc as pay_svc
    from app.service.proposal_svc import create_proposal, decide_proposal

    called: dict = {}

    async def _fake_refund(out_trade_no: str, amount: float, *, refund_reason: str = "", out_request_no: str = "") -> dict:
        called.update(out_trade_no=out_trade_no, amount=amount, reason=refund_reason, req=out_request_no)
        return {"trade_no": "T123", "fund_change": "Y"}

    monkeypatch.setattr(pay_svc, "alipay_refund", _fake_refund)
    t1, s1 = tenants["t1"].id, tenants["s1"].id
    p = await create_proposal(
        tenant_id=t1, store_id=s1, action_type="refund",
        payload={
            "out_trade_no": "OTN1", "channel": "alipay", "refund_amount": 0.01,
            "reason": "菜品太咸", "order_id": 9,
        },
        customer_hash="ch4",
    )
    res = await decide_proposal(
        p["id"], tenant_id=t1, store_id=s1, approve=True, actor_id=7, confirm=True
    )
    assert res["ok"] is True and res["proposal"]["status"] == "approved"
    assert res["proposal"]["result"]["trade_no"] == "T123"
    assert called == {
        "out_trade_no": "OTN1",
        "amount": 0.01,
        "reason": "菜品太咸",
        "req": f"RF{p['id']}",
    }


async def test_proposal_refund_mock_channel_does_not_call_alipay(
    monkeypatch: pytest.MonkeyPatch, db_session, tenants  # type: ignore[no-untyped-def]
) -> None:
    import app.service.pay_svc as pay_svc
    from app.service.proposal_svc import create_proposal, decide_proposal

    async def _boom(*a, **kw):  # type: ignore[no-untyped-def]
        raise AssertionError("mock 通道不应调用支付宝退款")

    monkeypatch.setattr(pay_svc, "alipay_refund", _boom)
    t1, s1 = tenants["t1"].id, tenants["s1"].id
    p = await create_proposal(
        tenant_id=t1, store_id=s1, action_type="refund",
        payload={"out_trade_no": "OTN2", "channel": "mock", "refund_amount": 1.0, "reason": "测试"},
        customer_hash="ch5",
    )
    res = await decide_proposal(
        p["id"], tenant_id=t1, store_id=s1, approve=True, actor_id=7, confirm=True
    )
    assert res["ok"] is True and res["proposal"]["status"] == "approved"
    assert res["proposal"]["result"]["channel"] == "mock"


async def test_orchestrator_routes_consult_through_tool_loop(
    monkeypatch: pytest.MonkeyPatch, redis_mock
) -> None:  # type: ignore[no-untyped-def]
    from app.agent import orchestrator
    from app.agent.guardrail import GuardResult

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

    async def _fake_execute(name: str, args: dict, ctx: ToolContext) -> dict:
        return {"proposal_id": 88, "status": "pending_owner_confirm"}

    script = [
        ChatResponse(
            content="",
            usage=Usage(total_tokens=6),
            model="m",
            provider="p",
            tool_calls=[
                ToolCall(id="c1", name="propose_reservation", arguments='{"time":"18:00","party_size":2}')
            ],
        ),
        ChatResponse(content="信息已记录，店长确认后回复您。", usage=Usage(total_tokens=6), model="m", provider="p"),
    ]

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        return script.pop(0)

    monkeypatch.setattr(orchestrator, "classify", _classify)
    monkeypatch.setattr(orchestrator, "pick", lambda *a, **kw: "kb_qa")
    monkeypatch.setattr(orchestrator, "guardrail_engine", _FakeGuard())
    monkeypatch.setattr(orchestrator, "_check_turn_limits", _noop)
    monkeypatch.setattr(orchestrator, "_persist_reply", _noop)
    monkeypatch.setattr(orchestrator, "_mark_session_handoff", _noop)
    monkeypatch.setattr("app.agent.context.assemble", _noop)
    monkeypatch.setattr("app.rag.index.hybrid_search", _noop_search)
    monkeypatch.setattr(tool_loop, "get_settings", lambda: _fake_settings())
    monkeypatch.setattr(tool_loop, "execute_tool", _fake_execute)
    monkeypatch.setattr(tool_loop.gateway, "chat", _fake_chat)

    out = await orchestrator.handle(
        {"tenant_id": 1, "store_id": 1, "session_id": 5, "msg_id": "m1", "content": {"text": "订今晚6点2位"}}
    )
    assert out["tool_loop"] is True
    assert out["notify_owner"] is True
    assert out["reply"] == "信息已记录，店长确认后回复您。"
    assert out["handoff"] is False


# ---------- 5. 小程序提案审批接口 ----------


async def test_miniapp_proposal_endpoints_require_confirm(client, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.service.proposal_svc import create_proposal

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    p = await create_proposal(
        tenant_id=t1, store_id=s1, action_type="reservation",
        payload={"time": "18:00", "party_size": 2}, customer_hash="ch6",
    )
    listed = await client.get("/api/v1/miniapp/proposals", params={"store_id": s1, "status": "pending"})
    assert listed.status_code == 200
    assert any(x["id"] == p["id"] for x in listed.json()["items"])

    no_confirm = await client.post(f"/api/v1/miniapp/proposals/{p['id']}/decide", json={"approve": True})
    assert no_confirm.status_code == 400

    ok = await client.post(
        f"/api/v1/miniapp/proposals/{p['id']}/decide",
        json={"approve": True, "confirm": True, "store_id": s1},
    )
    assert ok.status_code == 200
    assert ok.json()["proposal"]["status"] == "approved"

    pending_after = await client.get(
        "/api/v1/miniapp/proposals", params={"store_id": s1, "status": "pending"}
    )
    assert all(x["id"] != p["id"] for x in pending_after.json()["items"])

    all_items = await client.get(
        "/api/v1/miniapp/proposals", params={"store_id": s1, "status": "all"}
    )
    assert any(x["id"] == p["id"] and x["status"] == "approved" for x in all_items.json()["items"])


# ---------- 6. 阶段 2：备货转采购单提案 ----------


async def test_proposal_purchase_order_executes_and_adopts_suggestions(db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from datetime import date, timedelta

    from app.models.report import RestockSuggestion
    from app.service.proposal_svc import create_proposal, decide_proposal
    from sqlalchemy import select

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

    payload = {
        "suggest_date": target.isoformat(),
        "items": [
            {"suggestion_id": r.id, "item_name": r.item_name, "qty": float(r.suggested_qty)}
            for r in rows
        ],
        "source": "forecast",
    }
    p = await create_proposal(
        tenant_id=t1, store_id=s1, action_type="purchase_order", payload=payload
    )
    assert p["status"] == "pending"
    # 同参数 10 分钟内幂等复用
    p2 = await create_proposal(
        tenant_id=t1, store_id=s1, action_type="purchase_order", payload=payload
    )
    assert p2["id"] == p["id"]

    no_confirm = await decide_proposal(p["id"], tenant_id=t1, store_id=s1, approve=True, actor_id=1)
    assert no_confirm["ok"] is False and no_confirm["error"] == "confirm_required"

    ok = await decide_proposal(
        p["id"], tenant_id=t1, store_id=s1, approve=True, actor_id=1, confirm=True
    )
    assert ok["ok"] is True and ok["proposal"]["status"] == "approved"
    result = ok["proposal"]["result"]
    assert result["type"] == "purchase_order"
    assert result["po_no"] == f"PO-{s1}-{target.strftime('%Y%m%d')}-{p['id']}"
    assert result["items_count"] == 2 and result["total_qty"] == 20.0
    assert result["adopted_suggestions"] == 2

    refreshed = (
        await db_session.execute(
            select(RestockSuggestion).where(RestockSuggestion.id.in_([r.id for r in rows]))
        )
    ).scalars().all()
    for r in refreshed:
        await db_session.refresh(r)
        assert r.adopted is True


async def test_proposal_purchase_order_rejects_empty_items(db_session, tenants) -> None:  # type: ignore[no-untyped-def]
    from app.service.proposal_svc import create_proposal, decide_proposal

    t1, s1 = tenants["t1"].id, tenants["s1"].id
    p = await create_proposal(
        tenant_id=t1, store_id=s1, action_type="purchase_order", payload={"items": []}
    )
    res = await decide_proposal(
        p["id"], tenant_id=t1, store_id=s1, approve=True, actor_id=1, confirm=True
    )
    assert res["ok"] is True and res["proposal"]["status"] == "failed"
    assert res["proposal"]["result"]["reason"] == "empty_items"
