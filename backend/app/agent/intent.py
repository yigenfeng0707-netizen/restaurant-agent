"""意图识别（spec 03 §2）：规则优先 + 轻量模型兜底的混合方案。

规则层毫秒级、零成本、高准确率；未命中或权重不足时走 gateway 的
`intent_classify` 场景（系统提示固定走缓存，单次成本近零）。
模型异常一律降级为 consult 低置信，保证主流程可用性。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from sqlalchemy import select

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.llm.gateway.client import AllProvidersDownError, QuotaExhaustedError, gateway
from app.models.ai import IntentRule

logger = get_logger("app.agent.intent")

# 规则采信权重阈值（spec 附录：RULE_CONFIRM_THRESHOLD=1.0）
RULE_CONFIRM_THRESHOLD = 1.0
# 模型结果采纳阈值（spec 附录：MODEL_ACCEPT=0.70）
MODEL_ACCEPT = 0.70
MODEL_LOW = 0.40
# 规则置信度公式：0.6 + weight*0.3，封顶 0.99
RULE_CONF_BASE = 0.6
RULE_CONF_STEP = 0.3
RULE_CONF_MAX = 0.99


class INTENTS(StrEnum):
    """七类意图（spec 03 §2.1）。"""

    CONSULT = "consult"
    RESERVE = "reserve"
    COMPLAIN = "complain"
    URGE_ORDER = "urge_order"
    CHITCHAT = "chitchat"
    OPS_QUERY = "ops_query"
    ESCALATE = "escalate"


@dataclass
class IntentResult:
    """意图识别结果。"""

    intent: str
    confidence: float
    source: str  # rule / model / rule_with_model_fix / degrade
    slots: dict[str, str] = field(default_factory=dict)


@dataclass
class _Rule:
    """内置规则行（结构对齐 intent_rule 表）。"""

    intent: str
    pattern: str
    is_regex: bool = False
    weight: float = 1.0
    slot_extract: dict[str, str] = field(default_factory=dict)
    priority: int = 100

    def matches(self, text: str) -> bool:
        if self.is_regex:
            return re.search(self.pattern, text) is not None
        return any(kw in text for kw in self.pattern.split("|"))

    def score(self) -> float:
        return self.weight * self.priority / 100


# spec 03 §2.2 内置规则表（关键词以 | 分隔；weight>=1.0 命中即直接采信）
_BUILTIN_RULES: list[_Rule] = [
    _Rule(
        "escalate",
        "拉肚子|食物中毒|过敏|恶心|头晕|呕吐|腹疼|腹泻|吃完不舒服",
        weight=2.0,
    ),
    _Rule(
        "complain",
        "投诉|差评|难吃|不卫生|退款|赔偿|变质|异物|发酸|有虫|过期|吃坏",
        weight=1.2,
        slot_extract={"order_id": r"[A-Za-z0-9]{6,12}"},
    ),
    _Rule(
        "urge_order",
        "催单|还没到|多久能到|出餐了吗|还没出餐|等了好久|怎么还没送来|还没送",
        weight=1.0,
        slot_extract={"order_id": r"[A-Za-z0-9]{6,12}"},
    ),
    _Rule(
        "reserve",
        "预订|预约|订位|订个|留座|今晚有位|订桌|包间|几位|订一桌",
        weight=1.0,
        slot_extract={
            "time": r"(今天|明天|今晚|明晚|周[一二三四五六日天])\s*(?:[上下]午)?\d{1,2}[点时:分]?\d{0,2}",
            "party_size": r"(\d{1,2})\s*(人|位|个)",
        },
    ),
    _Rule(
        "ops_query",
        "今日营收|日报|简报|备货|库存|昨天卖了|营业额|热销",
        weight=1.0,
    ),
    _Rule(
        "consult",
        "多少钱|价格|打折|优惠|有没有活动|便宜点|抹零",
        weight=1.0,
    ),
]

# 槽位抽取具名分组兼容：统一用匿名组取第一个分组
_SLOT_ORDER_ID = re.compile(r"[A-Za-z0-9]{6,12}")
_SLOT_TIME = re.compile(r"(?:今天|明天|今晚|明晚|周[一二三四五六日天])\s*(?:[上下]午)?\d{1,2}(?:[点时:](?:\d{1,2})?)?")
_SLOT_PARTY_SIZE = re.compile(r"(\d{1,2})\s*(?:人|位|个)")

_SLOT_PATTERNS: dict[str, re.Pattern[str]] = {
    "order_id": _SLOT_ORDER_ID,
    "time": _SLOT_TIME,
    "party_size": _SLOT_PARTY_SIZE,
}


def _extract_slots(rule: _Rule, text: str) -> dict[str, str]:
    """从文本中抽取槽位（order_id/time/party_size）。"""
    slots: dict[str, str] = {}
    for key in rule.slot_extract:
        pat = _SLOT_PATTERNS.get(key)
        if pat is None:
            continue
        m = pat.search(text)
        if m:
            slots[key] = m.group(1) if m.groups() else m.group(0)
    return slots


def rule_classify(text: str) -> IntentResult | None:
    """规则层匹配：命中且权重 >= 阈值则直接采信，否则交还模型层。"""
    if not text:
        return None
    hits = [r for r in _active_rules() if r.matches(text)]
    if not hits:
        return None
    top = max(hits, key=lambda r: r.score())
    if top.weight < RULE_CONFIRM_THRESHOLD:
        return None
    conf = min(RULE_CONF_BASE + top.weight * RULE_CONF_STEP, RULE_CONF_MAX)
    return IntentResult(
        intent=top.intent,
        confidence=conf,
        source="rule",
        slots=_extract_slots(top, text),
    )


_INTENT_SYSTEM_PROMPT = (
    "你是餐饮门店客服系统的意图分类器。只输出严格 JSON，不要解释、不要代码块。\n"
    '输出格式：{"intent":"consult|reserve|complain|urge_order|chitchat|ops_query|escalate",'
    '"confidence":0.0-1.0,"reason":"20 字内理由"}\n'
    "intent 含义：consult 咨询（菜品/营业时间/地址等）、reserve 预订、complain 投诉/退款/赔偿、"
    "urge_order 催单、chitchat 闲聊寒暄、ops_query 店主经营查询（营收/简报/备货）、"
    "escalate 食品安全/身体不适等需转人工。"
)

_VALID_MODEL_INTENTS = {i.value for i in INTENTS}


def _parse_model_json(content: str) -> dict[str, Any] | None:
    """解析模型输出的严格 JSON（容错：剥离代码块与多余文本）。"""
    text = content.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*", "", text).strip()
        text = re.sub(r"```$", "", text).strip()
    start = text.find("{")
    end = text.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return None
    if isinstance(data, dict):
        return data
    return None


async def model_classify(text: str, tenant_id: int, store_id: int) -> IntentResult:
    """模型层分类：调 gateway.chat(scene=intent_classify)，输出严格 JSON。

    阈值策略（spec 03 §2.3）：
    - confidence >= 0.70：直接采纳；
    - 0.40 ~ 0.70：二次规则校验，冲突降级 consult 标低置信；
    - < 0.40：直接 consult 低置信（由护栏 R6 兜底）。
    - 模型异常：降级 consult 低置信，不抛错。
    """
    try:
        resp = await gateway.chat(
            scene="intent_classify",
            tenant_id=tenant_id,
            store_id=store_id,
            messages=[
                {"role": "system", "content": _INTENT_SYSTEM_PROMPT},
                {"role": "user", "content": text[:500]},
            ],
            max_tokens=128,
            temperature=0.0,
        )
    except (AllProvidersDownError, QuotaExhaustedError) as e:
        logger.warning("意图分类模型不可用，降级 consult 低置信", error=str(e))
        return IntentResult(intent=INTENTS.CONSULT.value, confidence=0.2, source="degrade")
    except Exception as e:  # noqa: BLE001
        logger.warning("意图分类模型异常，降级 consult 低置信", error=str(e))
        return IntentResult(intent=INTENTS.CONSULT.value, confidence=0.2, source="degrade")

    data = _parse_model_json(resp.content)
    if data is None:
        logger.warning("意图分类输出非 JSON，降级 consult 低置信", model=resp.model)
        return IntentResult(intent=INTENTS.CONSULT.value, confidence=0.2, source="degrade")

    intent = str(data.get("intent", "")).strip()
    if intent not in _VALID_MODEL_INTENTS:
        intent = INTENTS.CONSULT.value
    try:
        conf = float(data.get("confidence", 0.0))
    except (TypeError, ValueError):
        conf = 0.0
    conf = max(0.0, min(conf, 1.0))

    if conf >= MODEL_ACCEPT:
        return IntentResult(intent=intent, confidence=conf, source="model")

    if conf >= MODEL_LOW:
        # 0.40~0.70：二次规则校验，冲突则降级 consult 低置信
        rule_hit = rule_classify(text)
        if rule_hit is not None and rule_hit.intent != intent:
            logger.info(
                "模型与规则冲突，降级 consult",
                model_intent=intent, rule_intent=rule_hit.intent, confidence=conf,
            )
            return IntentResult(
                intent=INTENTS.CONSULT.value, confidence=MODEL_LOW, source="rule_with_model_fix"
            )
        return IntentResult(intent=intent, confidence=conf, source="model")

    # < 0.40：直接 consult 低置信（触发护栏 R6）
    return IntentResult(intent=INTENTS.CONSULT.value, confidence=conf, source="model")


# ---- 评审债务：intent_rule 表热加载（60s TTL；失败/空表沿用内置规则）----
_RULES_TTL_SEC = 60
_db_rules: list[_Rule] | None = None
_db_rules_loaded_at: float = 0.0


async def refresh_rules() -> None:
    """TTL 到期时从 intent_rule 表加载启用规则，替换内置规则表。"""
    global _db_rules, _db_rules_loaded_at
    now = time.monotonic()
    if _db_rules is not None and now - _db_rules_loaded_at < _RULES_TTL_SEC:
        return
    _db_rules_loaded_at = now  # 先冷却：DB 故障时不至每条消息打库
    try:
        async with AsyncSessionFactory() as session:
            rows = (
                await session.execute(
                    select(IntentRule).where(IntentRule.enabled.is_(True)).order_by(IntentRule.priority)
                )
            ).scalars().all()
        if rows:
            _db_rules = [
                _Rule(
                    intent=r.intent,
                    pattern=r.pattern,
                    is_regex=r.is_regex,
                    weight=float(r.weight),
                    slot_extract=dict(r.slot_extract or {}),
                    priority=r.priority,
                )
                for r in rows
            ]
            logger.info("意图规则已从数据库加载", count=len(_db_rules))
    except Exception as e:  # noqa: BLE001
        logger.warning("意图规则 DB 加载失败，沿用内置规则", error=str(e))


def _active_rules() -> list[_Rule]:
    """当前生效规则：DB 已加载用 DB，否则内置。"""
    return _db_rules if _db_rules is not None else _BUILTIN_RULES


async def classify(text: str, tenant_id: int, store_id: int) -> IntentResult:
    """混合意图识别入口：规则优先，规则未命中走模型，模型异常降级兜底。"""
    await refresh_rules()  # 评审债务：意图规则 60s 热加载
    rule_hit = rule_classify(text)
    if rule_hit is not None:
        logger.debug("意图识别命中规则层", intent=rule_hit.intent, confidence=rule_hit.confidence)
        return rule_hit
    return await model_classify(text, tenant_id, store_id)


__all__ = [
    "INTENTS",
    "MODEL_ACCEPT",
    "MODEL_LOW",
    "RULE_CONFIRM_THRESHOLD",
    "IntentResult",
    "classify",
    "model_classify",
    "rule_classify",
]
