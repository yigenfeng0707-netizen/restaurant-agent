"""Agent 工具注册表（阶段 1：原生 tool_calls 的有界工具层）。

约束：
- 工具声明 Pydantic 参数 schema、允许角色与超时；tenant_id/store_id 一律由服务端
  从 ToolContext 注入，绝不信任模型传入的租户/门店参数；
- 只读工具（search_knowledge / get_order_status / get_store_info）直接执行；
- 写操作（propose_reservation / propose_refund）只创建 pending 提案，
  由店主在小程序确认后由 proposal_svc 的确定性执行器落地，模型不得直接写库。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field

from app.config import get_settings
from app.core.logging import get_logger

logger = get_logger("app.agent.tools")

CUSTOMER = "customer"
OWNER = "owner"


class SearchKnowledgeArgs(BaseModel):
    query: str = Field(..., min_length=1, max_length=100, description="要查询的知识库问题或关键词")


class EmptyArgs(BaseModel):
    pass


class ProposeReservationArgs(BaseModel):
    time: str = Field(..., min_length=1, max_length=64, description="预订时间，如 明天18:00")
    party_size: int = Field(..., ge=1, le=50, description="就餐人数")
    mobile_tail: str = Field("", max_length=8, description="手机号后4位")
    note: str = Field("", max_length=120, description="备注")


class ProposeRefundArgs(BaseModel):
    reason: str = Field(..., min_length=1, max_length=120, description="退款原因")
    amount: float | None = Field(None, gt=0, description="退款金额，不填为全额退款")


class ProposeDiscountArgs(BaseModel):
    amount: float = Field(..., gt=0, le=10000, description="申请优惠/补偿金额（元），不得超过订单实付")
    reason: str = Field(..., min_length=1, max_length=120, description="申请原因，如出餐慢/菜品问题")
    note: str = Field("", max_length=120, description="补充说明")


class DateArgs(BaseModel):
    date: str = Field(
        "", max_length=10, description="日期 YYYY-MM-DD；不填取默认（简报默认昨日，备货默认次日）"
    )


@dataclass
class ToolContext:
    """工具执行上下文（租户/门店/角色由服务端注入）。"""

    tenant_id: int
    store_id: int
    role: str = CUSTOMER
    customer_hash: str = ""
    trace_id: str = ""
    session_key: str = ""
    channel: str = ""


@dataclass
class ToolSpec:
    name: str
    description: str
    args_model: type[BaseModel]
    roles: frozenset[str]
    kind: str  # read | proposal
    handler: Callable[[ToolContext, Any], Awaitable[dict[str, Any]]]

    def to_openai_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.args_model.model_json_schema(),
            },
        }


_TOOLS: dict[str, ToolSpec] = {}


def register_tool(spec: ToolSpec) -> None:
    _TOOLS[spec.name] = spec


def get_tool(name: str) -> ToolSpec | None:
    return _TOOLS.get(name)


def list_tool_schemas(role: str) -> list[dict[str, Any]]:
    """按角色返回 OpenAI 风格工具声明（白名单）。"""
    return [spec.to_openai_schema() for spec in _TOOLS.values() if role in spec.roles]


async def execute_tool(name: str, arguments: dict[str, Any] | str | None, ctx: ToolContext) -> dict[str, Any]:
    """执行工具：白名单 → 参数校验 → 超时保护；任何失败返回结构化错误供模型继续推理。"""
    spec = _TOOLS.get(name)
    if spec is None:
        return {"error": "unknown_tool", "message": f"未知工具：{name}"}
    if ctx.role not in spec.roles:
        return {"error": "permission_denied", "message": f"当前角色无权调用工具：{name}"}
    if isinstance(arguments, str):
        try:
            raw: Any = json.loads(arguments or "{}")
        except ValueError:
            return {"error": "invalid_arguments", "message": "工具参数不是合法 JSON"}
    elif isinstance(arguments, dict):
        raw = arguments
    else:
        raw = {}
    if not isinstance(raw, dict):
        return {"error": "invalid_arguments", "message": "工具参数必须是 JSON 对象"}
    try:
        parsed = spec.args_model.model_validate(raw)
    except Exception as e:
        return {"error": "invalid_arguments", "message": str(e)[:200]}

    timeout = get_settings().tool_timeout_sec
    try:
        result = await asyncio.wait_for(spec.handler(ctx, parsed), timeout=timeout)
    except TimeoutError:
        logger.warning("工具执行超时", tool=name, trace_id=ctx.trace_id)
        return {"error": "tool_timeout", "message": f"工具 {name} 执行超时"}
    except Exception as e:
        logger.warning("工具执行异常", tool=name, trace_id=ctx.trace_id, error=str(e))
        return {"error": "tool_failed", "message": str(e)[:200]}
    return result if isinstance(result, dict) else {"result": result}


# ---- 只读工具 ----


async def _search_knowledge(ctx: ToolContext, args: SearchKnowledgeArgs) -> dict[str, Any]:
    from app.rag.index import hybrid_search

    hits = await hybrid_search(ctx.tenant_id, ctx.store_id, args.query, top_k=4)
    items = [
        {"content": (h.content or "")[:300], "score": round(float(h.raw_score or 0.0), 3)}
        for h in hits
        if h.content
    ]
    if not items:
        return {"hits": [], "note": "知识库未命中，请勿编造菜品/价格/政策，可转店长确认"}
    return {"hits": items}


async def _get_order_status(ctx: ToolContext, args: EmptyArgs) -> dict[str, Any]:
    from app.agent.context import (
        _load_active_order,
        _load_customer_id,
        _load_order_snapshot,
        _load_queue_count,
    )

    customer_id = await _load_customer_id(ctx.tenant_id, ctx.store_id, ctx.customer_hash)
    if customer_id is None:
        return {"has_order": False, "note": "未找到该顾客的订单"}
    order = await _load_active_order(ctx.tenant_id, ctx.store_id, customer_id)
    if order is None:
        return {"has_order": False, "note": "当前没有在途订单"}
    return {
        "has_order": True,
        "order_no": order.platform_order_id,
        "status": order.status,
        "pay_amount": float(order.pay_amount or 0),
        "queue_count": await _load_queue_count(ctx.tenant_id, ctx.store_id),
        "items": await _load_order_snapshot(ctx.tenant_id, order.id) or "无",
    }


async def _get_store_info(ctx: ToolContext, args: EmptyArgs) -> dict[str, Any]:
    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.tenant import Store

    async with AsyncSessionFactory() as session:
        store = (
            await session.execute(
                select(Store).where(Store.tenant_id == ctx.tenant_id, Store.id == ctx.store_id)
            )
        ).scalars().first()
    if store is None:
        return {"found": False}
    return {
        "found": True,
        "name": store.name,
        "status": store.status,
        "address": store.address or "",
        "business_hours": store.business_hours or {},
        "booking_rules": store.booking_rules or {},
    }


# ---- 提案型写工具（不直接执行，交由店主确认） ----


async def _propose_reservation(ctx: ToolContext, args: ProposeReservationArgs) -> dict[str, Any]:
    from app.service.proposal_svc import create_proposal

    payload = {
        "time": args.time,
        "party_size": args.party_size,
        "mobile_tail": args.mobile_tail,
        "note": args.note,
    }
    proposal = await create_proposal(
        tenant_id=ctx.tenant_id,
        store_id=ctx.store_id,
        action_type="reservation",
        payload=payload,
        customer_hash=ctx.customer_hash,
    )
    return {
        "proposal_id": proposal["id"],
        "status": "pending_owner_confirm",
        "message": "预订需求已记录，待店长确认席位后回复顾客",
    }


async def _propose_refund(ctx: ToolContext, args: ProposeRefundArgs) -> dict[str, Any]:
    from sqlalchemy import select

    from app.agent.context import _load_customer_id
    from app.db.session import AsyncSessionFactory
    from app.models.payment import Payment
    from app.models.trade import Order
    from app.service.proposal_svc import create_proposal

    customer_id = await _load_customer_id(ctx.tenant_id, ctx.store_id, ctx.customer_hash)
    if customer_id is None:
        return {"error": "no_paid_order", "message": "未找到该顾客的已支付订单"}
    async with AsyncSessionFactory() as session:
        order = (
            await session.execute(
                select(Order)
                .where(
                    Order.tenant_id == ctx.tenant_id,
                    Order.store_id == ctx.store_id,
                    Order.customer_id == customer_id,
                    Order.status.in_(("paid", "cooking", "delivered", "completed")),
                )
                .order_by(Order.placed_at.desc())
                .limit(1)
            )
        ).scalars().first()
        if order is None:
            return {"error": "no_paid_order", "message": "未找到可退款的订单"}
        payment = (
            await session.execute(
                select(Payment)
                .where(
                    Payment.tenant_id == ctx.tenant_id,
                    Payment.store_id == ctx.store_id,
                    Payment.order_id == order.id,
                    Payment.status == "paid",
                )
                .order_by(Payment.id.desc())
                .limit(1)
            )
        ).scalars().first()
        if payment is None:
            return {"error": "no_paid_order", "message": "未找到已支付流水，无法发起退款"}
        pay_amount = float(payment.amount or 0)
        refund_amount = float(args.amount) if args.amount is not None else pay_amount
        if refund_amount <= 0 or refund_amount > pay_amount:
            return {"error": "invalid_amount", "message": f"退款金额需在 0~{pay_amount} 之间"}
        payload = {
            "order_id": order.id,
            "order_no": order.platform_order_id,
            "out_trade_no": payment.out_trade_no,
            "channel": payment.channel,
            "pay_amount": pay_amount,
            "refund_amount": round(refund_amount, 2),
            "reason": args.reason,
        }
    proposal = await create_proposal(
        tenant_id=ctx.tenant_id,
        store_id=ctx.store_id,
        action_type="refund",
        payload=payload,
        customer_hash=ctx.customer_hash,
    )
    return {
        "proposal_id": proposal["id"],
        "status": "pending_owner_confirm",
        "message": "退款申请已记录，待店长审核确认",
    }


async def _propose_discount(ctx: ToolContext, args: ProposeDiscountArgs) -> dict[str, Any]:
    """提交优惠/补偿申请（待店长审核，不直接发券或改价）。"""
    from sqlalchemy import select

    from app.agent.context import _load_customer_id
    from app.db.session import AsyncSessionFactory
    from app.models.trade import Order
    from app.service.proposal_svc import create_proposal

    customer_id = await _load_customer_id(ctx.tenant_id, ctx.store_id, ctx.customer_hash)
    if customer_id is None:
        return {"error": "no_order", "message": "未找到该顾客的订单"}
    async with AsyncSessionFactory() as session:
        order = (
            await session.execute(
                select(Order)
                .where(
                    Order.tenant_id == ctx.tenant_id,
                    Order.store_id == ctx.store_id,
                    Order.customer_id == customer_id,
                    Order.status.in_(("paid", "cooking", "delivered", "completed")),
                )
                .order_by(Order.placed_at.desc())
                .limit(1)
            )
        ).scalars().first()
    if order is None:
        return {"error": "no_order", "message": "未找到可申请优惠的订单"}
    pay_amount = float(order.pay_amount or 0)
    amount = round(float(args.amount), 2)
    if pay_amount <= 0 or amount > pay_amount:
        return {
            "error": "invalid_amount",
            "message": f"优惠金额需在 0~{pay_amount:.2f} 元之间（不超过订单实付）",
        }
    payload = {
        "order_id": order.id,
        "order_no": order.platform_order_id,
        "pay_amount": round(pay_amount, 2),
        "discount_amount": amount,
        "reason": args.reason,
        "note": args.note,
    }
    proposal = await create_proposal(
        tenant_id=ctx.tenant_id,
        store_id=ctx.store_id,
        action_type="discount",
        payload=payload,
        customer_hash=ctx.customer_hash,
    )
    return {
        "proposal_id": proposal["id"],
        "status": "pending_owner_confirm",
        "message": "优惠/补偿申请已记录，待店长审核确认后发放",
    }


# ---- 店主侧经营工具（brief_query / stock_query / ops_query 工具循环） ----


async def _get_daily_brief(ctx: ToolContext, args: DateArgs) -> dict[str, Any]:
    from datetime import date, timedelta

    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.report import Briefing, DailyMetric
    from app.tasks.jobs.common import to_float

    try:
        target = date.fromisoformat(args.date) if args.date else date.today() - timedelta(days=1)
    except ValueError:
        return {"error": "invalid_date", "message": "日期格式应为 YYYY-MM-DD"}
    async with AsyncSessionFactory() as session:
        metric = await session.scalar(
            select(DailyMetric).where(
                DailyMetric.tenant_id == ctx.tenant_id,
                DailyMetric.store_id == ctx.store_id,
                DailyMetric.stat_date == target,
            )
        )
        briefing = await session.scalar(
            select(Briefing).where(
                Briefing.tenant_id == ctx.tenant_id,
                Briefing.store_id == ctx.store_id,
                Briefing.briefing_date == target,
            )
        )
    content = (briefing.content if briefing else {}) or {}
    if metric is None and briefing is None:
        return {"date": target.isoformat(), "found": False, "message": "该日暂无经营数据"}
    metrics = content.get("metrics") or {}
    revenue = (
        to_float(metric.revenue) if metric is not None else float(metrics.get("revenue") or 0)
    )
    order_count = (
        metric.order_count if metric is not None else int(metrics.get("order_count") or 0)
    )
    bad_reviews = (
        metric.bad_review_count if metric is not None else int(metrics.get("bad_review_count") or 0)
    )
    return {
        "date": target.isoformat(),
        "found": True,
        "revenue": round(revenue, 2),
        "order_count": order_count,
        "avg_ticket": round(revenue / order_count, 2) if order_count else 0.0,
        "bad_review_count": bad_reviews,
        "top5": content.get("top5") or [],
        "anomalies": [
            {"metric": a.get("metric"), "deviation": a.get("deviation")}
            for a in (content.get("anomalies") or [])
            if isinstance(a, dict)
        ],
        "action_cards": [
            {"title": c.get("title"), "reason": c.get("reason")}
            for c in (content.get("action_cards") or [])
            if isinstance(c, dict)
        ],
        "summary": (briefing.content_text or "")[:300] if briefing else "",
    }


async def _get_forecast_suggestions(ctx: ToolContext, args: DateArgs) -> dict[str, Any]:
    from datetime import date, timedelta

    from sqlalchemy import select

    from app.db.session import AsyncSessionFactory
    from app.models.report import RestockSuggestion

    try:
        target = date.fromisoformat(args.date) if args.date else date.today() + timedelta(days=1)
    except ValueError:
        return {"error": "invalid_date", "message": "日期格式应为 YYYY-MM-DD"}

    def _stmt(d: date) -> Any:
        return (
            select(RestockSuggestion)
            .where(
                RestockSuggestion.tenant_id == ctx.tenant_id,
                RestockSuggestion.store_id == ctx.store_id,
                RestockSuggestion.suggest_date == d,
            )
            .order_by(RestockSuggestion.id)
        )

    async with AsyncSessionFactory() as session:
        rows = (await session.execute(_stmt(target))).scalars().all()
        if not rows and not args.date:
            latest = (
                await session.execute(
                    select(RestockSuggestion)
                    .where(
                        RestockSuggestion.tenant_id == ctx.tenant_id,
                        RestockSuggestion.store_id == ctx.store_id,
                    )
                    .order_by(RestockSuggestion.suggest_date.desc())
                    .limit(1)
                )
            ).scalars().first()
            if latest is not None:
                target = latest.suggest_date
                rows = (await session.execute(_stmt(target))).scalars().all()
    items = [
        {
            "item_name": r.item_name,
            "suggest_qty": float(r.suggested_qty),
            "confidence": float(r.confidence) if r.confidence is not None else None,
        }
        for r in rows
    ]
    return {
        "date": target.isoformat(),
        "found": bool(items),
        "items_count": len(items),
        "total_qty": round(sum(i["suggest_qty"] for i in items), 2),
        "items": items[:20],
    }


async def _propose_purchase_order(ctx: ToolContext, args: DateArgs) -> dict[str, Any]:
    from datetime import date

    from app.service.forecast_svc import build_purchase_order_proposal

    try:
        target = date.fromisoformat(args.date) if args.date else None
    except ValueError:
        return {"error": "invalid_date", "message": "日期格式应为 YYYY-MM-DD"}
    res = await build_purchase_order_proposal(
        tenant_id=ctx.tenant_id, store_id=ctx.store_id, suggest_date=target
    )
    if not res.get("ok"):
        return {"error": "no_suggestions", "message": res.get("message", "暂无备货建议可转采购单")}
    proposal = res["proposal"]
    return {
        "proposal_id": proposal["id"],
        "status": "pending_owner_confirm",
        "suggest_date": res["suggest_date"],
        "items_count": res["items_count"],
        "message": f"采购单提案 #{proposal['id']} 已生成，请在提案页确认后执行",
    }


register_tool(
    ToolSpec(
        name="search_knowledge",
        description="检索门店知识库（菜单、价格、营业政策、FAQ），回答门店相关问题前优先调用。",
        args_model=SearchKnowledgeArgs,
        roles=frozenset({CUSTOMER, OWNER}),
        kind="read",
        handler=_search_knowledge,
    )
)
register_tool(
    ToolSpec(
        name="get_order_status",
        description="查询当前顾客在本店最近一笔在途订单的状态、排队数与菜品明细。",
        args_model=EmptyArgs,
        roles=frozenset({CUSTOMER}),
        kind="read",
        handler=_get_order_status,
    )
)
register_tool(
    ToolSpec(
        name="get_store_info",
        description="查询门店名称、营业状态、地址、营业时间与预订规则。",
        args_model=EmptyArgs,
        roles=frozenset({CUSTOMER, OWNER}),
        kind="read",
        handler=_get_store_info,
    )
)
register_tool(
    ToolSpec(
        name="propose_reservation",
        description="顾客预订信息齐备时提交预订申请，交由店长确认席位（不会直接确认成功）。",
        args_model=ProposeReservationArgs,
        roles=frozenset({CUSTOMER}),
        kind="proposal",
        handler=_propose_reservation,
    )
)
register_tool(
    ToolSpec(
        name="propose_refund",
        description="顾客要求退款时提交退款申请，交由店长审核确认后由系统执行退款。",
        args_model=ProposeRefundArgs,
        roles=frozenset({CUSTOMER}),
        kind="proposal",
        handler=_propose_refund,
    )
)
register_tool(
    ToolSpec(
        name="propose_discount",
        description="顾客投诉要求补偿/优惠时提交优惠申请（金额不超过订单实付），交由店长审核确认后发券，不会直接改价或发券。",
        args_model=ProposeDiscountArgs,
        roles=frozenset({CUSTOMER}),
        kind="proposal",
        handler=_propose_discount,
    )
)
register_tool(
    ToolSpec(
        name="get_daily_brief",
        description="查询门店某日经营简报（营收、订单、客单价、差评、热销、异常与行动卡），默认昨日。仅店主可用。",
        args_model=DateArgs,
        roles=frozenset({OWNER}),
        kind="read",
        handler=_get_daily_brief,
    )
)
register_tool(
    ToolSpec(
        name="get_forecast_suggestions",
        description="查询门店某日备货建议（品项与建议数量），默认次日、无数据时回退最近一期。仅店主可用。",
        args_model=DateArgs,
        roles=frozenset({OWNER}),
        kind="read",
        handler=_get_forecast_suggestions,
    )
)
register_tool(
    ToolSpec(
        name="propose_purchase_order",
        description="把门店某日备货建议聚合为采购单提案，交由店长在提案页确认后生成采购单（不会直接下单）。仅店主可用。",
        args_model=DateArgs,
        roles=frozenset({OWNER}),
        kind="proposal",
        handler=_propose_purchase_order,
    )
)


__all__ = [
    "CUSTOMER",
    "OWNER",
    "ToolContext",
    "ToolSpec",
    "execute_tool",
    "get_tool",
    "list_tool_schemas",
    "register_tool",
]
