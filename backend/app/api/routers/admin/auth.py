"""管理后台认证（spec 05 §6.2）：密码 + TOTP 双因素 + 短期会话。

E1-01 硬化：
- 账号 + IP 双维度登录限流；
- 禁用账号/不存在账号统一 401；首登强制改密；
- TOTP 绑定 + 一次性恢复码（只存哈希）；
- 短期 access + refresh jti 轮换/重放撤销/登出撤销/密码变更撤销。
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, HTTPException, Request, Response, status
from sqlalchemy import delete, select, update

from app.api.deps import ACCESS_COOKIE_NAME, CurrentPrincipal
from app.config import get_settings
from app.core.logging import get_logger
from app.core.redis import get_redis
from app.core.security import (
    create_access_token,
    create_refresh_token,
    decode_token,
    generate_recovery_codes,
    generate_totp_secret,
    hash_recovery_code,
    new_jti,
    provisioning_uri,
    verify_password,
    verify_totp,
)
from app.core.web_security import CSRF_COOKIE_NAME, new_csrf_token
from app.service.audit_svc import write_audit

logger = get_logger("app.api.admin.auth")
router = APIRouter(prefix="/admin/auth", tags=["admin-auth"])
settings = get_settings()

BIND_SECRET_TTL_SEC = 600
CHALLENGE_TTL_MIN = 5
INVALID_LOGIN_MSG = "账号或密码错误"
# 账号不存在时也走一次 PBKDF2，避免响应时间泄露账号是否存在。
DUMMY_PASSWORD_HASH = (
    "pbkdf2$200000$srfyqON7ovZ/8/n2W6iVeA==$qmqrxdxF75OYnn8NGkypQE6ExTCE0kdzYV0JSnFbzlk="
)


def _hash_key(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:24]


def _account_fail_key(phone_mac: str) -> str:
    return f"ra:login:fails:{_hash_key(phone_mac.strip().lower())}"


def _ip_fail_key(ip: str) -> str:
    return f"ra:login:ip_fails:{_hash_key(ip)}"


def _client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def _set_session_cookie(response: Response, access_token: str) -> None:
    """管理后台会话 Cookie：httpOnly + SameSite（魔搭 WAF 会拦截 Bearer 头）。

    - 模式 A（同域）：SameSite=Lax；模式 B（跨域 RA_COOKIE_CROSS_SITE=true）：SameSite=None; Secure
    - 同时下发非 httpOnly 的 ra_csrf（CSRF 双提交令牌，spec 07 §6.3）
    """
    samesite = "none" if settings.cookie_cross_site else "lax"
    secure = settings.is_prod or settings.cookie_cross_site
    max_age = settings.access_token_expire_minutes * 60
    response.set_cookie(
        ACCESS_COOKIE_NAME,
        access_token,
        max_age=max_age,
        httponly=True,
        samesite=samesite,
        path="/",
        secure=secure,
    )
    response.set_cookie(
        CSRF_COOKIE_NAME,
        new_csrf_token(),
        max_age=max_age,
        httponly=False,
        samesite=samesite,
        path="/",
        secure=secure,
    )


async def _get_fail(redis, key: str) -> int:  # type: ignore[no-untyped-def]
    return int(await redis.get(key) or 0)


async def _record_fail(redis, *keys: str) -> None:  # type: ignore[no-untyped-def]
    for key in keys:
        await redis.incr(key)
        await redis.expire(key, settings.login_lock_seconds)


async def _clear_fails(redis, phone_mac: str, ip: str) -> None:  # type: ignore[no-untyped-def]
    await redis.delete(_account_fail_key(phone_mac), _ip_fail_key(ip))


async def _locked(redis, phone_mac: str, ip: str) -> bool:  # type: ignore[no-untyped-def]
    return (
        await _get_fail(redis, _account_fail_key(phone_mac)) >= settings.login_max_fails_per_account
        or await _get_fail(redis, _ip_fail_key(ip)) >= settings.login_max_fails_per_ip
    )


def _is_demo_superadmin(phone_mac: str) -> bool:
    """演示模式：指定账号免改密 / 免 2FA，直接以平台超管身份登录（生产禁用）。"""
    return settings.demo_mode and (phone_mac or "").strip() == settings.demo_superadmin_phone


def _claims_for_user(user) -> dict:  # type: ignore[no-untyped-def]
    if _is_demo_superadmin(getattr(user, "phone_mac", "") or ""):
        role = "platform_founder"
    else:
        role = "tenant_admin" if user.user_type == "admin" else "tenant_staff"
    return {
        "tenant_id": user.tenant_id,
        "role": role,
        "scope": "admin",
        "tv": int(getattr(user, "token_version", 1) or 1),
    }


async def _fetch_user(user_id: int):  # type: ignore[no-untyped-def]
    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import User

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            return await session.get(User, user_id)


async def _verify_second_factor(user, totp_code: str, recovery_code: str) -> bool:  # type: ignore[no-untyped-def]
    """校验 TOTP 或一次性恢复码；恢复码消费后立即落库。"""
    if totp_code and user.totp_secret_enc:
        try:
            if verify_totp(_decrypt_totp(user.totp_secret_enc), str(totp_code).strip()):
                return True
        except Exception:
            logger.warning("TOTP 校验异常", user_id=user.id)

    if not recovery_code:
        return False

    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import UserRecoveryCode

    code_hash = hash_recovery_code(recovery_code)
    now = datetime.now(UTC)
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            row = await session.scalar(
                select(UserRecoveryCode).where(
                    UserRecoveryCode.user_id == user.id,
                    UserRecoveryCode.code_hash == code_hash,
                    UserRecoveryCode.used_at.is_(None),
                )
            )
            if row is None:
                return False
            row.used_at = now
            await session.commit()
    await write_audit(
        action="auth.recovery_used",
        resource="user",
        actor_id=user.id,
        actor_type="user",
        tenant_id=user.tenant_id,
        resource_id=user.id,
    )
    return True


async def _issue_tokens(user) -> dict:  # type: ignore[no-untyped-def]
    """签发 access + refresh，并落库 refresh jti（轮换/撤销依据）。"""
    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import AuthRefreshToken, User

    claims = _claims_for_user(user)
    access = create_access_token(str(user.id), claims=claims)
    refresh_jti = new_jti()
    refresh = create_refresh_token(str(user.id), claims={**claims, "jti": refresh_jti})
    now = datetime.now(UTC)
    expires_at = now + timedelta(days=settings.refresh_token_expire_days)
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            db_user = await session.get(User, user.id)
            if db_user is None or db_user.status != "active":
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号不可用")
            db_user.last_login_at = now
            session.add(
                AuthRefreshToken(
                    jti=refresh_jti,
                    user_id=user.id,
                    tenant_id=user.tenant_id,
                    expires_at=expires_at,
                )
            )
            await session.commit()
    return {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": "bearer",
        "expires_in": settings.access_token_expire_minutes * 60,
        "refresh_expires_in": settings.refresh_token_expire_days * 86400,
    }


async def _audit_login(
    action: str,
    *,
    user_id: int | None = None,
    tenant_id: int | None = None,
    reason: str | None = None,
) -> None:
    detail = {"reason": reason} if reason else None
    await write_audit(
        action=action,
        resource="user",
        actor_id=user_id,
        actor_type="user" if user_id else "system",
        tenant_id=tenant_id,
        resource_id=user_id,
        detail=detail,
    )


@router.post("/login", summary="登录（密码 / 2FA challenge + 动态码或恢复码）")
async def login(body: dict, request: Request, response: Response) -> dict:
    redis = get_redis()
    ip = _client_ip(request)

    # 第二步：使用 2FA 登录 challenge（无需重复提交密码）
    challenge = str(body.get("challenge") or "")
    if challenge:
        return await _login_with_challenge(body, challenge, redis, ip, response)

    phone_mac = str(body.get("phone_mac") or "").strip()
    password = str(body.get("password") or "")
    totp_code = str(body.get("totp") or "").strip()
    recovery_code = str(body.get("recovery_code") or "").strip()

    if await _locked(redis, phone_mac, ip):
        await _audit_login("auth.login_locked", reason="locked")
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "连续登录失败过多，请稍后再试")

    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import User

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            user = (
                await session.scalars(
                    select(User).where(User.phone_mac == phone_mac).order_by(User.id).limit(1)
                )
            ).first()

    password_ok = verify_password(
        password, user.password_hash if user is not None else DUMMY_PASSWORD_HASH
    )
    if not phone_mac or user is None or not password_ok:
        await _record_fail(redis, _account_fail_key(phone_mac), _ip_fail_key(ip))
        await _audit_login("auth.login_fail", reason="bad_credentials")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, INVALID_LOGIN_MSG)

    if user.status != "active":
        await _record_fail(redis, _account_fail_key(phone_mac), _ip_fail_key(ip))
        await _audit_login(
            "auth.login_fail", user_id=user.id, tenant_id=user.tenant_id, reason="disabled"
        )
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号不可用")

    # 首登强制改密：在 TOTP 绑定/登录之前完成，避免弱初始口令进入业务。
    # 演示超管例外：直接签发会话（免改密、免 2FA），仅演示环境且生产启动强校验拦截。
    demo_super = _is_demo_superadmin(phone_mac)
    if getattr(user, "must_change_password", False) and not demo_super:
        pwd_challenge = create_access_token(
            f"pwd:{user.id}",
            claims={"scope": "pwd_change", "purpose": "password_change"},
            expires_minutes=10,
        )
        return {"status": "password_change_required", "challenge": pwd_challenge}

    if user.totp_enabled and not demo_super:
        if not totp_code and not recovery_code:
            login_challenge = create_access_token(
                f"2fa:{user.id}",
                claims={"scope": "2fa_login", "purpose": "login"},
                expires_minutes=CHALLENGE_TTL_MIN,
            )
            return {"status": "2fa_required", "challenge": login_challenge}
        if not await _verify_second_factor(user, totp_code, recovery_code):
            await _record_fail(redis, _account_fail_key(phone_mac), _ip_fail_key(ip))
            await _audit_login(
                "auth.login_fail", user_id=user.id, tenant_id=user.tenant_id, reason="2fa_failed"
            )
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "动态码或恢复码错误")
    elif not demo_super:
        secret = generate_totp_secret()
        await redis.set(f"ra:2fa:bind:{user.id}", secret, ex=BIND_SECRET_TTL_SEC)
        bind_challenge = create_access_token(
            f"2fa:{user.id}",
            claims={"scope": "2fa", "purpose": "bind"},
            expires_minutes=10,
        )
        uri = provisioning_uri(secret, phone_mac)
        return {
            "status": "bind_totp_required",
            "challenge": bind_challenge,
            "totp_secret": secret,
            "provisioning_uri": uri,
            "otpauth_uri": uri,
        }

    await _clear_fails(redis, phone_mac, ip)
    tokens = await _issue_tokens(user)
    _set_session_cookie(response, tokens["access_token"])
    await _audit_login("auth.login", user_id=user.id, tenant_id=user.tenant_id)
    return tokens


async def _login_with_challenge(body: dict, challenge: str, redis, ip: str, response: Response) -> dict:  # type: ignore[no-untyped-def]
    try:
        claims = decode_token(challenge, expected_type="access")
    except Exception:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "登录会话无效或已过期") from None
    if claims.get("scope") != "2fa_login" or not str(claims.get("sub", "")).startswith("2fa:"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "challenge 用途不符")
    user_id = int(str(claims["sub"]).split(":", 1)[1])
    user = await _fetch_user(user_id)
    if user is None or user.status != "active":
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号不可用")

    phone_mac = user.phone_mac or ""
    if await _locked(redis, phone_mac, ip):
        await _audit_login("auth.login_locked", user_id=user.id, tenant_id=user.tenant_id, reason="locked")
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "连续登录失败过多，请稍后再试")

    totp_code = str(body.get("totp") or "").strip()
    recovery_code = str(body.get("recovery_code") or "").strip()
    if not totp_code and not recovery_code:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "请输入动态码或恢复码")
    if not await _verify_second_factor(user, totp_code, recovery_code):
        await _record_fail(redis, _account_fail_key(phone_mac), _ip_fail_key(ip))
        await _audit_login(
            "auth.login_fail", user_id=user.id, tenant_id=user.tenant_id, reason="2fa_failed"
        )
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "动态码或恢复码错误")

    await _clear_fails(redis, phone_mac, ip)
    tokens = await _issue_tokens(user)
    _set_session_cookie(response, tokens["access_token"])
    await _audit_login("auth.login", user_id=user.id, tenant_id=user.tenant_id)
    return tokens


def _decrypt_totp(cipher: bytes | str) -> str:
    from app.core.crypto import decrypt_field

    return decrypt_field(cipher)


@router.post("/refresh", summary="刷新令牌（轮换 + 重放撤销）")
async def refresh(body: dict, response: Response) -> dict:
    token = str(body.get("refresh_token") or "")
    try:
        claims = decode_token(token, expected_type="refresh")
    except Exception:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "refresh token 无效") from None

    jti = str(claims.get("jti") or "")
    sub = str(claims.get("sub") or "")
    if not jti or not sub.isdigit():
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "refresh token 无效")

    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import AuthRefreshToken, User

    user_id = int(sub)
    now = datetime.now(UTC)
    replay = False
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            user = await session.get(User, user_id)
            if user is None or user.status != "active":
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号不可用")
            row = await session.get(AuthRefreshToken, jti)
            if row is None or row.user_id != user.id:
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "refresh token 无效")
            if row.expires_at <= now:
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "refresh token 已过期")
            tenant_id, actor_id = user.tenant_id, user.id
            if row.revoked_at is not None:
                # 旧 refresh 重放：撤销该账号全部活跃 refresh，强制重新登录。
                replay = True
                await session.execute(
                    update(AuthRefreshToken)
                    .where(
                        AuthRefreshToken.user_id == user.id,
                        AuthRefreshToken.revoked_at.is_(None),
                    )
                    .values(revoked_at=now)
                )
                await session.commit()
            elif int(claims.get("tv") or 0) != int(user.token_version or 1):
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "refresh token 已失效")
            else:
                rotated_jti = new_jti()
                row.revoked_at = now
                row.replaced_by = rotated_jti
                session.add(
                    AuthRefreshToken(
                        jti=rotated_jti,
                        user_id=user.id,
                        tenant_id=user.tenant_id,
                        expires_at=now + timedelta(days=settings.refresh_token_expire_days),
                    )
                )
                await session.commit()
                claim_payload = _claims_for_user(user)
                access = create_access_token(str(user.id), claims=claim_payload)
                new_refresh = create_refresh_token(
                    str(user.id), claims={**claim_payload, "jti": rotated_jti}
                )

    if replay:
        await write_audit(
            action="auth.refresh_replay",
            resource="user",
            actor_id=user_id,
            actor_type="user",
            tenant_id=tenant_id,
            resource_id=user_id,
            detail={"reason": "refresh_replay"},
        )
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "refresh token 已失效，请重新登录")

    await write_audit(
        action="auth.refresh",
        resource="user",
        actor_id=actor_id,
        actor_type="user",
        tenant_id=tenant_id,
        resource_id=actor_id,
    )
    _set_session_cookie(response, access)
    return {
        "access_token": access,
        "refresh_token": new_refresh,
        "token_type": "bearer",
        "expires_in": settings.access_token_expire_minutes * 60,
        "refresh_expires_in": settings.refresh_token_expire_days * 86400,
    }


@router.post("/logout", summary="登出（撤销当前及全部会话）")
async def logout(principal: CurrentPrincipal, response: Response, body: dict | None = None) -> dict:
    """撤销 refresh 并递增 token_version，使该账号已签发 access 立即失效。"""
    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import AuthRefreshToken, User

    now = datetime.now(UTC)
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            user = await session.get(User, principal.user_id)
            if user is not None:
                user.token_version = int(user.token_version or 1) + 1
                await session.execute(
                    update(AuthRefreshToken)
                    .where(
                        AuthRefreshToken.user_id == user.id,
                        AuthRefreshToken.revoked_at.is_(None),
                    )
                    .values(revoked_at=now)
                )
                await session.commit()
    await write_audit(
        action="auth.logout",
        resource="user",
        actor_id=principal.user_id,
        actor_type="user",
        tenant_id=principal.tenant_id,
        resource_id=principal.user_id,
    )
    response.delete_cookie(ACCESS_COOKIE_NAME, path="/")
    response.delete_cookie(CSRF_COOKIE_NAME, path="/")
    return {"status": "logged_out"}


@router.post("/password/change", summary="首登/主动修改密码（challenge 校验）")
async def change_password(body: dict) -> dict:
    challenge = str(body.get("challenge") or "")
    new_password = str(body.get("new_password") or body.get("password") or "")
    if not challenge or not new_password:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "challenge 与新密码必填")
    try:
        claims = decode_token(challenge, expected_type="access")
    except Exception:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "改密会话无效或已过期") from None
    if claims.get("scope") != "pwd_change" or not str(claims.get("sub", "")).startswith("pwd:"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "challenge 用途不符")
    if len(new_password) < settings.password_min_length:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"新密码长度至少 {settings.password_min_length} 位"
        )

    user_id = int(str(claims["sub"]).split(":", 1)[1])
    from app.core.security import hash_password
    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import AuthRefreshToken, User

    now = datetime.now(UTC)
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            user = await session.get(User, user_id)
            if user is None or user.status != "active":
                raise HTTPException(status.HTTP_401_UNAUTHORIZED, "账号不可用")
            if verify_password(new_password, user.password_hash):
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "新密码不得与旧密码相同")
            user.password_hash = hash_password(new_password)
            user.must_change_password = False
            user.token_version = int(user.token_version or 1) + 1
            await session.execute(
                update(AuthRefreshToken)
                .where(
                    AuthRefreshToken.user_id == user.id,
                    AuthRefreshToken.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            tenant_id = user.tenant_id
            await session.commit()

    await write_audit(
        action="auth.password_change",
        resource="user",
        actor_id=user_id,
        actor_type="user",
        tenant_id=tenant_id,
        resource_id=user_id,
    )
    return {"status": "password_changed"}


@router.get("/me", summary="当前账号信息")
async def me(principal: CurrentPrincipal) -> dict:
    return {
        "user_id": principal.user_id,
        "tenant_id": principal.tenant_id,
        "role": principal.role,
        "name": principal.name,
        "phone_mac": principal.phone_mac,
    }


@router.post("/2fa/qr", summary="2FA 绑定二维码（PNG data URI，供验证器 App 扫码）")
async def totp_qr(body: dict) -> dict:
    """按绑定 challenge 取暂存 secret，返回 otpauth 二维码（data URI）。

    二维码只包含 otpauth:// 配置，不含任何业务数据；绑定 challenge 10 分钟有效。
    """
    import base64
    import io

    import segno

    challenge = str(body.get("challenge") or "")
    if not challenge:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "challenge 必填")
    try:
        claims = decode_token(challenge, expected_type="access")
    except Exception:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "challenge 无效或已过期") from None
    if claims.get("scope") != "2fa" or not str(claims.get("sub", "")).startswith("2fa:"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "challenge 用途不符")

    user_id = int(str(claims["sub"]).split(":", 1)[1])
    secret = await get_redis().get(f"ra:2fa:bind:{user_id}")
    if not secret:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "绑定会话已过期，请重新登录发起绑定")
    user = await _fetch_user(user_id)
    uri = provisioning_uri(secret, (user.phone_mac if user else None) or "admin")

    buf = io.BytesIO()
    segno.make(uri, error="m").save(buf, kind="png", scale=8, border=3)
    encoded = base64.b64encode(buf.getvalue()).decode()
    return {"qr_data_uri": f"data:image/png;base64,{encoded}", "otpauth_uri": uri}


@router.post("/2fa/bind", summary="2FA 绑定确认（challenge + 动态码；返回一次性恢复码）")
async def bind_2fa(body: dict) -> dict:
    """校验 challenge 与动态码；加密落库 TOTP secret，并生成一次性恢复码。"""
    from app.core.crypto import encrypt_field
    from app.db.session import AsyncSessionFactory
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import User, UserRecoveryCode

    challenge = body.get("challenge", "")
    totp_code = str(body.get("totp") or "")
    if not challenge or not totp_code:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "challenge 与动态码必填")

    try:
        claims = decode_token(challenge, expected_type="access")
    except Exception:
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

    recovery_codes = generate_recovery_codes()
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            user = await session.get(User, user_id)
            if user is None or user.status != "active":
                raise HTTPException(status.HTTP_404_NOT_FOUND, "账号不存在")
            if user.totp_enabled:
                raise HTTPException(status.HTTP_409_CONFLICT, "2FA 已绑定，请直接登录")
            user.totp_secret_enc = encrypt_field(secret)
            user.totp_enabled = True
            await session.execute(
                delete(UserRecoveryCode).where(UserRecoveryCode.user_id == user_id)
            )
            for code in recovery_codes:
                session.add(
                    UserRecoveryCode(
                        user_id=user_id,
                        tenant_id=user.tenant_id,
                        code_hash=hash_recovery_code(code),
                    )
                )
            tenant_id = user.tenant_id
            await session.commit()

    await redis.delete(bind_key)
    await write_audit(
        action="auth.2fa_bind",
        resource="user",
        actor_id=user_id,
        actor_type="user",
        tenant_id=tenant_id,
        resource_id=user_id,
    )
    # 明文恢复码仅此一次返回；服务端只保存哈希。
    return {"status": "bound", "recovery_codes": recovery_codes}
