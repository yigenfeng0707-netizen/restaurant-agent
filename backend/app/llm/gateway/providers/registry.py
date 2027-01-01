"""厂商适配注册表 + Mock Provider（dev/测试用）。

厂商 base_url 与模型名（spec 03 §1.3，价格口径 2026-11）：
- 智谱 GLM：open.bigmodel.cn/api/paas/v4，glm-4.5-flash（免费档）
- 阿里百炼：dashscope.aliyuncs.com/compatible-mode/v1，qwen-flash / qwen-plus
- DeepSeek：api.deepseek.com/v1，deepseek-chat
- 火山豆包：ark.cn-beijing.volces.com/api/v3，doubao-lite-4k
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncIterator

from app.config import get_settings
from app.llm.gateway.providers.base import (
    AnthropicCompatProvider,
    ChatRequest,
    ChatResponse,
    EmbedRequest,
    EmbedResponse,
    LLMProvider,
    OpenAICompatProvider,
    ProviderError,
    ProviderErrorCode,
    ProviderProfile,
    ToolCall,
    Usage,
)

_settings = get_settings()

PROVIDER_PROFILES: dict[str, ProviderProfile] = {
    "glm": ProviderProfile(
        name="glm",
        base_url="https://open.bigmodel.cn/api/paas/v4",
        api_key=_settings.zhipu_api_key,
        default_model="glm-4.5-flash",
        model_map={"glm-4.5-flash": "glm-4.5-flash"},
    ),
    "qwen": ProviderProfile(
        name="qwen",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        api_key=_settings.dashscope_api_key,
        default_model="qwen-flash",
        model_map={"qwen-flash": "qwen-flash", "qwen-plus": "qwen-plus"},
        extra_body={"enable_thinking": False},
    ),
    "deepseek": ProviderProfile(
        name="deepseek",
        base_url="https://api.deepseek.com/v1",
        api_key=_settings.deepseek_api_key,
        default_model="deepseek-chat",
        model_map={"deepseek-chat": "deepseek-chat"},
    ),
    "doubao": ProviderProfile(
        name="doubao",
        base_url="https://ark.cn-beijing.volces.com/api/v3",
        api_key=_settings.volc_api_key,
        default_model="doubao-lite-4k",
        model_map={"doubao-lite": "doubao-lite-4k"},
    ),
    "scnet": ProviderProfile(
        name="scnet",
        base_url=_settings.scnet_base_url,
        api_key=_settings.scnet_api_key,
        default_model=_settings.scnet_model,
        model_map={"scnet-max": _settings.scnet_model},
        protocol="anthropic",
    ),
}

EMBED_PROVIDER = ProviderProfile(
    name="dashscope-embed",
    base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    api_key=_settings.dashscope_api_key,
    default_model="text-embedding-v3",
    embed_model="text-embedding-v3",
)


class MockProvider:
    """确定性 Mock：不调用任何真实厂商，供 dev/staging/测试联调。

    遵守网关契约：消耗返回固定 usage，便于计量链路验证。
    """

    name = "mock"

    async def chat(self, req: ChatRequest) -> ChatResponse:
        tool_call: ToolCall | None = None
        if req.tools:
            last_role = req.messages[-1].role if req.messages else ""
            if last_role != "tool":
                tool_call = self._mock_tool_call(req)
            text = "" if tool_call is not None else "已根据查询结果为您处理，请稍候。（mock）"
        else:
            text = self._render(req)
        prompt_tokens = sum(len(m.content) // 3 or 1 for m in req.messages)
        completion_tokens = len(text) // 3 or 1
        return ChatResponse(
            content=text,
            usage=Usage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
            model="mock-1",
            provider=self.name,
            finish_reason="tool_calls" if tool_call is not None else "stop",
            tool_calls=[tool_call] if tool_call is not None else [],
        )

    def _mock_tool_call(self, req: ChatRequest) -> ToolCall | None:
        """确定性工具调用：取首个工具，按 JSON Schema 的 required 字段填最小合法参数。"""
        tools = req.tools or []
        if not tools:
            return None
        fn = tools[0].get("function") or {}
        name = str(fn.get("name") or "")
        if not name:
            return None
        schema = fn.get("parameters") or {}
        props = schema.get("properties") or {}
        required = schema.get("required") or []
        last_user = next((m.content for m in reversed(req.messages) if m.role == "user"), "")
        args: dict[str, object] = {}
        for key in required:
            spec = props.get(key) or {}
            typ = spec.get("type", "string")
            if typ == "integer":
                args[key] = 2
            elif typ == "number":
                args[key] = 1.0
            elif typ == "boolean":
                args[key] = True
            else:
                args[key] = last_user[:30] or "测试"
        return ToolCall(id="call_mock_1", name=name, arguments=json.dumps(args, ensure_ascii=False))

    async def chat_stream(self, req: ChatRequest) -> AsyncIterator[str]:
        yield self._render(req)

    async def embed(self, req: EmbedRequest) -> EmbedResponse:
        vectors = [self._vec(t) for t in req.texts]
        return EmbedResponse(vectors=vectors, model="mock-embed", usage_tokens=sum(len(t) // 3 for t in req.texts))

    async def health(self) -> bool:
        return True

    def _render(self, req: ChatRequest) -> str:
        last_user = next((m.content for m in reversed(req.messages) if m.role == "user"), "")
        # 意图分类场景：模拟真实模型遵守 system 提示输出严格 JSON（E2E 发现原实现
        # 回纯文本导致意图识别永远降级 consult）
        system = next((m.content for m in req.messages if m.role == "system"), "")
        if "意图分类器" in system:
            return '{"intent":"consult","confidence":0.9,"reason":"mock 分类"}'
        # 模拟"知识库约束"输出：不含任何敏感承诺
        return f"已收到您的问题「{last_user[:40]}」，已为您查询门店信息，将尽快回复。（mock）"

    def _vec(self, text: str, dim: int = 64) -> list[float]:
        """确定性伪向量：词频哈希投影，仅供检索链路联调。"""
        vec = [0.0] * dim
        for tok in re.findall(r"[\u4e00-\u9fff]|([a-zA-Z]+)", text):
            h = int(hashlib.sha256((tok or "x").encode()).hexdigest(), 16)
            vec[h % dim] += 1.0
        norm = sum(v * v for v in vec) ** 0.5 or 1.0
        return [round(v / norm, 6) for v in vec]


def get_provider(name: str) -> LLMProvider:
    """按名称取 provider；仅显式 enable_mock_llm=true 时允许 mock。

    生产未开 mock 开关时，缺 API Key、provider 未注册或模型映射到 mock 一律抛
    CONFIG_ERROR，交由网关推进降级链，严禁静默把带「（mock）」的测试文本发给顾客。
    """
    if name == "mock":
        if _settings.enable_mock_llm:
            return MockProvider()
        raise ProviderError(name, ProviderErrorCode.CONFIG_ERROR, "非 mock 模式禁止使用 MockProvider")
    if _settings.enable_mock_llm:
        return MockProvider()
    profile = PROVIDER_PROFILES.get(name)
    if profile is None or not profile.api_key:
        raise ProviderError(
            name, ProviderErrorCode.CONFIG_ERROR, f"供应商 {name} 未配置 API Key 或未注册，禁止回退 Mock"
        )
    if profile.protocol == "anthropic":
        return AnthropicCompatProvider(profile)
    return OpenAICompatProvider(profile)


def get_embed_provider() -> LLMProvider:
    if _settings.enable_mock_llm:
        return MockProvider()
    return OpenAICompatProvider(EMBED_PROVIDER)


__all__ = [
    "PROVIDER_PROFILES",
    "MockProvider",
    "ProviderError",
    "ProviderErrorCode",
    "get_embed_provider",
    "get_provider",
]
