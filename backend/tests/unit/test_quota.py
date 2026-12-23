"""配额水位与计量单元测试（Q1-Q6，spec 06 §1.4）。"""

from __future__ import annotations

import pytest
from app.service.quota_svc import PLAN_QUOTA, QuotaService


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
