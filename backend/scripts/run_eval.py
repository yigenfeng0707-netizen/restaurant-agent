"""AI 评测集离线跑分（阶段 4 评测飞轮）。

用法（在 backend 目录下执行）：
    python -m scripts.run_eval
    python -m scripts.run_eval --json --min-score 0.95
    python -m scripts.run_eval --out /tmp/eval-report.json

覆盖四类确定性契约（不调真实模型，CI 可跑）：
- intent：内置规则层意图识别 + 槽位抽取；
- router：意图 → 技能路由；
- tool_policy：角色工具白名单（customer / owner 权限隔离）；
- prompt：关键 Prompt 契约（注入隔离声明、长期记忆占位、提案工具名）。

反馈飞轮：小程序接口 /api/v1/miniapp/assistant/feedback/summary 返回的点踩难例
（hard_cases）可人工/批量补入 evals/cases.yaml，成为下一轮回归基线。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

DEFAULT_CASES = Path(__file__).resolve().parent.parent / "evals" / "cases.yaml"


def load_cases(path: str | Path = DEFAULT_CASES) -> list[dict[str, Any]]:
    """读取 YAML 评测集，返回 case 列表。"""
    import yaml

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    cases = data.get("cases") if isinstance(data, dict) else data
    if not isinstance(cases, list):
        raise ValueError("评测集格式错误：顶层需为 cases 列表")
    return cases


def _check_intent(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    from app.agent.intent import rule_classify
    from app.agent.router import pick

    res = rule_classify(case["text"])
    if res is None:
        return False, {"error": "rule_miss", "expected_intent": case["expected_intent"]}
    actual: dict[str, Any] = {
        "intent": res.intent,
        "confidence": res.confidence,
        "slots": res.slots,
    }
    ok = res.intent == case["expected_intent"]
    if case.get("expected_skill"):
        actual["skill"] = pick(res.intent, res.slots, case["text"])
        ok = ok and actual["skill"] == case["expected_skill"]
    for key, expected in (case.get("expected_slots") or {}).items():
        ok = ok and str(res.slots.get(key, "")) == str(expected)
    return ok, actual


def _check_router(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    from app.agent.router import pick

    actual_skill = pick(case["intent"], case.get("slots") or {}, case.get("text", ""))
    return actual_skill == case["expected_skill"], {"skill": actual_skill}


def _check_tool_policy(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    from app.agent.tools import list_tool_schemas

    names = {s["function"]["name"] for s in list_tool_schemas(case["role"])}
    allowed = set(case.get("expect_allowed") or [])
    denied = set(case.get("expect_denied") or [])
    missing = sorted(allowed - names)
    leaked = sorted(denied & names)
    ok = not missing and not leaked
    return ok, {"missing_allowed": missing, "leaked_denied": leaked, "tools": sorted(names)}


def _check_prompt(case: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    from app.agent.prompts import TEMPLATES

    template = TEMPLATES.get(case["template"])
    if template is None:
        return False, {"error": "unknown_template", "template": case["template"]}
    missing = [token for token in (case.get("must_contain") or []) if token not in template]
    return not missing, {"missing": missing}


_CHECKERS = {
    "intent": _check_intent,
    "router": _check_router,
    "tool_policy": _check_tool_policy,
    "prompt": _check_prompt,
}


def evaluate(cases: list[dict[str, Any]]) -> dict[str, Any]:
    """对评测集逐条打分，返回 {total, passed, failed, score, by_type, failures, results}。"""
    results: list[dict[str, Any]] = []
    by_type: dict[str, dict[str, Any]] = {}
    for case in cases:
        case_type = str(case.get("type", ""))
        checker = _CHECKERS.get(case_type)
        if checker is None:
            passed, actual = False, {"error": "unknown_type", "type": case_type}
        else:
            try:
                passed, actual = checker(case)
            except Exception as exc:  # 单条异常不中断整轮评测
                passed, actual = False, {"error": f"{type(exc).__name__}: {exc}"}
        results.append(
            {"id": case.get("id", ""), "type": case_type, "passed": passed, "actual": actual}
        )
        bucket = by_type.setdefault(case_type, {"total": 0, "passed": 0})
        bucket["total"] += 1
        if passed:
            bucket["passed"] += 1

    total = len(results)
    passed_count = sum(1 for r in results if r["passed"])
    for bucket in by_type.values():
        bucket["score"] = round(bucket["passed"] / bucket["total"], 4) if bucket["total"] else 0.0
    return {
        "total": total,
        "passed": passed_count,
        "failed": total - passed_count,
        "score": round(passed_count / total, 4) if total else 0.0,
        "by_type": by_type,
        "failures": [r for r in results if not r["passed"]],
        "results": results,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI 评测集离线跑分")
    parser.add_argument("--cases", default=str(DEFAULT_CASES), help="评测集 YAML 路径")
    parser.add_argument("--min-score", type=float, default=0.95, help="通过分数线（默认 0.95）")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON 报告")
    parser.add_argument("--out", default="", help="将 JSON 报告写入指定文件")
    args = parser.parse_args(argv)

    report = evaluate(load_cases(args.cases))
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"AI 评测集：{report['passed']}/{report['total']} 通过，"
            f"得分 {report['score']:.2%}（分数线 {args.min_score:.0%}）"
        )
        for case_type, stat in report["by_type"].items():
            print(f"  - {case_type}: {stat['passed']}/{stat['total']} ({stat['score']:.0%})")
        for failure in report["failures"]:
            print(f"  ! {failure['id']} ({failure['type']}): {failure['actual']}")
    return 0 if report["score"] >= args.min_score else 1


if __name__ == "__main__":
    sys.exit(main())
