"""小票打印服务：渲染 80mm 小票文本 + 打印任务入队/派发（mock / custom）。

设计取舍：
- 打印内容落库为文本快照（订单菜品与金额，不含手机号等 L3/L4），便于重打与审计；
- provider=mock 时不出网，任务直接置 printed，用于演示与联调；
- provider=custom 时按 printer.endpoint_url 回传（云打印厂商开放接口），
  密钥解密后放 X-Print-Secret 头，失败落 last_error 供店员重试。
"""

from __future__ import annotations

import unicodedata
from datetime import UTC, datetime

from app.config import get_settings
from app.core.logging import get_logger

logger = get_logger("app.service.print")
settings = get_settings()

RECEIPT_WIDTH = 32


def _disp_width(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def _pad(text: str, width: int = RECEIPT_WIDTH) -> str:
    """右侧补空格到指定显示宽度（中文按 2 列计）。"""
    return text + " " * max(0, width - _disp_width(text))


def _lr(left: str, right: str, width: int = RECEIPT_WIDTH) -> str:
    space = max(1, width - _disp_width(left) - _disp_width(right))
    return f"{left}{' ' * space}{right}"


def render_receipt(
    *,
    store_name: str,
    order_no: str,
    placed_at: datetime | None,
    items: list[dict],
    total: float,
    table_no: str | None = None,
    note: str | None = None,
) -> str:
    """渲染小票文本（等宽字体友好；宽度 32 列 ≈ 80mm 纸）。"""
    separator = "-" * RECEIPT_WIDTH
    lines = [
        _pad(f"{store_name}"),
        _pad("顾客小票 / CUSTOMER RECEIPT"),
        separator,
        _lr("单号", order_no),
        _lr("时间", placed_at.astimezone(UTC).strftime("%m-%d %H:%M") if placed_at else "-"),
    ]
    if table_no:
        lines.append(_lr("桌号", table_no))
    lines.append(separator)
    for item in items:
        lines.append(_pad(str(item["name"])))
        qty = item["quantity"]
        price = float(item["unit_price"])
        subtotal = float(item["subtotal"])
        lines.append(_lr(f"  {qty} x {price:.2f}", f"{subtotal:.2f}"))
    lines.append(separator)
    lines.append(_lr("合计", f"￥{total:.2f}"))
    if note:
        lines.append(_pad(f"备注：{note}"))
    lines.append(separator)
    lines.append(_pad("感谢惠顾，欢迎再次光临"))
    return "\n".join(lines)


async def _post_custom(printer, job) -> tuple[bool, str | None]:  # type: ignore[no-untyped-def]
    """按云打印厂商回调地址派发；返回 (是否成功, 错误摘要)。"""
    import httpx

    from app.core.crypto import decrypt_field

    if not printer.endpoint_url:
        return False, "打印机未配置回传地址（endpoint_url）"
    headers = {"Content-Type": "application/json"}
    if printer.secret_enc:
        headers["X-Print-Secret"] = decrypt_field(printer.secret_enc)
    payload = {"sn": printer.sn or "", "content": job.content, "job_id": job.id}
    try:
        async with httpx.AsyncClient(timeout=settings.platform_http_timeout_sec) as client:
            resp = await client.post(printer.endpoint_url, json=payload, headers=headers)
        if resp.status_code >= 400:
            return False, f"云打印返回 {resp.status_code}: {resp.text[:200]}"
        return True, None
    except Exception as exc:  # 网络/超时/解密异常都不阻断业务
        logger.warning("小票打印派发失败", job_id=job.id, error=str(exc))
        return False, f"{type(exc).__name__}: {exc}"


async def dispatch_job(job_id: int) -> dict:
    """派发单个打印任务（先占位 attempts，再按 provider 结果落状态）。"""
    from app.db.session import AsyncSessionFactory
    from app.models.print import Printer, PrintJob

    async with AsyncSessionFactory() as session:
        job = await session.get(PrintJob, job_id)
        if job is None:
            return {"job_id": job_id, "status": "missing"}
        printer = await session.get(Printer, job.printer_id) if job.printer_id else None
        job.attempts = int(job.attempts or 0) + 1

        if printer is not None and printer.provider == "custom":
            ok, error = await _post_custom(printer, job)
        else:
            # mock / 未配置打印机：演示环境视为打印成功
            ok, error = True, None

        if ok:
            job.status = "printed"
            job.printed_at = datetime.now(UTC)
            job.last_error = None
        else:
            job.status = "failed"
            job.last_error = (error or "未知错误")[:500]
        await session.commit()
        return {
            "job_id": job.id,
            "status": job.status,
            "attempts": job.attempts,
            "error": job.last_error,
        }


async def enqueue_order_receipt(
    order_id: int, *, tenant_id: int, store_id: int | None = None
) -> dict:
    """按订单生成小票任务并立即派发；返回任务与文本快照。"""
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.print import Printer, PrintJob
    from app.models.tenant import Store
    from app.models.trade import Order, OrderItem

    async with AsyncSessionFactory() as session:
        stmt = select(Order).where(Order.id == order_id, Order.tenant_id == tenant_id)
        if store_id:
            stmt = stmt.where(Order.store_id == store_id)
        order = (await session.scalars(stmt)).first()
        if order is None:
            raise ValueError("订单不存在")
        rows = (
            await session.scalars(
                select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id)
            )
        ).all()
        if not rows:
            raise ValueError("订单无明细，无法打印小票")
        store = await session.get(Store, order.store_id)
        printer = (
            await session.scalars(
                select(Printer)
                .where(
                    Printer.tenant_id == tenant_id,
                    Printer.store_id == order.store_id,
                    Printer.status == "active",
                )
                .order_by(Printer.is_default.desc(), Printer.id)
                .limit(1)
            )
        ).first()
        raw = order.raw or {}
        content = render_receipt(
            store_name=store.name if store else f"门店 {order.store_id}",
            order_no=order.order_no or order.platform_order_id,
            placed_at=order.placed_at,
            items=[
                {
                    "name": r.name,
                    "quantity": r.quantity,
                    "unit_price": r.unit_price,
                    "subtotal": r.subtotal,
                }
                for r in rows
            ],
            total=float(order.pay_amount),
            table_no=raw.get("table_no"),
            note=raw.get("note"),
        )
        job = PrintJob(
            tenant_id=tenant_id,
            store_id=order.store_id,
            order_id=order.id,
            printer_id=printer.id if printer else None,
            kind="receipt",
            status="queued",
            attempts=0,
            content=content,
        )
        session.add(job)
        await session.flush()
        job_id = job.id
        printer_name = printer.name if printer else None
        await session.commit()

    result = await dispatch_job(job_id)
    result.update({"content": content, "printer": printer_name, "order_id": order_id})
    return result


__all__ = ["dispatch_job", "enqueue_order_receipt", "render_receipt"]
