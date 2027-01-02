"""商户小程序后端（spec 01 §4.3）：看板/消息/简报/备货/知识库/转人工。"""

from __future__ import annotations

import hashlib
import secrets
from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import Principal, get_current_principal, require_perm, require_tenant_id
from app.config import get_settings
from app.core.security import create_access_token

router = APIRouter(prefix="/miniapp", tags=["miniapp"])
settings = get_settings()


@router.post("/auth/login", summary="小程序登录（code2session → 绑定账号 → JWT）")
async def login(body: dict) -> dict:
    """code → code2session → openid → 已绑定员工账号 → 本平台 JWT。

    - 配置了微信小程序 AppID/Secret：走真实 code2session，按 openid 找员工账号签令牌；
      生产未绑定 openid 直接 403（不能自助建号，避免越权）；
    - 未配置（演示/联调）：非生产回落到设备级令牌（tenant_miniapp），生产直接 501。
    session_key 只在服务端使用，服务端禁止下发。
    """
    code = str(body.get("code") or "").strip()
    if not code:
        raise HTTPException(400, "缺少 code")

    from app.service.wechat_svc import code2session

    try:
        identity = await code2session(code)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from None

    if identity.get("mock"):
        if settings.is_prod:
            raise HTTPException(501, "生产小程序登录需配置微信 code2session 凭据")
        tenant_id, store_id = 1, 1
        token = create_access_token(
            f"mini:{code[:8]}",
            claims={"tenant_id": tenant_id, "role": "tenant_staff", "scope": "tenant_miniapp"},
        )
        return {
            "access_token": token,
            "merchant_id": tenant_id,
            "stores": [{"store_id": store_id, "name": "示例门店"}],
        }

    import secrets as _secrets

    from sqlalchemy import select

    from app.core.security import hash_password
    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import Store, User
    from app.service.audit_svc import write_audit

    openid = str(identity["openid"])
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            user = (
                await session.scalars(
                    select(User).where(User.wechat_openid == openid).order_by(User.id).limit(1)
                )
            ).first()
            if user is None:
                if settings.is_prod:
                    raise HTTPException(403, "该微信账号未绑定门店员工，请让店长在员工管理里绑定 openid")
                # 非生产：自动建演示店员，降低联调门槛（生产禁止自助建号）
                stores = (
                    await session.scalars(select(Store).where(Store.tenant_id == 1).order_by(Store.id))
                ).all()
                user = User(
                    tenant_id=1,
                    user_type="staff",
                    name="微信访客",
                    phone_mac=f"wx:{openid[-14:]}",
                    wechat_openid=openid,
                    password_hash=hash_password(_secrets.token_urlsafe(18)),
                    status="active",
                    must_change_password=True,
                    token_version=1,
                )
                session.add(user)
                await session.flush()
            if user.status != "active":
                raise HTTPException(401, "账号不可用")
            user.last_login_at = datetime.now(UTC)
            stores = (
                await session.scalars(
                    select(Store).where(Store.tenant_id == user.tenant_id).order_by(Store.id)
                )
            ).all()
            token = _issue_miniapp_token(user)
            result = {
                "access_token": token,
                "token_type": "bearer",
                "role": _role_of(user),
                "user": {"id": user.id, "name": user.name, "phone_masked": _mask_phone(user.phone_mac)},
                "stores": [{"store_id": s.id, "name": s.name} for s in stores],
            }
            user_id, tenant_id = user.id, user.tenant_id
            await session.commit()

    await write_audit(
        action="auth.login",
        resource="user",
        actor_id=user_id,
        actor_type="user",
        tenant_id=tenant_id,
        resource_id=user_id,
        detail={"reason": "wechat_code2session"},
    )
    return result


# ---------- 账号口令登录 / 改密（店长与店员） ----------

# 初始口令字符集：去掉易混淆的 0/O/1/l/I
_INITIAL_PWD_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789"
_INITIAL_PWD_LEN = 12


def _gen_initial_password() -> str:
    return "".join(secrets.choice(_INITIAL_PWD_ALPHABET) for _ in range(_INITIAL_PWD_LEN))


def _mask_phone(phone: str | None) -> str:
    value = (phone or "").strip()
    if len(value) < 7:
        return "****"
    return f"{value[:3]}****{value[-4:]}"


def _role_of(user) -> str:  # type: ignore[no-untyped-def]
    return "tenant_admin" if user.user_type == "admin" else "tenant_staff"


def _login_fail_key(phone: str) -> str:
    digest = hashlib.sha256(phone.strip().lower().encode("utf-8")).hexdigest()[:24]
    return f"ra:mini:login:fails:{digest}"


def _issue_miniapp_token(user) -> str:  # type: ignore[no-untyped-def]
    return create_access_token(
        str(user.id),
        claims={
            "tenant_id": user.tenant_id,
            "role": _role_of(user),
            "scope": "admin",
            "tv": int(user.token_version or 1),
        },
    )


