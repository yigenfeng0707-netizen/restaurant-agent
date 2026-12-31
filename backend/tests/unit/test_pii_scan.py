"""PII 扫描脚本（压测/日志样本无手机号、身份证号明文）。"""

from __future__ import annotations

import sys
from pathlib import Path

# CI 以 `pytest` 命令运行（非 python -m pytest），backend 根目录不在 sys.path，需显式加入
_BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(_BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(_BACKEND_DIR))


def test_scan_text_detects_plaintext_and_ignores_masked():  # type: ignore[no-untyped-def]
    from scripts.pii_scan import scan_text

    text = (
        "user 13800138000 ok\n"
        "masked 138****8000\n"
        "id 11010519491231002X\n"
        "order 202612310001\n"
    )
    hits = scan_text(text)
    kinds = {(lineno, kind) for lineno, kind, _ in hits}
    assert (1, "phone") in kinds
    assert (3, "id_card") in kinds
    # 已脱敏的手机号不误报
    assert all(lineno != 2 for lineno, _, _ in hits)
    # 普通订单号（12 位）不误报
    assert all(lineno != 4 for lineno, _, _ in hits)
    # 输出必须脱敏，不出现完整手机号
    assert all(value != "13800138000" for _, _, value in hits)
    assert any(value == "138****8000" for _, kind, value in hits if kind == "phone")


def test_pii_scan_cli_exit_code_and_masking(tmp_path, capsys):  # type: ignore[no-untyped-def]
    from scripts.pii_scan import main

    sample = tmp_path / "sample.log"
    sample.write_text("call 13912345678\n", encoding="utf-8")
    assert main([str(sample)]) == 1
    out = capsys.readouterr().out
    assert "phone" in out and "139****5678" in out and "13912345678" not in out

    clean = tmp_path / "clean.log"
    clean.write_text("nothing sensitive here\n", encoding="utf-8")
    assert main([str(clean)]) == 0
