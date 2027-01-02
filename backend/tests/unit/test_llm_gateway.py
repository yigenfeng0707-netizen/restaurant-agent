"""网关/成本/缓存/降级单元测试。"""

from __future__ import annotations

from decimal import Decimal

import fakeredis.aioredis
import pytest
from app.llm.gateway.cache import build_cache_key
from app.llm.gateway.cost import CACHE_COST_RATIO, estimate_cost_yuan
from app.llm.gateway.providers.base import ChatRequest, EmbedRequest
from app.llm.gateway.providers.registry import MockProvider
from app.llm.gateway.router import Router


def test_cost_paid_model():
    """qwen-plus：输入 0.0008/千 + 输出 0.002/千。"""
    cost = estimate_cost_yuan("qwen-plus", 1000, 1000)
    assert cost == Decimal("0.0028")
    cached = estimate_cost_yuan("qwen-plus", 1000, 1000, cache_hit=True)
    # 本地响应缓存命中不调用上游模型，外部成本为 0（CACHE_COST_RATIO=0）
    assert cached == Decimal("0") and cached == Decimal("0.0028") * CACHE_COST_RATIO


def test_cost_free_model_zero():
    assert estimate_cost_yuan("glm-4.5-flash", 9999, 9999) == 0


def test_route_chain_and_priority():
    router = Router()
    assert router.get_route("customer_chat").primary_model == "scnet-max"
    assert router.get_route("customer_chat").fallback_chain == ["glm-4.5-flash", "qwen-flash"]
    assert router.get_route("customer_chat").priority == "high"
    assert router.get_route("marketing_copy").priority == "low"


def test_route_skip_circuit():
    """熔断模型剔除后走降级链；全链路故障抛错。"""
    router = Router()
    assert router.resolve_chain("customer_chat", skip_circuit={"scnet-max"}) == ["glm-4.5-flash", "qwen-flash"]
    with pytest.raises(RuntimeError):
        router.resolve_chain("customer_chat", skip_circuit={"scnet-max", "glm-4.5-flash", "qwen-flash"})


def test_route_quota_downgrade():
    """配额 80% 以上：customer_chat / marketing_copy 均切最低价模型（spec 03 §1.5）。"""
    router = Router()
    chain = router.quota_downgrade_model("customer_chat", ["glm-4.5-flash", "qwen-flash", "doubao-lite"])
    assert chain[0] == "doubao-lite"
    chain2 = router.quota_downgrade_model("marketing_copy", ["qwen-flash", "glm-4.5-flash"])
    assert chain2[0] == "glm-4.5-flash"
    # 非降级场景不换序
    chain3 = router.quota_downgrade_model("daily_brief", ["qwen-plus", "qwen-flash"])
    assert chain3[0] == "qwen-plus"


def test_cache_key_kb_versioned():
    """缓存 key 含知识库版本：更新菜单后旧缓存自然失效。"""
    msgs = [{"role": "user", "content": "招牌菜"}]
    k1 = build_cache_key("customer_chat", 1, 1, msgs, kb_version=3)
    assert k1 == build_cache_key("customer_chat", 1, 1, msgs, kb_version=3)
    assert k1 != build_cache_key("customer_chat", 1, 1, msgs, kb_version=4)


async def test_mock_provider_chat():
    resp = await MockProvider().chat(ChatRequest(messages=[{"role": "user", "content": "在吗"}]))
    assert resp.content and resp.usage.total_tokens > 0


async def test_mock_provider_embed_deterministic():
    p = MockProvider()
    v1 = (await p.embed(EmbedRequest(texts=["你好"]))).vectors
    v2 = (await p.embed(EmbedRequest(texts=["你好"]))).vectors
    assert v1[0] == v2[0] and len(v1[0]) == 64


class _FakeQuotaGate:
    async def get_level(self, tenant_id, store_id, scene):  # type: ignore[no-untyped-def]
        return "ok"

    async def get_usage(self, tenant_id, store_id):  # type: ignore[no-untyped-def]
        return 0, 80000


class _Sink:
    def __init__(self) -> None:
        self.records: list[dict] = []

    async def record(self, **kw) -> None:
        self.records.append(kw)