@router.post("/auth/password-login", summary="账号口令登录（店长/店员；首登强制改密）")
async def password_login(body: dict) -> dict:
    """手机号 + 口令登录门店端；首次登录必须同时提交 new_password 更换初始口令。

    说明：设备码登录（/auth/login）只拿到 tenant_miniapp 设备令牌；账号口令登录
    按账号实际 user_type 签发角色（店长 tenant_admin / 店员 tenant_staff）。
    """
    from sqlalchemy import select

    from app.api.routers.admin.auth import DUMMY_PASSWORD_HASH
    from app.core.redis import get_redis
    from app.core.security import hash_password, verify_password
    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import Store, User
    from app.service.audit_svc import write_audit

    phone = str(body.get("phone") or "").strip()
    password = str(body.get("password") or "")
    new_password = str(body.get("new_password") or "")
    if not phone or not password:
        raise HTTPException(400, "请输入账号与口令")

    redis = get_redis()
    fail_key = _login_fail_key(phone)
    if int(await redis.get(fail_key) or 0) >= settings.login_max_fails_per_account:
        raise HTTPException(429, "连续登录失败过多，请稍后再试")

    async def _record_fail() -> None:
        await redis.incr(fail_key)
        await redis.expire(fail_key, settings.login_lock_seconds)

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            user = (
                await session.scalars(
                    select(User).where(User.phone_mac == phone).order_by(User.id).limit(1)
                )
            ).first()
            # 账号不存在也跑一次 PBKDF2，避免响应时间泄露账号是否存在
            password_ok = verify_password(
                password, user.password_hash if user is not None else DUMMY_PASSWORD_HASH
            )
            if user is None or not password_ok:
                await _record_fail()
                raise HTTPException(401, "账号或口令错误")
            if user.status != "active":
                raise HTTPException(401, "账号不可用")
            if user.must_change_password:
                if not new_password:
                    return {
                        "status": "password_change_required",
                        "message": "首次登录请设置新口令（至少 "
                        f"{settings.password_min_length} 位），与初始口令一并提交",
                    }
                if len(new_password) < settings.password_min_length:
                    raise HTTPException(
                        400, f"新口令长度至少 {settings.password_min_length} 位"
                    )
                if new_password == password:
                    raise HTTPException(400, "新口令不得与初始口令相同")
                user.password_hash = hash_password(new_password)
                user.must_change_password = False
                # 改密后旧令牌（若有）立即失效
                user.token_version = int(user.token_version or 1) + 1
            user.last_login_at = datetime.now(UTC)
            await session.commit()
            await redis.delete(fail_key)
            store_rows = (
                await session.scalars(
                    select(Store).where(Store.tenant_id == user.tenant_id).order_by(Store.id)
                )
            ).all()
            token = _issue_miniapp_token(user)
            result = {
                "access_token": token,
                "token_type": "bearer",
                "role": _role_of(user),
                "user": {"id": user.id, "name": user.name, "phone_masked": _mask_phone(user.phone_mac)},
                "stores": [{"store_id": s.id, "name": s.name} for s in store_rows],
            }
            user_id, tenant_id = user.id, user.tenant_id

    await write_audit(
        action="auth.login",
        resource="user",
        actor_id=user_id,
        actor_type="user",
        tenant_id=tenant_id,
        resource_id=user_id,
        detail={"reason": "miniapp_password"},
    )
    return result


@router.post("/auth/change-password", summary="修改口令（校验旧口令，签发新令牌）")
async def change_password(
    body: dict,
    principal: Annotated[Principal, Depends(get_current_principal)],
) -> dict:
    from app.core.security import hash_password, verify_password
    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import User
    from app.service.audit_svc import write_audit

    if principal.scope == "tenant_miniapp" or principal.user_id <= 0:
        raise HTTPException(400, "设备码登录不支持改密，请改用账号口令登录")
    old_password = str(body.get("old_password") or "")
    new_password = str(body.get("new_password") or "")
    if not old_password or not new_password:
        raise HTTPException(400, "旧口令与新口令必填")
    if len(new_password) < settings.password_min_length:
        raise HTTPException(400, f"新口令长度至少 {settings.password_min_length} 位")
    if new_password == old_password:
        raise HTTPException(400, "新口令不得与旧口令相同")

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            user = await session.get(User, principal.user_id)
            if user is None or user.status != "active":
                raise HTTPException(401, "账号不可用")
            if not verify_password(old_password, user.password_hash):
                raise HTTPException(400, "旧口令不正确")
            user.password_hash = hash_password(new_password)
            user.must_change_password = False
            user.token_version = int(user.token_version or 1) + 1
            await session.commit()
            token = _issue_miniapp_token(user)
            tenant_id = user.tenant_id

    await write_audit(
        action="auth.password_change",
        resource="user",
        actor_id=principal.user_id,
        actor_type="user",
        tenant_id=tenant_id,
        resource_id=principal.user_id,
        detail={"reason": "miniapp_change"},
    )
    return {"access_token": token, "token_type": "bearer", "status": "password_changed"}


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
    content = b.content or {}
    return {"store_id": store_id, "date": b.briefing_date.isoformat(), "content": content,
            "content_text": b.content_text, "action_cards": content.get("action_cards") or []}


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


