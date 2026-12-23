"""提示级缓存（spec 03 §1.7）。

cache_key = sha256(scene:tenant:store:sha256(prompt_rendered):kbv{version})[:40]
- 知识库版本进入 key：店主更新菜单/话术后版本号 +1，旧缓存自然失效。
- 仅缓存确定性输出（temperature=0）；负缓存护栏结论 5 分钟。
"""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from app.core.redis import get_redis


def build_cache_key(
    scene: str,
    tenant_id: int,
    store_id: int,
    messages: list[dict],
    kb_version: int | None = None,
) -> str:
    rendered = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    inner = hashlib.sha256(rendered.encode("utf-8")).hexdigest()
    raw = f"{scene}:{tenant_id}:{store_id}:{inner}:kbv{kb_version or 0}"
    return "llm:cache:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:40]


class ResponseCache:
    """Redis 缓存：value 为 {content, model, usage, created_at}。"""

    async def get(self, key: str) -> dict[str, Any] | None:
        redis = get_redis()
        raw = await redis.get(key)
        if raw is None:
            return None
        try:
            value = json.loads(raw)
            value.setdefault("from_cache", True)
            return value
        except json.JSONDecodeError:
            await redis.delete(key)
            return None

    async def set(self, key: str, value: dict[str, Any], ttl_sec: int,
                  tenant_id: int | None = None, store_id: int | None = None) -> None:
        if ttl_sec <= 0:
            return
        redis = get_redis()
        payload = json.dumps({**value, "created_at": time.time()}, ensure_ascii=False)
        await redis.set(key, payload, ex=ttl_sec)
        # 评审 P1：维护租户/门店级索引，invalidate_store 才能按店清理而非清空全局
        if tenant_id is not None and store_id is not None:
            idx = f"llm:cache:idx:{tenant_id}:{store_id}"
            await redis.sadd(idx, key)
            await redis.expire(idx, max(ttl_sec, 3600))

    async def invalidate_store(self, tenant_id: int, store_id: int) -> None:
        """按门店失效（知识库版本升级时兜底；正常依赖 key 内版本号自动失效）。"""
        redis = get_redis()
        idx = f"llm:cache:idx:{tenant_id}:{store_id}"
        keys = await redis.smembers(idx)
        if keys:
            await redis.delete(*keys)
        await redis.delete(idx)


response_cache = ResponseCache()
