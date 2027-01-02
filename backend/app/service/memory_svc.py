"""长期记忆服务（阶段 4）：跨会话保留的顾客偏好 / 店主备注。

设计约束：
- 有界：单个主体最多 MAX_PER_SUBJECT 条，单条 ≤ 60 字，自动抽取最多 3 条/轮；
- 隐私：抽取前剥离长数字串（手机号/证件号），含敏感词（密码/银行卡/手机号等）整条丢弃；
- 可删：每条记忆有独立 id，店长/顾客可随时删除（forget_memory）；
- 去重：同主体同内容按 sha256 去重，重复提及不新增；
- 过期：自动记忆默认 90 天过期，读取时过滤已过期条目。
"""

from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.db.tenant import without_tenant_filter
from app.models.ai import AgentMemory

logger = get_logger("app.service.memory")

MAX_CONTENT_LEN = 60
ALLOWED_MEMORY_TYPES = ("preference", "fact", "note")
MAX_PER_SUBJECT = 20
MAX_EXTRACT_PER_TURN = 3
DEFAULT_TTL_DAYS = 90
DEFAULT_LOAD_LIMIT = 5

# 含以下词的记忆整条丢弃（隐私红线）
SENSITIVE_WORDS = (
    "密码", "身份证", "银行卡", "验证码", "手机", "电话", "住址", "地址", "微信号", "姓名",
)

# 候选抽取规则：(正则, 类型, 置信度, 模板)；按顺序匹配，同一文本可命中多条
_PATTERNS: tuple[tuple[re.Pattern[str], str, float, str], ...] = (
    (re.compile(r"^(?:请)?记住[：:，,\s]*(.{2,60})$"), "note", 0.95, "{0}"),
    (re.compile(r"(?:我|本人)?(?:不吃|不能吃|吃不了|忌口)\s*([\u4e00-\u9fa5]{1,6})"), "preference", 0.85, "不吃{0}"),
    (re.compile(r"(?:不要|别放|别加|不放|不加)\s*([\u4e00-\u9fa5]{1,6})"), "preference", 0.8, "不要{0}"),
    (re.compile(r"对\s*([\u4e00-\u9fa5]{1,6})\s*过敏"), "fact", 0.95, "对{0}过敏"),
    (re.compile(r"(?:喜欢|爱吃|爱喝|偏好)\s*(?:吃|喝)?\s*([\u4e00-\u9fa5]{1,8})"), "preference", 0.7, "偏好{0}"),
)

# 候选截断词（避免把整句吞进偏好）
_CUT_WORDS = re.compile(r"(?:也|和|但|不过|还有|了|的|啊|呢|吧|就|都|呀|哦)")
_STOP_TOKENS = frozenset({"了", "的", "亏", "错", "消", "下", "完", "起", "住", "透", "开", "动", "饭"})
_LONG_DIGITS = re.compile(r"\d{5,}")
_MULTI_SPACE = re.compile(r"\s+")


def _content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:48]


def _clean_token(raw: str) -> str:
    token = _CUT_WORDS.split(raw or "", maxsplit=1)[0].strip()
    if len(token) < 1 or token in _STOP_TOKENS or len(token) > 8:
        return ""
    return token


def _sanitize(content: str) -> str:
    """规范化并做隐私过滤；返回空串表示丢弃。"""
    text = _MULTI_SPACE.sub(" ", (content or "").strip())
    if not text:
        return ""
    if _LONG_DIGITS.search(text):
        return ""
    if any(w in text for w in SENSITIVE_WORDS):
        return ""
    if len(text) > MAX_CONTENT_LEN:
        text = text[:MAX_CONTENT_LEN]
    return text


def extract_candidates(text: str) -> list[tuple[str, str, float]]:
    """从一轮用户文本中抽取记忆候选 [(memory_type, content, confidence)]。

    纯规则、零成本、可离线评测；不调用模型。最多返回 MAX_EXTRACT_PER_TURN 条。
    """
    raw = (text or "").strip()
    if not raw:
        return []
    # 先剥离长数字串（手机号/证件号），避免进入候选
    cleaned = _LONG_DIGITS.sub(" ", raw)
    found: list[tuple[str, str, float]] = []
    seen: set[str] = set()
    for pattern, mem_type, conf, template in _PATTERNS:
        for m in pattern.finditer(cleaned):
            if mem_type == "note":
                content = _sanitize(m.group(1))
            else:
                token = _clean_token(m.group(1))
                content = _sanitize(template.format(token)) if token else ""
            if not content or content in seen:
                continue
            seen.add(content)
            found.append((mem_type, content, conf))
            if len(found) >= MAX_EXTRACT_PER_TURN:
                return found
    return found