@router.post("/forecast/purchase-order", summary="备货转采购单提案（店长确认后生成采购单）")
async def create_purchase_order(
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("forecast:write"))],
) -> dict:
    from app.service.forecast_svc import build_purchase_order_proposal

    tenant_id = require_tenant_id(principal)
    store_id = body.get("store_id")
    if store_id is None:
        raise HTTPException(400, "缺少 store_id")
    raw_date = body.get("date")
    try:
        suggest_date = date.fromisoformat(str(raw_date)) if raw_date else None
    except ValueError:
        raise HTTPException(400, "date 格式应为 YYYY-MM-DD") from None
    result = await build_purchase_order_proposal(
        tenant_id=tenant_id, store_id=int(store_id), suggest_date=suggest_date
    )
    if not result.get("ok"):
        raise HTTPException(400, str(result.get("message") or "暂无备货建议可转采购单"))
    return result


@router.post("/assistant/chat", summary="店主经营助手（工具循环：简报/备货/采购单提案）")
async def assistant_chat(
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("tenant:read"))],
) -> dict:
    from app.agent.owner_assistant import handle_owner

    tenant_id = require_tenant_id(principal)
    text = str(body.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "缺少 text")
    store_id = body.get("store_id")
    if store_id is None:
        raise HTTPException(400, "缺少 store_id")
    try:
        return await handle_owner(
            {
                "tenant_id": tenant_id,
                "store_id": int(store_id),
                "text": text,
                "user_id": principal.user_id or "device",
                "session_key": body.get("session_key"),
            }
        )
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(503, "经营助手暂时不可用，请稍后重试") from exc


# ---------- 长期记忆与反馈飞轮（阶段 4） ----------


@router.get("/assistant/memories", summary="长期记忆列表（店主备注/顾客偏好）")
async def assistant_memories(
    store_id: int,
    principal: Annotated[Principal, Depends(require_perm("tenant:read"))],
    scope: str = "owner",
    subject_key: str | None = None,
) -> dict:
    from app.service.memory_svc import list_memories

    tenant_id = require_tenant_id(principal)
    if scope not in ("owner", "customer"):
        raise HTTPException(400, "scope 需为 owner 或 customer")
    items = await list_memories(
        tenant_id=tenant_id, store_id=store_id, scope=scope, subject_key=subject_key
    )
    return {"items": items}


@router.delete("/assistant/memories/{memory_id}", summary="删除一条长期记忆")
async def assistant_memory_forget(
    memory_id: int,
    store_id: int,
    principal: Annotated[Principal, Depends(require_perm("tenant:read"))],
) -> dict:
    from app.service.memory_svc import forget_memory

    tenant_id = require_tenant_id(principal)
    ok = await forget_memory(tenant_id=tenant_id, store_id=store_id, memory_id=memory_id)
    if not ok:
        raise HTTPException(404, "记忆不存在")
    return {"ok": True}


@router.post("/assistant/feedback", summary="助手回复反馈（赞/踩 → 评测难例）")
async def assistant_feedback(
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("tenant:read"))],
) -> dict:
    from app.service.feedback_svc import record_feedback

    tenant_id = require_tenant_id(principal)
    store_id = body.get("store_id")
    if store_id is None:
        raise HTTPException(400, "缺少 store_id")
    raw_rating = body.get("rating")
    if isinstance(raw_rating, str):
        rating = 1 if raw_rating in ("up", "1", "+1") else (-1 if raw_rating in ("down", "-1") else 0)
    else:
        try:
            rating = int(raw_rating or 0)
        except (TypeError, ValueError):
            rating = 0
    if rating not in (-1, 1):
        raise HTTPException(400, "rating 需为 1（赞）或 -1（踩）")
    try:
        return await record_feedback(
            tenant_id=tenant_id,
            store_id=int(store_id),
            rating=rating,
            scope="owner",
            subject_key=f"owner:{principal.user_id or 'device'}",
            session_key=str(body.get("session_key") or ""),
            intent=str(body.get("intent") or ""),
            skill=str(body.get("skill") or ""),
            reason=str(body.get("reason") or ""),
            user_text=str(body.get("user_text") or ""),
            reply_text=str(body.get("reply_text") or ""),
            tool_names=body.get("tool_names") if isinstance(body.get("tool_names"), list) else None,
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None


@router.get("/assistant/feedback/summary", summary="助手反馈汇总（满意度 + 难例回流）")
async def assistant_feedback_summary(
    store_id: int,
    principal: Annotated[Principal, Depends(require_perm("tenant:read"))],
    days: int = 7,
) -> dict:
    from app.service.feedback_svc import summarize_feedback

    tenant_id = require_tenant_id(principal)
    return await summarize_feedback(
        tenant_id=tenant_id, store_id=store_id, days=max(1, min(days, 90))
    )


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


# ---------- 动作提案账本（阶段 1：模型只提案，店主确认后确定性执行） ----------


@router.get("/proposals", summary="动作提案列表（预订/退款，待店长确认）")
async def list_action_proposals(
    principal: Annotated[Principal, Depends(require_perm("ticket:read"))],
    store_id: int | None = None,
    status: str = "pending",
) -> dict:
    from app.service.proposal_svc import list_proposals

    tenant_id = require_tenant_id(principal)
    # status=all 或空串表示不过滤状态（用于「全部」页签）
    effective_status = "" if status in ("all", "") else status
    items = await list_proposals(tenant_id=tenant_id, store_id=store_id, status=effective_status)
    return {"items": items}


@router.post("/proposals/{proposal_id}/decide", summary="店主确认/拒绝动作提案（确认执行需二次确认）")
async def decide_action_proposal(
    proposal_id: int,
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("ticket:read"))],
) -> dict:
    from app.service.proposal_svc import decide_proposal

    tenant_id = require_tenant_id(principal)
    approve = body.get("approve")
    if approve is None:
        raise HTTPException(400, "缺少 approve 参数")
    confirm = body.get("confirm") is True
    if approve and not confirm:
        raise HTTPException(400, "确认执行需二次确认（confirm=true）")
    store_id = body.get("store_id")
    result = await decide_proposal(
        proposal_id,
        tenant_id=tenant_id,
        store_id=int(store_id) if store_id is not None else None,
        approve=bool(approve),
        actor_id=principal.user_id or None,
        confirm=confirm,
    )
    if not result.get("ok"):
        raise HTTPException(400, str(result.get("error") or "操作失败"))
    return result


