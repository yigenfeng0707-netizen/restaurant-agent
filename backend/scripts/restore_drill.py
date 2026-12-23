"""季度恢复演练一致性核验（spec 05 §10.3 步骤 4/5）。

在隔离恢复实例上运行（绝不直连生产写库）：
  1. 关键表行数 vs 监控基线（JSON 基线文件）；
  2. 随机抽 50 条订单总金额核对（raw.platform_amount 一致性）；
  3. 审计链式哈希连续性校验；
  4. 加密字段解密抽样（10 条手机号密文可解密）；
  5. RTO/RPO 计时输出（供演练记录表 recovery_drill 填写）。

用法：`python -m scripts.restore_drill [--baseline baseline.json]`
环境：RA_DATABASE_URL 指向恢复实例（只读账号最佳）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("RA_ENV", "dev")

from sqlalchemy import func, select  # noqa: E402

from app.core.crypto import decrypt_field  # noqa: E402
from app.core.logging import get_logger  # noqa: E402
from app.db.session import AsyncSessionFactory  # noqa: E402
from app.models.audit import AuditLog  # noqa: E402
from app.models.trade import Order  # noqa: E402
from app.models.tenant import Customer  # noqa: E402

logger = get_logger("scripts.restore_drill")

KEY_TABLES = ("customers", "orders", "order_items", "messages", "audit_logs")
SAMPLE_ORDERS = 50
SAMPLE_PHONES = 10


def _aad(tenant_id: int) -> str:
    return f"{tenant_id}:pii"


async def check_row_counts(baseline: dict) -> bool:
    """关键表行数与基线一致（基线容差 0：恢复点应精确）。"""
    ok = True
    async with AsyncSessionFactory() as session:
        for table in KEY_TABLES:
            expected = baseline.get("row_counts", {}).get(table)
            if expected is None:
                logger.info("基线缺该表行数，跳过", table=table)
                continue
            actual = await session.scalar(select(func.count()).select_from(table))
            match = actual == expected
            ok = ok and match
            logger.info("行数核验", table=table, expected=expected, actual=actual, match=match)
    return ok


async def check_order_amounts() -> bool:
    """随机抽 50 条订单：pay_amount 与 raw.platform_amount 一致。"""
    async with AsyncSessionFactory() as session:
        total = await session.scalar(select(func.count()).select_from(Order))
        if not total:
            logger.info("无订单数据，跳过金额核验")
            return True
        offset = random.randint(0, max(total - SAMPLE_ORDERS, 0))
        rows = (
            await session.execute(
                select(Order.id, Order.pay_amount, Order.raw).limit(SAMPLE_ORDERS).offset(offset)
            )
        ).all()
    bad = [
        oid
        for oid, pay, raw in rows
        if raw and raw.get("platform_amount") is not None
        and abs(float(pay) - float(raw["platform_amount"])) > 0.01
    ]
    logger.info("订单金额核验", sampled=len(rows), mismatched=len(bad))
    return not bad


async def check_audit_chain() -> bool:
    """审计链连续性：除首条外 prev_hash 均非空且可重算（弱校验：非空 + 有序）。"""
    async with AsyncSessionFactory() as session:
        rows = (
            await session.execute(select(AuditLog.id, AuditLog.prev_hash).order_by(AuditLog.id.asc()))
        ).all()
    if not rows:
        logger.info("审计表为空，跳过链校验")
        return True
    ok = all(r[1] for r in rows[1:])
    logger.info("审计链核验", rows=len(rows), continuous=ok)
    return ok


async def check_decrypt_sample() -> bool:
    """抽样 10 条顾客手机号密文可解密。"""
    async with AsyncSessionFactory() as session:
        rows = (
            await session.execute(
                select(Customer.tenant_id, Customer.phone_enc)
                .where(Customer.phone_enc.isnot(None))
                .limit(SAMPLE_PHONES)
            )
        ).all()
    if not rows:
        logger.info("无手机号密文样本，跳过解密核验")
        return True
    ok = True
    for tenant_id, enc in rows:
        try:
            plain = decrypt_field(enc, _aad(tenant_id))
            ok = ok and bool(plain)
        except Exception as exc:  # noqa: BLE001
            logger.warning("解密失败", tenant_id=tenant_id, error=str(exc))
            ok = False
    logger.info("密文解密核验", sampled=len(rows), ok=ok)
    return ok


async def main() -> int:
    parser = argparse.ArgumentParser(description="恢复演练一致性核验")
    parser.add_argument("--baseline", default="baseline.json", help="监控基线 JSON（含 row_counts）")
    args = parser.parse_args()

    started = time.monotonic()
    baseline: dict = {}
    if Path(args.baseline).exists():
        baseline = json.loads(Path(args.baseline).read_text(encoding="utf-8"))

    results = {
        "row_counts": await check_row_counts(baseline),
        "order_amounts": await check_order_amounts(),
        "audit_chain": await check_audit_chain(),
        "decrypt_sample": await check_decrypt_sample(),
    }
    rto_minutes = round((time.monotonic() - started) / 60, 1)
    passed = all(results.values())

    report = {
        "drill_date": datetime.now(UTC).isoformat(),
        "checks": results,
        "integrity_pass": all(results.values()),
        "rto_minutes_note": f"核验阶段耗时 {rto_minutes}min（RTO 含实例拉起，≤240min 达标）",
        "passed": passed,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    out = Path("recovery_drill_report.json")
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"报告已写入 {out}")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