async def test_gateway_chat_caches(monkeypatch):  # type: ignore[no-untyped-def]
    """temperature=0 走缓存；命中计量 cache_hit=True。"""
    monkeypatch.setattr("app.core.redis._redis", fakeredis.aioredis.FakeRedis(decode_responses=True))
    from app.llm.gateway.client import LLMGateway

    sink = _Sink()
    g = LLMGateway()
    g.attach(_FakeQuotaGate(), sink)  # type: ignore[arg-type]
    msgs = [{"role": "user", "content": "营业时间"}]
    r1 = await g.chat("customer_chat", 1, 1, msgs)
    r2 = await g.chat("customer_chat", 1, 1, msgs)
    assert r1.content == r2.content
    assert sink.records and sink.records[-1]["cache_hit"] is True


async def test_gateway_skips_cache_for_random(monkeypatch):  # type: ignore[no-untyped-def]
    """temperature>0 不写缓存（只缓存确定性输出）。"""
    monkeypatch.setattr("app.core.redis._redis", fakeredis.aioredis.FakeRedis(decode_responses=True))
    from app.llm.gateway.client import LLMGateway

    sink = _Sink()
    g = LLMGateway()
    g.attach(_FakeQuotaGate(), sink)  # type: ignore[arg-type]
    msgs = [{"role": "user", "content": "今天天气"}]
    await g.chat("customer_chat", 1, 1, msgs, temperature=0.7)
    assert not sink.records or sink.records[-1]["cache_hit"] is False


# ---- Q3：配额耗尽冻结非核心场景（spec 06 §1.4）----


class _LimitedQuotaGate:
    """模拟配额 100% 耗尽。"""

    async def get_level(self, tenant_id, store_id, scene):  # type: ignore[no-untyped-def]
        return "limited"

    async def get_usage(self, tenant_id, store_id):  # type: ignore[no-untyped-def]
        return 100_000, 100_000


async def test_q3_quota_freezes_non_core_scene(monkeypatch):  # type: ignore[no-untyped-def]
    """Q3：配额 100% 时，非核心场景（marketing_copy=low）直接拒绝、不调用模型。"""
    monkeypatch.setattr("app.core.redis._redis", fakeredis.aioredis.FakeRedis(decode_responses=True))
    from app.llm.gateway.client import LLMGateway, QuotaExhaustedError

    g = LLMGateway()
    g.attach(_LimitedQuotaGate(), _Sink())  # type: ignore[arg-type]
    with pytest.raises(QuotaExhaustedError):
        await g.chat("marketing_copy", 1, 1, [{"role": "user", "content": "写文案"}])


async def test_q3_quota_keeps_core_scene(monkeypatch):  # type: ignore[no-untyped-def]
    """Q3：核心场景（customer_chat=high）配额耗尽仍可调用（由编排层降级话术库兜底）。"""
    monkeypatch.setattr("app.core.redis._redis", fakeredis.aioredis.FakeRedis(decode_responses=True))
    from app.llm.gateway.client import LLMGateway

    sink = _Sink()
    g = LLMGateway()
    g.attach(_LimitedQuotaGate(), sink)  # type: ignore[arg-type]
    resp = await g.chat("customer_chat", 1, 1, [{"role": "user", "content": "营业时间"}], no_cache=True)
    assert resp.content
    assert sink.records  # 计量照常记录


async def test_gateway_retries_when_max_tokens_truncates_to_empty(monkeypatch):  # type: ignore[no-untyped-def]
    """推理模型 thinking 耗尽 max_tokens 返回空回复时，网关加倍预算重试一次并合并 usage。"""
    from app.llm.gateway.client import LLMGateway
    from app.llm.gateway.providers.base import ChatResponse, ToolCall, Usage

    monkeypatch.setattr("app.core.redis._redis", fakeredis.aioredis.FakeRedis(decode_responses=True))
    seen_tokens: list[int] = []

    class _ThinkingProvider:
        async def chat(self, req):  # type: ignore[no-untyped-def]
            seen_tokens.append(req.max_tokens)
            if req.max_tokens < 800:
                return ChatResponse(
                    content="",
                    usage=Usage(
                        prompt_tokens=50,
                        completion_tokens=req.max_tokens,
                        total_tokens=50 + req.max_tokens,
                    ),
                    model="reasoner",
                    provider="fake",
                    finish_reason="max_tokens",
                )
            return ChatResponse(
                content="",
                usage=Usage(prompt_tokens=50, completion_tokens=120, total_tokens=170),
                model="reasoner",
                provider="fake",
                finish_reason="tool_use",
                tool_calls=[ToolCall(id="c1", name="propose_refund", arguments="{}")],
            )

    monkeypatch.setattr("app.llm.gateway.providers.registry.PROVIDER_PROFILES", {})
    monkeypatch.setattr("app.llm.gateway.client.get_provider", lambda name: _ThinkingProvider())

    g = LLMGateway()
    resp = await g.chat(
        "customer_chat",
        1,
        1,
        [{"role": "user", "content": "直接帮我退款"}],
        max_tokens=300,
        no_cache=True,
        tools=[{"type": "function", "function": {"name": "propose_refund"}}],
    )
    assert seen_tokens == [300, 800]
    assert resp.tool_calls and resp.tool_calls[0].name == "propose_refund"
    assert resp.usage.completion_tokens == 300 + 120
    assert resp.usage.prompt_tokens == 100


