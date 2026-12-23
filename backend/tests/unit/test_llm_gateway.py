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
    assert cached == Decimal("0.0028") * CACHE_COST_RATIO


def test_cost_free_model_zero():
    assert estimate_cost_yuan("glm-4.5-flash", 9999, 9999) == 0


def test_route_chain_and_priority():
    router = Router()
    assert router.get_route("customer_chat").primary_model == "glm-4.5-flash"
    assert router.get_route("customer_chat").fallback_chain == ["qwen-flash", "doubao-lite"]
    assert router.get_route("customer_chat").priority == "high"
    assert router.get_route("marketing_copy").priority == "low"


def test_route_skip_circuit():
    """熔断模型剔除后走降级链；全链路故障抛错。"""
    router = Router()
    assert router.resolve_chain("customer_chat", skip_circuit={"glm-4.5-flash"}) == ["qwen-flash", "doubao-lite"]
    with pytest.raises(RuntimeError):
        router.resolve_chain("customer_chat", skip_circuit={"glm-4.5-flash", "qwen-flash", "doubao-lite"})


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
