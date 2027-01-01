"""前后端分离 Web 安全用例（spec 07 P14-W1/W3）。

覆盖：
- RA_CORS_ORIGINS 白名单解析 + 生产拒绝 `*`；
- Cookie 属性随 RA_COOKIE_CROSS_SITE 切换（Lax↔None+Secure）与 ra_csrf 下发；
- CSRF 双提交矩阵：缺 token / 错 token 403 CSRF_FAILED；正确 token 放行；
  Header 令牌请求免 CSRF；public 豁免路径（pay/webhook）；
- 安全响应头 + 新 SPA 严格 CSP。
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from app.config import Settings
from fastapi import Response
from httpx import ASGITransport, AsyncClient


def _prod_settings(**extra):  # type: ignore[no-untyped-def]
    kw = {
        "env": "prod",
        "jwt_secret": "x" * 48,
        "enable_mock_llm": False,
        "demo_mode": False,
        "wechat_token": "wechat-token",
        "meituan_app_secret": "meituan-secret",
        "douyin_app_secret": "douyin-secret",
        "dev_data_key_b64": "PcWUNre+WU3XMB8/3e63WiwWFwXn0CZqpp8Eug56wYM=",
    }
    kw.update(extra)
    return Settings(**kw)


# ---- 配置与生产守卫 ----


def test_cors_origin_list_parsing():  # type: ignore[no-untyped-def]
    s = Settings(cors_origins=" https://admin.example.com , https://b.example.com ,")
    assert s.cors_origin_list == ["https://admin.example.com", "https://b.example.com"]
    assert Settings().cors_origin_list == []


def test_prod_guard_rejects_wildcard_cors():  # type: ignore[no-untyped-def]
    with pytest.raises(ValueError) as ei:
        _prod_settings(cors_origins="*")
    assert "RA_CORS_ORIGINS" in str(ei.value)

    with pytest.raises(ValueError):
        _prod_settings(cors_origins="https://admin.example.com,*")

    # 显式白名单可通过生产校验
    ok = _prod_settings(cors_origins="https://admin.example.com")
    assert ok.cors_origin_list == ["https://admin.example.com"]


# ---- Cookie 属性与 CSRF 令牌下发 ----


def test_session_cookie_switches_samesite(monkeypatch):  # type: ignore[no-untyped-def]
    from app.api.routers.admin import auth as auth_mod

    def _headers(cross_site: bool) -> list[str]:
        monkeypatch.setattr(auth_mod.settings, "cookie_cross_site", cross_site)
        resp = Response()
        auth_mod._set_session_cookie(resp, "tok-abc")
        return [v.decode() if isinstance(v, bytes) else v for v in resp.headers.getlist("set-cookie")]

    h_same = _headers(False)
    access = next(h for h in h_same if h.startswith("ra_access=tok-abc"))
    assert "HttpOnly" in access
    assert "samesite=lax" in access.lower()
    csrf = next(h for h in h_same if h.startswith("ra_csrf="))
    assert "HttpOnly" not in csrf  # 双提交令牌需前端 JS 可读
    assert "samesite=lax" in csrf.lower()

    h_cross = _headers(True)
    access2 = next(h for h in h_cross if h.startswith("ra_access=tok-abc"))
    assert "samesite=none" in access2.lower()
    assert "secure" in access2.lower()


# ---- CSRF 双提交中间件 ----


@pytest_asyncio.fixture
async def bare_client() -> AsyncIterator[AsyncClient]:
    from app.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def test_csrf_matrix_for_cookie_requests(bare_client):  # type: ignore[no-untyped-def]
    c = bare_client
    c.cookies.set("ra_access", "dummy-token")

    # 1) 缺 X-CSRF-Token → 403 CSRF_FAILED
    r = await c.post("/api/v1/admin/tenants", json={"name": "x"})
    assert r.status_code == 403
    assert r.json()["code"] == "CSRF_FAILED"

    # 2) 错 token → 403 CSRF_FAILED
    c.cookies.set("ra_csrf", "csrf-ok-value")
    r2 = await c.post(
        "/api/v1/admin/tenants", json={"name": "x"}, headers={"X-CSRF-Token": "wrong-value"}
    )
    assert r2.status_code == 403
    assert r2.json()["code"] == "CSRF_FAILED"

    # 3) 正确 token → 通过 CSRF，进入鉴权（dummy 会话无效 → 401）
    r3 = await c.post(
        "/api/v1/admin/tenants", json={"name": "x"}, headers={"X-CSRF-Token": "csrf-ok-value"}
    )
    assert r3.status_code == 401

    # 4) Header 令牌请求免 CSRF（Authorization / X-Access-Token）→ 401 而非 CSRF 403
    r4 = await c.post(
        "/api/v1/admin/tenants", json={"name": "x"}, headers={"Authorization": "Bearer invalid"}
    )
    assert r4.status_code == 401
    r5 = await c.post(
        "/api/v1/admin/tenants", json={"name": "x"}, headers={"X-Access-Token": "invalid"}
    )
    assert r5.status_code == 401

    # 5) 公开回调豁免：webhook / pay 不因 Cookie 缺 CSRF 而 403
    for path in ("/api/v1/webhook/wechat", "/api/v1/pay/alipay/notify"):
        rx = await c.post(path, content=b"payload")
        assert not (rx.status_code == 403 and rx.json().get("code") == "CSRF_FAILED"), path


async def test_csrf_not_applied_to_safe_methods(bare_client):  # type: ignore[no-untyped-def]
    c = bare_client
    c.cookies.set("ra_access", "dummy-token")
    r = await c.get("/api/v1/ops/health")
    assert r.status_code == 200


# ---- 安全响应头 + CSP ----


def test_security_headers_helper():  # type: ignore[no-untyped-def]
    from app.core.web_security import security_headers

    h = security_headers(
        "/admin/", is_prod=True, cors_origins=["https://admin.example.com"], admin_strict_csp=True
    )
    assert h["X-Content-Type-Options"] == "nosniff"
    assert h["X-Frame-Options"] == "DENY"
    assert h["Strict-Transport-Security"].startswith("max-age=31536000")
    csp = h["Content-Security-Policy"]
    assert "script-src 'self'" in csp
    assert "connect-src 'self' https://admin.example.com" in csp
    assert "frame-ancestors 'none'" in csp

    # 旧单页回落（admin_strict_csp=False）不施加 CSP，避免阻挡内联脚本
    h_legacy = security_headers("/admin/", is_prod=False, admin_strict_csp=False)
    assert "Content-Security-Policy" not in h_legacy
    assert "Strict-Transport-Security" not in h_legacy

    # 非 /admin 路径不加 CSP
    h_api = security_headers("/api/v1/ops/health", is_prod=False, admin_strict_csp=True)
    assert "Content-Security-Policy" not in h_api


async def test_security_headers_on_responses(bare_client):  # type: ignore[no-untyped-def]
    r = await bare_client.get("/api/v1/ops/health")
    assert r.headers["X-Content-Type-Options"] == "nosniff"
    assert r.headers["Referrer-Policy"] == "strict-origin-when-cross-origin"
    assert r.headers["X-Frame-Options"] == "DENY"


# ---- CORS 白名单响应（新建 app 实例验证） ----


async def test_cors_whitelist_headers(monkeypatch):  # type: ignore[no-untyped-def]
    from app import main as main_mod

    monkeypatch.setattr(main_mod.settings, "cors_origins", "https://admin.example.com")
    app2 = main_mod.create_app()
    transport = ASGITransport(app=app2)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        ok = await c.get("/api/v1/ops/health", headers={"Origin": "https://admin.example.com"})
        assert ok.headers.get("access-control-allow-origin") == "https://admin.example.com"
        assert ok.headers.get("access-control-allow-credentials") == "true"

        other = await c.get("/api/v1/ops/health", headers={"Origin": "https://evil.example.com"})
        assert "access-control-allow-origin" not in other.headers

        pre = await c.options(
            "/api/v1/admin/tenants",
            headers={
                "Origin": "https://admin.example.com",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,x-csrf-token",
            },
        )
        assert pre.status_code == 200
        assert "x-csrf-token" in pre.headers.get("access-control-allow-headers", "").lower()


# ---- 静态挂载：/admin 回落 admin-legacy + /admin-legacy 可访问 ----


async def test_admin_static_fallback_mount(bare_client):  # type: ignore[no-untyped-def]
    r = await bare_client.get("/admin/")
    assert r.status_code == 200
    assert "管理后台" in r.text
    legacy = await bare_client.get("/admin-legacy/")
    assert legacy.status_code == 200


async def test_admin_spa_dist_mount_with_strict_csp(monkeypatch):  # type: ignore[no-untyped-def]
    """新 SPA dist 存在时：/admin/ 服务 SPA html 且带严格 CSP（无 dist 时 skip）。"""
    from pathlib import Path

    from app import main as main_mod

    dist = Path(__file__).resolve().parents[3] / "admin-web" / "dist"
    if not (dist / "index.html").is_file():
        pytest.skip("admin-web/dist 未构建（CI 由 web-admin job 单独构建校验）")
    monkeypatch.setattr(main_mod.settings, "admin_static_dir", str(dist))
    app2 = main_mod.create_app()
    assert app2.state.admin_strict_csp is True
    transport = ASGITransport(app=app2)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/admin/")
        assert r.status_code == 200
        csp = r.headers.get("content-security-policy", "")
        assert "script-src 'self'" in csp
        assert "frame-ancestors 'none'" in csp
