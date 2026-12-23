"""webhook 回调统一限流（spec 06 Q1）。

顾客级滑动窗口：同一顾客 `webhook_msg_window_sec` 秒内不得超过
`webhook_msg_limit_per_customer` 条回调（Q1：超限 429 + Retry-After）。
在验签之后执行（非法流量直接 401，不占用限流计数）。

租户咨询 QPS 不在此处生效——「咨询应答 2 QPS/租户」约束的是编排层
LLM 调用速率，由编排层 `_check_turn_limits`实施（命中时抛回队列退避重投）。

返回值：None 表示放行；PlainTextResponse(429) 表示限流，直接回给平台。
"""

from __future__ import annotations

from fastapi.responses import PlainTextResponse

from app.config import get_settings
from app.core.ratelimit import SlidingWindowLimiter
from app.core.redis import get_redis


async def check_callback_rate_limit(
    tenant_id: int,
    store_id: int,
    customer_key: str,
) -> PlainTextResponse | None:
    """平台消息回调的统一限流闸口。

    customer_key 为顾客在该平台的稳定标识（如 openid 或 customer_hash），
    仅内存/Redis 流转，不落库。
    """
    settings = get_settings()
    window = settings.webhook_msg_window_sec
    limit = settings.webhook_msg_limit_per_customer
    key = f"sw:msg:{tenant_id}:{store_id}:{customer_key}"
    sliding = SlidingWindowLimiter(get_redis())
    try:
        allowed = await sliding.hit(key, limit, window)
    except Exception:
        # Redis 故障：fail-open（放行），队列侧仍有配额/降级兜底
        return None
    if not allowed:
        retry = await sliding.retry_after(key, window)
        return PlainTextResponse(
            "rate limited",
            status_code=429,
            headers={"Retry-After": str(max(1, retry))},
        )
    return None
