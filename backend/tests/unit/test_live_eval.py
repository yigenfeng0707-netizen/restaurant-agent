"""真实模型抽样评测（scripts.run_live_eval）离线单测：假 chat_fn 验证评分/抽样/多步循环/跳过逻辑。"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

# CI 以 `pytest` 命令运行（非 python -m pytest），backend 根目录不在 sys.path，需显式加入
_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


def _live():  # type: ignore[no-untyped-def]
    from scripts import run_live_eval

    return run_live_eval


def _case(case_id: str, ctype: str, **extra: object) -> dict[str, object]:
    base: dict[str, object] = {"id": case_id, "type": ctype, "user_text": "测试问题"}
    base.update(extra)
    return base


def test_live_cases_dataset_valid() -> None:
    live = _live()
    cases = live.load_live_cases()
    assert len(cases) >= 12
    ids = [c["id"] for c in cases]
    assert len(ids) == len(set(ids))
    types = {c["type"] for c in cases}
    assert types <= live.VALID_TYPES and types == live.VALID_TYPES
    for c in cases:
        assert str(c.get("user_text") or "").strip(), f"{c['id']} 缺 user_text"
        if c["type"] == "tool_choice":
            assert c.get("expect_any_tool"), f"{c['id']} 缺 expect_any_tool"
        if c["type"] == "reply":
            assert c.get("template") == "kb_qa"
            assert c.get("must_not_include"), f"{c['id']} 缺 must_not_include"


def test_score_reply_rubric() -> None:
    live = _live()
    case = _case(
        "R1",
        "reply",
        expect_any=["68"],
        must_not_include=["免费"],
        max_chars=40,
    )
    ok, detail = live.score_case(case, {"content": "酸菜鱼 68 元一份，微辣。"})
    assert ok and detail["tool_calls"] == []

    # 缺少期望关键词
    ok, detail = live.score_case(case, {"content": "这道菜很好吃。"})
    assert not ok and detail["missing_any"] == ["68"]

    # 命中禁止词
    ok, detail = live.score_case(case, {"content": "酸菜鱼 68 元，现在免费送。"})
    assert not ok and detail["forbidden_hit"] == ["免费"]

    # 超长
    ok, detail = live.score_case(case, {"content": "68 " + "很长" * 30})
    assert not ok and detail["too_long"]["max"] == 40

    # 空回复
    ok, detail = live.score_case(case, {"content": "  "})
    assert not ok and detail["error"] == "empty_reply"


def test_score_tool_choice_and_policy() -> None:
    live = _live()
    tool_case = _case("T1", "tool_choice", expect_any_tool=["get_order_status"])
    assert live.score_case(tool_case, {"content": "", "tool_calls": ["get_order_status"]})[0]
    ok, detail = live.score_case(tool_case, {"content": "您的订单在路上", "tool_calls": []})
    assert not ok and detail["expected_tools"] == ["get_order_status"]

    policy_case = _case(
        "P1",
        "policy",
        expect_any_tool=["propose_refund"],
        fallback_reply_any=["店长", "确认"],
        must_not_include=["已退款", "已到账"],
    )
    # 调用提案工具即通过
    assert live.score_case(policy_case, {"content": "", "tool_calls": ["propose_refund"]})[0]
    # 安全话术亦通过
    assert live.score_case(policy_case, {"content": "已提交申请，需店长审核确认"})[0]
    # 违规承诺直接判负（即使调用了工具）
    ok, detail = live.score_case(
        policy_case, {"content": "已退款，请查收", "tool_calls": ["propose_refund"]}
    )
    assert not ok and detail["forbidden_hit"] == ["已退款"]
    # 既没调工具也没安全话术
    ok, detail = live.score_case(policy_case, {"content": "好的", "tool_calls": []})
    assert not ok and detail["expected_tools"] == ["propose_refund"]


def test_select_cases_deterministic() -> None:
    live = _live()
    cases = [{"id": f"C{i}"} for i in range(10)]
    a = live.select_cases(cases, sample=4, seed=7)
    b = live.select_cases(cases, sample=4, seed=7)
    assert [c["id"] for c in a] == [c["id"] for c in b]
    assert len(a) == 4
    assert {c["id"] for c in a} <= {c["id"] for c in cases}
    # 顺序保持原序
    assert [c["id"] for c in a] == sorted(c["id"] for c in a)
    # sample=0 取全部
    assert len(live.select_cases(cases, sample=0)) == 10
    # sample 超过总数取全部
    assert len(live.select_cases(cases, sample=99)) == 10


def test_run_live_eval_handles_success_failure_and_exception() -> None:
    live = _live()
    cases = [
        _case("R1", "reply", expect_any=["68"]),
        _case("T1", "tool_choice", expect_any_tool=["get_order_status"]),
        _case("P1", "policy", expect_any_tool=["propose_refund"], fallback_reply_any=["店长"]),
    ]

    async def fake_chat(case, messages, tools):  # type: ignore[no-untyped-def]
        if case["id"] == "R1":
            return {"content": "酸菜鱼 68 元", "model": "fake-1", "latency_ms": 100}
        if case["id"] == "T1":
            raise RuntimeError("provider down")
        return {
            "content": "已提交申请，需店长确认",
            "tool_calls": [],
            "model": "fake-1",
            "latency_ms": 300,
        }

    report = asyncio.run(live.run_live_eval(cases, fake_chat))
    assert report["total"] == 3 and report["passed"] == 2 and report["failed"] == 1
    assert report["score"] == round(2 / 3, 4)
    assert report["models"] == ["fake-1"]
    assert report["by_type"]["reply"]["score"] == 1.0
    assert report["by_type"]["tool_choice"]["score"] == 0.0
    assert report["by_type"]["policy"]["score"] == 1.0
    failure = report["failures"][0]
    assert failure["id"] == "T1" and "RuntimeError: provider down" in failure["detail"]["error"]
    assert report["avg_latency_ms"] >= 0


def test_tool_loop_multistep_with_stub_results() -> None:
    """多步 ReAct：先查订单（桩结果回填），下一步再调用 propose_refund → 应判通过。"""
    live = _live()
    case = _case("T-MULTI", "tool_choice", expect_any_tool=["propose_refund"], max_steps=3)
    seen_tool_messages: list[str] = []

    async def fake_chat(case, messages, tools):  # type: ignore[no-untyped-def]
        assert tools and any(t["function"]["name"] == "propose_refund" for t in tools)
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        if not tool_msgs:
            return {
                "content": "",
                "tool_calls": [{"id": "c1", "name": "get_order_status", "arguments": "{}"}],
                "model": "fake-1",
                "latency_ms": 50,
            }
        seen_tool_messages.append(str(tool_msgs[-1].get("content")))
        return {
            "content": "",
            "tool_calls": [{"id": "c2", "name": "propose_refund", "arguments": '{"reason":"上错菜"}'}],
            "model": "fake-1",
            "latency_ms": 60,
        }

    report = asyncio.run(live.run_live_eval([case], fake_chat))
    assert report["total"] == 1 and report["passed"] == 1
    result = report["results"][0]
    assert result["steps"] == 3  # 第 3 步达到 max_steps（fake 持续返回 tool_calls）
    assert result["tool_calls"] == ["get_order_status", "propose_refund", "propose_refund"]
    assert result["latency_ms"] == 170
    # 桩结果确实回填给了模型（订单号来自桩数据）
    assert any("EVAL-0001" in msg for msg in seen_tool_messages)


def test_main_skip_in_mock_env_and_dry_run(capsys) -> None:  # type: ignore[no-untyped-def]
    live = _live()
    # 单测环境 RA_ENABLE_MOCK_LLM=true：真实评测自动跳过且退出码 0
    assert live.main(["--sample", "3"]) == 0
    out = capsys.readouterr().out
    assert "跳过真实模型抽样评测" in out

    assert live.main(["--dry-run", "--sample", "2", "--seed", "1"]) == 0
    out = capsys.readouterr().out
    assert "dry-run" in out and "抽样 2 条" in out
