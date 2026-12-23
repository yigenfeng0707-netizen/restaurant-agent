"""意图识别 / 备货预测 / 调度分片单元测试。"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.agent.intent import classify, rule_classify
from app.forecast.restock import DayQty, guess_holiday_factor, predict_qty
from app.tasks.scheduler import time_slot


# ---- 意图识别（规则层，S04 的 5 类典型意图） ----

def test_intent_rule_urge_order():
    r = rule_classify("我的单怎么还没到，能不能催一下")
    assert r and r.intent == "urge_order" and r.confidence >= 0.7


def test_intent_rule_reserve():
    r = rule_classify("今晚六点订个四位的位置")
    assert r and r.intent == "reserve"


def test_intent_rule_complain():
    r = rule_classify("太难吃了我要投诉退款")
    assert r and r.intent == "complain"


def test_intent_rule_medical_escalate():
    r = rule_classify("吃完你们家菜拉肚子恶心头晕")
    assert r and r.intent == "escalate"


def test_intent_rule_ops_query():
    r = rule_classify("今天营业额多少，给我看下简报")
    assert r and r.intent == "ops_query"


def test_intent_rule_miss_returns_none():
    assert rule_classify("嗯嗯好的") is None


async def test_intent_classify_falls_back_on_error(monkeypatch):  # type: ignore[no-untyped-def]
    """规则未命中且模型异常时降级 consult 低置信（可用性优先）。"""
    from app.llm.gateway.client import AllProvidersDownError

    async def boom(*a, **kw):  # type: ignore[no-untyped-def]
        raise AllProvidersDownError("intent_classify")

    monkeypatch.setattr("app.agent.intent.gateway.chat", boom)
    r = await classify("这是一句完全无法理解的话", 1, 1)
    assert r.intent in ("consult", "chitchat")


# ---- 备货预测（spec 03 §6） ----

def _history(weekday: int, qty: float, weeks: int = 4) -> list[DayQty]:
    today = date.today()
    out: list[DayQty] = []
    d = today
    while len(out) < weeks:
        d -= timedelta(days=1)
        if d.weekday() == weekday:
            out.append(DayQty(date=d, qty=qty))
    return out


def test_forecast_same_weekday_mean():
    """近 4 个同星期均值 × 系数 = 点估计（工作日系数 1.0 时 ≈ 均值）。"""
    monday_qty = 100.0
    hist = _history(0, monday_qty, weeks=4)
    target = date.today() + timedelta(days=(7 - date.today().weekday()) % 7 or 7)
    suggestion = predict_qty(hist, target, holiday_factor=1.0, weather_factor=1.0)
    assert suggestion.point == pytest.approx(monday_qty, abs=2)
    assert suggestion.low <= suggestion.point <= suggestion.high


def test_forecast_confidence_by_sample_size():
    """样本越多置信越高：4 周 < 8 周。"""
    hist4 = _history(0, 100.0, weeks=4)
    hist8 = _history(0, 100.0, weeks=8)
    target = date.today() + timedelta(days=1)
    s4 = predict_qty(hist4, target, 1.0, 1.0)
    s8 = predict_qty(hist8, target, 1.0, 1.0)
    assert s8.confidence >= s4.confidence


def test_forecast_low_confidence_cold_start():
    """样本不足（<4 周）→ 低置信。"""
    hist2 = _history(0, 100.0, weeks=2)
    target = date.today() + timedelta(days=1)
    s = predict_qty(hist2, target, 1.0, 1.0)
    assert s.confidence < 0.5


def test_holiday_factor_weekend():
    d = date(2026, 12, 26)  # 周六
    assert guess_holiday_factor(d) > 1.0
    d_work = date(2026, 12, 23)  # 周三
    assert guess_holiday_factor(d_work) == 1.0


def test_forecast_output_interval():
    hist = _history(0, 100.0, weeks=6)
    target = date.today() + timedelta(days=1)
    s = predict_qty(hist, target, holiday_factor=1.15, weather_factor=1.0)
    assert s.low <= s.point <= s.high and s.basis


# ---- 调度分片错峰（spec 04 §4.2） ----

def test_time_slot_stable_and_bounded():
    s1 = time_slot(101, period_sec=300, shard_count=20)
    s2 = time_slot(101, period_sec=300, shard_count=20)
    s3 = time_slot(202, period_sec=300, shard_count=20)
    assert s1 == s2
    assert 0 <= s1 < 300 and 0 <= s3 < 300
    # 不同门店应分散到多个槽
    slots = {time_slot(i, 300, 20) for i in range(1, 60)}
    assert len(slots) >= 5
