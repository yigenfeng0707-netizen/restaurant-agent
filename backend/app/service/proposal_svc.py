"""动作提案账本服务（阶段 1 分级自治）。

模型只能通过 propose_* 工具创建 pending 提案（含参数快照 / 幂等键 / 过期时间）；
店主在小程序二次确认后由本服务的确定性执行器落地（退款走支付宝退款接口），
全程写审计链。模型自由文本永不直接写资金/预订数据。
"""

from __future__ import annotations

import hashlib
import json
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.config import get_settings
from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.db.tenant import without_tenant_filter
from app.models.ai import ActionProposal
from app.service.audit_svc import write_audit

logger = get_logger("app.service.proposal")

ALLOWED_TYPES = frozenset({"reservation", "refund", "purchase_order", "discount"})


def _to_dict(p: ActionProposal) -> dict[str, Any]:
    return {
        "id": p.id,
        "tenant_id": p.tenant_id,
        "store_id": p.store_id,
        "session_id": p.session_id,
        "action_type": p.action_type,
        "payload": p.payload or {},
        "status": p.status,
        "expires_at": p.expires_at.isoformat() if p.expires_at else None,
        "decided_by": p.decided_by,
        "decided_at": p.decided_at.isoformat() if p.decided_at else None,
        "result": p.result or {},
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


def _idempotency_key(
    tenant_id: int,
    store_id: int,
    action_type: str,
    customer_hash: str,
    payload: dict[str, Any],
) -> str:
    """10 分钟桶幂等键：同参数重试不重复建单，过期/被拒后允许重新发起。"""
    bucket = int(time.time() // 600)
    raw = json.dumps(
        {
            "t": tenant_id,
            "s": store_id,
            "type": action_type,
            "c": customer_hash,
            "p": payload,
            "b": bucket,
        },
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:48]


async def create_proposal(
    *,
    tenant_id: int,
    store_id: int,
    action_type: str,
    payload: dict[str, Any],
    customer_hash: str = "",
    session_id: int | None = None,
    ttl_sec: int | None = None,
) -> dict[str, Any]:
    """创建（或幂等复用）pending 提案。"""
    if action_type not in ALLOWED_TYPES:
        raise ValueError(f"不支持的提案类型：{action_type}")
    settings = get_settings()
    ttl = ttl_sec if ttl_sec is not None else settings.proposal_ttl_sec
    key = _idempotency_key(tenant_id, store_id, action_type, customer_hash, payload)
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            existing = (
                await session.execute(
                    select(ActionProposal).where(
                        ActionProposal.tenant_id == tenant_id,
                        ActionProposal.idempotency_key == key,
                    )
                )
            ).scalars().first()
            if existing is not None:
                return _to_dict(existing)
            proposal = ActionProposal(
                tenant_id=tenant_id,
                store_id=store_id,
                session_id=session_id,
                customer_hash=customer_hash or None,
                action_type=action_type,
                payload=payload,
                status="pending",
                idempotency_key=key,
                expires_at=datetime.now(UTC) + timedelta(seconds=ttl),
            )
            session.add(proposal)
            try:
                await session.commit()
            except IntegrityError:
                await session.rollback()
                existing = (
                    await session.execute(
                        select(ActionProposal).where(
                            ActionProposal.tenant_id == tenant_id,
                            ActionProposal.idempotency_key == key,
                        )
                    )
                ).scalars().first()
                if existing is not None:
                    return _to_dict(existing)
                raise
            await session.refresh(proposal)
            return _to_dict(proposal)


async def list_proposals(
    *,
    tenant_id: int,
    store_id: int | None = None,
    status: str = "pending",
    limit: int = 50,
) -> list[dict[str, Any]]:
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            stmt = select(ActionProposal).where(ActionProposal.tenant_id == tenant_id)
            if store_id is not None:
                stmt = stmt.where(ActionProposal.store_id == store_id)
            if status:
                stmt = stmt.where(ActionProposal.status == status)
            stmt = stmt.order_by(ActionProposal.id.desc()).limit(limit)
            rows = (await session.execute(stmt)).scalars().all()
            return [_to_dict(p) for p in rows]


async def _execute_refund(proposal: ActionProposal) -> dict[str, Any]:
    payload = proposal.payload or {}
    out_trade_no = payload.get("out_trade_no")
    amount = payload.get("refund_amount")
    channel = payload.get("channel")
    if not out_trade_no or amount is None:
        return {"status": "failed", "reason": "missing_payment_info"}
    if channel == "mock":
        return {"status": "approved", "channel": "mock", "note": "mock 通道不发起真实退款"}
    if channel == "alipay":
        from app.service.pay_svc import alipay_refund

        res = await alipay_refund(
            str(out_trade_no),
            amount,
            refund_reason=str(payload.get("reason") or "店长确认退款"),
            out_request_no=f"RF{proposal.id}",
        )
        return {
            "status": "approved",
            "channel": "alipay",
            "trade_no": res.get("trade_no"),
            "fund_change": res.get("fund_change"),
            "gmt_refund_pay": res.get("gmt_refund_pay"),
        }
    return {"status": "failed", "reason": f"unsupported_channel:{channel}"}


async def _execute_purchase_order(proposal: ActionProposal) -> dict[str, Any]:
    """采购单执行器：校验品项快照 → 生成采购单号 → 回标对应备货建议为已采纳。"""
    payload = proposal.payload or {}
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        return {"status": "failed", "reason": "empty_items"}
    normalized: list[dict[str, Any]] = []
    suggestion_ids: list[int] = []
    for it in items:
        if not isinstance(it, dict):
            return {"status": "failed", "reason": "invalid_items"}
        name = str(it.get("item_name") or "").strip()
        try:
            qty = float(it.get("qty"))
        except (TypeError, ValueError):
            return {"status": "failed", "reason": "invalid_items"}
        if not name or qty <= 0:
            return {"status": "failed", "reason": "invalid_items"}
        normalized.append({"item_name": name, "qty": round(qty, 2)})
        sid = it.get("suggestion_id")
        if isinstance(sid, int):
            suggestion_ids.append(sid)

    suggest_date = str(payload.get("suggest_date") or "")
    po_no = f"PO-{proposal.store_id}-{suggest_date.replace('-', '') or 'NA'}-{proposal.id}"
    adopted = 0
    if suggestion_ids:
        from sqlalchemy import update

        from app.models.report import RestockSuggestion

        with without_tenant_filter():
            async with AsyncSessionFactory() as session:
                res = await session.execute(
                    update(RestockSuggestion)
                    .where(
                        RestockSuggestion.id.in_(suggestion_ids),
                        RestockSuggestion.tenant_id == proposal.tenant_id,
                        RestockSuggestion.store_id == proposal.store_id,
                    )
                    .values(adopted=True)
                )
                await session.commit()
                adopted = int(res.rowcount or 0)

    total_qty = round(sum(i["qty"] for i in normalized), 2)
    return {
        "status": "approved",
        "type": "purchase_order",
        "po_no": po_no,
        "suggest_date": suggest_date,
        "items": normalized,
        "items_count": len(normalized),
        "total_qty": total_qty,
        "adopted_suggestions": adopted,
        "summary": f"采购单 {po_no} 已生成：{len(normalized)} 个品项，合计 {total_qty:g} 份",
    }


async def _execute_discount(proposal: ActionProposal) -> dict[str, Any]:
    """优惠/补偿申请执行器：校验金额与原因 → 生成确定性优惠券码（由店长核销）。"""
    payload = proposal.payload or {}
    try:
        amount = round(float(payload.get("discount_amount")), 2)
    except (TypeError, ValueError):
        return {"status": "failed", "reason": "invalid_amount"}
    pay_amount = payload.get("pay_amount")
    reason = str(payload.get("reason") or "").strip()
    if amount <= 0:
        return {"status": "failed", "reason": "invalid_amount"}
    if pay_amount is not None:
        try:
            if amount > float(pay_amount) + 1e-6:
                return {"status": "failed", "reason": "amount_exceeds_order"}
        except (TypeError, ValueError):
            return {"status": "failed", "reason": "invalid_amount"}
    if not reason:
        return {"status": "failed", "reason": "missing_reason"}
    coupon_code = f"DISC-{proposal.store_id}-{proposal.id}"
    order_no = str(payload.get("order_no") or "")
    return {
        "status": "approved",
        "type": "discount",
        "coupon_code": coupon_code,
        "discount_amount": amount,
        "order_no": order_no,
        "reason": reason,
        "summary": (
            f"优惠券 {coupon_code} 已生成：{amount:.2f} 元"
            + (f"（订单 {order_no}）" if order_no else "")
        ),
    }


async def _execute(proposal: ActionProposal) -> dict[str, Any]:
    if proposal.action_type == "reservation":
        payload = proposal.payload or {}
        return {
            "status": "approved",
            "type": "reservation",
            "summary": (
                f"预订已确认：{payload.get('time', '')} / {payload.get('party_size', '')} 位"
            ),
        }
    if proposal.action_type == "refund":
        return await _execute_refund(proposal)
    if proposal.action_type == "purchase_order":
        return await _execute_purchase_order(proposal)
    if proposal.action_type == "discount":
        return await _execute_discount(proposal)
    return {"status": "failed", "reason": "unknown_action_type"}


async def decide_proposal(
    proposal_id: int,
    *,
    tenant_id: int,
    store_id: int | None = None,
    approve: bool,
    actor_id: int | None = None,
    confirm: bool = False,
) -> dict[str, Any]:
    """店主确认/拒绝提案；确认时执行确定性动作并写审计。"""
    if approve and not confirm:
        return {"ok": False, "error": "confirm_required"}
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            stmt = select(ActionProposal).where(
                ActionProposal.id == proposal_id,
                ActionProposal.tenant_id == tenant_id,
            )
            if store_id is not None:
                stmt = stmt.where(ActionProposal.store_id == store_id)
            proposal = (
                await session.execute(stmt.with_for_update())
            ).scalars().first()
            if proposal is None:
                return {"ok": False, "error": "not_found"}
            if proposal.status != "pending":
                return {"ok": False, "error": "invalid_status", "status": proposal.status}
            now = datetime.now(UTC)
            if proposal.expires_at is not None and proposal.expires_at < now:
                proposal.status = "expired"
                proposal.decided_at = now
                await session.commit()
                return {"ok": False, "error": "expired", "status": "expired"}
            if not approve:
                proposal.status = "rejected"
                proposal.decided_by = actor_id
                proposal.decided_at = now
                proposal.result = {"status": "rejected"}
            else:
                try:
                    exec_result = await _execute(proposal)
                except Exception as e:  # 执行失败也要落状态，避免重复执行
                    logger.warning(
                        "提案执行失败", proposal_id=proposal.id, action_type=proposal.action_type, error=str(e)
                    )
                    exec_result = {"status": "failed", "reason": str(e)[:200]}
                proposal.result = exec_result
                proposal.decided_by = actor_id
                proposal.decided_at = now
                proposal.status = "approved" if exec_result.get("status") == "approved" else "failed"
            await session.commit()
            await session.refresh(proposal)
            result = _to_dict(proposal)
            action_type = proposal.action_type

    try:
        await write_audit(
            action="proposal.approve" if approve else "proposal.reject",
            resource="action_proposal",
            actor_id=actor_id,
            actor_type="owner",
            tenant_id=tenant_id,
            resource_id=proposal_id,
            detail={
                "action": action_type,
                "result": result["status"],
                "operator": actor_id,
            },
        )
    except Exception as e:
        logger.warning("提案审计写入失败（不影响主流程）", proposal_id=proposal_id, error=str(e))
    return {"ok": True, "proposal": result}


__all__ = [
    "ALLOWED_TYPES",
    "create_proposal",
    "decide_proposal",
    "list_proposals",
]