async def remember(
    *,
    tenant_id: int,
    store_id: int,
    scope: str,
    subject_key: str,
    content: str,
    memory_type: str = "preference",
    source: str = "auto",
    confidence: float = 0.8,
    ttl_days: int | None = DEFAULT_TTL_DAYS,
) -> dict[str, Any]:
    """写入一条长期记忆（去重 + 上限保护）；返回 {stored, id, reason?}。"""
    if scope not in ("customer", "owner"):
        raise ValueError(f"不支持的记忆作用域：{scope}")
    subject = (subject_key or "").strip()
    if not subject:
        return {"stored": False, "reason": "empty_subject"}
    clean = _sanitize(content)
    if not clean:
        return {"stored": False, "reason": "rejected"}
    digest = _content_hash(clean)
    expires_at = datetime.now(UTC) + timedelta(days=ttl_days) if ttl_days else None

    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            existing = (
                await session.execute(
                    select(AgentMemory).where(
                        AgentMemory.tenant_id == tenant_id,
                        AgentMemory.store_id == store_id,
                        AgentMemory.scope == scope,
                        AgentMemory.subject_key == subject,
                        AgentMemory.content_hash == digest,
                    )
                )
            ).scalars().first()
            if existing is not None:
                return {"stored": False, "id": existing.id, "reason": "duplicate"}
            count = (
                await session.execute(
                    select(func.count())
                    .select_from(AgentMemory)
                    .where(
                        AgentMemory.tenant_id == tenant_id,
                        AgentMemory.store_id == store_id,
                        AgentMemory.scope == scope,
                        AgentMemory.subject_key == subject,
                    )
                )
            ).scalar_one_or_none() or 0
            if int(count) >= MAX_PER_SUBJECT:
                return {"stored": False, "reason": "limit"}
            row = AgentMemory(
                tenant_id=tenant_id,
                store_id=store_id,
                scope=scope,
                subject_key=subject,
                memory_type=memory_type,
                content=clean,
                content_hash=digest,
                source=source,
                confidence=confidence,
                expires_at=expires_at,
            )
            session.add(row)
            await session.commit()
            return {"stored": True, "id": row.id}


async def extract_and_remember(
    *,
    tenant_id: int,
    store_id: int,
    scope: str,
    subject_key: str,
    text: str,
) -> list[str]:
    """从用户文本抽取并写入记忆，返回本轮新写入的内容列表（失败仅告警不抛出）。"""
    if not tenant_id or not store_id or not (subject_key or "").strip():
        return []
    stored: list[str] = []
    try:
        for mem_type, content, conf in extract_candidates(text):
            res = await remember(
                tenant_id=tenant_id,
                store_id=store_id,
                scope=scope,
                subject_key=subject_key,
                content=content,
                memory_type=mem_type,
                confidence=conf,
            )
            if res.get("stored"):
                stored.append(content)
    except Exception as e:
        logger.warning("长期记忆写入失败（不影响主流程）", error=str(e))
    return stored


async def load_memories(
    *,
    tenant_id: int,
    store_id: int,
    scope: str,
    subject_key: str,
    limit: int = DEFAULT_LOAD_LIMIT,
) -> list[str]:
    """读取主体未过期的最近记忆（最新在前），失败返回空列表。"""
    if not tenant_id or not store_id or not (subject_key or "").strip():
        return []
    now = datetime.now(UTC)
    try:
        with without_tenant_filter():
            async with AsyncSessionFactory() as session:
                rows = (
                    await session.execute(
                        select(AgentMemory.content)
                        .where(
                            AgentMemory.tenant_id == tenant_id,
                            AgentMemory.store_id == store_id,
                            AgentMemory.scope == scope,
                            AgentMemory.subject_key == subject_key,
                            (AgentMemory.expires_at.is_(None)) | (AgentMemory.expires_at > now),
                        )
                        .order_by(
                            AgentMemory.confidence.desc().nullslast(),
                            AgentMemory.updated_at.desc(),
                            AgentMemory.id.desc(),
                        )
                        .limit(limit)
                    )
                ).scalars().all()
        return [r for r in rows if r]
    except Exception as e:
        logger.warning("长期记忆读取失败，降级为空", error=str(e))
        return []