async def test_gateway_retries_on_truncated_tool_markup(monkeypatch):  # type: ignore[no-untyped-def]
    """输出被截断为半截 <tool_call> 文本时同样加倍预算重试，避免残文外发给顾客。"""
    from app.llm.gateway.client import LLMGateway
    from app.llm.gateway.providers.base import ChatResponse, ToolCall, Usage

    monkeypatch.setattr("app.core.redis._redis", fakeredis.aioredis.FakeRedis(decode_responses=True))
    seen_tokens: list[int] = []

    class _TruncMarkupProvider:
        async def chat(self, req):  # type: ignore[no-untyped-def]
            seen_tokens.append(req.max_tokens)
            if req.max_tokens < 1200:
                return ChatResponse(
                    content="<tool_call>propose_refund<arg_key>reason</arg_key><arg_value>",
                    usage=Usage(prompt_tokens=50, completion_tokens=req.max_tokens, total_tokens=50 + req.max_tokens),
                    model="reasoner",
                    provider="fake",
                    finish_reason="max_tokens",
                )
            return ChatResponse(
                content="",
                usage=Usage(prompt_tokens=50, completion_tokens=140, total_tokens=190),
                model="reasoner",
                provider="fake",
                finish_reason="tool_use",
                tool_calls=[ToolCall(id="c1", name="propose_refund", arguments="{}")],
            )

    monkeypatch.setattr("app.llm.gateway.providers.registry.PROVIDER_PROFILES", {})
    monkeypatch.setattr("app.llm.gateway.client.get_provider", lambda name: _TruncMarkupProvider())

    g = LLMGateway()
    resp = await g.chat(
        "customer_chat",
        1,
        1,
        [{"role": "user", "content": "直接帮我退款"}],
        max_tokens=1000,
        no_cache=True,
        tools=[{"type": "function", "function": {"name": "propose_refund"}}],
    )
    assert seen_tokens == [1000, 1200]
    assert resp.tool_calls and resp.tool_calls[0].name == "propose_refund"
    assert resp.content == ""


async def test_q3_quota_warn_downgrades_model(monkeypatch):  # type: ignore[no-untyped-def]
    """Q2/Q3 联动：warn（≥80%）水位将降级链切到最低价模型。"""

    class _WarnGate:
        async def get_level(self, tenant_id, store_id, scene):  # type: ignore[no-untyped-def]
            return "warn"

        async def get_usage(self, tenant_id, store_id):  # type: ignore[no-untyped-def]
            return 80_000, 100_000

    monkeypatch.setattr("app.core.redis._redis", fakeredis.aioredis.FakeRedis(decode_responses=True))
    from app.llm.gateway.client import LLMGateway
    from app.llm.gateway.providers.registry import MockProvider

    requested: list[str] = []
    inner = MockProvider()

    class _SpyProvider(MockProvider):  # type: ignore[misc]
        async def chat(self, req: ChatRequest):  # type: ignore[no-untyped-def]
            requested.append(req.model)
            return await inner.chat(req)

    monkeypatch.setattr(
        "app.llm.gateway.providers.registry.PROVIDER_PROFILES", {}
    )  # 确保 get_provider 不命中真实 profile
    monkeypatch.setattr("app.llm.gateway.client.get_provider", lambda name: _SpyProvider())

    g = LLMGateway()
    g.attach(_WarnGate(), _Sink())  # type: ignore[arg-type]
    resp = await g.chat("customer_chat", 1, 1, [{"role": "user", "content": "营业时间"}], no_cache=True)
    assert resp.content
    # 降级链首选被切到最低价模型（customer_chat 链中 qwen-flash 最低）
    assert requested and requested[0] == "qwen-flash"
