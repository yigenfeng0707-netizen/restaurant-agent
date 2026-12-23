"""效期与证照提醒（08:00，spec 02 附录 B）。

- 扫描 Store.license_expiry 距到期 ≤ 30 天 → alerts(license_expiring)；
- MenuItem.shelf_life_days 与昨日库存：无库存表时跳过，仅统计提示性效期品项数；
- 去重：同 store + alert_type + due_at 的 open alert 已存在则跳过。
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from sqlalchemy import func, select

from app.db.session import AsyncSessionFactory
from app.models.audit import Alert
from app.models.kb import MenuItem
from app.tasks.jobs.common import iter_active_stores

LICENSE_WARN_DAYS = 30


async def run_expiry() -> dict:
    """效期与证照提醒主入口：返回 {license_alerts, shelf_life_items}。"""
    today = date.today()
    license_alerts = 0
    shelf_items = 0
    async for _tenant, store in iter_active_stores():
        expiry = store.license_expiry
        if expiry is not None and 0 <= (expiry - today).days <= LICENSE_WARN_DAYS:
            due_at = datetime.combine(expiry, datetime.min.time(), tzinfo=UTC)
            exists = await _has_open_alert(store.id, "license_expiring", due_at)
            if not exists:
                days = (expiry - today).days
                async with AsyncSessionFactory() as session:
                    session.add(
                        Alert(
                            store_id=store.id,
                            level="critical" if days <= 7 else "warn",
                            alert_type="license_expiring",
                            title=f"证照 {store.license_no or ''} 将于 {expiry.isoformat()} 到期",
                            payload={"license_no": store.license_no, "days_left": days},
                            status="open",
                            due_at=due_at,
                        )
                    )
                    await session.commit()
                license_alerts += 1

        async with AsyncSessionFactory() as session:
            shelf_items += int(
                await session.scalar(
                    select(func.count())
                    .select_from(MenuItem)
                    .where(MenuItem.store_id == store.id, MenuItem.shelf_life_days.is_not(None))
                )
                or 0
            )

    return {
        "license_alerts": license_alerts,
        "shelf_life_items": shelf_items,
        "rows_affected": license_alerts,
    }


async def _has_open_alert(store_id: int, alert_type: str, due_at: datetime) -> bool:
    """同 store+type+due_at 的 open alert 是否已存在（去重）。"""
    async with AsyncSessionFactory() as session:
        row = await session.scalar(
            select(Alert.id).where(
                Alert.store_id == store_id,
                Alert.alert_type == alert_type,
                Alert.due_at == due_at,
                Alert.status == "open",
            )
        )
        return row is not None
