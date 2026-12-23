"""运维探针与操作面（spec 01 §4.4）：health/readiness/metrics/灰度/熔断。"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from typing import Annotated

from app.api.deps import Principal, require_perm
from app.core.redis import get_redis
from app.config import get_settings

router = APIRouter(prefix="/ops", tags=["ops"])
settings = get_settings()


@router.get("/health", summary="存活检查（拨测入口，不依赖任何下游）")
async def health() -> dict:
    return {"status": "ok"}


@router.get("/readiness", summary="就绪检查（db/redis 依赖探活）")
async def readiness() -> dict:
    checks: dict[str, str] = {"app": "ok"}
    try:
        redis = get_redis()
        await redis.ping()
        checks["redis"] = "ok"
    except Exception:  # noqa: BLE001
        checks["redis"] = "down"
    from sqlalchemy import text

    from app.db.session import AsyncSessionFactory

    try:
        async with AsyncSessionFactory() as session:
            await session.execute(text("SELECT 1"))
        checks["db"] = "ok"
    except Exception:  # noqa: BLE001
        checks["db"] = "down"
    status = "ok" if all(v == "ok" for v in checks.values()) else "degraded"
    return {"status": status, "checks": checks}


@router.get("/metrics", summary="指标 JSON（云监控拨测抓取）")
async def metrics() -> dict:
    from app.monitoring.alerts import metrics as metrics_registry

    return metrics_registry.snapshot()


@router.post("/gray/on", summary="开启灰度（发布流水线调用）")
async def gray_on(principal: Annotated[Principal, Depends(require_perm("tenant:write"))]) -> dict:
    redis = get_redis()
    await redis.set("ra:gray:enabled", "1", ex=7 * 86400)
    return {"enabled": True}


@router.post("/gray/off", summary="关闭灰度（全量）")
async def gray_off(principal: Annotated[Principal, Depends(require_perm("tenant:write"))]) -> dict:
    redis = get_redis()
    await redis.delete("ra:gray:enabled")
    return {"enabled": False}


@router.get("/circuits", summary="熔断状态查看（LLM 降级链）")
async def circuits() -> dict:
    from app.llm.gateway.client import gateway

    return gateway.circuit_status()


@router.post("/circuits/reset", summary="复位熔断（指定 model 或全量）")
async def circuits_reset(
    model: str | None = None,
    principal: Annotated[Principal, Depends(require_perm("tenant:write"))] = None,  # type: ignore[assignment]
) -> dict:
    from app.llm.gateway.client import gateway

    return gateway.reset_circuit(model)
