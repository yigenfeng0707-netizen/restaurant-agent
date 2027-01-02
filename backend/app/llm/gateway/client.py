"""LLM 网关统一入口（spec 03 §1.9）：路由 + 缓存 + 降级 + 计量。

约束：应用层禁止传入 model 名（模型选择权完全归路由表）。
配额水位：<80% 正常；≥80% 预警仍走首选；≥90% 强制切低价模型；
100% 非核心场景拒绝，核心场景降级到话术库直答（由编排层处理）。
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Literal, Protocol

from app.core.logging import get_logger
from app.core.ratelimit import GlobalConcurrencyPool
from app.llm.gateway.cache import build_cache_key, response_cache
from app.llm.gateway.cost import estimate_cost_yuan, estimate_embed_cost_yuan
from app.llm.gateway.providers.base import (
    ChatRequest,
    ChatResponse,
    EmbedRequest,
    ProviderError,
    ProviderErrorCode,
    Usage,
)
from app.llm.gateway.providers.registry import get_embed_provider, get_provider
from app.llm.gateway.router import MODEL_PROVIDER, SceneKey, router

logger = get_logger("app.llm.gateway")

# 推理模型 thinking 块耗尽 max_tokens 导致空回复时，网关加倍预算重试一次的上限
_RETRY_MAX_TOKENS_CAP = 1200

QuotaLevel = Literal["ok", "warn", "degraded", "limited"]


class QuotaGate(Protocol):
    """配额水位查询（由 billing 服务实现，网关只读不写，避免循环依赖）。"""

    async def get_level(self, tenant_id: int, store_id: int, scene: SceneKey) -> QuotaLevel: ...

    async def get_usage(self, tenant_id: int, store_id: int) -> dict[str, Any]: ...


class UsageSink(Protocol):
    """计量落库（由 billing 服务实现：写 llm_usage_log）。"""

    async def record(
        self,
        *,
        tenant_id: int,
        store_id: int,
        scene: SceneKey,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cache_hit: bool,
        cost_yuan: Decimal,
        latency_ms: int,
        status: str,
    ) -> None: ...


@dataclass
class GatewayDeps:
    """可注入依赖（测试时替换）；默认从服务层注入。"""

    quota_gate: QuotaGate | None = None
    usage_sink: UsageSink | None = None


class AllProvidersDownError(Exception):
    """全链路模型不可用：编排层应回退话术库直答。"""

    def __init__(self, scene: str) -> None:
        super().__init__(f"场景 {scene} 全链路模型不可用")
        self.scene = scene


class QuotaExhaustedError(Exception):
    def __init__(self, tenant_id: int) -> None:
        super().__init__(f"租户 {tenant_id} 配额已耗尽")
        self.tenant_id = tenant_id


class LLMGateway:
    """单一控制点：所有大模型调用（chat/embed）一律经此。"""

    CIRCUIT_COOLDOWN_SEC = 60  # 评审 P1：熔断冷却期（半开恢复）

    def __init__(self, pool: GlobalConcurrencyPool | None = None) -> None:
        self.pool = pool or GlobalConcurrencyPool()
        self.deps = GatewayDeps()
        # 评审 P1：熔断带时间戳（60s 冷却后半开自动恢复），不再是永久剔除
        self._circuit_open: dict[str, float] = {}

    def attach(self, quota_gate: QuotaGate, usage_sink: UsageSink) -> None:
        self.deps.quota_gate = quota_gate
        self.deps.usage_sink = usage_sink

    # ---- 熔断状态（运维面） ----

    def _active_circuits(self) -> list[str]:
        """冷却期（60s）内的熔断模型；过期的自动半开放回降级链。"""
        now = time.monotonic()
        expired = [m for m, ts in self._circuit_open.items() if now - ts >= self.CIRCUIT_COOLDOWN_SEC]
        for m in expired:
            del self._circuit_open[m]
            logger.info("熔断冷却期满，模型重新进入降级链（半开）", model=m)
        return list(self._circuit_open)

    def circuit_status(self) -> dict:
        """当前熔断中的模型列表（供 ops /circuits 查看与告警联动）。"""
        return {"open": sorted(self._active_circuits())}

    def reset_circuit(self, model: str | None = None) -> dict:
        """手动复位熔断（全量或指定模型）；成功后该模型重新进入降级链。"""
        if model is None:
            removed = sorted(self._circuit_open)
            self._circuit_open.clear()
        else:
            removed = [m for m in self._circuit_open if m == model]
            self._circuit_open.pop(model, None)
        return {"reset": removed}

    # ---- chat ----
    async def chat(
        self,
        scene: SceneKey,
        tenant_id: int,
        store_id: int,
        messages: list[dict],
        *,
        kb_version: int | None = None,
        max_tokens: int = 512,
        temperature: float = 0.0,
        no_cache: bool = False,
        tools: list[dict] | None = None,
        tool_choice: str | dict | None = None,
    ) -> ChatResponse:
        await router.refresh_if_stale()  # 评审债务：路由表 60s 热加载
        route = router.get_route(scene)
        quota_level = await self._quota_level(tenant_id, store_id, scene)

        # 100% 且非核心场景：直接拒绝（核心场景由编排层降级话术库）
        if quota_level == "limited" and route.priority == "low":
            raise QuotaExhaustedError(tenant_id)

        # 缓存（仅确定性输出；带 tools 的调用有工具执行副作用/时效数据，禁用缓存）
        cache_key = None
        if not no_cache and not tools and temperature == 0 and route.cache_ttl_sec > 0:
            cache_key = build_cache_key(scene, tenant_id, store_id, messages, kb_version)
            hit = await response_cache.get(cache_key)
            if hit:
                await self._meter(
                    tenant_id, store_id, scene, hit.get("provider", "cache"), hit.get("model", "cache"),
                    hit.get("prompt_tokens", 0), hit.get("completion_tokens", 0),
                    cache_hit=True, latency_ms=1, status="cache_hit",
                )
                return ChatResponse(
                    content=hit["content"],
                    usage=Usage(**hit.get("usage", {})),
                    model=hit.get("model", "cache"),
                    provider=hit.get("provider", "cache"),
                )

        # 候选链（配额水位联动）
        chain = router.resolve_chain(scene, skip_circuit=set(self._active_circuits()))
        if quota_level in ("warn", "degraded"):
            chain = router.quota_downgrade_model(scene, chain)

        last_err: Exception | None = None
        for model in chain:
            provider_name = MODEL_PROVIDER.get(model, "mock")
            try:
                # 缺 Key / 未开 mock 时的配置错误放在 try 内抛出，确保能推进降级链
                provider = get_provider(provider_name)
                # 并发池：低优先级让位核心链路
                if route.priority == "high":
                    await self.pool.acquire_core()
                    release = self.pool.release_core
                else:
                    await self.pool.acquire_low_priority()
                    release = self.pool.release_low_priority
                started = time.monotonic()
                try:
                    resp = await provider.chat(
                        ChatRequest(
                            messages=messages,  # type: ignore[arg-type]
                            model=model,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            timeout=15.0,
                            tools=tools,
                            tool_choice=tool_choice,
                        )
                    )
                    # 推理模型 thinking 块可能耗尽 max_tokens 导致空回复或半截 <tool_call> 文本
                    # （如 SCNet GLM 推理模式）：加倍预算重试一次，避免把空/残文外发；两次 usage 合并计量
                    content_text = (resp.content or "").strip()
                    truncated_empty = not content_text
                    truncated_markup = content_text.startswith("<tool_call>")
                    if (
                        resp.finish_reason == "max_tokens"
                        and not resp.tool_calls
                        and (truncated_empty or truncated_markup)
                        and max_tokens < _RETRY_MAX_TOKENS_CAP
                    ):
                        retry_tokens = min(max_tokens * 2 + 200, _RETRY_MAX_TOKENS_CAP)
                        logger.info(
                            "模型输出被 max_tokens 截断且为空，加倍预算重试",
                            scene=scene,
                            model=model,
                            first_tokens=max_tokens,
                            retry_tokens=retry_tokens,
                        )
                        second = await provider.chat(
                            ChatRequest(
                                messages=messages,  # type: ignore[arg-type]
                                model=model,
                                temperature=temperature,
                                max_tokens=retry_tokens,
                                timeout=15.0,
                                tools=tools,
                                tool_choice=tool_choice,
                            )
                        )
                        merged_usage = Usage(
                            prompt_tokens=resp.usage.prompt_tokens + second.usage.prompt_tokens,
                            completion_tokens=(
                                resp.usage.completion_tokens + second.usage.completion_tokens
                            ),
                            total_tokens=resp.usage.total_tokens + second.usage.total_tokens,
                        )
                        resp = second.model_copy(update={"usage": merged_usage})
                finally:
                    release()
                latency_ms = int((time.monotonic() - started) * 1000)
                await self._meter(
                    tenant_id, store_id, scene, resp.provider, resp.model,
                    resp.usage.prompt_tokens, resp.usage.completion_tokens,
                    cache_hit=False, latency_ms=latency_ms, status="ok",
                )
                if cache_key:
                    await response_cache.set(
                        cache_key,
                        {
                            "content": resp.content,
                            "model": resp.model,
                            "provider": resp.provider,
                            "usage": resp.usage.model_dump(),
                            "prompt_tokens": resp.usage.prompt_tokens,
                            "completion_tokens": resp.usage.completion_tokens,
                        },
                        route.cache_ttl_sec,
                        tenant_id=tenant_id,
                        store_id=store_id,
                    )
                # 评审 P1：调用成功即复位该模型熔断（半开探测成功）
                self._circuit_open.pop(model, None)
                return resp
            except ProviderError as e:
                last_err = e
                if e.code in (ProviderErrorCode.AUTH_ERROR, ProviderErrorCode.CONTENT_FILTER):
                    raise  # 配置错误/审核拒绝：不降级
                logger.warning(
                    "provider 故障，推进降级链",
                    scene=scene, model=model, code=str(e.code), error=str(e),
                )
                self._circuit_open[model] = time.monotonic()  # 评审 P1：带冷却时间戳
            except Exception as e:
                last_err = e
                logger.warning("provider 异常，推进降级链", scene=scene, model=model, error=str(e))
                self._circuit_open[model] = time.monotonic()  # 评审 P1：带冷却时间戳

        raise AllProvidersDownError(scene) from last_err

    # ---- embed ----
    async def embed(
        self, texts: list[str], tenant_id: int, *, scene: str = "embedding"
    ) -> tuple[list[list[float]], str, int]:
        provider = get_embed_provider()
        started = time.monotonic()
        resp = await provider.embed(EmbedRequest(texts=texts, timeout=30.0))
        latency_ms = int((time.monotonic() - started) * 1000)
        await self._meter(
            tenant_id, 0, "embedding", provider.name, resp.model,
            resp.usage_tokens, 0, cache_hit=False, latency_ms=latency_ms, status="ok",
        )
        return resp.vectors, resp.model, resp.usage_tokens

    # ---- 配额水位 ----
    async def _quota_level(self, tenant_id: int, store_id: int, scene: SceneKey) -> QuotaLevel:
        gate = self.deps.quota_gate
        if gate is None:
            return "ok"
        return await gate.get_level(tenant_id, store_id, scene)

    async def _meter(
        self,
        tenant_id: int,
        store_id: int,
        scene: SceneKey,
        provider: str,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cache_hit: bool,
        latency_ms: int,
        status: str,
    ) -> None:
        sink = self.deps.usage_sink
        if sink is None:
            return
        cost = estimate_cost_yuan(model, prompt_tokens, completion_tokens, cache_hit)
        try:
            await sink.record(
                tenant_id=tenant_id, store_id=store_id, scene=scene, provider=provider, model=model,
                prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                cache_hit=cache_hit, cost_yuan=cost, latency_ms=latency_ms, status=status,
            )
        except Exception as e:
            logger.error("计量落库失败（不影响主流程）", scene=scene, error=str(e))


gateway = LLMGateway()


async def embed_cost(model: str, tokens: int) -> Decimal:
    return estimate_embed_cost_yuan(model, tokens)
