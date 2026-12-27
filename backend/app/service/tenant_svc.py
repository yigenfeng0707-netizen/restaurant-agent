"""租户/门店服务（spec 01 §2.3 tenant_svc）。"""

from __future__ import annotations

from sqlalchemy import select

from app.db.session import AsyncSessionFactory
from app.models.tenant import Store, Tenant, User
from app.service.audit_svc import write_audit
from app.service.quota_svc import PLAN_QUOTA


async def create_tenant(name: str, plan: str = "basic", contact_name: str | None = None) -> Tenant:
    from app.db.tenant import without_tenant_filter

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            tenant = Tenant(
                name=name,
                plan_type=plan,
                status="active",
                quota_tokens_month=PLAN_QUOTA.get(plan, PLAN_QUOTA["basic"]),
                max_stores={"basic": 1, "standard": 5, "pro": 20}.get(plan, 1),
                contact_name=contact_name,
            )
            session.add(tenant)
            await session.commit()
            await session.refresh(tenant)
    await write_audit(
        action="data.update", resource="tenant", actor_type="system",
        tenant_id=tenant.id, resource_id=tenant.id, detail={"plan": plan},
    )
    return tenant


async def get_tenant(tenant_id: int) -> Tenant | None:
    from app.db.tenant import without_tenant_filter

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            row = await session.execute(select(Tenant).where(Tenant.id == tenant_id))
            return row.scalar_one_or_none()


async def register_store(
    tenant_id: int, name: str, *, platform: str = "wechat_mp", adapter_steps: dict | None = None
) -> Store:
    """注册门店（单店适配入口；知识库模板克隆见 kb_svc.seed_default_kb）。"""
    async with AsyncSessionFactory() as session:
        store = Store(tenant_id=tenant_id, name=name, status="open")
        session.add(store)
        await session.commit()
        await session.refresh(store)
        return store


async def list_stores(tenant_id: int) -> list[Store]:
    async with AsyncSessionFactory() as session:
        rows = await session.execute(select(Store).where(Store.tenant_id == tenant_id))
        return list(rows.scalars().all())


async def get_store(tenant_id: int, store_id: int) -> Store | None:
    async with AsyncSessionFactory() as session:
        row = await session.execute(
            select(Store).where(Store.tenant_id == tenant_id, Store.id == store_id)
        )
        return row.scalar_one_or_none()


async def find_admin_by_phone(phone_mac: str) -> User | None:
    from app.db.tenant import without_tenant_filter

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            row = await session.execute(select(User).where(User.phone_mac == phone_mac))
            return row.scalar_one_or_none()
