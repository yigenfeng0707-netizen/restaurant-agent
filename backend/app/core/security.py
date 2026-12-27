"""认证与验签工具：JWT、密码哈希、管理后台双因素（TOTP）、平台回调验签。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time
import uuid

import jwt
import pyotp

from app.config import get_settings

settings = get_settings()

# ---- JWT ----

ALGORITHM = settings.jwt_algorithm
RECOVERY_CODE_COUNT = 10


def new_jti() -> str:
    return uuid.uuid4().hex


def create_access_token(subject: str, claims: dict | None = None, expires_minutes: int | None = None) -> str:
    expire = int(time.time()) + (expires_minutes or settings.access_token_expire_minutes) * 60
    payload = {
        "sub": subject,
        "exp": expire,
        "iat": int(time.time()),
        "type": "access",
        "jti": new_jti(),
        "tv": 1,
    }
    payload.update(claims or {})
    return jwt.encode(payload, settings.jwt_secret, algorithm=ALGORITHM)


def create_refresh_token(subject: str, claims: dict | None = None) -> str:
    expire = int(time.time()) + settings.refresh_token_expire_days * 86400
    payload = {
        "sub": subject,
        "exp": expire,
        "iat": int(time.time()),
        "type": "refresh",
        "jti": new_jti(),
        "tv": 1,
    }
    payload.update(claims or {})
    return jwt.encode(payload, settings.jwt_secret, algorithm=ALGORITHM)


# ---- 一次性恢复码（E1-01） ----

def generate_recovery_codes(count: int = RECOVERY_CODE_COUNT) -> list[str]:
    """返回明文恢复码（仅展示一次）；每码 10 位 URL-safe 随机串。"""
    return [secrets.token_urlsafe(8) for _ in range(count)]


def hash_recovery_code(code: str) -> str:
    normalized = "".join((code or "").strip().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def normalize_recovery_code(code: str) -> str:
    return "".join((code or "").strip().split())


def decode_token(token: str, expected_type: str | None = None) -> dict:
    """解码并校验 JWT；失败抛 jwt.PyJWTError（由 API 层映射 401）。

    评审 P1：expected_type 非空时校验 type 声明——refresh token（30 天）
    不可当 access token 用，access token 也不可在 refresh 端点换新（无限续期）。
    """
    payload = jwt.decode(token, settings.jwt_secret, algorithms=[ALGORITHM])
    if expected_type is not None and payload.get("type") != expected_type:
        raise jwt.InvalidTokenError(f"令牌类型不符（期望 {expected_type}，实际 {payload.get('type')}）")
    return payload


# ---- 密码哈希（管理后台账号） ----

def hash_password(password: str) -> str:
    """PBKDF2-HMAC-SHA256；格式 pbkdf2$iter$salt_b64$hash_b64。"""
    salt = os.urandom(16)
    iteration = 200_000
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iteration)
    return f"pbkdf2${iteration}${base64.b64encode(salt).decode()}${base64.b64encode(digest).decode()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, iteration, salt_b64, hash_b64 = stored.split("$")
        if scheme != "pbkdf2":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), base64.b64decode(salt_b64), int(iteration)
        )
        return hmac.compare_digest(digest, base64.b64decode(hash_b64))
    except Exception:
        return False


# ---- 双因素 TOTP（管理后台敏感操作） ----

def generate_totp_secret() -> str:
    return pyotp.random_base32()


def verify_totp(secret: str, code: str) -> bool:
    totp = pyotp.TOTP(secret)
    return totp.verify(code, valid_window=1)


def provisioning_uri(secret: str, account: str, issuer: str = "restaurant-agent") -> str:
    return pyotp.TOTP(secret).provisioning_uri(name=account, issuer_name=issuer)


# ---- 平台回调验签 ----

def verify_wechat_signature(token: str, timestamp: str, nonce: str, signature: str) -> bool:
    """微信公众号回调验签：字典序排序后 sha1。"""
    parts = sorted([token, timestamp, nonce])
    digest = hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()
    return hmac.compare_digest(digest, signature)


def hmac_sha256_base64(secret: str, message: bytes | str) -> str:
    """美团回调验签：HMAC-SHA256 + Base64。"""
    msg = message.encode("utf-8") if isinstance(message, str) else message
    digest = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("ascii")


def sha256_hex(message: bytes | str) -> str:
    msg = message.encode("utf-8") if isinstance(message, str) else message
    return hashlib.sha256(msg).hexdigest()
