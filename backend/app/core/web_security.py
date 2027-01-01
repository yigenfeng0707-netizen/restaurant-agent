"""前后端分离的 Web 安全辅助（spec 07 §6.3 CSRF 双提交 / §7 安全头）。

- CSRF 双提交：登录成功下发非 httpOnly 的 ra_csrf Cookie，前端读取后放到
  X-CSRF-Token 头；后端对「非安全方法 + 凭 Cookie 鉴权」的请求做常量时间比对。
- Header 令牌（Authorization / X-Access-Token）请求不依赖 Cookie，免 CSRF。
- 公开回调（pay / webhook）与登录/刷新端点豁免。
"""

from __future__ import annotations

import hmac
import secrets

from fastapi import Request

CSRF_COOKIE_NAME = "ra_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"
# 与 app.api.deps.ACCESS_COOKIE_NAME 一致（core 层不反向依赖 api 层，避免循环导入）
ACCESS_COOKIE_NAME = "ra_access"

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "TRACE"})
CSRF_EXEMPT_PREFIXES = ("/api/v1/pay/", "/api/v1/webhook/")
CSRF_EXEMPT_PATHS = frozenset({"/api/v1/admin/auth/login", "/api/v1/admin/auth/refresh"})


def new_csrf_token() -> str:
    """生成 CSRF 双提交令牌（随机 32 字节 URL-safe）。"""
    return secrets.token_urlsafe(32)


def csrf_required(request: Request) -> bool:
    """该请求是否必须通过 CSRF 双提交校验。

    条件：非安全方法 + /api/v1 路径 + 未豁免 + 携带 Cookie 会话且未使用 Header 令牌。
    """
    if request.method.upper() in SAFE_METHODS:
        return False
    path = request.url.path
    if not path.startswith("/api/v1/"):
        return False
    if path in CSRF_EXEMPT_PATHS or path.startswith(CSRF_EXEMPT_PREFIXES):
        return False
    if not request.cookies.get(ACCESS_COOKIE_NAME):
        return False
    # Header 令牌优先（跨站无法伪造自定义头），不依赖 Cookie 的请求免 CSRF
    return not (request.headers.get("authorization") or request.headers.get("x-access-token"))


def csrf_token_valid(request: Request) -> bool:
    """校验 Cookie 中的 ra_csrf 与请求头 X-CSRF-Token 是否一致（常量时间比较）。"""
    cookie_val = request.cookies.get(CSRF_COOKIE_NAME, "")
    header_val = request.headers.get(CSRF_HEADER_NAME, "")
    if not cookie_val or not header_val:
        return False
    return hmac.compare_digest(cookie_val, header_val)


def security_headers(
    path: str,
    *,
    is_prod: bool,
    cors_origins: list[str] | None = None,
    cookie_cross_site: bool = False,
    admin_strict_csp: bool = False,
) -> dict[str, str]:
    """通用安全响应头；新管理后台 SPA（/admin/）追加严格 CSP（无内联脚本）。

    admin_strict_csp=False（如 /admin/ 回落旧单页 admin-legacy）时不下发 CSP，
    避免阻挡旧页内联脚本；新模式上线后自动启用严格 CSP。
    """
    headers: dict[str, str] = {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "X-Frame-Options": "DENY",
    }
    if is_prod or cookie_cross_site:
        headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    if admin_strict_csp and (path == "/admin" or path.startswith("/admin/")):
        connect = " ".join(["'self'", *(cors_origins or [])])
        headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
            f"img-src 'self' data:; connect-src {connect}; frame-ancestors 'none'; base-uri 'self'"
        )
    return headers
