#!/usr/bin/env python3
"""从 app/models 元数据重新生成初始迁移 alembic/versions/202612220100_initial_schema.py。

模型变更后重跑本脚本（幂等覆盖），再 `alembic upgrade head`。
评审 D1：CreateTable 之外同步生成全部 CreateIndex（此前 32 个二级索引全部丢失）。
评审债务：audit_logs 声明式月分区（PARTITION BY RANGE (created_at)，主键含分区键），
迁移预建当月+未来 3 个月分区，后续分区由 jobs/audit_retention.ensure_audit_partitions 维护。
"""

from __future__ import annotations

import re
from datetime import date

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

PARTITIONED_TABLES = {"audit_logs": "created_at"}
PARTITIONS_AHEAD = 3  # 迁移预建的未来月份数


def _partition_bounds(today: date) -> list[tuple[date, date]]:
    """当月起的连续月份边界 [start, end)。"""
    bounds: list[tuple[date, date]] = []
    year, month = today.year, today.month
    for _ in range(PARTITIONS_AHEAD + 1):
        start = date(year, month, 1)
        if month == 12:
            nxt = date(year + 1, 1, 1)
        else:
            nxt = date(year, month + 1, 1)
        bounds.append((start, nxt))
        year, month = nxt.year, nxt.month
    return bounds


def _compile(stmt) -> str:  # type: ignore[no-untyped-def]
    return str(stmt.compile(dialect=postgresql.dialect())).strip().replace("\n", " ")


def _compile_table(table) -> str:  # type: ignore[no-untyped-def]
    ddl = _compile(CreateTable(table))
    key = PARTITIONED_TABLES.get(table.name)
    if key is None:
        return ddl
    # 分区表：主键必须包含分区键；末尾追加 PARTITION BY
    ddl = re.sub(r"PRIMARY KEY \(([^)]*)\)", lambda m: f"PRIMARY KEY ({m.group(1)}, {key})" if key not in m.group(1) else m.group(0), ddl, count=1)
    assert ddl.endswith(")"), f"unexpected DDL for {table.name}"
    return ddl[:-1] + f" ) PARTITION BY RANGE ({key})"


def main() -> None:
    import sys

    sys.path.insert(0, ".")
    from app.db.base import Base
    import app.models  # noqa: F401

    ddl: list[str] = []
    index_count = 0
    for table in Base.metadata.sorted_tables:
        ddl.append(_compile_table(table))
        for idx in table.indexes:
            ddl.append(_compile(CreateIndex(idx)))
            index_count += 1
    extra = [
        "ALTER TABLE kb_chunks ADD COLUMN tsv tsvector GENERATED ALWAYS AS (to_tsvector('simple', content)) STORED",
        "CREATE INDEX IF NOT EXISTS ix_kbchunks_tsv ON kb_chunks USING gin (tsv)",
        "CREATE INDEX IF NOT EXISTS ix_kbchunks_vec ON kb_chunks USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 64)",
    ]
    # 评审债务：audit_logs 初始分区（当月 + 未来 3 个月；后续由月度任务维护）
    for start, end in _partition_bounds(date.today()):
        name = f"audit_logs_y{start.year}m{start.month:02d}"
        extra.append(
            f"CREATE TABLE IF NOT EXISTS {name} PARTITION OF audit_logs "
            f"FOR VALUES FROM ('{start.isoformat()}') TO ('{end.isoformat()}')"
        )
    drop_order = [t.name for t in reversed(Base.metadata.sorted_tables)]

    lines = ["    'CREATE EXTENSION IF NOT EXISTS vector',"]
    lines += [f"    {s!r}," for s in ddl]
    lines += [f"    {s!r}," for s in extra]

    migration = f'''"""初始 schema：{len(Base.metadata.sorted_tables)} 张表 + {index_count} 个索引 + pgvector 扩展。

Revision ID: 202612220100
Revises:
Create Date: 2026-12-22 01:00:00

由 scripts/gen_initial_migration.py 生成（勿手改 DDL 段，改模型后重跑脚本）。
前向兼容规范（spec 02 §8）：新列可空/带默认；旧列保留一个发布周期；大索引低峰执行。
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "202612220100"
down_revision = None
branch_labels = None
depends_on = None

DDL = [
{chr(10).join(lines)}
]

DROP_ORDER = {drop_order!r}


def upgrade() -> None:
    for stmt in DDL:
        op.execute(sa.text(stmt))


def downgrade() -> None:
    # 仅开发/演练用；生产前向修复优先（DDL 易逆、数据难逆）
    for table in DROP_ORDER:
        op.execute(sa.text(f"DROP TABLE IF EXISTS {{table}} CASCADE"))
'''
    path = "alembic/versions/202612220100_initial_schema.py"
    with open(path, "w", encoding="utf-8") as f:
        f.write(migration)
    print(f"written {path} ({len(Base.metadata.sorted_tables)} tables, {index_count} indexes)")


if __name__ == "__main__":
    main()
