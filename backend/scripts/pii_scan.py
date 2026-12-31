#!/usr/bin/env python3
"""压测/日志样本 PII 扫描：查找明文手机号（11 位）与身份证号（18 位）。

用法（在 backend 目录执行）：
    python -m scripts.pii_scan <文件或目录> [--quiet]

- 退出码：0 = 未发现明文 PII；1 = 发现（打印 文件:行号 与脱敏片段，不打印完整号码）；
- 已脱敏形式（如 138****8000）不会被误报；
- 对应安全清单「压测样本无 11 位手机号明文」验收项，生产压测后对样本/日志跑一遍即可。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

# 中国大陆手机号：1 开头 + 第二位 3-9 + 9 位数字，前后不能紧邻数字
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
# 18 位身份证号（含末位 X）
ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")

TEXT_SUFFIXES = {".log", ".txt", ".json", ".jsonl", ".csv", ".md", ".out", ".err", ""}


def _mask(value: str) -> str:
    if len(value) >= 7:
        return value[:3] + "****" + value[-4:]
    return "****"


def scan_text(text: str) -> list[tuple[int, str, str]]:
    """返回 [(行号, 类型, 脱敏值)]。"""
    hits: list[tuple[int, str, str]] = []
    for lineno, line in enumerate(text.splitlines(), start=1):
        for kind, regex in (("phone", PHONE_RE), ("id_card", ID_CARD_RE)):
            for m in regex.finditer(line):
                hits.append((lineno, kind, _mask(m.group(0))))
    return hits


def _iter_files(target: Path):
    if target.is_file():
        yield target
        return
    for path in sorted(target.rglob("*")):
        if path.is_file() and path.suffix.lower() in TEXT_SUFFIXES:
            yield path


def scan_path(target: Path) -> int:
    total = 0
    for path in _iter_files(target):
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, kind, masked in scan_text(text):
            total += 1
            print(f"{path}:{lineno} [{kind}] {masked}")
    return total


def main(argv: list[str]) -> int:
    if not argv or argv[0] in {"-h", "--help"}:
        print(__doc__)
        return 0
    quiet = "--quiet" in argv
    args = [a for a in argv if a != "--quiet"]
    target = Path(args[0])
    if not target.exists():
        print(f"路径不存在：{target}", file=sys.stderr)
        return 2
    hits = scan_path(target)
    if not quiet:
        print(f"扫描完成：发现 {hits} 处明文 PII" if hits else "扫描完成：未发现明文 PII")
    return 1 if hits else 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
