"""计费服务单元测试（B 类计费用例，spec 01 §2.3 / 方案表 15）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from app.service.billing_svc import (
    ADDON_PRICE_PER_1K,
    PLAN_PRICE_MONTH,
    buy_addon,
    create_subscription,
    daily_cost_report,
    get_subscription,
)


@pytest.mark.asyncio
async def test_b_create_subscription(db_session, tenants):  # type: ignore[no-untyped-def]
    """B 类：订阅建立，周期至次月同日，审计留痕。"""
    from app.models.report import Subscription

    t1 = tenants["t1"]
    sub = await create_subscription(t1.id, "standard", 1)
    assert sub.tenant_id == t1.id
    assert sub.plan_type == "standard"
    assert sub.status == "active"
    assert sub.period_end > sub.period_start
    assert sub.auto_renew is True
    # 落库可见
    db = await db_session.get(Subscription, sub.id)
    assert db is not None and db.quantity == 1


@pytest.mark.asyncio
async def test_b_subscription_trial(db_session, tenants):  # type: ignore[no-untyped-def]
    """B 类：试用订阅状态为 trial，查询接口可取回。"""
    t1 = tenants["t1"]
    sub = await create_subscription(t1.id, "basic", 1, trial=True)
    assert sub.status == "trial"
    got = await get_subscription(t1.id)
    assert got is not None and got.id == sub.id


@pytest.mark.asyncio
async def test_b_buy_addon_pricing(db_session, tenants):  # type: ignore[no-untyped-def]
    """B 类：加油包 0.05 元/千 tokens，独立账单不关联订阅（subscription_id 可空）。"""
    from app.models.report import Invoice

    t1 = tenants["t1"]
    inv = await buy_addon(t1.id, 10)  # 10 千 tokens
    assert inv.amount == ADDON_PRICE_PER_1K * Decimal(10)
    assert inv.amount == Decimal("0.50")
    assert inv.subscription_id is None
    assert inv.invoice_no.startswith(f"ADD-{t1.id}-")
    assert inv.issued_at is not None
    assert inv.status == "issued"
    # 落库可查（修复前 subscription_id=0 触发 FK 违规、issued_at 缺失触发 NOT NULL 违规）
    db = await db_session.get(Invoice, inv.id)
    assert db is not None and db.amount == Decimal("0.50")


@pytest.mark.asyncio
async def test_b_daily_cost_report(db_session, tenants):  # type: ignore[no-untyped-def]
    """B 类：日成本报表按门店聚合 tokens / cache_hits / 估算成本。"""
    from app.service.quota_svc import QuotaService

    t1, s1 = tenants["t1"], tenants["s1"]
    svc = QuotaService()
    await svc.record(
        tenant_id=t1.id, store_id=s1.id, scene="customer_chat", provider="glm",
        model="glm-4.5-flash", prompt_tokens=100, completion_tokens=50,
        cache_hit=False, cost_yuan=Decimal("0.01"), latency_ms=10, status="ok",
    )
    await svc.record(
        tenant_id=t1.id, store_id=s1.id, scene="review_reply", provider="qwen",
        model="qwen-flash", prompt_tokens=10, completion_tokens=5,
        cache_hit=True, cost_yuan=Decimal("0.005"), latency_ms=2, status="ok",
    )
    report = await daily_cost_report(t1.id, date.today())
    assert report["date"] == date.today().isoformat()
    assert len(report["items"]) == 1
    item = report["items"][0]
    assert item["store_id"] == s1.id
    assert item["tokens"] == 165  # 150 + 15
    assert item["cache_hits"] == 1
    assert Decimal(item["est_cost"]) == Decimal("0.015")


@pytest.mark.asyncio
async def test_b_daily_cost_report_empty(db_session, tenants):  # type: ignore[no-untyped-def]
    """B 类：无消耗的日期返回空列表。"""
    report = await daily_cost_report(tenants["t1"].id, date.today())
    assert report["items"] == []


def test_b_plan_price_table():
    """B 类：套餐价格口径（方案表 15）。"""
    assert {"basic": Decimal("95"), "standard": Decimal("299"), "pro": Decimal("899")} == PLAN_PRICE_MONTH
