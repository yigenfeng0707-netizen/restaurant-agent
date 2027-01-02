"""评价回复服务：店长确认后发布到平台，本地留痕并写审计。

- 支持平台：美团、抖音（调用适配器人工确认发布接口，不受自动回复开关限制）；
- 其他渠道（如微信小程序）：仅保存本地回复，返回 published=False 及说明；
- 平台发布失败：保持 pending 状态并抛 ReviewPublishError，供店长重试，避免静默丢回复。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.config import get_settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.trade import Review
from app.platforms.adapters.base import TenantContext
from app.platforms.creds import CredentialVault
from app.platforms.mock import make_adapter
from app.platforms.models import Channel
from app.service.audit_svc import write_audit

logger = get_logger(__name__)
settings = get_settings()

_PLATFORM_CHANNELS: dict[str, Channel] = {
    "美团": Channel.MEITUAN,
    "meituan": Channel.MEITUAN,
    "抖音": Channel.DOUYIN,
    "douyin": Channel.DOUYIN,
}


class ReviewPublishError(RuntimeError):
    """平台发布失败（评价保持 pending，供店长重试）。"""


def _channel_for(platform: str) -> Channel | None:
    key = (platform or "").strip()
    return _PLATFORM_CHANNELS.get(key) or _PLATFORM_CHANNELS.get(key.lower())


async def _publish_to_platform(
    *, tenant_id: int, store_id: int, platform: str, platform_review_id: str, content: str
) -> tuple[bool, str | None, str]:
    """发布评价回复。返回 (published, platform_reply_id, note)。"""
    channel = _channel_for(platform)
    if channel is None:
        return False, None, f"渠道「{platform}」暂不支持接口回复，已保存本地回复"

    adapter = make_adapter(channel)
    cred = None
    if not getattr(adapter, "mock", False):
        try:
            cred = await CredentialVault().get(tenant_id, store_id, channel)
        except Exception:  # 凭证表异常/未配置时不阻断，由适配器给出明确报错
            cred = None
    ctx = TenantContext(
        tenant_id=tenant_id,
        store_id=store_id,
        channel=channel,
        credential=cred,
    )
    try:
        if hasattr(adapter, "publish_review_reply"):
            reply_id = await adapter.publish_review_reply(ctx, platform_review_id, content)
        else:
            reply_id = await adapter.reply_review(ctx, platform_review_id, content)
    except Exception as exc:
        logger.warning(
            "评价回复发布失败",
            tenant_id=tenant_id,
            store_id=store_id,
            channel=channel.value,
            review_id=platform_review_id,
            error=str(exc),
        )
        raise ReviewPublishError(str(exc) or exc.__class__.__name__) from exc
    return True, str(reply_id), f"已发布到{platform}"


async def submit_review_reply(
    review_id: int,
    *,
    tenant_id: int | None,
    action: str,
    content: str,
    actor_id: int | None,
) -> dict:
    """回复或忽略评价。reply 会先尝试发布到平台，成功后才置为 replied。"""
    async with AsyncSessionFactory() as session:
        stmt = select(Review).where(Review.id == review_id)
        if tenant_id is not None:
            stmt = stmt.where(Review.tenant_id == tenant_id)
        review = (await session.execute(stmt)).scalar_one_or_none()
        if review is None:
            raise LookupError("评价不存在")
        snapshot = {
            "tenant_id": review.tenant_id,
            "store_id": review.store_id,
            "platform": review.platform,
            "platform_review_id": review.platform_review_id,
            "reply_status": review.reply_status,
        }

    if action == "ignore":
        async with AsyncSessionFactory() as session:
            stmt = select(Review).where(Review.id == review_id)
            if tenant_id is not None:
                stmt = stmt.where(Review.tenant_id == tenant_id)
            review = (await session.execute(stmt)).scalar_one()
            before = review.reply_status
            review.reply_status = "ignored"
            review.reply_content = None
            await write_audit(
                action="review.ignore",
                resource="review",
                actor_id=actor_id,
                actor_type="user",
                tenant_id=review.tenant_id,
                resource_id=review.id,
                detail={"before": before, "after": "ignored"},
                session=session,
            )
            await session.commit()
        return {
            "id": review_id,
            "reply_status": "ignored",
            "published": False,
            "platform_reply_id": None,
            "note": "已忽略",
        }

    try:
        published, platform_reply_id, note = await _publish_to_platform(
            tenant_id=snapshot["tenant_id"],
            store_id=snapshot["store_id"],
            platform=snapshot["platform"],
            platform_review_id=snapshot["platform_review_id"],
            content=content,
        )
    except ReviewPublishError as exc:
        async with AsyncSessionFactory() as session:
            await write_audit(
                action="review.publish_fail",
                resource="review",
                actor_id=actor_id,
                actor_type="user",
                tenant_id=snapshot["tenant_id"],
                resource_id=review_id,
                detail={"error": str(exc), "platform": snapshot["platform"]},
                session=session,
            )
            await session.commit()
        raise

    async with AsyncSessionFactory() as session:
        stmt = select(Review).where(Review.id == review_id)
        if tenant_id is not None:
            stmt = stmt.where(Review.tenant_id == tenant_id)
        review = (await session.execute(stmt)).scalar_one()
        before = review.reply_status
        review.reply_status = "replied"
        review.reply_content = content
        await write_audit(
            action="review.reply",
            resource="review",
            actor_id=actor_id,
            actor_type="user",
            tenant_id=review.tenant_id,
            resource_id=review.id,
            detail={
                "before": before,
                "after": "replied",
                "published": published,
                "platform_reply_id": platform_reply_id,
                "note": note,
            },
            session=session,
        )
        await session.commit()

    return {
        "id": review_id,
        "reply_status": "replied",
        "published": published,
        "platform_reply_id": platform_reply_id,
        "note": note,
    }


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def review_insights(
    *, tenant_id: int, store_id: int | None = None, days: int = 30
) -> dict[str, Any]:
    """差评回复效果统计：回复率、平台拆分、每日趋势、平均回复时长与最近差评明细。"""
    from app.db.tenant import without_tenant_filter

    days = max(1, min(int(days), 180))
    now = datetime.now(UTC)
    since = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            stmt = select(Review).where(
                Review.tenant_id == tenant_id, Review.synced_at >= since
            )
            if store_id is not None:
                stmt = stmt.where(Review.store_id == store_id)
            rows = (
                await session.execute(stmt.order_by(Review.synced_at.desc()))
            ).scalars().all()

    total = len(rows)
    bad_rows = [r for r in rows if r.is_bad]
    replied_rows = [r for r in rows if r.reply_status == "replied"]
    ignored = sum(1 for r in rows if r.reply_status == "ignored")
    pending = sum(1 for r in rows if r.reply_status == "pending")
    bad_replied = [r for r in bad_rows if r.reply_status == "replied"]
    latencies = [
        (r.updated_at - r.synced_at).total_seconds() / 3600
        for r in replied_rows
        if r.updated_at is not None and r.synced_at is not None and r.updated_at >= r.synced_at
    ]

    daily: dict[str, dict[str, Any]] = {}
    for i in range(days):
        d = (since + timedelta(days=i)).date()
        daily[d.isoformat()] = {
            "date": d.isoformat(),
            "day": d.strftime("%m-%d"),
            "total": 0,
            "bad": 0,
            "replied": 0,
            "bad_replied": 0,
        }
    by_platform: dict[str, dict[str, Any]] = {}
    for r in rows:
        day = r.synced_at.astimezone(UTC).date().isoformat()
        if day in daily:
            daily[day]["total"] += 1
            if r.is_bad:
                daily[day]["bad"] += 1
            if r.reply_status == "replied":
                daily[day]["replied"] += 1
                if r.is_bad:
                    daily[day]["bad_replied"] += 1
        bucket = by_platform.setdefault(
            r.platform,
            {"platform": r.platform, "total": 0, "bad": 0, "replied": 0, "bad_replied": 0},
        )
        bucket["total"] += 1
        if r.is_bad:
            bucket["bad"] += 1
        if r.reply_status == "replied":
            bucket["replied"] += 1
            if r.is_bad:
                bucket["bad_replied"] += 1
    for bucket in by_platform.values():
        bucket["bad_reply_rate"] = (
            round(bucket["bad_replied"] / bucket["bad"], 4) if bucket["bad"] else None
        )

    recent_bad = [
        {
            "id": r.id,
            "store_id": r.store_id,
            "platform": r.platform,
            "rating": r.rating,
            "content": (r.content or "")[:200],
            "reply_status": r.reply_status,
            "reply_content": (r.reply_content or "")[:200] or None,
            "synced_at": _iso(r.synced_at),
            "replied_at": _iso(r.updated_at) if r.reply_status == "replied" else None,
        }
        for r in bad_rows[:10]
    ]
    return {
        "days": days,
        "store_id": store_id,
        "overview": {
            "total": total,
            "bad": len(bad_rows),
            "replied": len(replied_rows),
            "ignored": ignored,
            "pending": pending,
            "bad_replied": len(bad_replied),
            "bad_reply_rate": (
                round(len(bad_replied) / len(bad_rows), 4) if bad_rows else None
            ),
            "reply_rate": round(len(replied_rows) / total, 4) if total else None,
            "avg_rating": round(sum(r.rating for r in rows) / total, 2) if total else None,
            "avg_reply_hours": (
                round(sum(latencies) / len(latencies), 2) if latencies else None
            ),
        },
        "by_platform": sorted(by_platform.values(), key=lambda x: (-x["total"], x["platform"])),
        "daily": list(daily.values()),
        "recent_bad": recent_bad,
    }
