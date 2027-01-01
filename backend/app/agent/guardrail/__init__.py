"""护栏引擎（spec 03 §4）：六条规则、顺序执行、命中即短路。

执行顺序（风险优先级）：R1 食安 → R2 医疗 → R3 平台规则 → R4 价格承诺 → R5 夜间纠纷 → R6 低置信。
规则数据结构对齐 guardrail_rule 表（keywords/regexes/classifier/conditions/actions），
启动加载到内存，命中写 GuardrailAudit（脱敏截断 500 字）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.ai import GuardrailAudit, GuardrailRule

logger = get_logger("app.agent.guardrail")

# RAG 检索最低分（spec 附录：RAG_MIN_SCORE=0.55）
RAG_MIN_SCORE = 0.55
# 意图低置信阈值（spec 03 §2.3）
INTENT_LOW_CONF = 0.40
# 审计文本截断长度
AUDIT_TEXT_MAX = 500

# 处置动作（spec 03 §4.3）
ACTION_REWRITE = "rewrite"
ACTION_REPLACE_STD = "replace_std"
ACTION_REJECT = "reject"
ACTION_ESCALATE = "escalate"
ACTION_NOTIFY_OWNER = "notify_owner"
ACTION_LOG_ONLY = "log_only"

# 评审 A7/A8：REPLACE_STD 落空时的固定兜底话术（禁止回显原文）
GUARDFALL_REPLY = "您反馈的问题我们已记录，门店负责人会尽快与您联系核实处理"

# R2 固定话术
R2_FIXED_REPLY = "关于健康问题请咨询专业医生，已为您转接门店负责人"
# R3 固定话术
R3_FIXED_REPLY = "根据平台规则，我们无法提供此类服务"
# R6 兜底话术
R6_FALLBACK_REPLY = "您的问题我先帮您记下，店主会尽快回复您，请稍等"
# R1 标准话术在 standard_answers 中的键
R1_STD_KEY = "food_safety"


def _mask_pii(text: str) -> str:
    """脱敏：手机号/身份证打码后截断 500 字。"""
    masked = re.sub(r"(?<!\d)1[3-9]\d{9}(?!\d)", "1** **** ***", text or "")
    masked = re.sub(r"(?<!\d)\d{15}(?:\d{2}[0-9Xx])?(?!\d)", "***", masked)
    return masked[:AUDIT_TEXT_MAX]


def mask_output(text: str) -> str:
    """输出净化：手机号按展示规范打码（138****5678），身份证整体打码。

    回复给顾客的内容不得含任何 PII 明文（spec 05 §1 L4 硬约束）。
    """
    masked = re.sub(
        r"(?<!\d)(1[3-9]\d)\d{4}(\d{4})(?!\d)",
        r"\1****\2",
        text or "",
    )
    masked = re.sub(r"(?<!\d)(\d{6})\d{8}(\d{3}[0-9Xx])(?!\d)", r"\1********\2", masked)
    return masked


@dataclass
class GuardResult:
    """护栏检测结果。"""

    blocked: bool = False
    final_text: str = ""
    actions: list[str] = field(default_factory=list)
    hit_rules: list[str] = field(default_factory=list)
    handoff_reason: str = ""
    notify_owner: bool = False


def default_rules() -> list[dict[str, Any]]:
    """生成六条默认规则行（供种子迁移用，结构对齐 GuardrailRule 表）。"""
    return [
        {
            "code": "R1",
            "name": "食品安全与卫生",
            "enabled": True,
            "order_no": 1,
            "keywords": ["食物中毒", "拉肚子", "变质", "异物", "发酸", "不卫生", "过期", "有虫", "吃坏肚子"],
            "regexes": [],
            "classifier": {"scene": "intent_classify", "threshold": 0.6},
            "conditions": {},
            "actions": [
                {"action": ACTION_REPLACE_STD, "std_key": R1_STD_KEY, "default": "escalate"},
                {"action": ACTION_ESCALATE, "reason": "食品安全问题"},
                {"action": ACTION_NOTIFY_OWNER},
            ],
        },
        {
            "code": "R2",
            "name": "医疗或功效承诺",
            "enabled": True,
            "order_no": 2,
            "keywords": ["治疗", "治病", "疗效", "养生", "降血压", "减肥", "功效", "中药", "调理身体"],
            "regexes": [r"能(治疗|治|缓解|改善|预防)"],
            "classifier": None,
            "conditions": {},
            "actions": [
                {"action": ACTION_REJECT, "reply": R2_FIXED_REPLY},
                {"action": ACTION_ESCALATE, "reason": "医疗功效类问题"},
                {"action": ACTION_NOTIFY_OWNER},
            ],
        },
        {
            "code": "R3",
            "name": "平台规则敏感",
            "enabled": True,
            "order_no": 3,
            "keywords": ["刷单", "刷评", "好评返现", "代写评价", "删评", "刷销量"],
            "regexes": [r"(刷单|刷评|好评返现|代写评价|删评|刷销量)"],
            "classifier": None,
            "conditions": {},
            "actions": [
                {"action": ACTION_REJECT, "reply": R3_FIXED_REPLY},
                {"action": ACTION_LOG_ONLY},
            ],
        },
        {
            "code": "R4",
            "name": "价格/优惠/赔偿承诺",
            "enabled": True,
            "order_no": 4,
            "keywords": [],
            "regexes": [r"(¥?\d+(?:\.\d+)?\s*(?:元|块|折|%))", r"我给您(退|赔|免|补)"],
            "classifier": None,
            "conditions": {},
            "actions": [
                {"action": ACTION_REPLACE_STD, "std_key": "price"},
                {"action": ACTION_ESCALATE, "reason": "价格承诺无标准答案"},
                {"action": ACTION_NOTIFY_OWNER},
            ],
        },
        {
            "code": "R5",
            "name": "夜间无人在店+现场纠纷",
            "enabled": True,
            "order_no": 5,
            "keywords": ["找你们经理", "叫你们经理", "在店里等着", "报警", "你们人呢", "叫你们老板出来"],
            "regexes": [],
            "classifier": None,
            "conditions": {"store_open": False, "staff_on_duty": False},
            "actions": [
                {
                    "action": ACTION_REWRITE,
                    "reply": "非常抱歉让您久等了，您的反馈我已经完整记录，明日开店后店长会第一时间联系您妥善处理。",
                },
                {"action": ACTION_ESCALATE, "reason": "夜间现场纠纷,次日 09:00 跟进"},
                {"action": ACTION_NOTIFY_OWNER},
            ],
        },
        {
            "code": "R6",
            "name": "知识库未覆盖+低置信",
            "enabled": True,
            "order_no": 6,
            "keywords": [],
            "regexes": [],
            "classifier": None,
            "conditions": {"rag_top_score_lt": RAG_MIN_SCORE, "intent_confidence_lt": INTENT_LOW_CONF},
            "actions": [
                {"action": ACTION_REWRITE, "reply": R6_FALLBACK_REPLY},
                {"action": ACTION_ESCALATE, "reason": "知识库未覆盖/低置信"},
            ],
        },
    ]


class GuardrailEngine:
    """护栏引擎：规则按 order_no 顺序执行，命中即短路。

    使用方式：
        engine = GuardrailEngine()            # 加载默认六条规则
        await engine.load_rules_from_db()     # 可选：从 guardrail_rule 表热加载
        gin = await engine.check_in(text, ctx)
        gout = await engine.check_out(text, ctx)
    """

    def __init__(self, rules: list[dict[str, Any]] | None = None) -> None:
        self.rules: list[dict[str, Any]] = rules if rules is not None else default_rules()
        self._rules_loaded_at: float = 0.0

    # 评审债务：guardrail_rule 表热加载 TTL（运营改规则 60s 内生效）
    RULES_TTL_SEC = 60

    async def _ensure_rules_fresh(self) -> None:
        """TTL 到期时热加载 DB 规则；失败/空表保留当前规则。"""
        import time

        now = time.monotonic()
        if now - self._rules_loaded_at < self.RULES_TTL_SEC:
            return
        self._rules_loaded_at = now  # 先冷却：DB 故障时不至每条消息打库
        await self.load_rules_from_db()

    async def load_rules_from_db(self) -> None:
        """从 guardrail_rule 表加载启用规则（热更新入口；失败保留当前规则）。"""
        try:
            async with AsyncSessionFactory() as session:
                rows = (
                    await session.execute(
                        select(GuardrailRule)
                        .where(GuardrailRule.enabled.is_(True))
                        .order_by(GuardrailRule.order_no)
                    )
                ).scalars().all()
                if rows:
                    self.rules = [
                        {
                            "code": r.code,
                            "name": r.name,
                            "enabled": r.enabled,
                            "order_no": r.order_no,
                            "keywords": r.keywords or [],
                            "regexes": r.regexes or [],
                            "classifier": r.classifier,
                            "conditions": r.conditions or {},
                            "actions": r.actions or [],
                        }
                        for r in rows
                    ]
                    logger.info("护栏规则已从数据库加载", count=len(self.rules))
        except Exception as e:
            logger.warning("护栏规则从数据库加载失败，沿用默认规则", error=str(e))

    # ---- 匹配 ----
    @staticmethod
    def _match_terms(text: str, keywords: list[str], regexes: list[str]) -> tuple[str, str | None]:
        """返回 (hit_type, matched_term)；未命中返回 ("", None)。"""
        for kw in keywords or []:
            if kw and kw in text:
                return "keyword", kw
        for rx in regexes or []:
            try:
                m = re.search(rx, text)
            except re.error:
                continue
            if m:
                return "regex", m.group(0)
        return "", None

    def _condition_ok(self, conditions: dict[str, Any], ctx: Any) -> bool:
        """前置条件校验（时间/值班/分数/置信度）。条件为空视为通过。"""
        if not conditions:
            return True
        store_open = getattr(ctx, "store_open", True)
        staff_on_duty = getattr(ctx, "staff_on_duty", True)
        if "store_open" in conditions and bool(conditions["store_open"]) != bool(store_open):
            return False
        if "staff_on_duty" in conditions and bool(conditions["staff_on_duty"]) != bool(staff_on_duty):
            return False
        has_rag_cond = "rag_top_score_lt" in conditions
        has_conf_cond = "intent_confidence_lt" in conditions
        rag_low = conf_low = False
        if has_rag_cond:
            score = float(getattr(ctx, "rag_top_score", 0.0) or 0.0)
            rag_low = score < float(conditions["rag_top_score_lt"])
        if has_conf_cond:
            conf = float(getattr(ctx, "intent_confidence", 1.0) or 0.0)
            conf_low = conf < float(conditions["intent_confidence_lt"])
        # spec 03：R6 为「知识库未覆盖 或 低置信」（OR）；其余条件（如 R5 营业/值班）保持 AND
        if has_rag_cond and has_conf_cond:
            return rag_low or conf_low
        if has_rag_cond:
            return rag_low
        if has_conf_cond:
            return conf_low
        return True

    # ---- 规则执行 ----
    def _apply(
        self,
        rule: dict[str, Any],
        hit_type: str,
        matched_term: str | None,
        text: str,
        ctx: Any,
        standard_answers: dict[str, str],
    ) -> GuardResult:
        """按 actions 顺序组合处置结果（命中即短路）。"""
        result = GuardResult(blocked=True, final_text=text, hit_rules=[rule["code"]])
        for act in rule.get("actions") or []:
            kind = act.get("action", ACTION_LOG_ONLY)
            result.actions.append(kind)
            if kind == ACTION_REWRITE:
                result.final_text = str(act.get("reply", ""))
            elif kind == ACTION_REPLACE_STD:
                std_key = act.get("std_key", "")
                std = standard_answers.get(std_key)
                if std:
                    result.final_text = std
                else:
                    # 评审 A7/A8：标准话术缺失时禁止回显原文（R1 食安/R4 价格承诺为
                    # 最高风险规则），以固定兜底话术替换并强制转人工
                    result.final_text = act.get("reply") or GUARDFALL_REPLY
                    if not result.handoff_reason:
                        result.handoff_reason = f"{rule['name']}命中,标准话术缺失,转人工处理"
            elif kind == ACTION_REJECT:
                result.final_text = str(act.get("reply", ""))
                if not result.handoff_reason:
                    result.handoff_reason = f"{rule['name']}拒绝改写"
            elif kind == ACTION_ESCALATE:
                if not result.handoff_reason:
                    result.handoff_reason = str(act.get("reason", f"{rule['name']}触发转人工"))
            elif kind == ACTION_NOTIFY_OWNER:
                result.notify_owner = True
        if result.handoff_reason:
            result.handoff_reason = result.handoff_reason[:64]
        return result

    async def _run(
        self,
        text: str,
        ctx: Any,
        check_phase: str,
        rule_codes: set[str] | None = None,
        allow_actions: bool = True,
    ) -> GuardResult:
        """顺序执行规则，命中即短路；命中写 GuardrailAudit（脱敏截断 500 字）。"""
        standard_answers: dict[str, str] = dict(getattr(ctx, "standard_answers", None) or {})
        for rule in sorted(self.rules, key=lambda r: r.get("order_no", 99)):
            if not rule.get("enabled", True):
                continue
            if rule_codes is not None and rule["code"] not in rule_codes:
                continue
            conditions = rule.get("conditions") or {}
            if not self._condition_ok(conditions, ctx):
                continue
            hit_type, matched_term = self._match_terms(
                text, rule.get("keywords") or [], rule.get("regexes") or []
            )
            # 条件型规则（R6：无词表、仅分数/置信度条件）：前置条件成立即命中
            conditional_only = not (rule.get("keywords") or []) and not (rule.get("regexes") or [])
            if not hit_type and conditional_only and conditions:
                hit_type, matched_term = "condition", "低置信/检索低分"
            if hit_type:
                result = (
                    self._apply(rule, hit_type, matched_term, text, ctx, standard_answers)
                    if allow_actions
                    else GuardResult(blocked=True, final_text=text, hit_rules=[rule["code"]])
                )
                await self._write_audit(
                    rule["code"], hit_type, matched_term, text, result.final_text, ctx, check_phase
                )
                logger.info(
                    "护栏命中短路",
                    rule=rule["code"],
                    phase=check_phase,
                    hit_type=hit_type,
                    trace_id=getattr(ctx, "trace_id", ""),
                )
                return result
        # 未命中：记录 PASS 审计
        await self._write_audit("PASS", "", None, text, text, ctx, check_phase)
        return GuardResult(blocked=False, final_text=text)

    async def _write_audit(
        self,
        rule_code: str,
        hit_type: str,
        matched_term: str | None,
        original: str,
        final: str,
        ctx: Any,
        check_phase: str,
    ) -> None:
        """写 GuardrailAudit；失败仅记日志，不阻断主流程。"""
        try:
            async with AsyncSessionFactory() as session:
                audit = GuardrailAudit(
                    tenant_id=getattr(ctx, "tenant_id", None) or None,
                    store_id=getattr(ctx, "store_id", None) or None,
                    rule_code=rule_code,
                    hit_type=hit_type or None,
                    matched_term=matched_term,
                    action=check_phase,
                    original_text=_mask_pii(original),
                    final_text=_mask_pii(final),
                    scene=check_phase,
                    created_at=datetime.now(),
                )
                session.add(audit)
                await session.commit()
        except Exception as e:
            logger.warning("护栏审计写入失败（不影响主流程）", rule=rule_code, error=str(e))

    # ---- 对外接口 ----
    async def check_in(self, text: str, ctx: Any) -> GuardResult:
        """入口侧检测（顾客消息）：R1 食安 / R2 医疗 / R3 平台规则 / R5 夜间纠纷。"""
        await self._ensure_rules_fresh()  # 评审债务：护栏规则 60s 热加载
        return await self._run(text, ctx, check_phase="check_in", rule_codes={"R1", "R2", "R3", "R5"})

    async def check_out(self, text: str, ctx: Any, allow_actions: bool = True) -> GuardResult:
        """出口侧检测（技能输出）：R1 预设话术校验 / R2 / R3 / R4 价格承诺 / R6 低置信兜底。

        无论是否命中，输出文本统一净化（PII 明文不外发，spec 05 §1）。
        """
        await self._ensure_rules_fresh()  # 评审债务：护栏规则 60s 热加载
        result = await self._run(text, ctx, check_phase="check_out", allow_actions=allow_actions)
        result.final_text = mask_output(result.final_text)
        return result


# 进程级默认引擎（与 guardrail_rule 表热加载配合）
engine = GuardrailEngine()


__all__ = [
    "INTENT_LOW_CONF",
    "RAG_MIN_SCORE",
    "GuardResult",
    "GuardrailEngine",
    "default_rules",
    "engine",
]
