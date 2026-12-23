"""计费服务（spec 01 §2.3 billing_svc；方案表 15 加油包 0.05 元/千 tokens）。"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import AsyncSessionFactory
from app.models.report import Invoice, Subscription
from app.service.audit_svc import write_audit
from app.service.quota_svc import PLAN_QUOTA

PLAN_PRICE_MONTH = {"basic": Decimal("95"), "standard": Decimal("299"), "pro": Decimal("899")}
ADDON_PRICE_PER_1K = Decimal("0.05")


async def create_subscription(tenant_id: int, plan: str, quantity: int = 1, *, trial: bool = False) -> Subscription:
    from calendar import monthrange

    today = date.today()
    # 月付：周期至次月同日
    nm_year = today.year if today.month < 12 else today.year + 1
    nm_month = (today.month % 12) + 1
    period_end = date(nm_year, nm_month, min(today.day, monthrange(nm_year, nm_month)[1]))
    async with AsyncSessionFactory() as session:
        sub = Subscription(
            tenant_id=tenant_id,
            plan_type=plan,
            quantity=quantity,
            status="trial" if trial else "active",
            period_start=today,
            period_end=period_end,
            auto_renew=True,
        )
        session.add(sub)
        await session.commit()
        await session.refresh(sub)
        await write_audit(
            action="data.update", resource="subscription", actor_type="system",
            tenant_id=tenant_id, resource_id=sub.id, detail={"plan": plan, "quantity": quantity},
        )
        return sub


async def buy_addon(tenant_id: int, tokens_k: int) -> Invoice:
    """购买加油包（0.05 元/千 tokens）。"""
    async with AsyncSessionFactory() as session:
        amount = ADDON_PRICE_PER_1K * Decimal(tokens_k)
        inv = Invoice(
            tenant_id=tenant_id,
            subscription_id=0,  # 加油包独立账单，无订阅关联
            invoice_no=f"ADD-{tenant_id}-{date.today().strftime('%Y%m%d')}-{tokens_k}K",
            period_start=date.today(),
            period_end=date.today(),
            amount=amount,
            status="issued",
        )
        session.add(inv)
        await session.commit()
        await session.refresh(inv)
        await write_audit(
            action="data.update", resource="invoice", actor_type="system",
            tenant_id=tenant_id, resource_id=inv.id, detail={"tokens_k": tokens_k},
        )
        return inv


async def get_subscription(tenant_id: int) -> Subscription | None:
    async with AsyncSessionFactory() as session:
        row = await session.execute(
            select(Subscription)
            .where(Subscription.tenant_id == tenant_id, Subscription.status.in_(["trial", "active"]))
            .order_by(Subscription.id.desc())
            .limit(1)
        )
        return row.scalar_one_or_none()


async def daily_cost_report(tenant_id: int, d: date) -> dict:
    """日粒度成本报表（方案 9.2：网关向管理后台输出）。"""
    from app.models.quota import QuotaUsageDaily

    async with AsyncSessionFactory() as session:
        rows = await session.execute(
            select(QuotaUsageDaily).where(
                QuotaUsageDaily.tenant_id == tenant_id, QuotaUsageDaily.stat_date == d
            )
        )
        items = [
            {
                "store_id": r.store_id,
                "tokens": r.tokens_used,
                "turns": r.turns_used,
                "cache_hits": r.cache_hits,
                "est_cost": str(r.est_cost),
            }
            for r in rows.scalars().all()
        ]
        return {"date": d.isoformat(), "items": items}
