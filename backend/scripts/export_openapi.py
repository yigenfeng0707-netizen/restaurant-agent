"""导出 OpenAPI 契约（外包前端对接用）。

用法：`python -m scripts.export_openapi [输出路径]`（默认 ../docs/openapi.json）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import app  # noqa: E402


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[2] / "docs" / "openapi.json"
    schema = app.openapi()
    out.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
    paths = len(schema.get("paths", {}))
    ops = sum(len(v) for v in schema.get("paths", {}).values())
    print(f"已导出 {out}（{paths} 个路径 / {ops} 个操作）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
