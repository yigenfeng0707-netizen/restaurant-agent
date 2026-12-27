"""平台运营分析：登录行为 + 顾客画像（只读聚合，不做明细导出）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_platform_perm
from app.db.session import get_db

router = APIRouter(prefix="/admin/analytics", tags=["admin-analytics"])

_PLATFORM_READ = require_platform_perm("platform:dashboard:read")


def _rows(result) -> list[dict[str, Any]]:  # type: ignore[no-untyped-def]
    return [dict(r._mapping) for r in result]


@router.get("/login-behavior", summary="登录行为分析（登录/失败/锁定趋势、来源 IP、活跃账号）")
async def login_behavior(
    days: int = Query(7, ge=1, le=90),
    principal=Depends(_PLATFORM_READ),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    window = f"{int(days)} days"
    params = {"window": window}

    summary = (
        await session.execute(
            text(
                """
                SELECT
                  count(*) FILTER (WHERE action = 'auth.login')        AS logins,
                  count(*) FILTER (WHERE action = 'auth.login_fail')   AS fails,
                  count(*) FILTER (WHERE action = 'auth.login_locked') AS locked,
                  count(*) FILTER (WHERE action = 'auth.password_change') AS password_changes,
                  count(*) FILTER (WHERE action = 'auth.2fa_bind')     AS totp_binds,
                  count(*) FILTER (WHERE action = 'auth.logout')       AS logouts
                FROM audit_logs
                WHERE action LIKE 'auth.%' AND created_at >= now() - (:window)::text::interval
                """
            ),
            params,
        )
    ).one()

    daily = await session.execute(
        text(
            """
            SELECT to_char(date_trunc('day', created_at), 'MM-DD') AS day,
                   count(*) FILTER (WHERE action = 'auth.login')      AS logins,
                   count(*) FILTER (WHERE action = 'auth.login_fail') AS fails
            FROM audit_logs
            WHERE action IN ('auth.login', 'auth.login_fail')
              AND created_at >= now() - (:window)::text::interval
            GROUP BY 1 ORDER BY 1
            """
        ),
        params,
    )

    hourly = await session.execute(
        text(
            """
            SELECT extract(hour FROM created_at)::int AS hour, count(*) AS logins
            FROM audit_logs
            WHERE action = 'auth.login' AND created_at >= now() - (:window)::text::interval
            GROUP BY 1 ORDER BY 1
            """
        ),
        params,
    )

    accounts = await session.execute(
        text(
            """
            SELECT coalesce(u.name, '未知账号') AS name,
                   coalesce(u.phone_mac, '-')   AS phone_mac,
                   count(*) FILTER (WHERE a.action = 'auth.login')      AS logins,
                   count(*) FILTER (WHERE a.action = 'auth.login_fail') AS fails,
                   max(a.created_at) AS last_at
            FROM audit_logs a
            LEFT JOIN users u ON u.id = a.actor_id
            WHERE a.action IN ('auth.login', 'auth.login_fail', 'auth.login_locked')
              AND a.created_at >= now() - (:window)::text::interval
            GROUP BY 1, 2 ORDER BY logins DESC, fails DESC LIMIT 10
            """
        ),
        params,
    )

    ips = await session.execute(
        text(
            """
            SELECT coalesce(host(ip), '-') AS ip, count(*) AS fails
            FROM audit_logs
            WHERE action IN ('auth.login_fail', 'auth.login_locked')
              AND created_at >= now() - (:window)::text::interval
            GROUP BY 1 ORDER BY fails DESC LIMIT 10
            """
        ),
        params,
    )

    recent = await session.execute(
        text(
            """
            SELECT to_char(a.created_at, 'MM-DD HH24:MI:SS') AS at,
                   a.action, coalesce(u.name, a.actor_id::text, '-') AS actor,
                   coalesce(host(a.ip), '-') AS ip,
                   coalesce(a.detail ->> 'reason', '') AS reason
            FROM audit_logs a LEFT JOIN users u ON u.id = a.actor_id
            WHERE a.action LIKE 'auth.%' AND a.created_at >= now() - (:window)::text::interval
            ORDER BY a.created_at DESC LIMIT 20
            """
        ),
        params,
    )

    return {
        "window_days": days,
        "summary": dict(summary._mapping),
        "daily": _rows(daily),
        "hourly": _rows(hourly),
        "accounts": _rows(accounts),
        "ips": _rows(ips),
        "recent": _rows(recent),
    }


@router.get("/customer-profile", summary="顾客画像分析（规模/同意率/标签/频次/渠道/高价值顾客）")
async def customer_profile(
    days: int = Query(30, ge=1, le=365),
    principal=Depends(_PLATFORM_READ),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    window = f"{int(days)} days"
    params = {"window": window}

    overview = (
        await session.execute(
            text(
                """
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE created_at >= now() - (:window)::text::interval) AS new_customers,
                       count(*) FILTER (WHERE consent_at IS NOT NULL)       AS consented,
                       count(*) FILTER (WHERE phone_consent_at IS NOT NULL)  AS phone_consented
                FROM customers WHERE deleted_at IS NULL
                """
            ),
            params,
        )
    ).one()

    tags = await session.execute(
        text(
            """
            SELECT t.tag, count(*) AS cnt
            FROM customers c, jsonb_array_elements_text(c.tags) AS t(tag)
            WHERE c.deleted_at IS NULL
            GROUP BY 1 ORDER BY cnt DESC LIMIT 12
            """
        )
    )

    freq = await session.execute(
        text(
            """
            WITH per_customer AS (
              SELECT customer_id, count(*) AS cnt, sum(pay_amount) AS amount
              FROM orders
              WHERE customer_id IS NOT NULL AND placed_at >= now() - (:window)::text::interval
              GROUP BY 1
            )
            SELECT CASE WHEN cnt = 1 THEN '1 次' WHEN cnt <= 3 THEN '2-3 次'
                        WHEN cnt <= 9 THEN '4-9 次' ELSE '10 次以上' END AS bucket,
                   count(*) AS customers, round(avg(amount), 2) AS avg_amount
            FROM per_customer GROUP BY 1
            ORDER BY min(cnt)
            """
        ),
        params,
    )

    channels = await session.execute(
        text(
            """
            SELECT platform, count(*) AS orders, round(sum(pay_amount), 2) AS amount
            FROM orders WHERE placed_at >= now() - (:window)::text::interval
            GROUP BY 1 ORDER BY orders DESC LIMIT 8
            """
        ),
        params,
    )

    top = await session.execute(
        text(
            """
            SELECT c.id,
                   coalesce(c.nickname, '顾客#' || c.id::text) AS nickname,
                   coalesce(c.tags::text, '[]') AS tags,
                   count(o.id) AS orders,
                   round(coalesce(sum(o.pay_amount), 0), 2) AS amount,
                   to_char(max(o.placed_at), 'MM-DD') AS last_order
            FROM customers c JOIN orders o ON o.customer_id = c.id
            WHERE c.deleted_at IS NULL AND o.placed_at >= now() - (:window)::text::interval
            GROUP BY c.id, c.nickname, c.tags
            ORDER BY amount DESC LIMIT 10
            """
        ),
        params,
    )

    return {
        "window_days": days,
        "overview": dict(overview._mapping),
        "tags": _rows(tags),
        "frequency": _rows(freq),
        "channels": _rows(channels),
        "top_customers": _rows(top),
    }
