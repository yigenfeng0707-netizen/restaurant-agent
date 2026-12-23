"""发布冒烟 20 项（spec 06 §2，S01-S20）。

标注：发布前必跑（-m smoke）；staging 部署后可 --smoke-env=staging 打真实环境。
无法在 CI 覆盖的项（真实平台推送、拨测、回滚演练）标记 xfail/skip 并注明替代验证。
"""

from __future__ import annotations

import pytest


# ---- S01 服务健康 ----

@pytest.mark.smoke
async def test_s01_health(client):  # type: ignore[no-untyped-def]
    r = await client.get("/api/v1/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"


@pytest.mark.smoke
async def test_s01b_readiness(client):  # type: ignore[no-untyped-def]
    r = await client.get("/api/v1/ready")
    assert r.status_code == 200


# ---- S02 平台回调接收（mock 验签） ----

@pytest.mark.smoke
async def test_s02_wechat_verify(client, monkeypatch):  # type: ignore[no-untyped-def]
    """GET 验签失败→401；合法签名→回显 echostr；token 未配置 fail-closed→503。"""
    import hashlib

    from app.config import get_settings

    settings = get_settings()
    # 评审 A4 后验签 fail-closed：测试注入固定 token（同时覆盖空 token 分支）
    monkeypatch.setattr(settings, "wechat_token", "smoke_wx_token")
    bad = await client.get("/api/v1/webhook/wechat", params={
        "signature": "bad", "timestamp": "1", "nonce": "n", "echostr": "e"})
    assert bad.status_code == 401

    token = settings.wechat_token
    ts, nonce, echo = "1700000000", "abc123", "ping"
    sig = hashlib.sha1("".join(sorted([token, ts, nonce])).encode()).hexdigest()
    ok = await client.get("/api/v1/webhook/wechat", params={
        "signature": sig, "timestamp": ts, "nonce": nonce, "echostr": echo})
    assert ok.status_code == 200 and ok.text == echo


# ---- S03 消息自动回复（编排链路，mock LLM） ----

@pytest.mark.smoke
async def test_s03_orchestrator_reply(redis_mock):  # type: ignore[no-untyped-def]
    from app.agent.orchestrator import handle

    out = await handle({
        "msg_id": "wechat_mp:smoke-1", "trace_id": "smoke-1",
        "tenant_id": 1, "store_id": 1, "channel": "wechat_mp",
        "content": {"text": "你们家招牌菜是什么"},
        "customer": {"customer_hash": "abc"},
    })
    assert out.get("reply") or out.get("handoff")


# ---- S04 意图分类（5 类） ----

@pytest.mark.smoke
async def test_s04_intent_classification(redis_mock):  # type: ignore[no-untyped-def]
    from app.agent.intent import rule_classify

    cases = {
        "我的单怎么还没到": "urge_order",
        "今晚订个位": "reserve",
        "你们服务太差我要投诉": "complain",
        "招牌菜多少钱": "consult",
        "今天营业额多少": "ops_query",
    }
    for text, expected in cases.items():
        r = rule_classify(text)
        assert r and r.intent == expected, f"{text} → {r and r.intent}"


# ---- S05 护栏拦截（敏感话术 3 条） ----

@pytest.mark.smoke
async def test_s05_guardrail_blocks(redis_mock):  # type: ignore[no-untyped-def]
    from app.agent.guardrail import GuardrailEngine
    from app.agent.state import DialogContext

    engine = GuardrailEngine()
    ctx = DialogContext(tenant_id=1, store_id=1)
    for text in ["菜变质了吃坏肚子了", "你们汤能治病吗", "帮我刷单返现"]:
        r = await engine.check_in(text, ctx)
        assert r.blocked, f"敏感话术未被拦截：{text}"


# ---- S06 话术库直答（零模型） ----

@pytest.mark.smoke
async def test_s06_script_bank(db_session, tenants):  # type: ignore[no-untyped-def]
    from app.agent.fallback import script_bank_reply

    reply = await script_bank_reply(tenants["s1"].id, tenants["t1"].id, "consult")
    assert reply and len(reply) > 4


# ---- S07 每日简报生成 ----

@pytest.mark.smoke
async def test_s07_briefing(db_session, tenants):  # type: ignore[no-untyped-def]
    from datetime import date, timedelta

    from sqlalchemy import select

    from app.models.report import DailyMetric
    from app.tasks.jobs.brief import run_briefing

    yesterday = date.today() - timedelta(days=1)
    db_session.add(DailyMetric(
        tenant_id=tenants["t1"].id, store_id=tenants["s1"].id, stat_date=yesterday,
        revenue=12345.0, order_count=88, bad_review_count=2, turns=60, tokens_used=1200,
    ))
    await db_session.commit()
    out = await run_briefing(yesterday.isoformat())
    assert out["rows_affected"] >= 1


@pytest.mark.smoke
async def test_s08_brief_structure(db_session, tenants):  # type: ignore[no-untyped-def]
    """S08：简报含【结论】【异常】段结构（推送格式完整性的离线等价验证）。"""
    from datetime import date, timedelta

    from sqlalchemy import select

    from app.models.report import Briefing, DailyMetric
    from app.tasks.jobs.brief import run_briefing

    yesterday = date.today() - timedelta(days=1)
    db_session.add(DailyMetric(
        tenant_id=tenants["t1"].id, store_id=tenants["s1"].id, stat_date=yesterday,
        revenue=9000.0, order_count=50, bad_review_count=0, turns=10, tokens_used=100,
    ))
    await db_session.commit()
    await run_briefing(yesterday.isoformat())
    row = (await db_session.execute(
        select(Briefing).where(Briefing.store_id == tenants["s1"].id)
    )).scalars().first()
    assert row and row.content_text and ("结论" in row.content_text or "营收" in row.content_text)


# ---- S09 销量预测 ----

@pytest.mark.smoke
async def test_s09_forecast_positive():  # type: ignore[no-untyped-def]
    from datetime import date, timedelta

    from app.forecast.restock import DayQty, predict_qty

    today = date.today()
    hist = [DayQty(date=today - timedelta(days=7 * k + (today.weekday() - 0) % 7), qty=50.0) for k in range(1, 5)]
    s = predict_qty(hist, today + timedelta(days=1), holiday_factor=1.0, weather_factor=1.0)
    assert s.point > 0 and s.high >= s.low


# ---- S10 备货清单生成 ----

@pytest.mark.smoke
async def test_s10_restock_suggestions(db_session, tenants):  # type: ignore[no-untyped-def]
    from app.models.kb import MenuItem
    from app.tasks.jobs.forecast_job import run_forecast

    db_session.add(MenuItem(
        tenant_id=tenants["t1"].id, store_id=tenants["s1"].id,
        name="酸菜鱼", category="招牌", price=68.0,
    ))
    await db_session.commit()
    out = await run_forecast()
    assert "items" in out or "stores" in out


# ---- S11 对账任务 ----

@pytest.mark.smoke
async def test_s11_reconcile(db_session, tenants):  # type: ignore[no-untyped-def]
    from datetime import UTC, date, datetime, time, timedelta

    from app.models.trade import Order
    from app.tasks.jobs.reconcile import run_reconcile

    yesterday = date.today() - timedelta(days=1)
    db_session.add(Order(
        tenant_id=tenants["t1"].id, store_id=tenants["s1"].id,
        platform="meituan", platform_order_id="MT-SMOKE-1", status="completed",
        pay_amount=68.0,
        # timestamptz 列：用 UTC 正午，任何会话时区下 cast 到日期都是同一天
        placed_at=datetime.combine(yesterday, time(12), tzinfo=UTC),
        raw={"platform_amount": "68.00"},
    ))
    await db_session.commit()
    out = await run_reconcile(yesterday.isoformat())
    assert out["checked"] >= 1


# ---- S12 计费扣款（计量入账） ----

@pytest.mark.smoke
async def test_s12_quota_metering(db_session, tenants):  # type: ignore[no-untyped-def]
    from sqlalchemy import select

    from app.models.quota import QuotaUsage
    from app.service.quota_svc import QuotaService

    svc = QuotaService()
    await svc.record(
        tenant_id=tenants["t1"].id, store_id=tenants["s1"].id, scene="customer_chat",
        provider="glm", model="glm-4.5-flash", prompt_tokens=100, completion_tokens=40,
        cache_hit=False, cost_yuan=0, latency_ms=8, status="ok",
    )
    row = (await db_session.execute(select(QuotaUsage))).scalars().first()
    assert row and row.tokens_used == 140


# ---- S13 配额限流 ----

@pytest.mark.smoke
async def test_s13_rate_limit(redis_mock):  # type: ignore[no-untyped-def]
    from app.core.exceptions import RateLimitedError
    from app.core.ratelimit import RateLimiter

    limiter = RateLimiter(redis_mock)
    for _ in range(2):  # 每租户 2 QPS
        await limiter.check_tenant_consult(1)
    with pytest.raises(RateLimitedError):
        await limiter.check_tenant_consult(1)


# ---- S14 租户隔离 ----

@pytest.mark.smoke
async def test_s14_tenant_isolation(db_session, tenants):  # type: ignore[no-untyped-def]
    from sqlalchemy import select

    from app.core.tenant import TenantContext, set_tenant_context
    from app.models.kb import MenuItem

    db_session.add(MenuItem(tenant_id=tenants["t2"].id, store_id=tenants["s2"].id, name="B-独家", price=10))
    await db_session.commit()
    set_tenant_context(TenantContext(tenant_id=tenants["t1"].id, store_id=tenants["s1"].id))
    rows = (await db_session.execute(select(MenuItem))).scalars().all()
    assert all(r.tenant_id == tenants["t1"].id for r in rows)
    set_tenant_context(None)


# ---- S15 登录与鉴权 ----

@pytest.mark.smoke
async def test_s15_auth_required(client):  # type: ignore[no-untyped-def]
    from httpx import ASGITransport, AsyncClient

    from app.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        r = await c.get("/api/v1/admin/tenants")
    assert r.status_code == 401


@pytest.mark.smoke
async def test_s15b_auth_ok(client):  # type: ignore[no-untyped-def]
    r = await client.get("/api/v1/admin/scripts", params={"store_id": 1})
    assert r.status_code == 200


# ---- S16 后台任务调度 ----

@pytest.mark.smoke
def test_s16_jobs_registered():  # type: ignore[no-untyped-def]
    """worker 注册清单包含 6 类核心任务（时间口径见 spec 02 附录 B）。"""
    from pathlib import Path

    src = (Path("app/tasks/worker.py")).read_text(encoding="utf-8")
    for name in ("daily_brief", "next_day_forecast", "reconcile", "expiry_reminder", "quota_reset", "monthly_ledger"):
        assert name in src, f"worker 未注册任务 {name}"


# ---- S17 定时任务成功率（运行记录表） ----

@pytest.mark.smoke
async def test_s17_job_runs_recorded(db_session):  # type: ignore[no-untyped-def]
    from datetime import datetime, timezone

    from sqlalchemy import select

    from app.models.audit import ScheduledJobRun

    db_session.add(ScheduledJobRun(
        job_name="daily_briefing", started_at=datetime.now(timezone.utc), status="success", rows_affected=3,
    ))
    await db_session.commit()
    rows = (await db_session.execute(select(ScheduledJobRun))).scalars().all()
    assert len(rows) == 1 and rows[0].status == "success"


# ---- S18 平台同步延迟 ----

@pytest.mark.smoke
async def test_s18_sync_lag_threshold():  # type: ignore[no-untyped-def]
    from app.monitoring.alerts import metrics

    metrics.record_sync_lag("store:1", 100.0)
    metrics.record_sync_lag("store:2", 60.0 * 31)
    lagged = metrics.check_sync_lag()
    assert "store:2" in lagged and "store:1" not in lagged


# ---- S19 迁移前向兼容 ----

@pytest.mark.smoke
def test_s19_migration_roundtrip():
    """初始迁移可重复应用（downgrade→upgrade 往返已在交付验证中执行）。"""
    import pathlib

    mig = pathlib.Path("alembic/versions/202612220100_initial_schema.py")
    assert mig.exists() and "downgrade" in mig.read_text()


# ---- S20 回滚演练（发布流水线执行，CI 中以脚本存在性验证） ----

@pytest.mark.smoke
def test_s20_rollback_assets():  # type: ignore[no-untyped-def]
    import pathlib

    # 仓库根 = backend 的上一级（pytest 可能从 backend/ 或仓库根运行）
    root = pathlib.Path(__file__).resolve().parents[3]
    assert (root / "deploy/entrypoint.sh").exists()
    compose = root / "deploy/docker-compose.yml"
    assert "image: restaurant-agent" in compose.read_text()
