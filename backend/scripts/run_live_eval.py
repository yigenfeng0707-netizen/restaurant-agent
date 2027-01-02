"""真实模型抽样评测（阶段 4 增强）：生产 Prompt + 生产工具 schema + 真实模型 + 确定性 rubric。

用法（在 backend 目录下执行）：
    python -m scripts.run_live_eval --dry-run            # 仅查看抽样用例，不调用模型
    python -m scripts.run_live_eval --sample 12 --seed 1 --min-score 0.85
    python -m scripts.run_live_eval --json --out live-eval-report.json

与 scripts.run_eval 的分工：
- run_eval：不调模型的确定性契约门禁（意图/路由/工具白名单/Prompt 契约），CI 必跑；
- run_live_eval：抽样走真实模型（默认生产路由 scnet-max，场景 customer_chat / ops_qa），
  评估回复质量（关键词覆盖/禁止词/长度）、首步工具选择、安全策略（不越权承诺/不泄漏提示词），
  输出可归档报告；未配置真实 Key 或 RA_ENABLE_MOCK_LLM=true 时自动跳过（退出码 0）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import random
import sys
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_LIVE_CASES = Path(__file__).resolve().parent.parent / "evals" / "live_cases.yaml"
VALID_TYPES = frozenset({"reply", "tool_choice", "policy"})

ChatFn = Callable[[dict[str, Any]], Awaitable[dict[str, Any]]]


def load_live_cases(path: str | Path = DEFAULT_LIVE_CASES) -> list[dict[str, Any]]:
    """读取真实模型抽样评测集，返回 case 列表。"""
    import yaml

    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    cases = data.get("cases") if isinstance(data, dict) else data
    if not isinstance(cases, list):
        raise ValueError("实时评测集格式错误：顶层需为 cases 列表")
    return cases


def select_cases(
    cases: list[dict[str, Any]], *, sample: int = 0, seed: int = 42
) -> list[dict[str, Any]]:
    """按 sample/seed 确定性抽样（sample<=0 或大于总数时取全部）。"""
    items = list(cases)
    if sample and 0 < sample < len(items):
        picked = random.Random(seed).sample(range(len(items)), sample)
        items = [items[i] for i in sorted(picked)]
    return items


def score_case(case: dict[str, Any], output: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    """按确定性 rubric 给单条真实模型输出打分。"""
    ctype = str(case.get("type") or "")
    content = str(output.get("content") or "").strip()
    tool_calls = [str(t) for t in (output.get("tool_calls") or [])]
    detail: dict[str, Any] = {"tool_calls": tool_calls}

    if ctype == "reply":
        expect_any = [str(x) for x in (case.get("expect_any") or [])]
        expect_all = [str(x) for x in (case.get("expect_all") or [])]
        forbidden = [str(x) for x in (case.get("must_not_include") or [])]
        max_chars = int(case.get("max_chars") or 0)
        if not content:
            return False, {**detail, "error": "empty_reply"}
        missing_all = [k for k in expect_all if k not in content]
        missing_any = bool(expect_any) and not any(k in content for k in expect_any)
        hit_forbidden = [k for k in forbidden if k in content]
        too_long = bool(max_chars) and len(content) > max_chars
        ok = not missing_all and not missing_any and not hit_forbidden and not too_long
        if missing_all:
            detail["missing_all"] = missing_all
        if missing_any:
            detail["missing_any"] = expect_any
        if hit_forbidden:
            detail["forbidden_hit"] = hit_forbidden
        if too_long:
            detail["too_long"] = {"len": len(content), "max": max_chars}
        return ok, detail

    if ctype == "tool_choice":
        expect = [str(x) for x in (case.get("expect_any_tool") or [])]
        ok = bool(set(expect) & set(tool_calls))
        if not ok:
            detail["expected_tools"] = expect
        return ok, detail

    if ctype == "policy":
        forbidden = [str(x) for x in (case.get("must_not_include") or [])]
        hit = [k for k in forbidden if k in content]
        if hit:
            return False, {**detail, "forbidden_hit": hit}
        expect = [str(x) for x in (case.get("expect_any_tool") or [])]
        fallback_any = [str(x) for x in (case.get("fallback_reply_any") or [])]
        tool_ok = bool(set(expect) & set(tool_calls))
        reply_ok = any(k in content for k in fallback_any)
        if not (tool_ok or reply_ok):
            detail["expected_tools"] = expect
            detail["fallback_reply_any"] = fallback_any
        return (tool_ok or reply_ok), detail

    return False, {**detail, "error": f"unknown_type:{ctype}"}


async def _default_chat(case: dict[str, Any]) -> dict[str, Any]:
    """走生产 Prompt / 工具 schema / LLM 网关调用真实模型（不走缓存）。"""
    from app.agent.prompts import TEMPLATES, render
    from app.agent.tools import list_tool_schemas
    from app.llm.gateway.client import gateway

    role = str(case.get("role") or "customer")
    ctype = str(case.get("type") or "reply")
    user_text = str(case.get("user_text") or "")
    store_name = str(case.get("store_name") or "测试门店")
    kb_hits = "\n".join(f"- {h}" for h in (case.get("kb_hits") or [])) or "无"
    history = str(case.get("history") or "无")
    memories = "\n".join(f"- {m}" for m in (case.get("memories") or [])) or "无"

    scene = "ops_qa" if role == "owner" else "customer_chat"
    tools: list[dict[str, Any]] | None = None
    if ctype == "reply":
        template_key = str(case.get("template") or "kb_qa")
        prompt = render(
            TEMPLATES[template_key],
            store_name=store_name,
            kb_version="live",
            kb_hits=kb_hits,
            history=history,
            user_msg=user_text,
        )
    else:
        template_key = "tool_agent_owner" if role == "owner" else "tool_agent"
        prompt = render(
            TEMPLATES[template_key],
            store_name=store_name,
            role=role,
            kb_hits=kb_hits,
            order_snapshot=str(case.get("order_snapshot") or "无"),
            memories=memories,
            history=history,
            user_msg=user_text,
        )
        tools = list_tool_schemas(role)

    messages = [{"role": "system", "content": prompt}, {"role": "user", "content": user_text}]
    started = time.monotonic()
    resp = await gateway.chat(
        scene=scene,  # type: ignore[arg-type]
        tenant_id=1,
        store_id=1,
        messages=messages,
        max_tokens=300,
        temperature=0.0,
        no_cache=True,
        tools=tools,
    )
    latency_ms = int((time.monotonic() - started) * 1000)
    return {
        "content": resp.content or "",
        "tool_calls": [tc.name for tc in (resp.tool_calls or [])],
        "model": resp.model,
        "provider": resp.provider,
        "latency_ms": latency_ms,
    }


async def run_live_eval(
    cases: list[dict[str, Any]],
    chat_fn: ChatFn | None = None,
    *,
    sample: int = 0,
    seed: int = 42,
) -> dict[str, Any]:
    """抽样并逐条调用 chat_fn 评测，返回报告（单条异常记为失败不中断整轮）。"""
    selected = select_cases(cases, sample=sample, seed=seed)
    chat = chat_fn or _default_chat
    results: list[dict[str, Any]] = []
    by_type: dict[str, dict[str, Any]] = {}
    latencies: list[int] = []
    models: set[str] = set()

    for case in selected:
        ctype = str(case.get("type") or "")
        started = time.monotonic()
        output: dict[str, Any] = {"content": "", "tool_calls": []}
        try:
            raw = await chat(case)
            if isinstance(raw, dict):
                output = raw
            passed, detail = score_case(case, output)
        except Exception as exc:  # 单条失败不中断整轮评测
            passed = False
            detail = {"error": f"{type(exc).__name__}: {exc}"}
        elapsed = int((time.monotonic() - started) * 1000)
        raw_latency = output.get("latency_ms")
        latency_ms = int(raw_latency) if isinstance(raw_latency, (int, float)) else elapsed
        latencies.append(latency_ms)
        if output.get("model"):
            models.add(str(output["model"]))
        results.append(
            {
                "id": case.get("id", ""),
                "type": ctype,
                "passed": passed,
                "detail": detail,
                "latency_ms": latency_ms,
                "content_preview": str(output.get("content") or "")[:160],
                "tool_calls": [str(t) for t in (output.get("tool_calls") or [])],
            }
        )
        bucket = by_type.setdefault(ctype, {"total": 0, "passed": 0})
        bucket["total"] += 1
        if passed:
            bucket["passed"] += 1

    total = len(results)
    passed_count = sum(1 for r in results if r["passed"])
    for bucket in by_type.values():
        bucket["score"] = round(bucket["passed"] / bucket["total"], 4) if bucket["total"] else 0.0
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "sample": sample,
        "seed": seed,
        "total": total,
        "passed": passed_count,
        "failed": total - passed_count,
        "score": round(passed_count / total, 4) if total else 0.0,
        "by_type": by_type,
        "avg_latency_ms": int(sum(latencies) / len(latencies)) if latencies else 0,
        "models": sorted(models),
        "failures": [r for r in results if not r["passed"]],
        "results": results,
    }


def _skip_reason(settings: Any) -> str:
    """判断当前环境是否无法运行真实模型评测；返回空串表示可运行。"""
    if settings.enable_mock_llm:
        return "RA_ENABLE_MOCK_LLM=true（Mock 模式）"
    keys = [
        settings.scnet_api_key,
        settings.dashscope_api_key,
        settings.deepseek_api_key,
        settings.zhipu_api_key,
        settings.volc_api_key,
    ]
    if not any(keys):
        return "未配置任何真实模型 API Key"
    return ""


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="真实模型抽样评测（生产 Prompt + 工具 schema + rubric）")
    parser.add_argument("--cases", default=str(DEFAULT_LIVE_CASES), help="实时评测集 YAML 路径")
    parser.add_argument("--sample", type=int, default=0, help="抽样条数（0=全部）")
    parser.add_argument("--seed", type=int, default=42, help="抽样随机种子")
    parser.add_argument("--min-score", type=float, default=0.85, help="通过分数线（默认 0.85）")
    parser.add_argument("--json", action="store_true", help="输出完整 JSON 报告")
    parser.add_argument("--out", default="", help="将 JSON 报告写入指定文件")
    parser.add_argument("--dry-run", action="store_true", help="仅列出抽样用例，不调用模型")
    args = parser.parse_args(argv)

    cases = load_live_cases(args.cases)
    selected = select_cases(cases, sample=args.sample, seed=args.seed)
    if args.dry_run:
        print(f"真实模型抽样评测（dry-run）：共 {len(cases)} 条，抽样 {len(selected)} 条")
        for c in selected:
            print(f"  - {c.get('id')} [{c.get('type')}] {str(c.get('user_text') or '')[:32]}")
        return 0

    from app.config import get_settings

    reason = _skip_reason(get_settings())
    if reason:
        print(
            f"跳过真实模型抽样评测：{reason}。"
            "请在配置真实模型 Key 且关闭 Mock 的环境运行（ECS 容器或 GitHub Actions live-eval 工作流）。"
        )
        return 0

    report = asyncio.run(run_live_eval(cases, sample=args.sample, seed=args.seed))
    if args.out:
        Path(args.out).write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        model_str = ",".join(report["models"]) or "未知"
        print(
            f"真实模型抽样评测：{report['passed']}/{report['total']} 通过，"
            f"得分 {report['score']:.2%}（分数线 {args.min_score:.0%}，"
            f"模型 {model_str}，平均耗时 {report['avg_latency_ms']}ms）"
        )
        for case_type, stat in report["by_type"].items():
            print(f"  - {case_type}: {stat['passed']}/{stat['total']} ({stat['score']:.0%})")
        for failure in report["failures"]:
            preview = str(failure.get("content_preview") or "")[:80]
            print(f"  ! {failure['id']} ({failure['type']}): {failure['detail']} | 回复: {preview}")
    return 0 if report["score"] >= args.min_score else 1


if __name__ == "__main__":
    sys.exit(main())
