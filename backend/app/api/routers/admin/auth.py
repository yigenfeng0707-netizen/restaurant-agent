"""管理后台认证（spec 05 §6.2）：密码 + TOTP 双因素。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app.api.deps import CurrentPrincipal
from app.core.logging import get_logger
from app.core.redis import get_redis
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    generate_totp_secret,
    provisioning_uri,
    verify_password,
    verify_totp,
)
from app.service.audit_svc import write_audit
from app.service.tenant_svc import find_admin_by_phone

logger = get_logger("app.api.admin.auth")
router = APIRouter(prefix="/admin/auth", tags=["admin-auth"])

LOGIN_FAIL_LIMIT = 5
LOCK_TTL_SEC = 900  # 连续 5 次失败锁定 15 分钟


@router.post("/login", summary="登录（密码校验后返回 2fa_required 或令牌）")
async def login(body: dict) -> dict:
    phone_mac = body.get("phone_mac") or ""
    password = body.get("password") or ""
    totp_code = body.get("totp")
    redis = get_redis()

    lock_key = f"ra:login:lock:{phone_mac}"
    fails = int(await redis.get(f"ra:login:fails:{phone_mac}") or 0)
    if fails >= LOGIN_FAIL_LIMIT:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "连续登录失败过多，已锁定 15 分钟")

    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import User

    async with AsyncSessionFactory() as session:
        row = await session.execute(select(User).where(User.phone_mac == phone_mac))
        user = row.scalar_one_or_none()
    if user is None or not verify_password(password, user.password_hash):
        await redis.incr(f"ra:login:fails:{phone_mac}")
        await redis.expire(f"ra:login:fails:{phone_mac}", LOCK_TTL_SEC)
        await write_audit(action="auth.login_fail", resource="user", detail={"phone_mac": phone_mac})
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号或密码错误")

    # TOTP：已绑定须校验；未绑定时首次登录返回 challenge token 绑定
    if user.totp_enabled:
        if not totp_code:
            challenge = create_access_token(f"2fa:{user.id}", claims={"scope": "2fa"}, expires_minutes=5)
            return {"status": "2fa_required", "challenge": challenge}
        if not user.totp_secret_enc or not verify_totp(_decrypt_totp(user.totp_secret_enc), totp_code):
            fail_key = f"ra:login:fails:{phone_mac}"
            await redis.incr(fail_key)
            await redis.expire(fail_key, LOCK_TTL_SEC)  # 评审 P1：补 TTL，防永久锁死无解锁路径
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "动态码错误")
    else:
        # 首次登录：生成 secret 暂存 Redis（10 分钟），返回绑定 URI + challenge；
        # 用户在 /admin/auth/2fa/bind 提交动态码确认后正式启用（评审债务：绑定流程闭环）
        secret = generate_totp_secret()
        await redis.set(f"ra:2fa:bind:{user.id}", secret, ex=600)
        challenge = create_access_token(f"2fa:{user.id}", claims={"scope": "2fa"}, expires_minutes=10)
        return {
            "status": "bind_totp_required",
            "challenge": challenge,
            "totp_secret": secret,
            "provisioning_uri": provisioning_uri(secret, phone_mac),
        }

    await redis.delete(f"ra:login:fails:{phone_mac}")
    claims = {"tenant_id": user.tenant_id, "role": "tenant_admin" if user.user_type == "admin" else "tenant_staff", "scope": "admin"}
    access = create_access_token(str(user.id), claims=claims)
    refresh = create_refresh_token(str(user.id), claims=claims)
    await write_audit(
        action="auth.login", resource="user", actor_id=user.id, actor_type="user",
        tenant_id=user.tenant_id, resource_id=user.id,
    )
    return {"access_token": access, "refresh_token": refresh, "expires_in": 7200}


def _decrypt_totp(cipher: str) -> str:
    from app.core.crypto import decrypt_field

    return decrypt_field(cipher)


@router.post("/refresh", summary="刷新令牌")
async def refresh(body: dict) -> dict:
    token = body.get("refresh_token", "")
    try:
        # 评审 P1：仅接受 type=refresh（access token 不可在 refresh 端点无限续期）
        claims = decode_token(token, expected_type="refresh")
    except Exception:  # noqa: BLE001
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "refresh token 无效") from None
    access = create_access_token(claims["sub"], claims={k: v for k, v in claims.items() if k in ("tenant_id", "role", "scope")})
    return {"access_token": access, "expires_in": 7200}


@router.get("/me", summary="当前账号信息")
async def me(principal: CurrentPrincipal) -> dict:
    return {"user_id": principal.user_id, "tenant_id": principal.tenant_id, "role": principal.role}


@router.post("/2fa/bind", summary="2FA 绑定确认（challenge + 动态码校验通过后正式启用）")
async def bind_2fa(body: dict) -> dict:
    """评审债务闭环：login 返回的 challenge（scope=2fa）+ 用户提交的动态码 →
    校验通过后加密落库 totp_secret 并置 totp_enabled=True，绑定才算生效。
    secret 仅从 Redis 暂存区取（login 时写入、10 分钟过期），请求体不携带 secret。"""
    from sqlalchemy import select

    from app.core.crypto import encrypt_field
    from app.db.session import AsyncSessionFactory
    from app.models.tenant import User

    challenge = body.get("challenge", "")
    totp_code = str(body.get("totp") or "")
    if not challenge or not totp_code:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "challenge 与动态码必填")

    try:
        claims = decode_token(challenge, expected_type="access")
    except Exception:  # noqa: BLE001
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "challenge 无效或已过期") from None
    if claims.get("scope") != "2fa" or not str(claims.get("sub", "")).startswith("2fa:"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "challenge 用途不符")
    user_id = int(str(claims["sub"]).split(":", 1)[1])

    redis = get_redis()
    bind_key = f"ra:2fa:bind:{user_id}"
    secret = await redis.get(bind_key)
    if not secret:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "绑定会话已过期，请重新登录发起绑定")
    if not verify_totp(secret, totp_code):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "动态码错误，请确认已按 URI 配置后重试")

    async with AsyncSessionFactory() as session:
        row = await session.execute(select(User).where(User.id == user_id))
        user = row.scalar_one_or_none()
        if user is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "账号不存在")
        user.totp_secret_enc = encrypt_field(secret)
        user.totp_enabled = True
        await session.commit()
        tenant_id = user.tenant_id
    await redis.delete(bind_key)
    await write_audit(
        action="auth.2fa_bind", resource="user", actor_id=user_id, actor_type="user",
        tenant_id=tenant_id, resource_id=user_id,
    )
    return {"status": "bound"}
