"""监控告警事件闭环服务（阶段 4 增强）：告警落库、去重计数、确认、恢复、列表。

复用 `alerts` 表：
- tenant_id=0 表示平台级运维/质量告警（HTTP 错误率、任务失败、满意度、护栏拦截率、队列积压等）；
- 业务告警（证照到期、配额超限等）仍由各自任务写入并归属门店租户；
- 同一 (tenant_id, alert_type) 的 open/ack 记录视为同一条活跃告警：重复触发累加 count 并刷新详情，
  已确认（ack）后再次触发会重新打开（open）；指标恢复时由监控评估自动置为 resolved 并推送恢复通知。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from app.config import get_settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.db.tenant import without_tenant_filter
from app.models.audit import Alert, AlertSetting

logger = get_logger("app.service.alert_svc")

_LEVEL_MAP = {
    "严重": "critical",
    "警告": "warn",
    "提示": "info",
    "info": "info",
    "warn": "warn",
    "critical": "critical",
}
ACTIVE_STATUSES = ("open", "ack")
SETTINGS_KEY = "global"
DEFAULT_CHANNELS: dict[str, bool] = {
    "wecom_enabled": True,
    "feishu_enabled": True,
    "webhook_enabled": True,
}
THRESHOLD_LIMITS: dict[str, tuple[float, float]] = {
    "satisfaction_min_samples": (1, 1000),
    "satisfaction_min_rate": (0, 1),
    "guardrail_block_min_samples": (1, 10000),
    "guardrail_block_rate": (0, 1),
    "queue_backlog_threshold": (1, 100000),
}


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _to_dict(row: Alert) -> dict[str, Any]:
    """告警行 → 接口/审计友好的字典（payload 内字段展开）。"""
    payload = row.payload or {}
    return {
        "id": row.id,
        "tenant_id": row.tenant_id,
        "store_id": row.store_id,
        "alert_type": row.alert_type,
        "level": row.level,
        "title": row.title,
        "status": row.status,
        "detail": str(payload.get("detail") or ""),
        "source": str(payload.get("source") or ""),
        "dedup_key": str(payload.get("dedup_key") or row.alert_type),
        "count": int(payload.get("count") or 1),
        "first_fired_at": payload.get("first_fired_at") or _iso(row.created_at),
        "last_fired_at": payload.get("last_fired_at") or _iso(row.updated_at),
        "acked_by": payload.get("acked_by"),
        "acked_at": payload.get("acked_at"),
        "resolved_at": _iso(row.resolved_at),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


async def fire_alert(
    *,
    alert_type: str,
    level: str,
    title: str,
    detail: str = "",
    source: str = "monitor",
    dedup_key: str = "",
    tenant_id: int = 0,
    store_id: int | None = None,
) -> dict[str, Any]:
    """记录/刷新一条活跃告警：已有 open/ack 记录则累加计数并刷新详情，否则新建 open 记录。"""
    db_level = _LEVEL_MAP.get(level, "warn")
    now = datetime.now(UTC)
    now_iso = now.isoformat()
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            row = (
                await session.execute(
                    select(Alert)
                    .where(
                        Alert.tenant_id == tenant_id,
                        Alert.alert_type == alert_type,
                        Alert.status.in_(ACTIVE_STATUSES),
                    )
                    .order_by(Alert.id.desc())
                    .limit(1)
                )
            ).scalars().first()
            if row is None:
                payload = {
                    "detail": detail[:500],
                    "source": source,
                    "dedup_key": dedup_key or alert_type,
                    "count": 1,
                    "first_fired_at": now_iso,
                    "last_fired_at": now_iso,
                }
                row = Alert(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    level=db_level,
                    alert_type=alert_type,
                    title=title[:128],
                    payload=payload,
                    status="open",
                )
                session.add(row)
            else:
                payload = dict(row.payload or {})
                payload["detail"] = detail[:500]
                payload["source"] = source
                payload["dedup_key"] = dedup_key or alert_type
                payload["count"] = int(payload.get("count") or 0) + 1
                payload["last_fired_at"] = now_iso
                row.payload = payload
                row.level = db_level
                row.title = title[:128]
                if row.status == "ack":
                    # 已确认后再次触发：重新打开，要求重新处理
                    row.status = "open"
            await session.commit()
            await session.refresh(row)
            return _to_dict(row)


async def active_alert_types(*, tenant_id: int = 0) -> list[str]:
    """返回当前 open/ack 的告警类型（用于恢复闭环比对）。"""
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            rows = (
                await session.execute(
                    select(Alert.alert_type)
                    .where(
                        Alert.tenant_id == tenant_id,
                        Alert.status.in_(ACTIVE_STATUSES),
                    )
                    .distinct()
                )
            ).scalars().all()
            return sorted(str(x) for x in rows)


async def resolve_alerts(*, alert_type: str, tenant_id: int = 0) -> list[dict[str, Any]]:
    """将指定类型的活跃告警置为 resolved，返回被恢复的告警列表。"""
    now = datetime.now(UTC)
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            rows = (
                await session.execute(
                    select(Alert).where(
                        Alert.tenant_id == tenant_id,
                        Alert.alert_type == alert_type,
                        Alert.status.in_(ACTIVE_STATUSES),
                    )
                )
            ).scalars().all()
            resolved: list[dict[str, Any]] = []
            for row in rows:
                row.status = "resolved"
                row.resolved_at = now
                resolved.append(_to_dict(row))
            await session.commit()
            return resolved


async def ack_alert(
    alert_id: int, *, actor_id: int | None = None, tenant_id: int | None = None
) -> dict[str, Any] | None:
    """确认一条告警（open → ack）；tenant_id 非空时禁止跨租户操作（平台告警 tenant_id=0 允许）。"""
    now_iso = datetime.now(UTC).isoformat()
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            row = (
                await session.execute(select(Alert).where(Alert.id == alert_id))
            ).scalars().first()
            if row is None:
                return None
            if tenant_id is not None and row.tenant_id not in (0, tenant_id):
                return None
            if row.status == "open":
                row.status = "ack"
                payload = dict(row.payload or {})
                payload["acked_by"] = actor_id
                payload["acked_at"] = now_iso
                row.payload = payload
                await session.commit()
                await session.refresh(row)
            return _to_dict(row)


async def list_alerts(
    *,
    tenant_id: int | None = None,
    status: str | None = None,
    alert_type: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """告警列表 + 状态计数；tenant_id 非空时包含平台级(0)与本租户告警。"""
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            stmt = select(Alert)
            count_stmt = select(Alert.status, func.count()).select_from(Alert)
            if tenant_id is not None:
                stmt = stmt.where(Alert.tenant_id.in_((0, tenant_id)))
                count_stmt = count_stmt.where(Alert.tenant_id.in_((0, tenant_id)))
            if status in ("open", "ack", "resolved"):
                stmt = stmt.where(Alert.status == status)
            if alert_type:
                stmt = stmt.where(Alert.alert_type == alert_type)
                count_stmt = count_stmt.where(Alert.alert_type == alert_type)
            rows = (
                await session.execute(
                    stmt.order_by(Alert.updated_at.desc(), Alert.id.desc())
                    .limit(limit)
                    .offset(max(0, offset))
                )
            ).scalars().all()
            counts = {"open": 0, "ack": 0, "resolved": 0}
            for st, cnt in (await session.execute(count_stmt.group_by(Alert.status))).all():
                if st in counts:
                    counts[st] = int(cnt)
            return {
                "items": [_to_dict(r) for r in rows],
                "counts": counts,
                "total": sum(counts.values()),
                "offset": max(0, offset),
                "limit": limit,
            }


# ---- 告警配置（阈值 / 通知渠道 / 静默窗口） ----


def _env_thresholds() -> dict[str, Any]:
    """环境变量默认阈值（DB 未配置时使用，也作为前端展示的默认值）。"""
    s = get_settings()
    return {
        "satisfaction_min_samples": int(s.alert_satisfaction_min_samples),
        "satisfaction_min_rate": float(s.alert_satisfaction_min_rate),
        "guardrail_block_min_samples": int(s.alert_guardrail_block_min_samples),
        "guardrail_block_rate": float(s.alert_guardrail_block_rate),
        "queue_backlog_threshold": int(s.alert_queue_backlog_threshold),
    }


def _normalize_thresholds(raw: dict[str, Any]) -> dict[str, Any]:
    """校验并归一化阈值；非法值抛 ValueError。"""
    out: dict[str, Any] = {}
    for key, value in raw.items():
        if key not in THRESHOLD_LIMITS:
            raise ValueError(f"未知阈值项：{key}")
        lo, hi = THRESHOLD_LIMITS[key]
        try:
            num = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"阈值 {key} 需为数字") from exc
        if num < lo or num > hi:
            raise ValueError(f"阈值 {key} 超出范围 [{lo:g}, {hi:g}]")
        if key.endswith("_samples") or key.endswith("_threshold"):
            out[key] = int(num)
        else:
            out[key] = round(num, 4)
    return out


def _normalize_channels(raw: dict[str, Any]) -> dict[str, bool]:
    out: dict[str, bool] = {}
    for key, value in raw.items():
        if key not in DEFAULT_CHANNELS:
            raise ValueError(f"未知通知渠道：{key}")
        out[key] = bool(value)
    return out


async def get_alert_settings() -> dict[str, Any]:
    """读取告警配置（DB 覆盖 env 默认值）；DB 不可用时降级为 env 默认值。"""
    thresholds = _env_thresholds()
    channels = dict(DEFAULT_CHANNELS)
    row: AlertSetting | None = None
    try:
        with without_tenant_filter():
            async with AsyncSessionFactory() as session:
                row = (
                    await session.execute(
                        select(AlertSetting).where(AlertSetting.scope_key == SETTINGS_KEY)
                    )
                ).scalars().first()
    except Exception as exc:  # 配置读取失败不得影响告警主流程
        logger.warning("告警配置读取失败，使用环境默认值", error=str(exc))
    mute_until: datetime | None = None
    mute_reason = ""
    if row is not None:
        for key, value in (row.thresholds or {}).items():
            if key in thresholds:
                thresholds[key] = value
        for key, value in (row.channels or {}).items():
            if key in channels:
                channels[key] = bool(value)
        mute_until = row.mute_until
        mute_reason = row.mute_reason or ""
    now = datetime.now(UTC)
    muted = bool(mute_until is not None and mute_until > now)
    return {
        "thresholds": thresholds,
        "channels": channels,
        "mute_until": _iso(mute_until),
        "mute_reason": mute_reason,
        "muted": muted,
        "updated_at": _iso(row.updated_at) if row is not None else None,
        "updated_by": row.updated_by if row is not None else None,
        "defaults": {"thresholds": _env_thresholds(), "channels": dict(DEFAULT_CHANNELS)},
    }


async def save_alert_settings(
    *,
    thresholds: dict[str, Any] | None = None,
    channels: dict[str, Any] | None = None,
    actor_id: int | None = None,
) -> dict[str, Any]:
    """保存阈值/渠道覆盖（只更新传入项，其余保持）；返回最新配置。"""
    th = _normalize_thresholds(thresholds or {})
    ch = _normalize_channels(channels or {})
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            row = (
                await session.execute(
                    select(AlertSetting).where(AlertSetting.scope_key == SETTINGS_KEY)
                )
            ).scalars().first()
            if row is None:
                row = AlertSetting(
                    scope_key=SETTINGS_KEY,
                    thresholds={},
                    channels={},
                    mute_reason="",
                )
                session.add(row)
            if th:
                row.thresholds = {**(row.thresholds or {}), **th}
            if ch:
                row.channels = {**(row.channels or {}), **ch}
            row.updated_by = actor_id
            await session.commit()
    return await get_alert_settings()


async def mute_alerts(
    *, until: datetime, reason: str = "", actor_id: int | None = None
) -> dict[str, Any]:
    """设置静默/维护窗口：期间告警仍落库计数，但不推送渠道通知。"""
    if until.tzinfo is None:
        until = until.replace(tzinfo=UTC)
    if until <= datetime.now(UTC):
        raise ValueError("静默截止时间必须晚于当前时间")
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            row = (
                await session.execute(
                    select(AlertSetting).where(AlertSetting.scope_key == SETTINGS_KEY)
                )
            ).scalars().first()
            if row is None:
                row = AlertSetting(
                    scope_key=SETTINGS_KEY,
                    thresholds={},
                    channels={},
                    mute_reason="",
                )
                session.add(row)
            row.mute_until = until
            row.mute_reason = reason[:200]
            row.updated_by = actor_id
            await session.commit()
    return await get_alert_settings()


async def unmute_alerts(*, actor_id: int | None = None) -> dict[str, Any]:
    """解除静默窗口。"""
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            row = (
                await session.execute(
                    select(AlertSetting).where(AlertSetting.scope_key == SETTINGS_KEY)
                )
            ).scalars().first()
            if row is not None:
                row.mute_until = None
                row.mute_reason = ""
                row.updated_by = actor_id
                await session.commit()
    return await get_alert_settings()


async def alert_stats(*, tenant_id: int | None = None, days: int = 14) -> dict[str, Any]:
    """近 N 天告警趋势：每日新增/恢复数量 + 按类型汇总（用于告警中心趋势图）。"""
    days = max(1, min(int(days), 90))
    now = datetime.now(UTC)
    since = now - timedelta(days=days - 1)
    since = since.replace(hour=0, minute=0, second=0, microsecond=0)
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            stmt = select(Alert).where(Alert.created_at >= since)
            if tenant_id is not None:
                stmt = stmt.where(Alert.tenant_id.in_((0, tenant_id)))
            rows = (await session.execute(stmt)).scalars().all()

    daily: dict[str, dict[str, Any]] = {}
    for i in range(days):
        d = (since + timedelta(days=i)).date()
        daily[d.isoformat()] = {"date": d.isoformat(), "day": d.strftime("%m-%d"), "fired": 0, "resolved": 0}
    by_type: dict[str, dict[str, int]] = {}
    total_resolved = 0
    for r in rows:
        created_day = r.created_at.astimezone(UTC).date().isoformat()
        if created_day in daily:
            daily[created_day]["fired"] += 1
        if r.resolved_at is not None:
            resolved_day = r.resolved_at.astimezone(UTC).date().isoformat()
            if resolved_day in daily:
                daily[resolved_day]["resolved"] += 1
                total_resolved += 1
        bucket = by_type.setdefault(
            r.alert_type, {"alert_type": r.alert_type, "count": 0, "open": 0, "resolved": 0}
        )
        bucket["count"] += 1
        if r.status in ACTIVE_STATUSES:
            bucket["open"] += 1
        elif r.status == "resolved":
            bucket["resolved"] += 1
    return {
        "days": days,
        "daily": list(daily.values()),
        "by_type": sorted(by_type.values(), key=lambda x: (-x["count"], x["alert_type"])),
        "totals": {"fired": len(rows), "resolved": total_resolved},
    }


__all__ = [
    "ACTIVE_STATUSES",
    "ack_alert",
    "active_alert_types",
    "alert_stats",
    "fire_alert",
    "get_alert_settings",
    "list_alerts",
    "mute_alerts",
    "resolve_alerts",
    "save_alert_settings",
    "unmute_alerts",
]
