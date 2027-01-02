"""阶段 0 P0 断链修复回归测试（专家团评审发现项逐项覆盖）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from app.agent import orchestrator, state
from app.agent.guardrail import GuardrailEngine, GuardResult
from app.agent.skills import SkillResult, complaint, kb_qa, reservation
from app.core.exceptions import RateLimitedError  # noqa: F401  (确保测试环境导入无误)
from app.llm.gateway import client as llm_client
from app.llm.gateway.client import AllProvidersDownError, LLMGateway
from app.llm.gateway.cost import estimate_cost_yuan
from app.llm.gateway.providers import registry
from app.llm.gateway.providers.base import (
    ChatResponse,
    ProviderError,
    ProviderErrorCode,
    Usage,
)
from app.rag.index import Hit

# ---------- P0-1 + P0-2：RAG 片段进 prompt + 多轮会话历史稳定 ----------


async def test_p0_rag_injected_and_multiturn_history(monkeypatch: pytest.MonkeyPatch, redis_mock) -> None:
    """生产默认 retriever=None 路径：kb_hits 回填进 prompt、hybrid_search 仅调用一次、跨 msg_id 有历史。"""
    calls = {"search": 0}

    async def _fake_search(tenant_id: int, store_id: int, query: str, *a, **kw):  # type: ignore[no-untyped-def]
        calls["search"] += 1
        return [Hit(id=1, document_id=1, chunk_index=0, content="招牌牛肉面28元", score=0.03, raw_score=0.88)]

    captured_prompts: list[str] = []

    async def _fake_chat(*a, **kw):  # type: ignore[no-untyped-def]
        captured_prompts.append(kw["messages"][0]["content"])
        return ChatResponse(
            content="招牌牛肉面28元，欢迎品尝。", usage=Usage(total_tokens=12), model="m", provider="p"
        )

    class _FakeGuard:
        async def check_in(self, text: str, ctx) -> GuardResult:  # type: ignore[no-untyped-def]
            return GuardResult(blocked=False, final_text="")

        async def check_out(self, text: str, ctx) -> GuardResult:  # type: ignore[no-untyped-def]
            return GuardResult(blocked=False, final_text=text)

    monkeypatch.setattr("app.rag.index.hybrid_search", _fake_search)
    monkeypatch.setattr(kb_qa.gateway, "chat", _fake_chat)
    monkeypatch.setattr(orchestrator, "guardrail_engine", _FakeGuard())

    async def _classify(*a, **kw):  # type: ignore[no-untyped-def]
        return SimpleNamespace(intent="kb_qa", confidence=0.95, slots={}, source="test")

    monkeypatch.setattr(orchestrator, "classify", _classify)
    monkeypatch.setattr(orchestrator, "pick", lambda *a, **kw: "kb_qa")

    async def _no_limits(*a, **kw):  # type: ignore[no-untyped-def]
        return None

    async def _noop(*a, **kw):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr(orchestrator, "_check_turn_limits", _no_limits)
    monkeypatch.setattr(orchestrator, "_persist_reply", _noop)
    monkeypatch.setattr(orchestrator, "_mark_session_handoff", _noop)
    monkeypatch.setattr("app.agent.context.assemble", _noop)

    base = {
        "tenant_id": 1, "store_id": 1, "session_id": 777, "channel": "wechat_mp",
        "customer": {"customer_hash": "ch1"},
    }
    out1 = await orchestrator.handle({**base, "msg_id": "m1", "content": {"text": "牛肉面多少钱"}})
    assert out1["handoff"] is False
    assert "招牌牛肉面28元" in captured_prompts[0], "RAG 检索片段必须出现在模型 system prompt 中"
    assert calls["search"] == 1, "默认路径每次请求只允许检索一次"

    out2 = await orchestrator.handle({**base, "msg_id": "m2", "content": {"text": "来一碗"}})
    assert out2["auto_send"] is True
    assert calls["search"] == 2
    assert "牛肉面多少钱" in captured_prompts[1], "第二轮必须能看到第一轮的用户消息"
    assert "招牌牛肉面28元" in captured_prompts[1], "第二轮必须能看到第一轮的助手回复"


def test_p0_session_key_priority() -> None:
    assert orchestrator._resolve_session_key({"session_id": 9, "msg_id": "a"}) == "sess-9"
    assert orchestrator._resolve_session_key({"msg_id": "a", "store_id": 2, "customer": {"customer_hash": "c"}}) == (
        orchestrator._resolve_session_key({"msg_id": "b", "store_id": 2, "customer": {"customer_hash": "c"}})
    )
    assert orchestrator._resolve_session_key({"msg_id": "x"}) == "msg-x"


async def test_p0_state_keeps_six_full_turns(redis_mock) -> None:
    key = state.session_state_key(1, "sess-test")
    for i in range(8):
        await state.append_turn(key, "user", f"第{i}问")
        await state.append_turn(key, "assistant", f"第{i}答")
    hist = await state.load_state(key)
    assert len(hist) == 12
    assert hist[0] == {"role": "user", "content": "第2问"}
    assert hist[-1] == {"role": "assistant", "content": "第7答"}


# ---------- P0-3：handoff 拦截模型自由文本外发 + Session 状态 ----------


async def test_p0_worker_blocks_unsafe_handoff_text(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.tasks import worker

    sent: list[str] = []

    async def _fake_handle(msg: dict):  # type: ignore[no-untyped-def]
        return {
            "reply": "模型私自承诺赔您 500 元", "handoff": True, "auto_send": False,
            "intent": "complaint", "guardrail_rules": [], "notify_owner": False,
        }

    async def _send(msg: dict, text: str) -> None:
        sent.append(text)

    async def _alert(*a, **kw):  # type: ignore[no-untyped-def]
        return None

    monkeypatch.setattr("app.agent.orchestrator.handle", _fake_handle)
    monkeypatch.setattr(worker, "_send_reply_to_customer", _send)
    monkeypatch.setattr("app.monitoring.alerts.alerter.send", _alert)
    await worker._session_message_handler({"msg_id": "m9"})
    assert sent == [orchestrator.HANDOFF_HOLD_REPLY]
    assert "500" not in sent[0]


async def test_p0_skill_handoff_sets_auto_send_false(monkeypatch: pytest.MonkeyPatch, redis_mock) -> None:
    async def _classify(*a, **kw):  # type: ignore[no-untyped-def]
        return SimpleNamespace(intent="complaint", confidence=0.9, slots={}, source="test")

    async def _skill(ctx, tenant_ctx=None):  # type: ignore[no-untyped-def]
        return SkillResult(text="模型想安抚的话", need_handoff=True, handoff_reason="投诉升级")

    class _FakeGuard:
        async def check_in(self, text: str, ctx) -> GuardResult:  # type: ignore[no-untyped-def]
            return GuardResult(blocked=False, final_text="")

        async def check_out(self, text: str, ctx) -> GuardResult:  # type: ignore[no-untyped-def]
            return GuardResult(blocked=False, final_text=text)

    async def _noop(*a, **kw):  # type: ignore[no-untyped-def]
        return None

    marked: list[str] = []

    async def _mark(msg: dict) -> None:
        marked.append("called")

    monkeypatch.setattr(orchestrator, "classify", _classify)
    monkeypatch.setattr(orchestrator, "pick", lambda *a, **kw: "complaint_handle")
    monkeypatch.setattr(orchestrator, "get_skill", lambda name: _skill)
    monkeypatch.setattr(orchestrator, "guardrail_engine", _FakeGuard())
    monkeypatch.setattr(orchestrator, "_check_turn_limits", _noop)
    monkeypatch.setattr(orchestrator, "_persist_reply", _noop)
    monkeypatch.setattr(orchestrator, "_mark_session_handoff", _mark)
    monkeypatch.setattr("app.agent.context.assemble", _noop)

    async def _noop_search(*a, **kw):  # type: ignore[no-untyped-def]
        return []

    monkeypatch.setattr("app.rag.index.hybrid_search", _noop_search)

    # 阶段 3：complaint_handle 已纳入工具循环；本用例验证「技能路径」的 handoff 语义，
    # 令工具循环回退以命中技能分支。
    from app.agent.tool_loop import ToolLoopResult

    async def _fallback_loop(*a, **kw):  # type: ignore[no-untyped-def]
        return ToolLoopResult(fallback=True)

    monkeypatch.setattr("app.agent.tool_loop.run_tool_loop", _fallback_loop)

    out = await orchestrator.handle(
        {"tenant_id": 1, "store_id": 1, "msg_id": "m1", "content": {"text": "上错菜了"}}
    )
    assert out["handoff"] is True and out["auto_send"] is False
    assert marked == ["called"]


# ---------- P0-4：非 mock 模式缺 Key 禁止回退 Mock，且网关推进降级链 ----------


def test_p0_get_provider_no_silent_mock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "_settings", SimpleNamespace(enable_mock_llm=False))
    monkeypatch.setattr(registry, "PROVIDER_PROFILES", {})
    with pytest.raises(ProviderError) as exc:
        registry.get_provider("qwen")
    assert exc.value.code == ProviderErrorCode.CONFIG_ERROR

    with pytest.raises(ProviderError) as exc2:
        registry.get_provider("mock")
    assert exc2.value.code == ProviderErrorCode.CONFIG_ERROR

    # 显式开启 mock 时才允许 MockProvider
    monkeypatch.setattr(registry, "_settings", SimpleNamespace(enable_mock_llm=True))
    assert isinstance(registry.get_provider("qwen"), registry.MockProvider)


async def test_p0_gateway_config_error_advances_chain(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    class _P:
        def __init__(self, name: str) -> None:
            self.name = name

        async def chat(self, req):  # type: ignore[no-untyped-def]
            calls.append(self.name)
            return ChatResponse(
                content="来自降级模型的回复", usage=Usage(total_tokens=5), model=req.model, provider=self.name
            )

    def _get_provider(name: str):  # type: ignore[no-untyped-def]
        if name == "badprov":
            raise ProviderError(name, ProviderErrorCode.CONFIG_ERROR, "缺 API Key")
        return _P(name)

    class _Router:
        async def refresh_if_stale(self) -> None:
            return None

        def get_route(self, scene: str):  # type: ignore[no-untyped-def]
            return SimpleNamespace(priority="high", cache_ttl_sec=0)

        def resolve_chain(self, scene: str, skip_circuit: set):  # type: ignore[no-untyped-def]
            return ["m1", "m2"]

        def quota_downgrade_model(self, scene: str, chain: list):  # type: ignore[no-untyped-def]
            return chain

    monkeypatch.setattr(llm_client, "router", _Router())
    monkeypatch.setattr(llm_client, "MODEL_PROVIDER", {"m1": "badprov", "m2": "goodprov"})
    monkeypatch.setattr(llm_client, "get_provider", _get_provider)

    gw = LLMGateway()
    resp = await gw.chat("customer_chat", 1, 1, [{"role": "user", "content": "hi"}])
    assert resp.content == "来自降级模型的回复" and calls == ["goodprov"]

    # 全部缺 Key 时必须抛 AllProvidersDownError 让编排走话术库，绝不回 mock 文本
    monkeypatch.setattr(llm_client, "get_provider", lambda name: (_ for _ in ()).throw(
        ProviderError(name, ProviderErrorCode.CONFIG_ERROR, "缺 API Key")
    ))
    with pytest.raises(AllProvidersDownError):
        await gw.chat("customer_chat", 1, 1, [{"role": "user", "content": "hi"}])


# ---------- P0-5：JSON 解析失败不外发原文 + 预订 book 待确认转人工 ----------


async def test_p0_json_parse_failure_never_echoes_raw(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_bad = '{"reply": "亲，我们大概会退一点钱", "need_esc'  # 截断的 JSON

    async def _chat(*a, **kw):  # type: ignore[no-untyped-def]
        return ChatResponse(content=raw_bad, usage=Usage(total_tokens=30), model="m", provider="p")

    monkeypatch.setattr(complaint.gateway, "chat", _chat)
    ctx = state.DialogContext(tenant_id=1, store_id=1, store_name="测试店", user_msg="不好吃")
    res = await complaint.run(ctx, None)
    assert res.need_handoff is True
    assert "我们大概会退" not in res.text and "{" not in res.text

    monkeypatch.setattr(reservation.gateway, "chat", _chat)
    rres = await reservation.run(
        state.DialogContext(tenant_id=1, store_id=1, store_name="测试店", user_msg="订桌"), None
    )
    assert rres.need_handoff is True and "{" not in rres.text


async def test_p0_reservation_book_requires_human_confirm(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _chat(*a, **kw):  # type: ignore[no-untyped-def]
        return ChatResponse(
            content='{"action":"book","reply":"好的","reservation":{"time":"18:00","party_size":2}}',
            usage=Usage(total_tokens=20), model="m", provider="p",
        )

    monkeypatch.setattr(reservation.gateway, "chat", _chat)
    res = await reservation.run(
        state.DialogContext(
            tenant_id=1, store_id=1, store_name="测试店", user_msg="今晚6点2位，手机尾号1234，确认"
        ),
        None,
    )
    assert res.need_handoff is True and res.meta.get("pending_confirm") is True
    assert "店长确认" in res.handoff_reason


# ---------- P0-6 + P0-7：CI 触发器、R6 OR、scnet-max 与缓存成本 ----------


def test_p0_ci_pull_request_not_path_filtered() -> None:
    ci_path = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "ci.yml"
    data = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    on = data.get("on") or data.get(True)
    assert "paths" not in on["pull_request"], "PR 不允许按 paths 过滤掉普通代码修改"


def test_p0_r6_or_semantics_and_r5_and_preserved() -> None:
    eng = GuardrailEngine()
    r6_cond = {"rag_top_score_lt": 0.55, "intent_confidence_lt": 0.4}
    assert eng._condition_ok(r6_cond, SimpleNamespace(rag_top_score=0.2, intent_confidence=0.95)) is True
    assert eng._condition_ok(r6_cond, SimpleNamespace(rag_top_score=0.9, intent_confidence=0.2)) is True
    assert eng._condition_ok(r6_cond, SimpleNamespace(rag_top_score=0.9, intent_confidence=0.95)) is False
    r5_cond = {"store_open": False, "staff_on_duty": False}
    assert eng._condition_ok(r5_cond, SimpleNamespace(store_open=False, staff_on_duty=False)) is True
    assert eng._condition_ok(r5_cond, SimpleNamespace(store_open=False, staff_on_duty=True)) is False


def test_p0_scnet_cost_and_zero_cache_cost() -> None:
    assert estimate_cost_yuan("scnet-max", 1000, 1000) > 0
    assert estimate_cost_yuan("scnet-max", 1000, 1000, cache_hit=True) == 0