async def list_memories(
    *,
    tenant_id: int,
    store_id: int,
    scope: str = "owner",
    subject_key: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """列出门店某作用域下的记忆（管理/审计视图）。"""
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            stmt = select(AgentMemory).where(
                AgentMemory.tenant_id == tenant_id,
                AgentMemory.store_id == store_id,
                AgentMemory.scope == scope,
            )
            if subject_key:
                stmt = stmt.where(AgentMemory.subject_key == subject_key)
            rows = (
                await session.execute(
                    stmt.order_by(AgentMemory.updated_at.desc(), AgentMemory.id.desc()).limit(limit)
                )
            ).scalars().all()
    return [
        {
            "id": r.id,
            "scope": r.scope,
            "subject_key": r.subject_key,
            "memory_type": r.memory_type,
            "content": r.content,
            "source": r.source,
            "confidence": float(r.confidence) if r.confidence is not None else None,
            "expires_at": r.expires_at.isoformat() if r.expires_at else None,
            "created_at": r.created_at.isoformat() if r.created_at else None,
        }
        for r in rows
    ]


async def forget_memory(*, tenant_id: int, store_id: int, memory_id: int) -> bool:
    """按 id 删除一条记忆（店长/顾客可清理），返回是否删除成功。"""
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            result = await session.execute(
                delete(AgentMemory).where(
                    AgentMemory.tenant_id == tenant_id,
                    AgentMemory.store_id == store_id,
                    AgentMemory.id == memory_id,
                )
            )
            await session.commit()
            return bool(result.rowcount)


async def update_memory(
    *,
    tenant_id: int,
    store_id: int,
    memory_id: int,
    content: str | None = None,
    memory_type: str | None = None,
) -> dict[str, Any]:
    """编辑一条记忆（内容/类型，管理后台手动纠错）；返回 {ok, id?, reason?}。"""
    with without_tenant_filter():
        async with AsyncSessionFactory() as session:
            row = (
                await session.execute(
                    select(AgentMemory).where(
                        AgentMemory.tenant_id == tenant_id,
                        AgentMemory.store_id == store_id,
                        AgentMemory.id == memory_id,
                    )
                )
            ).scalars().first()
            if row is None:
                return {"ok": False, "reason": "not_found"}
            new_type = row.memory_type
            if memory_type is not None:
                if memory_type not in ALLOWED_MEMORY_TYPES:
                    return {"ok": False, "reason": "invalid_type"}
                new_type = memory_type
            new_content = row.content
            new_hash = row.content_hash
            if content is not None:
                clean = _sanitize(content)
                if not clean:
                    return {"ok": False, "reason": "rejected"}
                if clean != row.content:
                    dup = (
                        await session.execute(
                            select(AgentMemory.id).where(
                                AgentMemory.tenant_id == tenant_id,
                                AgentMemory.store_id == store_id,
                                AgentMemory.scope == row.scope,
                                AgentMemory.subject_key == row.subject_key,
                                AgentMemory.content_hash == _content_hash(clean),
                                AgentMemory.id != memory_id,
                            )
                        )
                    ).first()
                    if dup is not None:
                        return {"ok": False, "reason": "duplicate"}
                new_content = clean
                new_hash = _content_hash(clean)
            row.content = new_content
            row.content_hash = new_hash
            row.memory_type = new_type
            row.updated_at = datetime.now(UTC)
            await session.commit()
            return {
                "ok": True,
                "id": memory_id,
                "content": new_content,
                "memory_type": new_type,
            }


__all__ = [
    "ALLOWED_MEMORY_TYPES",
    "DEFAULT_LOAD_LIMIT",
    "DEFAULT_TTL_DAYS",
    "MAX_CONTENT_LEN",
    "MAX_EXTRACT_PER_TURN",
    "MAX_PER_SUBJECT",
    "extract_and_remember",
    "extract_candidates",
    "forget_memory",
    "list_memories",
    "load_memories",
    "remember",
    "update_memory",
]