# ---------- 订单工作台 / 菜品 / 营业状态 ----------

# 门店可执行的状态流转（与 orders_status_check 的状态集一致）
_ORDER_TRANSITIONS: dict[str, tuple[frozenset[str], str]] = {
    "accept": (frozenset({"placed", "paid"}), "cooking"),
    "ready": (frozenset({"cooking"}), "delivered"),
    "complete": (frozenset({"delivered", "cooking"}), "completed"),
    "cancel": (frozenset({"placed", "paid", "cooking"}), "canceled"),
}
_STATUS_LABEL = {
    "placed": "待接单",
    "paid": "已支付待接单",
    "cooking": "制作中",
    "delivered": "待取餐",
    "completed": "已完成",
    "canceled": "已退单",
    "refunded": "已退款",
}
_PENDING = ("placed", "paid", "cooking")


@router.get("/orders", summary="订单工作台（新单优先，含条数与待处理总数）")
async def orders(
    store_id: int,
    principal: Annotated[Principal, Depends(require_perm("order:read"))],
    status: str | None = None,
    limit: int = 30,
) -> dict:
    from sqlalchemy import func, select

    from app.db.session import AsyncSessionFactory
    from app.models.trade import Order, OrderItem

    async with AsyncSessionFactory() as session:
        base = select(Order).where(Order.store_id == store_id)
        if principal.tenant_id is not None:
            base = base.where(Order.tenant_id == principal.tenant_id)
        stmt = base.where(Order.status == status) if status else base
        rows = (
            await session.execute(stmt.order_by(Order.placed_at.desc()).limit(limit))
        ).scalars().all()
        counts: dict[int, int] = {}
        if rows:
            res = await session.execute(
                select(OrderItem.order_id, func.count())
                .where(OrderItem.order_id.in_([r.id for r in rows]))
                .group_by(OrderItem.order_id)
            )
            counts = {oid: int(n) for oid, n in res.all()}
        pending_total = len((await session.execute(base.where(Order.status.in_(_PENDING)))).scalars().all())

    return {
        "items": [
            {
                "id": r.id,
                "order_no": r.platform_order_id,
                "platform": r.platform,
                "status": r.status,
                "status_label": _STATUS_LABEL.get(r.status, r.status),
                "amount": str(r.pay_amount),
                "pickup_type": r.pickup_type,
                "item_count": counts.get(r.id, 0),
                "placed_at": r.placed_at.isoformat() if r.placed_at else None,
            }
            for r in rows
        ],
        "pending_total": pending_total,
    }


@router.post("/orders/{order_id}/transition", summary="订单流转（接单/出餐/完成/退单，全程审计）")
async def transition_order(
    order_id: int,
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("order:write"))],
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.trade import Order
    from app.service.audit_svc import write_audit

    action = str(body.get("action") or "")
    rule = _ORDER_TRANSITIONS.get(action)
    if rule is None:
        raise HTTPException(400, f"不支持的动作：{action or '空'}")
    # 退单是不可逆的资金敏感操作：必须显式二次确认，避免误触
    if action == "cancel" and body.get("confirm") is not True:
        raise HTTPException(400, "退单需二次确认（confirm=true）")
    allowed_from, target = rule

    async with AsyncSessionFactory() as session:
        stmt = select(Order).where(Order.id == order_id)
        if principal.tenant_id is not None:
            stmt = stmt.where(Order.tenant_id == principal.tenant_id)
        order = (await session.execute(stmt)).scalar_one_or_none()
        if order is None:
            raise HTTPException(404, "订单不存在")
        if order.status not in allowed_from:
            raise HTTPException(409, f"当前状态 {_STATUS_LABEL.get(order.status, order.status)} 不允许该操作")
        before = order.status
        order.status = target
        await write_audit(
            action=f"order.{action}",
            resource="order",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=order.tenant_id,
            resource_id=order.id,
            detail={"before": before, "after": target, "order_no": order.platform_order_id},
            session=session,
        )
        await session.commit()

    return {"id": order_id, "status": target, "status_label": _STATUS_LABEL.get(target, target)}


@router.get("/menu", summary="菜品列表（含售罄状态）")
async def menu(store_id: int, principal: Annotated[Principal, Depends(require_perm("order:read"))]) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.kb import MenuItem

    async with AsyncSessionFactory() as session:
        stmt = select(MenuItem).where(MenuItem.store_id == store_id)
        if principal.tenant_id is not None:
            stmt = stmt.where(MenuItem.tenant_id == principal.tenant_id)
        rows = (await session.execute(stmt.order_by(MenuItem.category, MenuItem.id))).scalars().all()

    return {
        "items": [
            {
                "id": m.id,
                "name": m.name,
                "category": m.category,
                "price": str(m.price),
                "is_available": bool(m.is_available),
            }
            for m in rows
        ]
    }


