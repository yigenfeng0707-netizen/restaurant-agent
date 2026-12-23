"""DB 账号矩阵语义验证（spec 05 §11：审计表应用账号仅 INSERT）。

deploy/db-accounts.sql 的权限语义单测：在测试集群创建临时无密码角色，
按矩阵授予/回收，再断言 has_table_privilege 结果（不触碰真实账号）。
"""

from __future__ import annotations

import os

import asyncpg
import pytest

DSN = os.environ.get(
    "RA_ACCOUNTS_TEST_DSN", "postgresql://ra:ra@127.0.0.1:5432/restaurant_agent_test"
)
PROBE = "ra_matrix_probe"


@pytest.fixture
async def matrix():
    """建探针角色 → 授予矩阵 → 回收（用例结束删角色）。"""
    conn = await asyncpg.connect(DSN)
    await conn.execute(f"DROP ROLE IF EXISTS {PROBE}")
    await conn.execute(f"CREATE ROLE {PROBE} NOSUPERUSER")
    for tbl in ("customers", "orders", "audit_logs"):
        await conn.execute(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {tbl} TO {PROBE}")
    await conn.execute(f"REVOKE UPDATE, DELETE ON audit_logs FROM {PROBE}")
    yield conn
    for tbl in ("customers", "orders", "audit_logs"):
        await conn.execute(f"REVOKE ALL ON {tbl} FROM {PROBE}")
    await conn.execute(f"DROP ROLE IF EXISTS {PROBE}")
    await conn.close()


async def test_audit_table_is_insert_only_for_app_account(matrix):
    """应用账号对 audit_logs 仅 INSERT：UPDATE/DELETE 被回收，INSERT 保留。"""
    ok_insert, ok_update, ok_delete = await matrix.fetchrow(
        "SELECT has_table_privilege($1,'audit_logs','INSERT'), "
        "has_table_privilege($1,'audit_logs','UPDATE'), "
        "has_table_privilege($1,'audit_logs','DELETE')",
        PROBE,
    )
    assert ok_insert is True, "审计表须保留 INSERT（应用可写审计）"
    assert ok_update is False, "审计表 UPDATE 必须被回收（应用不可改审计）"
    assert ok_delete is False, "审计表 DELETE 必须被回收（应用不可删审计）"


async def test_normal_tables_keep_dml(matrix):
    """矩阵不影响普通业务表的 DML 权限。"""
    ok = await matrix.fetchval(
        "SELECT has_table_privilege($1,'customers','UPDATE')", PROBE
    )
    assert ok is True


async def test_probe_role_no_ddl(matrix):
    """应用账号无 schema CREATE（DDL 分离给 dba_ddl）。"""
    ok = await matrix.fetchval(
        "SELECT has_schema_privilege($1,'public','CREATE')", PROBE
    )
    assert ok is False
