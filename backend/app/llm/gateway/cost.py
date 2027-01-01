"""模型单价表与成本换算（spec 03 §1.6）。

价格为 2026-11 核实口径（元/千 token，输入/输出）：
缓存命中按原价 15%（CACHE_COST_RATIO）记成本，体现"命中缓存成本近零"。
"""

from __future__ import annotations

from decimal import Decimal

# 模型 → (输入价/千token, 输出价/千token) 元
PRICE_TABLE: dict[str, tuple[Decimal, Decimal]] = {
    "glm-4.5-flash": (Decimal("0.0"), Decimal("0.0")),      # 免费档
    "qwen-flash": (Decimal("0.0"), Decimal("0.0")),         # 免费档（百炼免费额度内）
    "qwen-plus": (Decimal("0.0008"), Decimal("0.002")),
    "deepseek-chat": (Decimal("0.001"), Decimal("0.002")),
    "doubao-lite": (Decimal("0.0003"), Decimal("0.0006")),
    "text-embedding-v3": (Decimal("0.00007"), Decimal("0.0")),
    "mock-1": (Decimal("0.0"), Decimal("0.0")),
}

CACHE_COST_RATIO = Decimal("0.0")  # 本地响应缓存命中不调用上游模型，外部 token 成本为 0


def _model_price(model: str) -> tuple[Decimal, Decimal]:
    from app.config import get_settings

    if model == "scnet-max":
        s = get_settings()
        return (Decimal(str(s.scnet_input_price_per_1k)), Decimal(str(s.scnet_output_price_per_1k)))
    return PRICE_TABLE.get(model, (Decimal("0.0"), Decimal("0.0")))


def estimate_cost_yuan(model: str, prompt_tokens: int, completion_tokens: int, cache_hit: bool = False) -> Decimal:
    price = _model_price(model)
    cost = (Decimal(prompt_tokens) * price[0] + Decimal(completion_tokens) * price[1]) / 1000
    if cache_hit:
        cost = cost * CACHE_COST_RATIO
    return cost.quantize(Decimal("0.000001"))


def estimate_embed_cost_yuan(model: str, tokens: int) -> Decimal:
    price = PRICE_TABLE.get(model, (Decimal("0.0"), Decimal("0.0")))
    return (Decimal(tokens) * price[0] / 1000).quantize(Decimal("0.000001"))
