"""配额水位与计量单元测试（Q1-Q6，spec 06 §1.4）。"""

from __future__ import annotations

import pytest
from app.models.quota import QuotaUsage
from app.service.quota_svc import PLAN_QUOTA, QuotaService
from sqlalchemy import select


@pytest.mark.asyncio
async def test_q_level_boundaries(monkeypatch):  # type: ignore[no-untyped-def]
    """Q2：80% 预警 / 90% 降级 / 100% 限流边界。"""
    svc = QuotaService()

    async def fake_usage(tenant_id, store_id):
        return (used, 100_000)

    svc.get_usage = fake_usage  # type: ignore[method-assign]
    for used, expected in [  # noqa: B007 - used 在闭包 fake_usage 中引用
        (50_000, "ok"),
        (80_000, "warn"),
        (90_000, "degraded"),
        (100_000, "limited"),
        (120_000, "limited"),
    ]:
        assert await svc.get_level(1, 1, "customer_chat") == expected


@pytest.mark.asyncio
async def test_q_zero_quota_is_limited(monkeypatch):  # type: ignore[no-untyped-def]
    svc = QuotaService()

    async def fake_usage(tenant_id, store_id):
        return (0, 0)

    svc.get_usage = fake_usage  # type: ignore[method-assign]
    assert await svc.get_level(1, 1, "customer_chat") == "limited"


def test_q_plan_quota_values():
    """套餐配额口径（方案 9.2）。"""
    assert PLAN_QUOTA["basic"] == 80_000
    assert PLAN_QUOTA["standard"] == 250_000
    assert PLAN_QUOTA["pro"] == 600_000


@pytest.mark.asyncio
async def test_q5_no_cross_tenant(db_session, tenants):
    """Q5：不同租户/门店的配额行互不串号。"""
    from app.models.quota import QuotaUsage
    from sqlalchemy import select

    svc = QuotaService()
    t1, t2, s1, s2 = tenants["t1"], tenants["t2"], tenants["s1"], tenants["s2"]
    await svc.record(
        tenant_id=t1.id, store_id=s1.id, scene="customer_chat", provider="glm", model="glm-4.5-flash",
        prompt_tokens=100, completion_tokens=50, cache_hit=False, cost_yuan=0, latency_ms=10, status="ok",
    )
    rows = (await db_session.execute(select(QuotaUsage))).scalars().all()
    by = {(r.tenant_id, r.store_id): r.tokens_used for r in rows}
    assert by[(t1.id, s1.id)] == 150
    assert (t2.id, s2.id) not in by


@pytest.mark.asyncio
async def test_q6_cache_hit_recorded(db_session, tenants):
    """Q6：缓存命中计入 cache_hits。"""
    from app.models.quota import QuotaUsage
    from sqlalchemy import select

    svc = QuotaService()
    t1, s1 = tenants["t1"], tenants["s1"]
    await svc.record(
        tenant_id=t1.id, store_id=s1.id, scene="review_reply", provider="qwen", model="qwen-flash",
        prompt_tokens=10, completion_tokens=5, cache_hit=True, cost_yuan=0.1, latency_ms=2, status="cache_hit",
    )
    row = (
        await db_session.execute(
            select(QuotaUsage).where(QuotaUsage.tenant_id == t1.id, QuotaUsage.store_id == s1.id)
        )
    ).scalar_one()
    assert row.cache_hits == 1


# ---- Q4：配额重置任务（spec 06 §1.4：重置幂等、不误伤进行中会话）----


@pytest.mark.asyncio
async def test_q4_quota_reset_idempotent(db_session, tenants, redis_mock):  # type: ignore[no-untyped-def]
    """Q4：重置任务对超配额门店写告警，重复执行不重复告警。"""
    from datetime import UTC, datetime

    from app.models.audit import Alert
    from app.tasks.jobs.quota_reset import run_quota_reset

    t1, s1 = tenants["t1"], tenants["s1"]
    now = datetime.now(UTC)
    db_session.add(
        QuotaUsage(
            tenant_id=t1.id, store_id=s1.id,
            period_year=now.year, period_month=now.month,
            tokens_used=999_999, turns_used=10,
        )
    )
    await db_session.commit()

    r1 = await run_quota_reset()
    assert r1["over_quota_alerts"] == 1
    # 幂等：重跑不再重复写 quota_over 告警
    r2 = await run_quota_reset()
    assert r2["over_quota_alerts"] == 0

    alerts = (
        await db_session.execute(
            select(Alert).where(Alert.store_id == s1.id, Alert.alert_type == "quota_over")
        )
    ).scalars().all()
    assert len(alerts) == 1
    assert alerts[0].status == "open"


@pytest.mark.asyncio
async def test_q4_quota_reset_clears_rate_limit_keys(db_session, tenants, redis_mock):  # type: ignore[no-untyped-def]
    """Q4：重置任务清理 Redis 限流计数（ra:rl:*），不影响其他键。"""
    from app.tasks.jobs.quota_reset import run_quota_reset

    await redis_mock.set("ra:rl:customer:1", "1")
    await redis_mock.set("ra:other", "1")
    result = await run_quota_reset()
    assert result["rl_keys_deleted"] == 1
    assert await redis_mock.get("ra:rl:customer:1") is None
    assert await redis_mock.get("ra:other") == "1"


@pytest.mark.asyncio
async def test_q4_quota_reset_no_false_alarm(db_session, tenants, redis_mock):  # type: ignore[no-untyped-def]
    """Q4：未超配额门店不产生告警（不误伤）。"""
    from datetime import UTC, datetime

    from app.tasks.jobs.quota_reset import run_quota_reset

    t1, s1 = tenants["t1"], tenants["s1"]
    now = datetime.now(UTC)
    db_session.add(
        QuotaUsage(
            tenant_id=t1.id, store_id=s1.id,
            period_year=now.year, period_month=now.month,
            tokens_used=1_000, turns_used=5,
        )
    )
    await db_session.commit()
    result = await run_quota_reset()
    assert result["over_quota_alerts"] == 0