@router.post("/menu/{item_id}/availability", summary="菜品上架/售罄（审计留痕）")
async def set_menu_availability(
    item_id: int,
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("menu:write"))],
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.kb import MenuItem
    from app.service.audit_svc import write_audit

    available = bool(body.get("available"))
    async with AsyncSessionFactory() as session:
        stmt = select(MenuItem).where(MenuItem.id == item_id)
        if principal.tenant_id is not None:
            stmt = stmt.where(MenuItem.tenant_id == principal.tenant_id)
        item = (await session.execute(stmt)).scalar_one_or_none()
        if item is None:
            raise HTTPException(404, "菜品不存在")
        before = bool(item.is_available)
        item.is_available = available
        await write_audit(
            action="menu.availability",
            resource="menu_item",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=item.tenant_id,
            resource_id=item.id,
            detail={"field": "is_available", "before": str(before), "after": str(available)},
            session=session,
        )
        await session.commit()

    return {"id": item_id, "is_available": available}


@router.get("/store/status", summary="营业状态查询")
async def get_store_status(
    store_id: int, principal: Annotated[Principal, Depends(require_perm("order:read"))]
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Store

    async with AsyncSessionFactory() as session:
        stmt = select(Store).where(Store.id == store_id)
        if principal.tenant_id is not None:
            stmt = stmt.where(Store.tenant_id == principal.tenant_id)
        store = (await session.execute(stmt)).scalar_one_or_none()
    if store is None:
        raise HTTPException(404, "门店不存在")
    return {
        "store_id": store.id,
        "name": store.name,
        "status": store.status,
        "is_open": store.status == "open",
    }


@router.post("/store/status", summary="营业开关（营业/打烊/暂停接单）")
async def set_store_status(
    store_id: int,
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("store:write"))],
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Store
    from app.service.audit_svc import write_audit

    target = str(body.get("status") or "")
    if target not in {"open", "closed", "temp_close", "paused"}:
        raise HTTPException(400, "非法营业状态")

    async with AsyncSessionFactory() as session:
        stmt = select(Store).where(Store.id == store_id)
        if principal.tenant_id is not None:
            stmt = stmt.where(Store.tenant_id == principal.tenant_id)
        store = (await session.execute(stmt)).scalar_one_or_none()
        if store is None:
            raise HTTPException(404, "门店不存在")
        before = store.status
        store.status = target
        await write_audit(
            action="store.status",
            resource="store",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=store.tenant_id,
            resource_id=store.id,
            detail={"field": "status", "before": before, "after": target},
            session=session,
        )
        await session.commit()

    return {"store_id": store_id, "status": target}


# ---------- 经营下钻 ----------


@router.get("/insights", summary="经营下钻：时段/热销/渠道/退单/趋势")
async def insights(
    store_id: int,
    principal: Annotated[Principal, Depends(require_perm("order:read"))],
    days: int = 7,
) -> dict:
    from sqlalchemy import func, select

    from app.db.session import AsyncSessionFactory
    from app.models.trade import Order, OrderItem

    days = max(1, min(days, 30))
    since = datetime.now(UTC) - timedelta(days=days)
    scope = [Order.store_id == store_id]
    if principal.tenant_id is not None:
        scope.append(Order.tenant_id == principal.tenant_id)

    async with AsyncSessionFactory() as session:
        hourly_rows = (
            await session.execute(
                select(
                    func.date_part("hour", Order.placed_at).label("h"),
                    func.count(),
                    func.coalesce(func.sum(Order.pay_amount), 0),
                )
                .where(*scope, Order.placed_at >= since)
                .group_by("h")
                .order_by("h")
            )
        ).all()

        dish_rows = (
            await session.execute(
                select(
                    OrderItem.name,
                    func.sum(OrderItem.quantity),
                    func.coalesce(func.sum(OrderItem.subtotal), 0),
                )
                .join(Order, Order.id == OrderItem.order_id)
                .where(*scope, Order.placed_at >= since)
                .group_by(OrderItem.name)
                .order_by(func.sum(OrderItem.quantity).desc())
                .limit(10)
            )
        ).all()

        channel_rows = (
            await session.execute(
                select(Order.platform, func.count(), func.coalesce(func.sum(Order.pay_amount), 0))
                .where(*scope, Order.placed_at >= since)
                .group_by(Order.platform)
                .order_by(func.count().desc())
            )
        ).all()

        refund_scope = [
            *scope,
            Order.placed_at >= since,
            Order.status.in_(("canceled", "refunded")),
        ]
        refund_count, refund_amount = (
            await session.execute(select(func.count(), func.coalesce(func.sum(Order.pay_amount), 0)).where(*refund_scope))
        ).one()
        refund_rows = (
            await session.execute(
                select(Order.id, Order.platform_order_id, Order.pay_amount, Order.status, Order.placed_at)
                .where(*refund_scope)
                .order_by(Order.placed_at.desc())
                .limit(5)
            )
        ).all()

        trend_rows = (
            await session.execute(
                select(
                    func.date(Order.placed_at).label("d"),
                    func.count(),
                    func.coalesce(func.sum(Order.pay_amount), 0),
                )
                .where(*scope, Order.placed_at >= since)
                .group_by("d")
                .order_by("d")
            )
        ).all()

    return {
        "days": days,
        "hourly": [
            {"hour": int(h), "orders": int(n), "revenue": float(amt)} for h, n, amt in hourly_rows
        ],
        "top_dishes": [
            {"name": name, "qty": int(qty), "revenue": float(amt)} for name, qty, amt in dish_rows
        ],
        "channels": [
            {"platform": p, "orders": int(n), "revenue": float(amt)} for p, n, amt in channel_rows
        ],
        "refunds": {
            "count": int(refund_count),
            "amount": float(refund_amount),
            "recent": [
                {
                    "id": rid,
                    "order_no": no,
                    "amount": str(amt),
                    "status": st,
                    "placed_at": at.isoformat() if at else None,
                }
                for rid, no, amt, st, at in refund_rows
            ],
        },
        "trend": [{"date": str(d), "orders": int(n), "revenue": float(amt)} for d, n, amt in trend_rows],
    }


