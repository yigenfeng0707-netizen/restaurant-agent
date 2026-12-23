"""恢复演练种子数据（scripts/restore_drill.py 配套，本地/演练实例用）。

灌入：12 顾客（含手机号密文）、60 订单（pay_amount=raw.platform_amount）、5 条审计链样本，
生成 baseline.json（restore_drill --baseline 行数比对用）。确定性清表后灌入。

用法：python scripts/seed_drill_data.py --db restaurant_agent_test --out baseline.json
（注意：--db 决定目标库，环境变量须在导入 app 前生效，脚本内部已处理）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

CUSTOMERS = 12
ORDERS = 60
AUDIT_ROWS = 5
# 清表顺序：依赖方在前（messages/sessions 引用 customers，order_items 引用 orders）
CLEAN_TABLES = ("messages", "sessions", "order_items", "orders", "audit_logs", "customers")


def _set_env(db: str) -> None:
    os.environ["RA_DATABASE_URL"] = f"postgresql+asyncpg://ra:ra@127.0.0.1:5432/{db}"
    os.environ.setdefault("RA_ENV", "dev")


async def seed(db: str) -> dict:
    """延迟导入：引擎在 env 就绪后创建（顶层导入会绑到默认库）。"""
    _set_env(db)
    from app.core.crypto import encrypt_field
    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Customer
    from sqlalchemy import func, select, text

    async with AsyncSessionFactory() as s:
        for t in CLEAN_TABLES:
            await s.execute(text(f"DELETE FROM {t}"))
        await s.commit()

        for i in range(CUSTOMERS):
            s.add(
                Customer(
                    tenant_id=1, store_id=1,
                    customer_hash=f"drill-{i:04d}".ljust(128, "x"),
                    nickname=f"演练顾客{i}",
                    phone_enc=encrypt_field(f"1380000{i:04d}", "1:pii"),
                    phone_mac=f"drill{i:04d}",
                )
            )
        await s.commit()

        for i in range(ORDERS):
            amount = round(25.5 + i * 0.5, 2)
            await s.execute(
                text(
                    "INSERT INTO orders (tenant_id, store_id, platform, platform_order_id, "
                    "placed_at, status, pay_amount, raw, created_at) "
                    "VALUES (1, 1, 'meituan', :oid, now(), 'paid', :amt, :raw, now())"
                ),
                {"oid": f"MT-2026{i:05d}", "amt": amount,
                 "raw": json.dumps({"platform_amount": amount, "seed": True})},
            )
        await s.commit()

        for i in range(AUDIT_ROWS):
            await s.execute(
                text(
                    "INSERT INTO audit_logs (tenant_id, actor_type, actor_id, action, resource, "
                    "resource_id, prev_hash, detail) VALUES (1, 'system', 0, 'drill.seed', "
                    "'test', :rid, :ph, '{}')"
                ),
                {"rid": i, "ph": f"drill-prev{i}"},
            )
        await s.commit()

        counts = {}
        for t in ("customers", "orders", "order_items", "messages", "audit_logs"):
            counts[t] = await s.scalar(select(func.count()).select_from(text(t)))
        return counts


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="restaurant_agent_test")
    parser.add_argument("--out", default="baseline.json")
    args = parser.parse_args()
    counts = await seed(args.db)
    Path(args.out).write_text(json.dumps({"row_counts": counts}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(counts, ensure_ascii=False))
    print(f"baseline → {args.out}")


if __name__ == "__main__":
    asyncio.run(main())
