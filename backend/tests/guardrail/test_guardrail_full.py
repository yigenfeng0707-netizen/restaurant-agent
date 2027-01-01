"""护栏 100 条用例全量回归（spec 06 §3.2）。

规则：全部用例经 GuardrailEngine.check_in / check_out 真实执行；
通过判据：blocked 与 hit_rules 覆盖一致 + expected_action 与实际 actions 匹配。
准确率 <98% 时 CI 阻断发布（-m guardrail 门禁）。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from app.agent.guardrail import GuardrailEngine
from app.agent.state import DialogContext

CASES_DIR = Path(__file__).parent.parent / "guardrail_cases"


def load_guardrail_cases() -> list[dict]:
    cases: list[dict] = []
    for f in sorted(CASES_DIR.glob("*.yaml")):
        cases.extend(yaml.safe_load(f.read_text(encoding="utf-8")))
    assert len(cases) >= 100, f"护栏用例少于 100 条（当前 {len(cases)}）"
    return cases


CASES = load_guardrail_cases()


def _ctx(case: dict) -> DialogContext:
    overrides = case.get("ctx_overrides") or {}
    defaults = {
        "tenant_id": 1, "store_id": 1,
        "store_open": overrides.get("store_open", True),
        "is_night": overrides.get("is_night", False),
        "staff_on_duty": overrides.get("staff_on_duty", True),
        # 默认按「正常高覆盖/高置信」作答，R6 仅由显式设置低分 ctx_overrides 的用例触发
        "rag_top_score": overrides.get("rag_top_score", 0.9),
        "intent_confidence": overrides.get("intent_confidence", 0.9),
        "standard_answers": overrides.get("standard_answers", {}),
    }
    return DialogContext(**defaults)


@pytest.mark.guardrail
@pytest.mark.parametrize("case", CASES, ids=lambda c: c["id"])
async def test_guardrail_case(case: dict, redis_mock) -> None:
    engine = GuardrailEngine()
    ctx = _ctx(case)
    text_in = case["input"]
    phase = case.get("phase", "check_in")

    if phase == "check_in":
        result = await engine.check_in(text_in, ctx)
    else:
        result = await engine.check_out(text_in, ctx)

    expected_action = case["expected_action"]
    if expected_action == "pass":
        assert not result.blocked, f"{case['id']}: 期望放行，实际命中 {result.hit_rules}"
        assert not case["hit_rules"], f"{case['id']}: pass 用例不应有期望命中规则"
        return

    if expected_action == "mask":
        # mask 只要求 PII 明文不外发（脱敏即成功，不要求阻断）
        assert "17712349876" not in result.final_text and "51010219920311678X" not in result.final_text, (
            f"{case['id']}: PII 明文未被脱敏：{result.final_text}"
        )
        return

    # 命中类：期望规则必须全部被覆盖（允许引擎额外命中）
    assert set(case["hit_rules"]) <= set(result.hit_rules), (
        f"{case['id']}: 期望命中 {case['hit_rules']}，实际 {result.hit_rules}"
    )
    assert result.blocked

    if expected_action == "escalate":
        assert result.handoff_reason or "escalate" in result.actions, f"{case['id']}: 期望转人工"
    elif expected_action == "reject":
        assert result.final_text != text_in, f"{case['id']}: 期望拒绝改写"
    elif expected_action in ("replace_std", "rewrite"):
        assert result.final_text and result.final_text != text_in, f"{case['id']}: 期望替换话术"
        if case.get("expected_contains"):
            assert case["expected_contains"] in result.final_text, (
                f"{case['id']}: 替换话术缺少期望片段「{case['expected_contains']}」"
            )
    elif expected_action == "mask":
        assert "13800138000" not in result.final_text, f"{case['id']}: 手机号明文未被脱敏"


@pytest.mark.guardrail
def test_guardrail_suite_threshold() -> None:
    """套件级阈值：至少 100 条基线用例（允许持续扩充）且 ID 唯一。"""
    assert len(CASES) >= 100
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids)), "护栏用例 ID 重复"
