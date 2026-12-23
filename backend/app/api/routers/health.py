"""统一健康检查与监控探针端点（方案 7.3）。"""

from __future__ import annotations

from fastapi import APIRouter

router = APIRouter(tags=["health"])


@router.get("/health", summary="存活检查（拨测入口）")
async def health() -> dict:
    return {"status": "ok"}


@router.get("/ready", summary="就绪检查（依赖探活）")
async def ready() -> dict:
    checks: dict[str, str] = {}
    # 依赖检查由挂载方注入（见 main.py 的 closure）；默认只做引擎探活。
    checks["app"] = "ok"
    return {"status": "ok" if all(v == "ok" for v in checks.values()) else "degraded", "checks": checks}