# ---------- 评价工作台 ----------


@router.get("/reviews", summary="评价工作台（差评优先，可按处理状态筛选）")
async def reviews(
    store_id: int,
    principal: Annotated[Principal, Depends(require_perm("review:read"))],
    only_bad: bool = False,
    status: str | None = None,
    limit: int = 30,
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.trade import Review

    async with AsyncSessionFactory() as session:
        base = select(Review).where(Review.store_id == store_id)
        if principal.tenant_id is not None:
            base = base.where(Review.tenant_id == principal.tenant_id)
        stmt = base
        if only_bad:
            stmt = stmt.where(Review.is_bad.is_(True))
        if status:
            stmt = stmt.where(Review.reply_status == status)
        rows = (
            await session.execute(
                stmt.order_by(Review.is_bad.desc(), Review.synced_at.desc()).limit(limit)
            )
        ).scalars().all()
        pending = len(
            (
                await session.execute(
                    base.where(Review.reply_status == "pending", Review.is_bad.is_(True))
                )
            ).scalars().all()
        )

    return {
        "items": [
            {
                "id": r.id,
                "platform": r.platform,
                "rating": r.rating,
                "content": r.content,
                "is_bad": bool(r.is_bad),
                "reply_status": r.reply_status,
                "reply_content": r.reply_content,
                "synced_at": r.synced_at.isoformat() if r.synced_at else None,
            }
            for r in rows
        ],
        "pending_bad": pending,
    }


@router.post("/reviews/{review_id}/reply", summary="回复/忽略评价（确认后发布平台并审计留痕）")
async def reply_review(
    review_id: int,
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("review:write"))],
) -> dict:
    from app.service.review_svc import ReviewPublishError, submit_review_reply

    action = str(body.get("action") or "reply")
    if action not in {"reply", "ignore"}:
        raise HTTPException(400, "仅支持 reply / ignore")
    content = str(body.get("content") or "").strip()
    if action == "reply" and len(content) < 2:
        raise HTTPException(400, "回复内容过短")

    try:
        return await submit_review_reply(
            review_id,
            tenant_id=principal.tenant_id,
            action=action,
            content=content,
            actor_id=principal.user_id or None,
        )
    except LookupError as exc:
        raise HTTPException(404, "评价不存在") from exc
    except ReviewPublishError as exc:
        raise HTTPException(502, f"平台发布失败：{exc}") from exc


# ---------- 员工管理（仅店长：staff:read / staff:write） ----------


def _staff_item(user) -> dict:  # type: ignore[no-untyped-def]
    # 注意：响应键不能叫 phone——全局脱敏中间件会把已打码值再打一次成 "***"
    return {
        "id": user.id,
        "name": user.name,
        "phone_masked": _mask_phone(user.phone_mac),
        "role": "admin" if user.user_type == "admin" else "staff",
        "role_label": "店长" if user.user_type == "admin" else "店员",
        "status": user.status,
        "must_change_password": bool(user.must_change_password),
        "wechat_bound": bool(user.wechat_openid),
        "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
    }


