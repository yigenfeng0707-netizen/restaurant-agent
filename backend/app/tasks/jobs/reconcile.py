"""多平台对账（09:00，spec 02 附录 B）。

- 昨日 orders（platform in meituan/douyin）与"平台侧金额"对账；
- 无真实平台接口时 platform_amount 取 orders.raw->>'platform_amount'（拉取时存入）；
- 金额不一致写 reconciliation_diffs(diff_type='amount')；
- 本地缺失平台单号（raw 无 platform_amount）写 diff_type='missing'。
"""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import Date, and_, cast, select

from app.db.session import AsyncSessionFactory
from app.models.report import ReconciliationDiff
from app.models.trade import Order
from app.tasks.jobs.common import iter_active_stores, to_float, validate_date

PLATFORMS: tuple[str, ...] = ("meituan", "douyin", "douyin_wm")
AMOUNT_TOLERANCE = 0.01


async def run_reconcile(date_str: str | None = None) -> dict:
    """多平台对账主入口：返回 {checked, diffs}。"""
    yesterday = validate_date(date_str, date.today() - timedelta(days=1))
    checked = 0
    diffs = 0
    async for _tenant, store in iter_active_stores():
        async with AsyncSessionFactory() as session:
            orders = (
                await session.scalars(
                    select(Order).where(
                        Order.store_id == store.id,
                        Order.platform.in_(PLATFORMS),
                        cast(Order.placed_at, Date) == yesterday,
                    )
                )
            ).all()
            for order in orders:
                checked += 1
                local_amount = round(to_float(order.pay_amount) - to_float(order.refund_amount), 2)
                raw_amount = (order.raw or {}).get("platform_amount")
                if raw_amount is None:
                    platform_amount = 0.0
                    diff_type = "missing"
                else:
                    platform_amount = to_float(raw_amount)
                    diff_type = "amount" if abs(local_amount - platform_amount) > AMOUNT_TOLERANCE else None

                if diff_type is None:
                    continue

                exists = await session.scalar(
                    select(ReconciliationDiff.id).where(
                        and_(
                            ReconciliationDiff.store_id == store.id,
                            ReconciliationDiff.reconcile_date == yesterday,
                            ReconciliationDiff.platform_order_id == order.platform_order_id,
                        )
                    )
                )
                if exists:
                    continue

                session.add(
                    ReconciliationDiff(
                        store_id=store.id,
                        reconcile_date=yesterday,
                        platform=order.platform,
                        order_id=order.id,
                        platform_order_id=order.platform_order_id,
                        local_amount=local_amount,
                        platform_amount=platform_amount,
                        diff_type=diff_type,
                        status="pending",
                    )
                )
                diffs += 1
            await session.commit()

    return {"checked": checked, "diffs": diffs, "rows_affected": checked}
