"""审计日志保留任务（spec 05 §5：审计留 180 天）。

- 每日 02:00 删除 created_at < now - 180d 的 audit_logs 与 guardrail_audit；
- 分批删除（每批 5000 行循环）避免长事务锁表；
- 返回 {audit_deleted, guardrail_deleted}。

评审债务：audit_logs 月分区维护——ensure_audit_partitions（每月 1 日 00:10）预建
当月+未来 2 个月分区（CREATE TABLE IF NOT EXISTS 幂等），迁移只预建 4 个月。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import get_settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.ai import GuardrailAudit
from app.models.audit import AuditLog

logger = get_logger("app.tasks.jobs.audit_retention")

RETENTION_DAYS = 180
BATCH_SIZE = 5000
PARTITIONS_AHEAD = 2  # 预建的未来月份数


@asynccontextmanager
async def _admin_session():
    """维护任务会话：配置了 RA_MIGRATION_DATABASE_URL 时使用 dba_ddl 连接执行 DDL/清理。

    运行时应用账号 app_rw 对 audit_logs 仅 INSERT/SELECT，无 DELETE 与 DDL 权限；
    分区维护与保留期清理属于运维任务，需走迁移专用账号（未配置时回落默认会话）。
    """
    settings = get_settings()
    admin_url = settings.migration_database_url
    if not admin_url or admin_url == settings.database_url:
        async with AsyncSessionFactory() as session:
            yield session
        return
    engine = create_async_engine(admin_url, pool_pre_ping=True)
    try:
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            yield session
    finally:
        await engine.dispose()


async def _batch_delete(session, model, cutoff) -> int:  # type: ignore[no-untyped-def]
    """按批删除旧记录，返回删除总数。

    PostgreSQL 不支持 `DELETE ... LIMIT`，使用 ctid 子查询分批（兼容分区表/普通表）。
    """
    table = model.__tablename__
    if table not in ("audit_logs", "guardrail_audit"):
        raise ValueError(f"不允许清理表: {table}")
    stmt = text(
        f"DELETE FROM {table} WHERE ctid IN ("
        f"SELECT ctid FROM {table} WHERE created_at < :cutoff LIMIT :batch_size)"
    )
    total = 0
    while True:
        result = await session.execute(stmt, {"cutoff": cutoff, "batch_size": BATCH_SIZE})
        deleted = result.rowcount or 0
        total += deleted
        await session.commit()
        if deleted < BATCH_SIZE:
            break
    return total


async def run_audit_retention() -> dict:
    """审计保留期清理主入口。"""
    cutoff = datetime.now(UTC) - timedelta(days=RETENTION_DAYS)
    async with _admin_session() as session:
        audit_deleted = await _batch_delete(session, AuditLog, cutoff)
        guardrail_deleted = await _batch_delete(session, GuardrailAudit, cutoff)
        await session.commit()
    logger.info(
        "审计保留期清理完成",
        audit_deleted=audit_deleted,
        guardrail_deleted=guardrail_deleted,
        retention_days=RETENTION_DAYS,
    )
    return {"audit_deleted": audit_deleted, "guardrail_deleted": guardrail_deleted}


def _month_bounds(today: date) -> list[tuple[date, date]]:
    """上月起连续 PARTITIONS_AHEAD+2 个月的边界（含上月兜底）。"""
    year, month = today.year, today.month
    # 回退一个月作为兜底（时钟漂移/时区边界）
    if month == 1:
        year, month = year - 1, 12
    else:
        month -= 1
    bounds: list[tuple[date, date]] = []
    for _ in range(PARTITIONS_AHEAD + 2):
        start = date(year, month, 1)
        nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
        bounds.append((start, nxt))
        year, month = nxt.year, nxt.month
    return bounds


async def ensure_audit_partitions() -> dict:
    """audit_logs 月分区维护：预建当月+未来 2 个月分区（幂等，每月 1 日 00:10）。"""
    created = 0
    async with _admin_session() as session:
        for start, end in _month_bounds(datetime.now(UTC).date()):
            name = f"audit_logs_y{start.year}m{start.month:02d}"
            stmt = text(
                f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF audit_logs "
                f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
            )
            result = await session.execute(stmt)
            created += 1 if result.rowcount != 0 else 0
        await session.commit()
    logger.info("audit_logs 分区维护完成", partitions_ensured=created)
    return {"partitions_ensured": created}