@router.get("/staff", summary="员工列表（店长）")
async def list_staff(
    principal: Annotated[Principal, Depends(require_perm("staff:read"))],
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import User

    tenant_id = require_tenant_id(principal)
    async with AsyncSessionFactory() as session:
        rows = (
            await session.scalars(
                select(User).where(User.tenant_id == tenant_id).order_by(User.id)
            )
        ).all()
    return {
        "items": [_staff_item(u) for u in rows],
        "total": len(rows),
        "current_user_id": principal.user_id,
    }


@router.post("/staff", summary="新建员工账号（一次性初始口令，首登强制改密）")
async def create_staff(
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("staff:write"))],
) -> dict:
    from sqlalchemy import select

    from app.core.crypto import encrypt_field
    from app.core.security import hash_password
    from app.db.session import AsyncSessionFactory
    from app.models.tenant import User
    from app.service.audit_svc import write_audit

    tenant_id = require_tenant_id(principal)
    name = str(body.get("name") or "").strip()
    phone = str(body.get("phone") or "").strip()
    role = str(body.get("role") or "staff").strip()
    wechat_openid = str(body.get("wechat_openid") or "").strip() or None
    if not (1 <= len(name) <= 64):
        raise HTTPException(400, "姓名必填（不超过 64 字）")
    if not (3 <= len(phone) <= 64):
        raise HTTPException(400, "登录账号（手机号）必填")
    if role not in {"staff", "admin"}:
        raise HTTPException(400, "角色仅支持 staff / admin")
    if wechat_openid is not None and len(wechat_openid) > 64:
        raise HTTPException(400, "openid 过长")

    initial_password = _gen_initial_password()
    async with AsyncSessionFactory() as session:
        exists = (
            await session.scalars(
                select(User.id).where(User.tenant_id == tenant_id, User.phone_mac == phone)
            )
        ).first()
        if exists is not None:
            raise HTTPException(409, "该登录账号已存在")
        if wechat_openid is not None:
            bound = (
                await session.scalars(
                    select(User.id).where(
                        User.tenant_id == tenant_id, User.wechat_openid == wechat_openid
                    )
                )
            ).first()
            if bound is not None:
                raise HTTPException(409, "该微信 openid 已绑定其他员工")
        user = User(
            tenant_id=tenant_id,
            user_type=role,
            name=name,
            phone_mac=phone,
            phone_enc=encrypt_field(phone),
            wechat_openid=wechat_openid,
            password_hash=hash_password(initial_password),
            status="active",
            must_change_password=True,
            token_version=1,
        )
        session.add(user)
        await session.flush()
        await write_audit(
            action="staff.create",
            resource="user",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=tenant_id,
            resource_id=user.id,
            detail={"role": role, "purpose": "staff_create"},
            session=session,
        )
        await session.commit()
        result = _staff_item(user)
        # login_account 是店长自己录入的账号，需原样回显以便转交；initial_password 仅此一次
        result.update({"login_account": phone, "initial_password": initial_password})

    return result


@router.post("/staff/{staff_id}/reset-password", summary="重置员工口令（返回一次性初始口令）")
async def reset_staff_password(
    staff_id: int,
    principal: Annotated[Principal, Depends(require_perm("staff:write"))],
) -> dict:
    from sqlalchemy import select

    from app.core.security import hash_password
    from app.db.session import AsyncSessionFactory
    from app.models.tenant import User
    from app.service.audit_svc import write_audit

    tenant_id = require_tenant_id(principal)
    initial_password = _gen_initial_password()
    async with AsyncSessionFactory() as session:
        user = (
            await session.scalars(
                select(User).where(User.id == staff_id, User.tenant_id == tenant_id)
            )
        ).first()
        if user is None:
            raise HTTPException(404, "员工不存在")
        user.password_hash = hash_password(initial_password)
        user.must_change_password = True
        # 旧令牌立即失效，强制用新口令重新登录
        user.token_version = int(user.token_version or 1) + 1
        await write_audit(
            action="staff.reset_password",
            resource="user",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=tenant_id,
            resource_id=user.id,
            detail={"purpose": "staff_reset"},
            session=session,
        )
        await session.commit()

    return {"id": staff_id, "initial_password": initial_password, "must_change_password": True}


@router.post("/staff/{staff_id}/status", summary="启用/停用员工账号（停用即踢下线）")
async def set_staff_status(
    staff_id: int,
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("staff:write"))],
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import User
    from app.service.audit_svc import write_audit

    target = str(body.get("status") or "")
    if target not in {"active", "disabled"}:
        raise HTTPException(400, "状态仅支持 active / disabled")
    if int(staff_id) == int(principal.user_id) and target == "disabled":
        raise HTTPException(400, "不能停用当前登录账号")

    tenant_id = require_tenant_id(principal)
    async with AsyncSessionFactory() as session:
        user = (
            await session.scalars(
                select(User).where(User.id == staff_id, User.tenant_id == tenant_id)
            )
        ).first()
        if user is None:
            raise HTTPException(404, "员工不存在")
        before = user.status
        user.status = target
        if target == "disabled":
            user.token_version = int(user.token_version or 1) + 1
        await write_audit(
            action="staff.status",
            resource="user",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=tenant_id,
            resource_id=user.id,
            detail={"field": "status", "before": before, "after": target},
            session=session,
        )
        await session.commit()

    return {"id": staff_id, "status": target}


# ---------- 云打印（小票） ----------


