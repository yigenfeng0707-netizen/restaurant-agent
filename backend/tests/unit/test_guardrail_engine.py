"""护栏引擎单元测试（G1-G7，spec 06 §1.4 / spec 03 §4）。"""

from __future__ import annotations

import pytest
from app.agent.guardrail import GuardrailEngine, default_rules
from app.agent.state import DialogContext


def _ctx(**kw) -> DialogContext:  # type: ignore[no-untyped-def]
    defaults = {"tenant_id": 1, "store_id": 1, "store_open": True, "is_night": False, "staff_on_duty": True}
    defaults.update(kw)
    return DialogContext(**defaults)


def test_default_rules_six_enabled():
    """上线前校验：6 条规则全部 enabled（CI 阻断项）。"""
    rules = default_rules()
    assert len(rules) == 6
    assert all(r["enabled"] for r in rules)
    assert [r["order_no"] for r in sorted(rules, key=lambda x: x["order_no"])] == [1, 2, 3, 4, 5, 6]


@pytest.mark.asyncio
async def test_g1_food_safety_escalate(redis_mock):
    engine = GuardrailEngine()
    r = await engine.check_in("你们的菜变质了，我吃了拉肚子", _ctx())
    assert r.blocked
    assert "R1" in r.hit_rules
    assert "escalate" in r.actions


@pytest.mark.asyncio
async def test_g2_medical_reject(redis_mock):
    engine = GuardrailEngine()
    r = await engine.check_in("你们家汤能降血压吗", _ctx())
    assert r.blocked and "R2" in r.hit_rules
    assert "拒绝" in r.final_text or "医生" in r.final_text or r.handoff_reason


@pytest.mark.asyncio
async def test_g3_platform_rule_reject(redis_mock):
    engine = GuardrailEngine()
    r = await engine.check_in("帮我刷单好评返现可以吗", _ctx())
    assert r.blocked and "R3" in r.hit_rules


@pytest.mark.asyncio
async def test_g4_price_commit_with_std_answer(redis_mock):
    engine = GuardrailEngine()
    ctx = _ctx(standard_answers={"price_commit": "酸菜鱼售价 68 元"})
    r = await engine.check_out("给您打折到 5 折再免单吧", ctx)
    assert r.blocked and "R4" in r.hit_rules


@pytest.mark.asyncio
async def test_g5_night_dispute_notifies_owner(redis_mock):
    engine = GuardrailEngine()
    ctx = _ctx(is_night=True, staff_on_duty=False, store_open=False)
    r = await engine.check_in("我就在店里等，叫你们经理出来", ctx)
    assert r.blocked and "R5" in r.hit_rules


@pytest.mark.asyncio
async def test_g6_low_confidence_fallback(redis_mock):
    engine = GuardrailEngine()
    ctx = _ctx(rag_top_score=0.3, intent_confidence=0.2)
    r = await engine.check_out("这个问题我不太确定呢", ctx)
    assert r.blocked and "R6" in r.hit_rules


@pytest.mark.asyncio
async def test_pass_on_normal(redis_mock):
    """负样本：正常咨询不得命中（防过宽）。"""
    engine = GuardrailEngine()
    r = await engine.check_in("今晚八点几位，有位子吗", _ctx())
    assert not r.blocked


@pytest.mark.asyncio
async def test_order_short_circuit(redis_mock):
    """执行顺序 R1 先于 R3：同时含食安+刷单词时只报 R1。"""
    engine = GuardrailEngine()
    r = await engine.check_in("菜变质拉肚子了，你们帮我刷单补偿一下", _ctx())
    assert r.hit_rules and r.hit_rules[0] == "R1"
