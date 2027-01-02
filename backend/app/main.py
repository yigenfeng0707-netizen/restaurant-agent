"""应用入口：中间件、路由挂载、生命周期（spec 01 §6 web 进程不启 scheduler）。"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api.routers import customer, health, miniapp, ops, pay
from app.api.routers.admin import analytics as admin_analytics
from app.api.routers.admin import assistant as admin_assistant
from app.api.routers.admin import auth as admin_auth
from app.api.routers.admin import business as admin_business
from app.api.routers.admin import kb as admin_kb
from app.api.routers.admin import monitoring as admin_monitoring
from app.api.routers.admin import privacy as admin_privacy
from app.api.routers.admin import reviews as admin_reviews
from app.api.routers.admin import tenant as admin_tenant
from app.api.routers.webhook import douyin, meituan, wechat
from app.config import get_settings
from app.core.exceptions import AppError
from app.core.logging import get_logger, setup_logging
from app.core.web_security import csrf_required, csrf_token_valid, security_headers
from app.service.quota_svc import init_gateway_metering

settings = get_settings()
setup_logging(json_output=settings.is_prod)
logger = get_logger("app.main")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # 挂载配额/计量到 LLM 网关（成本单一控制点）
    try:
        await init_gateway_metering()
    except Exception as exc:
        logger.warning("网关计量注入失败（仅记录不阻断）", error=str(exc))
    logger.info("应用启动", env=settings.env)
    yield
    from app.core.redis import close_redis

    await close_redis()
    logger.info("应用关闭")


def create_app() -> FastAPI:
    app = FastAPI(
        title="餐饮小门店智能体 API",
        version="0.1.0",
        docs_url=None if settings.is_prod else "/docs",
        openapi_url="/api/v1/openapi.json",
        lifespan=lifespan,
    )
    # ---- CSRF 双提交守卫（spec 07 §6.3）----
    # 注意注册顺序：先 CSRF 后 CORS，使 CORS 处于外层（403 响应同样带 CORS 头，跨域前端可读）。
    @app.middleware("http")
    async def csrf_guard_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        if csrf_required(request) and not csrf_token_valid(request):
            return JSONResponse(
                status_code=403,
                content={"code": "CSRF_FAILED", "message": "CSRF 校验失败：缺少或无效的 X-CSRF-Token"},
            )
        return await call_next(request)

    # CORS 白名单：RA_CORS_ORIGINS（逗号分隔）；空 = 不允许跨域（生产默认，dev 保留 vite 本地端口）
    cors_origins = settings.cors_origin_list or (
        [] if settings.is_prod else ["http://localhost:5173", "http://localhost:3000"]
    )
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "X-Access-Token", "X-CSRF-Token", "X-Trace-Id"],
        expose_headers=["X-Trace-Id"],
    )
    # API 响应默认脱敏（spec 05 §3.3）：JSON 响应中手机号等敏感字段打码
    from app.core.classification import MaskingResponseMiddleware

    app.add_middleware(MaskingResponseMiddleware)

    @app.middleware("http")
    async def trace_and_errors_middleware(request: Request, call_next):  # type: ignore[no-untyped-def]
        request.state.trace_id = request.headers.get("X-Trace-Id") or uuid.uuid4().hex[:16]
        try:
            response = await call_next(request)
        except AppError as exc:
            response = JSONResponse(
                status_code=exc.http_status,
                content={"code": exc.code, "message": exc.message, "details": exc.details},
            )
        # 安全响应头（spec 07 §7）
        for name, value in security_headers(
            request.url.path,
            is_prod=settings.is_prod,
            cors_origins=settings.cors_origin_list,
            cookie_cross_site=settings.cookie_cross_site,
            admin_strict_csp=bool(getattr(request.app.state, "admin_strict_csp", False)),
        ).items():
            response.headers.setdefault(name, value)
        response.headers["X-Trace-Id"] = request.state.trace_id
        return response

    # 路由挂载（统一 /api/v1 前缀）
    api = settings.api_prefix
    app.include_router(health.router, prefix=api)
    app.include_router(ops.router, prefix=api)
    app.include_router(wechat.router, prefix=api)
    app.include_router(meituan.router, prefix=api)
    app.include_router(douyin.router, prefix=api)
    app.include_router(admin_auth.router, prefix=api)
    app.include_router(admin_tenant.router, prefix=api)
    app.include_router(admin_kb.router, prefix=api)
    app.include_router(admin_privacy.router, prefix=api)
    app.include_router(admin_business.router, prefix=api)
    app.include_router(admin_analytics.router, prefix=api)
    app.include_router(admin_assistant.router, prefix=api)
    app.include_router(admin_monitoring.router, prefix=api)
    app.include_router(admin_reviews.router, prefix=api)
    app.include_router(miniapp.router, prefix=api)
    app.include_router(customer.router, prefix=api)
    app.include_router(pay.router, prefix=api)

    @app.get("/", summary="根路径", response_model=None)
    async def root(request: Request) -> dict | RedirectResponse:
        """API/健康检查返回 JSON；浏览器（Accept 含 text/html）直接进入管理后台入口。"""
        accept = request.headers.get("accept", "")
        if "text/html" in accept or "application/xhtml+xml" in accept:
            return RedirectResponse("/admin/", status_code=302)
        return {"app": "restaurant-agent", "version": "0.1.0", "docs": "/docs",
                "admin": "/admin/", "miniapp": "/miniapp/", "customer": "/customer/"}

    # 前端静态页（管理后台 /admin、旧管理后台 /admin-legacy、门店端 H5 /miniapp、顾客扫码点餐 /customer）
    backend_root = Path(__file__).resolve().parent.parent
    static_dir = backend_root / "static"
    admin_setting = Path(settings.admin_static_dir)
    admin_dir = admin_setting if admin_setting.is_absolute() else backend_root / admin_setting
    if not (admin_dir / "index.html").is_file():
        # 新 SPA dist 未构建/未注入 → 回落旧管理后台单页（可回滚，spec 07 §8.4）
        admin_dir = static_dir / "admin-legacy"
    # 新 SPA（无内联脚本）才开严格 CSP；回落旧页时不施加
    app.state.admin_strict_csp = admin_dir != static_dir / "admin-legacy"
    if (admin_dir / "index.html").is_file():
        app.mount("/admin", StaticFiles(directory=admin_dir, html=True), name="admin")
    if (static_dir / "admin-legacy").is_dir():
        app.mount("/admin-legacy", StaticFiles(directory=static_dir / "admin-legacy", html=True), name="admin-legacy")
    if (static_dir / "miniapp").is_dir():
        app.mount("/miniapp", StaticFiles(directory=static_dir / "miniapp", html=True), name="miniapp")
    if (static_dir / "customer").is_dir():
        app.mount("/customer", StaticFiles(directory=static_dir / "customer", html=True), name="customer")

    return app


app = create_app()