@router.get("/printers", summary="打印机列表（店长）")
async def list_printers(
    store_id: int,
    principal: Annotated[Principal, Depends(require_perm("printer:write"))],
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.print import Printer

    tenant_id = require_tenant_id(principal)
    async with AsyncSessionFactory() as session:
        rows = (
            await session.scalars(
                select(Printer)
                .where(Printer.tenant_id == tenant_id, Printer.store_id == store_id)
                .order_by(Printer.id)
            )
        ).all()
    return {
        "items": [
            {
                "id": p.id,
                "name": p.name,
                "provider": p.provider,
                "sn": p.sn,
                "is_default": bool(p.is_default),
                "status": p.status,
            }
            for p in rows
        ]
    }


@router.post("/printers", summary="新增打印机（mock 演示 / custom 云打印回调）")
async def create_printer(
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("printer:write"))],
) -> dict:
    from sqlalchemy import select

    from app.core.crypto import encrypt_field
    from app.db.session import AsyncSessionFactory
    from app.models.print import Printer
    from app.service.audit_svc import write_audit

    tenant_id = require_tenant_id(principal)
    name = str(body.get("name") or "").strip()
    provider = str(body.get("provider") or "mock").strip()
    sn = str(body.get("sn") or "").strip() or None
    endpoint_url = str(body.get("endpoint_url") or "").strip() or None
    secret = str(body.get("secret") or "").strip() or None
    store_id = int(body.get("store_id") or 0)
    if not (1 <= len(name) <= 64):
        raise HTTPException(400, "打印机名称必填（不超过 64 字）")
    if provider not in {"mock", "custom"}:
        raise HTTPException(400, "provider 仅支持 mock / custom")
    if provider == "custom" and not endpoint_url:
        raise HTTPException(400, "custom 打印机需配置云端回传地址 endpoint_url")
    if store_id <= 0:
        raise HTTPException(400, "缺少 store_id")

    async with AsyncSessionFactory() as session:
        exists = (
            await session.scalars(
                select(Printer.id).where(
                    Printer.tenant_id == tenant_id,
                    Printer.store_id == store_id,
                    Printer.name == name,
                )
            )
        ).first()
        if exists is not None:
            raise HTTPException(409, "同名打印机已存在")
        has_default = (
            await session.scalars(
                select(Printer.id).where(
                    Printer.tenant_id == tenant_id,
                    Printer.store_id == store_id,
                    Printer.is_default.is_(True),
                )
            )
        ).first()
        printer = Printer(
            tenant_id=tenant_id,
            store_id=store_id,
            name=name,
            provider=provider,
            sn=sn,
            endpoint_url=endpoint_url,
            secret_enc=encrypt_field(secret) if secret else None,
            is_default=has_default is None,
            status="active",
        )
        session.add(printer)
        await session.flush()
        await write_audit(
            action="printer.create",
            resource="printer",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=tenant_id,
            resource_id=printer.id,
            detail={"purpose": provider},
            session=session,
        )
        await session.commit()
        result = {
            "id": printer.id,
            "name": printer.name,
            "provider": printer.provider,
            "sn": printer.sn,
            "is_default": bool(printer.is_default),
            "status": printer.status,
        }

    return result


@router.post("/printers/{printer_id}/status", summary="启用/停用打印机")
async def set_printer_status(
    printer_id: int,
    body: dict,
    principal: Annotated[Principal, Depends(require_perm("printer:write"))],
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.print import Printer
    from app.service.audit_svc import write_audit

    target = str(body.get("status") or "")
    if target not in {"active", "disabled"}:
        raise HTTPException(400, "状态仅支持 active / disabled")
    tenant_id = require_tenant_id(principal)
    async with AsyncSessionFactory() as session:
        printer = (
            await session.scalars(
                select(Printer).where(
                    Printer.id == printer_id, Printer.tenant_id == tenant_id
                )
            )
        ).first()
        if printer is None:
            raise HTTPException(404, "打印机不存在")
        before = printer.status
        printer.status = target
        await write_audit(
            action="printer.status",
            resource="printer",
            actor_id=principal.user_id or None,
            actor_type="user",
            tenant_id=tenant_id,
            resource_id=printer.id,
            detail={"field": "status", "before": before, "after": target},
            session=session,
        )
        await session.commit()

    return {"id": printer_id, "status": target}


@router.post("/orders/{order_id}/print", summary="打印订单小票（mock/custom 派发，失败可重试）")
async def print_order_receipt(
    order_id: int,
    principal: Annotated[Principal, Depends(require_perm("print:write"))],
) -> dict:
    from app.service.audit_svc import write_audit
    from app.service.print_svc import enqueue_order_receipt

    tenant_id = require_tenant_id(principal)
    try:
        result = await enqueue_order_receipt(order_id, tenant_id=tenant_id)
    except ValueError as exc:
        raise HTTPException(404, str(exc)) from None
    await write_audit(
        action="print.receipt",
        resource="print_job",
        actor_id=principal.user_id or None,
        actor_type="user",
        tenant_id=tenant_id,
        resource_id=int(result.get("job_id") or 0) or None,
        detail={"result": result.get("status")},
    )
    return result


@router.get("/print-jobs", summary="打印任务列表（最近）")
async def list_print_jobs(
    store_id: int,
    principal: Annotated[Principal, Depends(require_perm("print:write"))],
    limit: int = 20,
) -> dict:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.print import PrintJob

    limit = max(1, min(limit, 100))
    async with AsyncSessionFactory() as session:
        rows = (
            await session.scalars(
                select(PrintJob)
                .where(PrintJob.store_id == store_id)
                .order_by(PrintJob.id.desc())
                .limit(limit)
            )
        ).all()
    return {
        "items": [
            {
                "id": j.id,
                "order_id": j.order_id,
                "status": j.status,
                "attempts": j.attempts,
                "last_error": j.last_error,
                "printed_at": j.printed_at.isoformat() if j.printed_at else None,
                "created_at": j.created_at.isoformat() if j.created_at else None,
                "preview": (j.content or "").split("\n")[0] if j.content else "",
            }
            for j in rows
        ]
    }


