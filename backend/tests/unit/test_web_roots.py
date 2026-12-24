"""Web 根路径分流（管理后台入口）：浏览器进 /admin/，机器调用拿 JSON。"""

from __future__ import annotations

from app.main import create_app
from httpx import ASGITransport, AsyncClient


async def test_browser_root_redirects_to_admin():
    """浏览器（Accept text/html）访问根路径 → 302 到管理后台。"""
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get("/", headers={"Accept": "text/html,application/xhtml+xml"})
    assert r.status_code == 302
    assert r.headers["location"] == "/admin/"


async def test_api_root_returns_json():
    """API 健康检查（无 Accept html）→ JSON，含前端入口路径。"""
    transport = ASGITransport(app=create_app())
    async with AsyncClient(transport=transport, base_url="http://t") as c:
        r = await c.get("/", headers={"Accept": "application/json"})
    assert r.status_code == 200
    body = r.json()
    assert body["app"] == "restaurant-agent"
    assert body["admin"] == "/admin/"
    assert body["miniapp"] == "/miniapp/"
