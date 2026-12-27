"""pytest 全局 fixture（spec 06 §1.3）。

策略：
- session 级 event loop（pyproject asyncio_*_loop_scope=session）；
- 导入期 subprocess 跑 alembic 建表（避免 asyncio.run 嵌套与 engine 生命周期冲突）；
- 真实 PostgreSQL（restaurant_agent_test 库），函数级 TRUNCATE 清表保证用例隔离；
- fakeredis 替换全局 Redis（限流/缓存/队列可测）；
- httpx AsyncClient ASGITransport 直连 app（合法 JWT 租户 token）。
"""

from __future__ import annotations

import os
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

# 强制测试环境（在导入 app 之前）
os.environ.setdefault("RA_ENV", "test")
os.environ.setdefault("RA_ENABLE_MOCK_LLM", "true")
# CI 可能注入空值（secret 未配置），空字符串同样视为未配置
if not os.environ.get("RA_DEV_DATA_KEY_B64"):
    os.environ["RA_DEV_DATA_KEY_B64"] = "PcWUNre+WU3XMB8/3e63WiwWFwXn0CZqpp8Eug56wYM="
os.environ.setdefault(
    "RA_DATABASE_URL", "postgresql+asyncpg://ra:ra@127.0.0.1:5432/restaurant_agent_test"
)
os.environ.setdefault("RA_REDIS_URL", "redis://127.0.0.1:6379/15")

BACKEND_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _ensure_schema() -> None:
    """导入期一次性建表（独立进程跑 alembic upgrade head）。"""
    r = subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=BACKEND_DIR, env=dict(os.environ), capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"alembic upgrade 失败：\n{r.stdout}\n{r.stderr}")


_ensure_schema()


@pytest_asyncio.fixture(scope="session")
async def engine():  # type: ignore[no-untyped-def]
    """应用模块级异步引擎（已指向测试库）。"""
    from app.db.session import engine as app_engine

    yield app_engine


async def _truncate_all(app_engine) -> None:  # type: ignore[no-untyped-def]
    async with app_engine.begin() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT tablename FROM pg_tables WHERE schemaname='public' "
                    "AND tablename <> 'alembic_version'"
                )
            )
        ).all()
        if rows:
            names = ", ".join(f'"{r[0]}"' for r in rows)
            await conn.execute(text(f"TRUNCATE {names} RESTART IDENTITY CASCADE"))


@pytest_asyncio.fixture
async def db_session(engine) -> AsyncIterator[AsyncSession]:  # type: ignore[no-untyped-def]
    """函数级会话：进入前清表；租户上下文由具体用例/fixture 设置。"""
    await _truncate_all(engine)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as session:
        yield session


@pytest.fixture(autouse=True)
def redis_mock(monkeypatch) -> Iterator:  # type: ignore[no-untyped-def]
    """fakeredis 替换全局 Redis（函数级新建实例即隔离，无需清理）。"""
    import fakeredis.aioredis

    fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr("app.core.redis._redis", fake)
    yield fake


# ---- 租户与账号 ----

@pytest_asyncio.fixture
async def tenants(db_session):  # type: ignore[no-untyped-def]
    from app.db.tenant import without_tenant_filter
    from app.models.tenant import Store, Tenant

    with without_tenant_filter():
        t1 = Tenant(name="测试商户A", plan_type="standard", quota_tokens_month=250000, status="active")
        t2 = Tenant(name="测试商户B", plan_type="basic", quota_tokens_month=80000, status="active")
        db_session.add_all([t1, t2])
        await db_session.flush()
        s1 = Store(tenant_id=t1.id, name="A-门店1", status="open")
        s2 = Store(tenant_id=t2.id, name="B-门店1", status="open")
        db_session.add_all([s1, s2])
        await db_session.commit()
    return {"t1": t1, "t2": t2, "s1": s1, "s2": s2}


@pytest.fixture
def tenant_ctx(tenants):  # type: ignore[no-untyped-def]
    from app.core.tenant import TenantContext, set_tenant_context

    ctx = TenantContext(tenant_id=tenants["t1"].id, store_id=tenants["s1"].id, role="owner")
    set_tenant_context(ctx)
    yield ctx
    set_tenant_context(None)


@pytest_asyncio.fixture
async def admin_user(db_session, tenants):  # type: ignore[no-untyped-def]
    from app.core.security import hash_password
    from app.models.tenant import User

    user = User(
        tenant_id=tenants["t1"].id, user_type="admin", name="测试管理员",
        phone_mac="adminmac1", password_hash=hash_password("passw0rd!"),
    )
    db_session.add(user)
    await db_session.commit()
    return user


@pytest_asyncio.fixture
async def client(db_session, tenants) -> AsyncIterator[AsyncClient]:  # type: ignore[no-untyped-def]
    """httpx 异步客户端：直连 FastAPI app，携带合法 JWT（对应真实 active 账号）。"""
    from app.core.security import create_access_token, hash_password
    from app.db.session import get_db
    from app.main import app
    from app.models.tenant import User

    user = User(
        tenant_id=tenants["t1"].id,
        user_type="admin",
        name="测试管理员",
        phone_mac="clientmac1",
        password_hash=hash_password("passw0rd!"),
        status="active",
        token_version=1,
    )
    db_session.add(user)
    await db_session.commit()

    token = create_access_token(
        str(user.id),
        claims={"tenant_id": tenants["t1"].id, "role": "tenant_admin", "scope": "admin", "tv": 1},
    )

    async def _override_db() -> AsyncIterator[AsyncSession]:
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport, base_url="http://test", headers={"Authorization": f"Bearer {token}"}
    ) as c:
        yield c
    app.dependency_overrides.clear()
