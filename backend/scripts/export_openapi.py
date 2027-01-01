"""导出 OpenAPI 契约（外包前端对接用）。

用法：`python -m scripts.export_openapi [输出路径]`（默认 ../docs/openapi.json）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.main import app  # noqa: E402


def _normalize(schema: dict) -> dict:
    """剔除 pydantic 版本相关的内部字段（ValidationError 的 input/ctx）。

    不同 pydantic 2.x 小版本在 FastAPI 生成的 ValidationError schema 上会多/少
    `input`/`ctx` 字段，影响「导出 == 已提交契约」CI 门禁的确定性；两者均非对外契约。
    """
    schemas = schema.get("components", {}).get("schemas", {})
    ve = schemas.get("ValidationError")
    if isinstance(ve, dict):
        props = ve.get("properties")
        if isinstance(props, dict):
            for key in ("input", "ctx"):
                props.pop(key, None)
    return schema


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[2] / "docs" / "openapi.json"
    schema = _normalize(app.openapi())
    out.write_text(json.dumps(schema, ensure_ascii=False, indent=2), encoding="utf-8")
    paths = len(schema.get("paths", {}))
    ops = sum(len(v) for v in schema.get("paths", {}).values())
    print(f"已导出 {out}（{paths} 个路径 / {ops} 个操作）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
