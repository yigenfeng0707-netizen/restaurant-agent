"""LLM Provider 抽象层与 OpenAI 兼容适配（spec 03-AI模块设计 §1.2-1.3）。

四家厂商（智谱 GLM / 阿里百炼 / DeepSeek / 火山豆包）均为 OpenAI 兼容或近兼容接口，
差异通过 ProviderProfile 注入：base_url / 鉴权 / 模型映射 / 错误码 / 限速。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, Field


class ToolCall(BaseModel):
    """模型发起的工具调用（OpenAI 与 Anthropic 协议统一结构）。"""

    id: str
    name: str
    arguments: str = "{}"  # JSON 字符串（OpenAI 风格；Anthropic 由 input 序列化而来）


class ChatMessage(BaseModel):
    role: str = Field(description="system|user|assistant|tool")
    content: str = ""
    # 仅 assistant 使用：OpenAI 线格式 [{"id","type":"function","function":{"name","arguments"}}]
    tool_calls: list[dict[str, Any]] | None = None
    # 仅 role=tool 使用：对应 assistant tool_call 的 id
    tool_call_id: str | None = None
    name: str | None = None


class ChatRequest(BaseModel):
    messages: list[ChatMessage]
    model: str | None = None  # 由路由表给出；provider 内做模型名映射
    temperature: float = 0.7
    max_tokens: int = 1024
    stream: bool = False
    timeout: float = 30.0
    retry: int = 2
    retry_backoff: float = 0.8
    user: str | None = None
    # OpenAI 风格工具声明 [{"type":"function","function":{name,description,parameters}}]
    tools: list[dict[str, Any]] | None = None
    tool_choice: str | dict[str, Any] | None = None


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached: bool = False
    estimated: bool = False


class ChatResponse(BaseModel):
    content: str
    usage: Usage
    model: str
    provider: str
    finish_reason: str = "stop"
    tool_calls: list[ToolCall] = Field(default_factory=list)
    raw: dict | None = None


class EmbedRequest(BaseModel):
    texts: list[str]
    timeout: float = 30.0
    retry: int = 2


class EmbedResponse(BaseModel):
    vectors: list[list[float]]
    model: str
    usage_tokens: int = 0


class ProviderErrorCode(StrEnum):
    RATE_LIMIT = "RATE_LIMIT"            # 429 / 免费档限速
    UPSTREAM_5XX = "UPSTREAM_5XX"
    TIMEOUT = "TIMEOUT"
    AUTH_ERROR = "AUTH_ERROR"            # 401/403 鉴权拒绝
    CONFIG_ERROR = "CONFIG_ERROR"        # 缺 Key/模型映射错误，推进降级链且禁 Mock 兜底
    CONTENT_FILTER = "CONTENT_FILTER"    # 内容审核拒绝
    QUOTA_EXHAUSTED = "QUOTA_EXHAUSTED"  # 余额耗尽
    UNKNOWN = "UNKNOWN"


class ProviderError(Exception):
    def __init__(self, provider: str, code: ProviderErrorCode, message: str, status: int | None = None) -> None:
        super().__init__(f"[{provider}] {code}: {message}")
        self.provider = provider
        self.code = code
        self.status = status


class LLMProvider(Protocol):
    name: str

    async def chat(self, req: ChatRequest) -> ChatResponse: ...

    async def chat_stream(self, req: ChatRequest) -> AsyncIterator[str]: ...

    async def embed(self, req: EmbedRequest) -> EmbedResponse: ...

    async def health(self) -> bool: ...


@dataclass
class ProviderProfile:
    """厂商差异描述：端点、鉴权、模型映射、额外参数。"""

    name: str
    base_url: str
    api_key: str
    default_model: str
    model_map: dict[str, str] = field(default_factory=dict)
    extra_body: dict[str, Any] = field(default_factory=dict)
    embed_model: str | None = None
    protocol: str = "openai"  # openai | anthropic


def map_http_error(provider: str, status: int, body: str) -> ProviderError:
    if status == 429:
        return ProviderError(provider, ProviderErrorCode.RATE_LIMIT, body, status)
    if status in (401, 403):
        return ProviderError(provider, ProviderErrorCode.AUTH_ERROR, body, status)
    if 500 <= status < 600:
        return ProviderError(provider, ProviderErrorCode.UPSTREAM_5XX, body, status)
    if status == 400 and ("content_filter" in body or "review" in body):
        return ProviderError(provider, ProviderErrorCode.CONTENT_FILTER, body, status)
    if "quota" in body.lower() or "insufficient" in body.lower():
        return ProviderError(provider, ProviderErrorCode.QUOTA_EXHAUSTED, body, status)
    return ProviderError(provider, ProviderErrorCode.UNKNOWN, body, status)


class OpenAICompatProvider:
    """四家厂商共用的 OpenAI 兼容适配基类。"""

    def __init__(self, profile: ProviderProfile) -> None:
        self.profile = profile
        self.name = profile.name

    def _resolve_model(self, model: str | None) -> str:
        if model:
            return self.profile.model_map.get(model, model)
        return self.profile.default_model

    async def chat(self, req: ChatRequest) -> ChatResponse:
        payload: dict[str, Any] = {
            "model": self._resolve_model(req.model),
            "messages": [m.model_dump(exclude_none=True) for m in req.messages],
            "temperature": req.temperature,
            "max_tokens": req.max_tokens,
            "stream": False,
        }
        if req.user:
            payload["user"] = req.user
        if req.tools:
            payload["tools"] = req.tools
            if req.tool_choice is not None:
                payload["tool_choice"] = req.tool_choice
        payload.update(self.profile.extra_body)

        last_err: Exception | None = None
        for attempt in range(req.retry + 1):
            try:
                resp = await self._post("/chat/completions", payload, timeout=req.timeout)
                return self._map_response(resp, payload["model"])
            except ProviderError as e:
                # AUTH_ERROR / CONTENT_FILTER 不重试
                if e.code in (ProviderErrorCode.AUTH_ERROR, ProviderErrorCode.CONTENT_FILTER):
                    raise
                last_err = e
                if e.code == ProviderErrorCode.RATE_LIMIT:
                    await asyncio.sleep(min(2**attempt, 8))
                else:
                    await asyncio.sleep(req.retry_backoff * (2**attempt))
            except (httpx.TimeoutException, TimeoutError) as e:
                last_err = e
                await asyncio.sleep(req.retry_backoff * (2**attempt))
        raise ProviderError(
            self.profile.name,
            ProviderErrorCode.TIMEOUT if isinstance(last_err, TimeoutError) else ProviderErrorCode.UPSTREAM_5XX,
            str(last_err),
        ) from last_err

    def _map_response(self, raw: dict, model: str) -> ChatResponse:
        choice = (raw.get("choices") or [{}])[0]
        msg = choice.get("message") or {}
        usage_raw = raw.get("usage") or {}
        usage = Usage(
            prompt_tokens=usage_raw.get("prompt_tokens", 0),
            completion_tokens=usage_raw.get("completion_tokens", 0),
            total_tokens=usage_raw.get("total_tokens", 0),
        )
        if usage.total_tokens == 0:
            content = msg.get("content") or ""
            usage.total_tokens = usage.prompt_tokens + len(content) // 3
            usage.completion_tokens = usage.completion_tokens or len(content) // 3
            usage.estimated = True
        tool_calls: list[ToolCall] = []
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") or {}
            tool_calls.append(
                ToolCall(
                    id=str(tc.get("id") or f"call_{i}"),
                    name=str(fn.get("name") or ""),
                    arguments=str(fn.get("arguments") or "{}"),
                )
            )
        return ChatResponse(
            content=msg.get("content") or "",
            usage=usage,
            model=raw.get("model", model),
            provider=self.profile.name,
            finish_reason=choice.get("finish_reason", "stop"),
            tool_calls=tool_calls,
        )

    async def chat_stream(self, req: ChatRequest) -> AsyncIterator[str]:
        payload = {
            "model": self._resolve_model(req.model),
            "messages": [m.model_dump() for m in req.messages],
            "temperature": req.temperature,
            "max_tokens": req.max_tokens,
            "stream": True,
        }
        payload.update(self.profile.extra_body)
        async with httpx.AsyncClient(timeout=req.timeout) as client, client.stream(
            "POST",
            f"{self.profile.base_url}/chat/completions",
            json=payload,
            headers=self._auth_headers(),
        ) as resp:
            if resp.status_code != 200:
                body = await resp.aread()
                raise map_http_error(self.profile.name, resp.status_code, body.decode("utf-8", "ignore"))
            async for line in resp.aiter_lines():
                if line.startswith("data: ") and line.strip() != "data: [DONE]":
                    import json

                    chunk = json.loads(line[6:])
                    delta = (chunk.get("choices") or [{}])[0].get("delta") or {}
                    if delta.get("content"):
                        yield delta["content"]

    async def embed(self, req: EmbedRequest) -> EmbedResponse:
        if not self.profile.embed_model:
            raise ProviderError(self.profile.name, ProviderErrorCode.UNKNOWN, "该 provider 未配置嵌入模型")
        payload = {"model": self.profile.embed_model, "input": req.texts}
        resp = await self._post("/embeddings", payload, timeout=req.timeout)
        data = sorted(resp.get("data", []), key=lambda d: d.get("index", 0))
        vectors = [d["embedding"] for d in data]
        usage_tokens = (resp.get("usage") or {}).get("total_tokens", sum(len(t) // 3 for t in req.texts))
        return EmbedResponse(vectors=vectors, model=self.profile.embed_model, usage_tokens=usage_tokens)

    async def health(self) -> bool:
        try:
            await self._post("/chat/completions", {
                "model": self.profile.default_model,
                "messages": [ChatMessage(role="user", content="ping").model_dump()],
                "max_tokens": 1,
            }, timeout=5.0)
            return True
        except Exception:
            return False

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.profile.api_key}", "Content-Type": "application/json"}

    async def _post(self, path: str, payload: dict, timeout: float) -> dict:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{self.profile.base_url}{path}", json=payload, headers=self._auth_headers())
        if resp.status_code != 200:
            raise map_http_error(self.profile.name, resp.status_code, resp.text)
        return resp.json()


class AnthropicCompatProvider:
    """Anthropic Messages 协议适配（/v1/messages），如国家超算互联网 SCNet。

    与 OpenAI 兼容层的差异：system 独立于 messages；鉴权用 x-api-key；响应为
    content 块数组（推理模型含 thinking 块，只取 text）；usage 字段名不同。
    """

    ANTHROPIC_VERSION = "2023-06-01"

    def __init__(self, profile: ProviderProfile) -> None:
        self.profile = profile
        self.name = profile.name

    def _resolve_model(self, model: str | None) -> str:
        if model:
            return self.profile.model_map.get(model, model)
        return self.profile.default_model

    @staticmethod
    def _split_system(messages: list[ChatMessage]) -> tuple[str, list[ChatMessage]]:
        system = "\n".join(m.content for m in messages if m.role == "system")
        rest = [m for m in messages if m.role != "system"]
        return system, rest

    @staticmethod
    def _to_anthropic_messages(messages: list[ChatMessage]) -> list[dict[str, Any]]:
        """OpenAI 线格式 → Anthropic Messages 线格式（tool_use / tool_result 块）。"""
        out: list[dict[str, Any]] = []
        for m in messages:
            if m.role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": m.tool_call_id or "",
                    "content": m.content or "",
                }
                if out and out[-1]["role"] == "user" and isinstance(out[-1]["content"], list):
                    out[-1]["content"].append(block)
                else:
                    out.append({"role": "user", "content": [block]})
                continue
            if m.role == "assistant":
                if m.tool_calls:
                    blocks: list[dict[str, Any]] = []
                    if m.content:
                        blocks.append({"type": "text", "text": m.content})
                    for tc in m.tool_calls:
                        fn = tc.get("function") or {}
                        raw_args = fn.get("arguments") or "{}"
                        try:
                            input_obj = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                        except (ValueError, TypeError):
                            input_obj = {}
                        blocks.append(
                            {
                                "type": "tool_use",
                                "id": tc.get("id") or "",
                                "name": fn.get("name") or "",
                                "input": input_obj if isinstance(input_obj, dict) else {},
                            }
                        )
                    out.append({"role": "assistant", "content": blocks})
                else:
                    out.append({"role": "assistant", "content": m.content or ""})
                continue
            out.append({"role": "user", "content": m.content or ""})
        return out

    @staticmethod
    def _to_anthropic_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for t in tools:
            fn = t.get("function") or {}
            result.append(
                {
                    "name": fn.get("name") or "",
                    "description": fn.get("description") or "",
                    "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
                }
            )
        return result

    async def chat(self, req: ChatRequest) -> ChatResponse:
        system, msgs = self._split_system(req.messages)
        payload: dict[str, Any] = {
            "model": self._resolve_model(req.model),
            "max_tokens": req.max_tokens,
            "temperature": req.temperature,
            "messages": self._to_anthropic_messages(msgs),
            "stream": False,
        }
        if system:
            payload["system"] = system
        if req.tools:
            payload["tools"] = self._to_anthropic_tools(req.tools)
            if req.tool_choice == "auto":
                payload["tool_choice"] = {"type": "auto"}
            elif req.tool_choice == "required":
                payload["tool_choice"] = {"type": "any"}
            elif isinstance(req.tool_choice, dict) and req.tool_choice.get("name"):
                payload["tool_choice"] = {"type": "tool", "name": req.tool_choice["name"]}
        payload.update(self.profile.extra_body)

        last_err: Exception | None = None
        for attempt in range(req.retry + 1):
            try:
                resp = await self._post("", payload, timeout=req.timeout)
                return self._map_response(resp, payload["model"])
            except ProviderError as e:
                if e.code in (ProviderErrorCode.AUTH_ERROR, ProviderErrorCode.CONTENT_FILTER):
                    raise
                last_err = e
                if e.code == ProviderErrorCode.RATE_LIMIT:
                    await asyncio.sleep(min(2**attempt, 8))
                else:
                    await asyncio.sleep(req.retry_backoff * (2**attempt))
            except (httpx.TimeoutException, TimeoutError) as e:
                last_err = e
                await asyncio.sleep(req.retry_backoff * (2**attempt))
        raise ProviderError(
            self.profile.name,
            ProviderErrorCode.TIMEOUT if isinstance(last_err, TimeoutError) else ProviderErrorCode.UPSTREAM_5XX,
            str(last_err),
        ) from last_err

    def _map_response(self, raw: dict, model: str) -> ChatResponse:
        content = "".join(
            block.get("text", "") for block in raw.get("content", []) if block.get("type") == "text"
        )
        tool_calls: list[ToolCall] = []
        for i, block in enumerate(raw.get("content", [])):
            if block.get("type") == "tool_use":
                tool_calls.append(
                    ToolCall(
                        id=str(block.get("id") or f"toolu_{i}"),
                        name=str(block.get("name") or ""),
                        arguments=json.dumps(block.get("input") or {}, ensure_ascii=False),
                    )
                )
        usage_raw = raw.get("usage") or {}
        prompt_tokens = usage_raw.get("input_tokens", 0)
        completion_tokens = usage_raw.get("output_tokens", 0)
        usage = Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=usage_raw.get("total_tokens", prompt_tokens + completion_tokens),
        )
        if usage.total_tokens == 0:
            usage.total_tokens = prompt_tokens + len(content) // 3
            usage.estimated = True
        return ChatResponse(
            content=content,
            usage=usage,
            model=raw.get("model", model),
            provider=self.profile.name,
            finish_reason=raw.get("stop_reason", "stop"),
            tool_calls=tool_calls,
        )

    async def chat_stream(self, req: ChatRequest) -> AsyncIterator[str]:
        system, msgs = self._split_system(req.messages)
        payload: dict[str, Any] = {
            "model": self._resolve_model(req.model),
            "max_tokens": req.max_tokens,
            "temperature": req.temperature,
            "messages": [m.model_dump() for m in msgs],
            "stream": True,
        }
        if system:
            payload["system"] = system
        payload.update(self.profile.extra_body)
        async with httpx.AsyncClient(timeout=req.timeout) as client, client.stream(
            "POST", self.profile.base_url, json=payload, headers=self._auth_headers()
        ) as resp:
            if resp.status_code != 200:
                body = await resp.aread()
                raise map_http_error(self.profile.name, resp.status_code, body.decode("utf-8", "ignore"))
            # Anthropic SSE：event 行 + data 行 + 空行结束一个事件；只转发 text_delta
            data_line: str | None = None
            async for line in resp.aiter_lines():
                if line.startswith("data: "):
                    data_line = line[6:]
                    continue
                if line.startswith("event:"):
                    continue
                if not line.strip():
                    if data_line is None:
                        continue
                    import json

                    chunk = json.loads(data_line)
                    data_line = None
                    delta = chunk.get("delta") or {}
                    if delta.get("type") == "text_delta" and delta.get("text"):
                        yield delta["text"]

    async def embed(self, req: EmbedRequest) -> EmbedResponse:
        raise ProviderError(self.profile.name, ProviderErrorCode.UNKNOWN, "该 provider 未配置嵌入模型")

    async def health(self) -> bool:
        try:
            await self._post("", {
                "model": self.profile.default_model,
                "max_tokens": 1,
                "messages": [ChatMessage(role="user", content="ping").model_dump()],
            }, timeout=5.0)
            return True
        except Exception:
            return False

    def _auth_headers(self) -> dict[str, str]:
        return {
            "x-api-key": self.profile.api_key,
            "anthropic-version": self.ANTHROPIC_VERSION,
            "Content-Type": "application/json",
        }

    async def _post(self, path: str, payload: dict, timeout: float) -> dict:
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(self.profile.base_url, json=payload, headers=self._auth_headers())
        if resp.status_code != 200:
            raise map_http_error(self.profile.name, resp.status_code, resp.text)
        return resp.json()
