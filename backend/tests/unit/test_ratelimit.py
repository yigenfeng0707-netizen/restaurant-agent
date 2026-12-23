"""限流单元测试（spec 06 Q1 滑动窗口 429 + C5 编排层轮次限流）。"""

from __future__ import annotations

import time

import pytest
from app.core.ratelimit import RateLimiter, SlidingWindowLimiter

# ---- Q1：滑动窗口限流器 ----


@pytest.mark.asyncio
async def test_q1_sliding_window_allows_within_limit(redis_mock):  # type: ignore[no-untyped-def]
    """窗口内 N 条全部放行。"""
    sw = SlidingWindowLimiter(redis_mock)
    for _ in range(20):
        assert await sw.hit("sw:t1", 20, 60) is True


@pytest.mark.asyncio
async def test_q1_sliding_window_blocks_and_retry_after(redis_mock):  # type: ignore[no-untyped-def]
    """第 N+1 条拒绝，Retry-After 落在窗口内。"""
    sw = SlidingWindowLimiter(redis_mock)
    for _ in range(3):
        await sw.hit("sw:t2", 3, 60)
    assert await sw.hit("sw:t2", 3, 60) is False
    retry = await sw.retry_after("sw:t2", 60)
    assert 1 <= retry <= 60


@pytest.mark.asyncio
async def test_q1_sliding_window_expires_old_entries(redis_mock):  # type: ignore[no-untyped-def]
    """滑窗特性：过期条目被清除，不因窗口边界切换产生双倍计数。"""
    sw = SlidingWindowLimiter(redis_mock)
    now = time.time()
    # 手造两条 90 秒前的旧记录（已出 60s 窗口）
    await redis_mock.zadd("sw:t3", {"a:1": now - 90, "a:2": now - 90})
    assert await sw.hit("sw:t3", 1, 60) is True


@pytest.mark.asyncio
async def test_q1_webhook_429_with_retry_after(redis_mock, monkeypatch):  # type: ignore[no-untyped-def]
    """Q1：webhook 顾客滑窗超限返回 429 且 Retry-After 头正确。"""
    from app.api.routers.webhook.ratelimit import check_callback_rate_limit
    from app.config import get_settings

    limit = get_settings().webhook_msg_limit_per_customer
    for _ in range(limit):
        assert await check_callback_rate_limit(1, 1, "openid_test") is None
    resp = await check_callback_rate_limit(1, 1, "openid_test")
    assert resp is not None
    assert resp.status_code == 429
    assert "Retry-After" in resp.headers
    assert int(resp.headers["Retry-After"]) >= 1
    # 另一顾客不受影响（按顾客隔离）
    assert await check_callback_rate_limit(1, 1, "openid_other") is None


@pytest.mark.asyncio
async def test_q1_webhook_redis_failure_fail_open(monkeypatch):  # type: ignore[no-untyped-def]
    """Redis 故障时 webhook 限流 fail-open（不阻断正常回调）。"""

    class _BrokenRedis:
        async def zadd(self, *a, **kw):  # type: ignore[no-untyped-def]
            raise ConnectionError("redis down")

        zremrangebyscore = zcard = expire = zadd

    from app.api.routers.webhook.ratelimit import check_callback_rate_limit

    monkeypatch.setattr("app.core.redis._redis", _BrokenRedis())
    assert await check_callback_rate_limit(1, 1, "openid_x") is None


# ---- C5：编排层轮次限流 ----


@pytest.mark.asyncio
async def test_c5_customer_session_burst(redis_mock, monkeypatch):  # type: ignore[no-untyped-def]
    """同一顾客 10 分钟超 30 轮：第 31 条被编排层限流（fail-open 计数路径先验证计数器）。"""
    limiter = RateLimiter(redis_mock)
    for _ in range(30):
        await limiter.check_customer_session(1, "hash_a")
    from app.core.exceptions import RateLimitedError

    with pytest.raises(RateLimitedError):
        await limiter.check_customer_session(1, "hash_a")
    # 另一顾客不受影响
    await limiter.check_customer_session(1, "hash_b")


@pytest.mark.asyncio
async def test_c5_store_daily_turn_limit(redis_mock, monkeypatch):  # type: ignore[no-untyped-def]
    """单店单日 500 轮：前 500 条放行，第 501 条限流。"""
    limiter = RateLimiter(redis_mock)
    for _ in range(500):
        await limiter.check_store_daily_turn(1)
    from app.core.exceptions import RateLimitedError

    with pytest.raises(RateLimitedError):
        await limiter.check_store_daily_turn(1)
    # 另一店不受影响
    await limiter.check_store_daily_turn(2)


@pytest.mark.asyncio
async def test_c5_orchestrator_store_limit_reply(redis_mock, monkeypatch):  # type: ignore[no-untyped-def]
    """编排层命中单店日上限：返回限流话术 + 转人工，不调用大模型。"""
    monkeypatch.setattr("app.core.ratelimit.settings.store_daily_turn_limit", 0)
    from app.agent.orchestrator import handle

    out = await handle({
        "msg_id": "m1", "message_id": 0,  # 无 DB 主键：跳过 AgentReply 落库
        "tenant_id": 1, "store_id": 1, "channel": "wechat_mp",
        "customer": {"customer_hash": "hash_x"},
        "content": {"text": "你好"},
        "trace_id": "t1",
    })
    assert out["rate_limited"] == "store_daily_limit"
    assert out["handoff"] is True
    assert out["notify_owner"] is True
    assert out["usage"] == 0
    assert "人工" in out["reply"]


@pytest.mark.asyncio
async def test_c5_orchestrator_customer_burst_reply(redis_mock, monkeypatch):  # type: ignore[no-untyped-def]
    """编排层命中顾客 10 分钟 30 轮：返回限流话术。"""
    monkeypatch.setattr("app.core.ratelimit.settings.customer_session_burst", 0)
    from app.agent.orchestrator import handle

    out = await handle({
        "msg_id": "m2", "message_id": 0,
        "tenant_id": 1, "store_id": 1, "channel": "wechat_mp",
        "customer": {"customer_hash": "hash_y"},
        "content": {"text": "在吗"},
        "trace_id": "t2",
    })
    assert out["rate_limited"] == "customer_burst"
    assert out["handoff"] is True


@pytest.mark.asyncio
async def test_c5_orchestrator_qos_requeue(redis_mock, monkeypatch):  # type: ignore[no-untyped-def]
    """租户咨询 QPS 超限：编排层抛 RateLimitedError 交由队列重投（不回话术）。"""
    monkeypatch.setattr("app.core.ratelimit.settings.tenant_qps_consult", 0)
    from app.agent.orchestrator import handle
    from app.core.exceptions import RateLimitedError

    with pytest.raises(RateLimitedError):
        await handle({
            "msg_id": "m3", "message_id": 0,
            "tenant_id": 1, "store_id": 1, "channel": "wechat_mp",
            "customer": {"customer_hash": "hash_z"},
            "content": {"text": "你好"},
            "trace_id": "t3",
        })


@pytest.mark.asyncio
async def test_c5_check_turn_limits_redis_down_fail_open(monkeypatch):  # type: ignore[no-untyped-def]
    """Redis 完全不可用时编排层限流 fail-open（放行，不阻断顾客消息）。"""

    class _BrokenRedis:
        async def incr(self, *a, **kw):  # type: ignore[no-untyped-def]
            raise ConnectionError("redis down")

        expire = incr

    monkeypatch.setattr("app.core.redis._redis", _BrokenRedis())
    from app.agent.orchestrator import _check_turn_limits

    assert await _check_turn_limits(1, 1, "hash_w") is None
