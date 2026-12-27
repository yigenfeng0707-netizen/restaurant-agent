"""运维探针与操作面（spec 01 §4.4）：health/readiness/metrics/灰度/熔断。

E1-02：/ops/metrics、/ops/circuits、灰度与熔断复位仅平台角色可访问；
健康/就绪探针保持公开供负载均衡与拨测使用。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.api.deps import Principal, require_platform_perm
from app.config import get_settings
from app.core.redis import get_redis
from app.service.audit_svc import write_audit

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
    except Exception:
        checks["redis"] = "down"
    from sqlalchemy import text

    from app.db.session import AsyncSessionFactory

    try:
        async with AsyncSessionFactory() as session:
            await session.execute(text("SELECT 1"))
        checks["db"] = "ok"
    except Exception:
        checks["db"] = "down"
    status = "ok" if all(v == "ok" for v in checks.values()) else "degraded"
    return {"status": status, "checks": checks}


@router.get("/metrics", summary="指标 JSON（仅平台角色/监控抓取）")
async def metrics(
    principal: Annotated[Principal, Depends(require_platform_perm("platform:ops:read"))],
) -> dict:
    from app.monitoring.alerts import metrics as metrics_registry

    return metrics_registry.snapshot()


@router.post("/gray/on", summary="开启灰度（发布流水线调用，仅平台角色）")
async def gray_on(
    principal: Annotated[Principal, Depends(require_platform_perm("platform:ops:write"))],
) -> dict:
    redis = get_redis()
    await redis.set("ra:gray:enabled", "1", ex=7 * 86400)
    await write_audit(
        action="config.update",
        resource="gray",
        actor_id=principal.user_id,
        actor_type="user",
        tenant_id=principal.tenant_id,
        detail={"action": "gray_on"},
    )
    return {"enabled": True}


@router.post("/gray/off", summary="关闭灰度（全量，仅平台角色）")
async def gray_off(
    principal: Annotated[Principal, Depends(require_platform_perm("platform:ops:write"))],
) -> dict:
    redis = get_redis()
    await redis.delete("ra:gray:enabled")
    await write_audit(
        action="config.update",
        resource="gray",
        actor_id=principal.user_id,
        actor_type="user",
        tenant_id=principal.tenant_id,
        detail={"action": "gray_off"},
    )
    return {"enabled": False}


@router.get("/circuits", summary="熔断状态查看（LLM 降级链，仅平台角色）")
async def circuits(
    principal: Annotated[Principal, Depends(require_platform_perm("platform:ops:read"))],
) -> dict:
    from app.llm.gateway.client import gateway

    return gateway.circuit_status()


@router.post("/circuits/reset", summary="复位熔断（指定 model 或全量，仅平台角色）")
async def circuits_reset(
    principal: Annotated[Principal, Depends(require_platform_perm("platform:ops:write"))],
    model: str | None = None,
) -> dict:
    from app.llm.gateway.client import gateway

    result = gateway.reset_circuit(model)
    await write_audit(
        action="config.update",
        resource="llm_circuit",
        actor_id=principal.user_id,
        actor_type="user",
        tenant_id=principal.tenant_id,
        detail={"action": "circuit_reset", "result": "ok"},
    )
    return result
