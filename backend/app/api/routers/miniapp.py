"""商户小程序后端（spec 01 §4.3）：看板/消息/简报/备货/知识库/转人工。"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import Principal, require_perm
from app.config import get_settings
from app.core.security import create_access_token

router = APIRouter(prefix="/miniapp", tags=["miniapp"])
settings = get_settings()


@router.post("/auth/login", summary="小程序登录（code2session 换发 JWT）")
async def login(body: dict) -> dict:
    """code → openid →（换发）本平台 JWT。session_key 服务端禁止下发。

    评审 A2：仅非生产环境允许 mock openid + 种子租户；生产必须走 code2session
    换取 openid 并映射真实用户（未接入前直接拒绝，防认证绕过）。
    """
    code = body.get("code", "")
    if not code:
        raise HTTPException(400, "缺少 code")
    if settings.is_prod:
        raise HTTPException(501, "生产小程序登录需接入微信 code2session，尚未配置")
    # dev/test：mock openid 与种子租户（降低为 staff 角色，不授予管理权限）
    tenant_id, store_id = 1, 1
    token = create_access_token(
        f"mini:{code[:8]}", claims={"tenant_id": tenant_id, "role": "tenant_staff", "scope": "tenant_miniapp"}
    )
    return {"access_token": token, "merchant_id": tenant_id, "stores": [{"store_id": store_id, "name": "示例门店"}]}


@router.get("/dashboard", summary="门店看板（当日）")
async def dashboard(store_id: int, principal: Annotated[Principal, Depends(require_perm("tenant:read"))], d: date | None = None) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.report import DailyMetric

    # 指标由 01:00 任务聚合「昨日」，缺省取昨日；显式传 d 时按传入日期
    stat_date = d or (date.today() - timedelta(days=1))
    async with AsyncSessionFactory() as session:
        stmt = select(DailyMetric).where(DailyMetric.store_id == store_id, DailyMetric.stat_date == stat_date)
        if principal.tenant_id is not None:
            stmt = stmt.where(DailyMetric.tenant_id == principal.tenant_id)
        m = (await session.execute(stmt)).scalar_one_or_none()
        if m is None and d is None:
            # 跨天后当日尚未聚合：回退到最近一次已生成的指标，避免页面空白
            latest = select(DailyMetric).where(DailyMetric.store_id == store_id)
            if principal.tenant_id is not None:
                latest = latest.where(DailyMetric.tenant_id == principal.tenant_id)
            m = (
                await session.execute(latest.order_by(DailyMetric.stat_date.desc()).limit(1))
            ).scalar_one_or_none()
    if m is None:
        return {"store_id": store_id, "date": stat_date.isoformat(), "note": "当日数据 01:00 聚合后生成"}
    stat_date = m.stat_date
    return {
        "store_id": store_id, "date": stat_date.isoformat(),
        "revenue": str(m.revenue), "order_count": m.order_count,
        "avg_ticket": str(m.avg_ticket) if m.avg_ticket else "0",
        "bad_review_count": m.bad_review_count, "alerts": [],
    }


@router.get("/brief", summary="每日简报（06:30 生成）")
async def brief(store_id: int, principal: Annotated[Principal, Depends(require_perm("tenant:read"))], d: date | None = None) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.report import Briefing

    briefing_date = d or (date.today() - timedelta(days=1))
    async with AsyncSessionFactory() as session:
        stmt = select(Briefing).where(Briefing.store_id == store_id, Briefing.briefing_date == briefing_date)
        if principal.tenant_id is not None:
            stmt = stmt.where(Briefing.tenant_id == principal.tenant_id)
        row = await session.execute(stmt)
        b = row.scalar_one_or_none()
        if b is None and d is None:
            # 跨天后当日简报尚未生成：回退到最近一期
            latest = select(Briefing).where(Briefing.store_id == store_id)
            if principal.tenant_id is not None:
                latest = latest.where(Briefing.tenant_id == principal.tenant_id)
            b = (
                await session.execute(latest.order_by(Briefing.briefing_date.desc()).limit(1))
            ).scalar_one_or_none()
    if b is None:
        return {"store_id": store_id, "date": briefing_date.isoformat(), "note": "简报每日 06:30 生成"}
    return {"store_id": store_id, "date": b.briefing_date.isoformat(), "content": b.content,
            "content_text": b.content_text}


@router.get("/forecast", summary="次日备货建议（15:00 生成）")
async def forecast(store_id: int, principal: Annotated[Principal, Depends(require_perm("tenant:read"))], d: date | None = None) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.report import RestockSuggestion

    suggest_date = d or (date.today() + timedelta(days=1))
    async with AsyncSessionFactory() as session:
        stmt = select(RestockSuggestion).where(
            RestockSuggestion.store_id == store_id, RestockSuggestion.suggest_date == suggest_date
        )
        if principal.tenant_id is not None:
            stmt = stmt.where(RestockSuggestion.tenant_id == principal.tenant_id)
        rows = await session.execute(stmt)
        result = rows.scalars().all()
        if not result and d is None:
            # 跨天后次日建议尚未生成：回退到最近一版
            latest = select(RestockSuggestion).where(RestockSuggestion.store_id == store_id)
            if principal.tenant_id is not None:
                latest = latest.where(RestockSuggestion.tenant_id == principal.tenant_id)
            latest_row = (
                await session.execute(latest.order_by(RestockSuggestion.suggest_date.desc()).limit(1))
            ).scalar_one_or_none()
            if latest_row is not None:
                suggest_date = latest_row.suggest_date
                again = select(RestockSuggestion).where(
                    RestockSuggestion.store_id == store_id,
                    RestockSuggestion.suggest_date == suggest_date,
                )
                if principal.tenant_id is not None:
                    again = again.where(RestockSuggestion.tenant_id == principal.tenant_id)
                result = (await session.execute(again)).scalars().all()
        items = [
            {
                "id": r.id, "item_name": r.item_name,
                "suggest_qty": float(r.suggested_qty),
                "suggest_qty_low": float(r.qty_low) if r.qty_low is not None else None,
                "suggest_qty_high": float(r.qty_high) if r.qty_high is not None else None,
                "confidence": float(r.confidence) if r.confidence is not None else None,
                "mode": "auto",
            }
            for r in result
        ]
    return {"items": items, "date": suggest_date.isoformat(), "history_hit_rate": None}


@router.post("/forecast/feedback", summary="备货反馈（采纳/实际销量→命中率）")
async def forecast_feedback(body: dict, principal: Annotated[Principal, Depends(require_perm("forecast:write"))]) -> dict:
    from sqlalchemy import update

    from app.db.session import AsyncSessionFactory
    from app.models.report import RestockSuggestion

    async with AsyncSessionFactory() as session:
        await session.execute(
            update(RestockSuggestion)
            .where(RestockSuggestion.id == int(body["forecast_id"]))
            .values(adopted=bool(body.get("adopted")), actual_sales=body.get("actual_qty"))
        )
        await session.commit()
    return {"ok": True}


@router.get("/messages", summary="消息中心")
async def messages(store_id: int, principal: Annotated[Principal, Depends(require_perm("session:read"))], mtype: str = "all", page: int = 1) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.message import Message

    async with AsyncSessionFactory() as session:
        stmt = select(Message).where(Message.store_id == store_id).order_by(Message.id.desc())
        if mtype == "customer":
            stmt = stmt.where(Message.direction == "in")
        if principal.tenant_id is not None:
            stmt = stmt.where(Message.tenant_id == principal.tenant_id)
        stmt = stmt.offset((page - 1) * 20).limit(20)
        rows = await session.execute(stmt)
        items = [
            {
                "id": m.id, "direction": m.direction, "platform": m.platform,
                "content_type": m.content_type,
                "preview": (m.content or "")[:40],  # L3：仅租户内展示
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in rows.scalars().all()
        ]
    return {"items": items, "page": page, "page_size": 20}


@router.post("/handoffs/{ticket_id}/resolve", summary="转人工工单处理")
async def resolve_handoff(ticket_id: int, body: dict, principal: Annotated[Principal, Depends(require_perm("ticket:read"))]) -> dict:
    from sqlalchemy import update

    from app.db.session import AsyncSessionFactory
    from app.models.message import Session

    async with AsyncSessionFactory() as session:
        await session.execute(
            update(Session).where(Session.id == ticket_id).values(
                status="closed", handoff_at=None
            )
        )
        await session.commit()
    return {"ok": True}
