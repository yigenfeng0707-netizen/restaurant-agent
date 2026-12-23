"""Redis 客户端单例：缓存/队列/限流/会话状态共用（方案 第四章技术选型）。"""

from __future__ import annotations

from redis.asyncio import Redis

from app.config import get_settings

settings = get_settings()

_redis: Redis | None = None


def get_redis() -> Redis:
    global _redis
    if _redis is None:
        # socket_timeout 必须大于队列 BLOCK_MS（5s），否则 XREADGROUP 长轮询每次空转超时
        _redis = Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=10.0)
    return _redis


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None
