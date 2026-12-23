"""向量化入库 + 混合检索（spec 03 §5.2 / §5.3）。

- 嵌入批量窗口 32 条，失败指数退避重试 3 次；
- 检索 = pgvector 向量检索 + ``to_tsvector('simple')`` 全文检索 + 菜名结构化精确匹配，
  RRF（Reciprocal Rank Fusion，k=60）融合重排；
- 所有 SQL 一律参数化并硬编码 ``tenant_id`` + ``store_id`` 过滤（spec 03 §5.3 租户强制）。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass

from sqlalchemy import or_, select, text

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.llm.gateway.client import gateway
from app.models.kb import MenuItem

__all__ = ["Hit", "embed_store_docs", "hybrid_search", "search_menu_items"]

logger = get_logger("app.rag.index")

EMBED_WINDOW = 32
EMBED_MAX_RETRY = 3
EMBED_BACKOFF_BASE = 0.4
RRF_K = 60

# 当前发布版本过滤器：只检索各文档 current_version_id 指向的切片，避免旧版本重复命中
# （E2E 发现：原片段缺 AND 前缀，拼接后 SQL 语法错误，向量检索整链路不可用）
_CURRENT_VERSION_FILTER = """
    AND c.version_id IN (
        SELECT d.current_version_id FROM kb_documents d
        WHERE d.tenant_id = :tenant_id
          AND d.store_id = :store_id
          AND d.status = 'published'
          AND d.current_version_id IS NOT NULL
    )
"""

_VECTOR_SQL = (
    """
SELECT c.id, c.document_id, c.chunk_index, c.content, c.doc_type,
       1 - (c.embedding <=> CAST(:vec AS vector)) AS score
FROM kb_chunks c
WHERE c.tenant_id = :tenant_id
  AND c.store_id = :store_id
  AND c.embedding IS NOT NULL
"""
    + _CURRENT_VERSION_FILTER
    + """
  AND (CAST(:doc_types AS text) IS NULL
       OR c.doc_type = ANY(string_to_array(CAST(:doc_types AS text), ',')))
ORDER BY c.embedding <=> CAST(:vec AS vector)
LIMIT :limit
"""
)

_FTS_SQL = (
    """
SELECT c.id, c.document_id, c.chunk_index, c.content, c.doc_type,
       ts_rank(to_tsvector('simple', c.content), plainto_tsquery('simple', :query)) AS score
FROM kb_chunks c
WHERE c.tenant_id = :tenant_id
  AND c.store_id = :store_id
  AND to_tsvector('simple', c.content) @@ plainto_tsquery('simple', :query)
"""
    + _CURRENT_VERSION_FILTER
    + """
  AND (CAST(:doc_types AS text) IS NULL
       OR c.doc_type = ANY(string_to_array(CAST(:doc_types AS text), ',')))
ORDER BY score DESC
LIMIT :limit
"""
)

_MENU_SQL = """
SELECT m.id, m.name, m.category, m.price, m.is_available
FROM menu_items m
WHERE m.tenant_id = :tenant_id
  AND m.store_id = :store_id
  AND m.is_available
  AND (m.name ILIKE :prefix OR m.name ILIKE :like)
LIMIT :limit
"""

_INSERT_CHUNK_SQL = """
INSERT INTO kb_chunks
    (tenant_id, store_id, document_id, version_id, doc_type, chunk_index,
     content, embedding, embed_model, tokens, metadata)
VALUES
    (:tenant_id, :store_id, :document_id, :version_id, :doc_type, :chunk_index,
     :content, CAST(:embedding AS vector), :embed_model, :tokens, CAST(:metadata AS jsonb))
"""


@dataclass
class Hit:
    """检索单条命中（RRF 融合后的统一结构）。"""

    id: int
    document_id: int | None
    chunk_index: int | None
    content: str
    score: float
    doc_type: str | None = None
    # 评审 A9：原始相关性分数（向量余弦相似度 0..1），供护栏 R6 判定知识库覆盖；
    # score 字段是 RRF 融合分（仅排序用，量级 ~0.03，与 RAG_MIN_SCORE 不可比）
    raw_score: float | None = None


def _chunked(items: list, size: int) -> list[list]:
    """固定窗口分组。"""
    return [items[i : i + size] for i in range(0, len(items), size)]


def _vec_to_str(vector: list[float]) -> str:
    """向量转 PostgreSQL vector 字面量（驱动无关，避免 asyncpg 自定义类型注册）。"""
    return "[" + ",".join(f"{v:.7g}" for v in vector) + "]"


def _escape_like(query: str) -> str:
    """转义 ILIKE 模式中的 % 与 _，防止用户输入污染通配语义。"""
    return query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _build_chunk_params(
    *,
    tenant_id: int,
    store_id: int,
    doc_id: int,
    version_id: int,
    doc_type: str,
    chunks: list[str],
    vectors: list[list[float]],
    model: str,
    tokens: int,
) -> list[dict]:
    """构造批量 INSERT 参数；网关返回的窗口 token 总量按字符占比摊到各片。"""
    total_chars = sum(len(chunk) for chunk in chunks) or 1
    params: list[dict] = []
    for index, (chunk, vector) in enumerate(zip(chunks, vectors, strict=True)):
        est_tokens = max(1, round(tokens * len(chunk) / total_chars)) if tokens else max(1, len(chunk) // 3)
        params.append(
            {
                "tenant_id": tenant_id,
                "store_id": store_id,
                "document_id": doc_id,
                "version_id": version_id,
                "doc_type": doc_type,
                "chunk_index": index,
                "content": chunk,
                "embedding": _vec_to_str(vector),
                "embed_model": model,
                "tokens": est_tokens,
                "metadata": json.dumps({"source": doc_type}, ensure_ascii=False),
            }
        )
    return params


async def embed_store_docs(
    store_id: int,
    doc_id: int,
    version_id: int,
    doc_type: str,
    chunks: list[str],
    tenant_id: int,
) -> int:
    """把切片批量嵌入并入库（spec 03 §5.2）。

    - 每窗 ``EMBED_WINDOW``(32) 条调 ``gateway.embed``；
    - 嵌入 + 入库整体失败按指数退避（0.4 * 2^n 秒）重试 3 次，仍失败抛出；成功返回入库条数。
    """
    if not chunks:
        return 0

    inserted = 0
    for window in _chunked(chunks, EMBED_WINDOW):
        last_error: Exception | None = None
        for attempt in range(EMBED_MAX_RETRY):
            try:
                vectors, model, tokens = await gateway.embed(window, tenant_id, scene="embedding")
                params = _build_chunk_params(
                    tenant_id=tenant_id,
                    store_id=store_id,
                    doc_id=doc_id,
                    version_id=version_id,
                    doc_type=doc_type,
                    chunks=window,
                    vectors=vectors,
                    model=model,
                    tokens=tokens,
                )
                async with AsyncSessionFactory() as session:
                    await session.execute(text(_INSERT_CHUNK_SQL), params)
                    await session.commit()
                last_error = None
                break
            except Exception as exc:  # noqa: BLE001 - 网关/DB 均需退避重试
                last_error = exc
                if attempt >= EMBED_MAX_RETRY - 1:
                    break
                await asyncio.sleep(EMBED_BACKOFF_BASE * (2**attempt))
        if last_error is not None:
            logger.error(
                "切片入库失败（重试耗尽）",
                tenant_id=tenant_id,
                store_id=store_id,
                document_id=doc_id,
                version_id=version_id,
                window=len(window),
                error=str(last_error),
            )
            raise last_error
        inserted += len(window)
    return inserted


def _rrf_add(fused: dict[tuple[str, int], Hit], hit: Hit, kind: str, hit_id: int, rank: int) -> None:
    """RRF 累加：score += 1/(60 + rank)；不同来源表的主键可能重复，按 (kind, id) 去重合并。"""
    bump = 1.0 / (RRF_K + rank + 1)
    key = (kind, hit_id)
    existing = fused.get(key)
    if existing is None:
        hit.score = bump
        fused[key] = hit
    else:
        existing.score += bump
        # 评审 A9：保留多来源中最大的原始相关性分数
        if hit.raw_score is not None:
            existing.raw_score = max(existing.raw_score or 0.0, hit.raw_score)


async def hybrid_search(
    tenant_id: int,
    store_id: int,
    query: str,
    top_k: int = 5,
    doc_types: list[str] | None = None,
) -> list[Hit]:
    """混合检索（spec 03 §5.3）：向量 + 全文 + 结构化菜单精确匹配，RRF 融合。

    - 向量检索取 ``top_k * 2`` 候选，全文检索同候选规模，菜单精确匹配取 ``top_k``；
    - 融合公式 ``1/(60+rank_vec) + 1/(60+rank_fts)``，菜单命中并入同一 RRF 排序；
    - 查询向量化失败时降级为全文 + 结构化检索（不阻断）；
    - 全程强制 ``tenant_id`` + ``store_id`` 过滤。
    """
    if not query or not query.strip():
        return []
    q = query.strip()
    limit = max(top_k * 2, 1)
    types_text = ",".join(doc_types) if doc_types else None

    vec_str: str | None
    try:
        vectors, _, _ = await gateway.embed([q], tenant_id, scene="embedding")
        vec_str = _vec_to_str(vectors[0])
    except Exception as exc:  # noqa: BLE001 - 检索降级而非失败
        logger.warning("查询向量化失败，降级全文+结构化检索", tenant_id=tenant_id, error=str(exc))
        vec_str = None

    fused: dict[tuple[str, int], Hit] = {}
    async with AsyncSessionFactory() as session:
        if vec_str is not None:
            rows = (
                (
                    await session.execute(
                        text(_VECTOR_SQL),
                        {
                            "tenant_id": tenant_id,
                            "store_id": store_id,
                            "vec": vec_str,
                            "doc_types": types_text,
                            "limit": limit,
                        },
                    )
                )
                .mappings()
                .all()
            )
            for rank, row in enumerate(rows):
                hit = Hit(
                    id=row["id"],
                    document_id=row["document_id"],
                    chunk_index=row["chunk_index"],
                    content=row["content"],
                    score=0.0,
                    doc_type=row["doc_type"],
                    raw_score=float(row["score"]),  # 余弦相似度 0..1
                )
                _rrf_add(fused, hit, "chunk", row["id"], rank)

        fts_rows = (
            (
                await session.execute(
                    text(_FTS_SQL),
                    {
                        "tenant_id": tenant_id,
                        "store_id": store_id,
                        "query": q,
                        "doc_types": types_text,
                        "limit": limit,
                    },
                )
            )
            .mappings()
            .all()
        )
        for rank, row in enumerate(fts_rows):
            hit = Hit(
                id=row["id"],
                document_id=row["document_id"],
                chunk_index=row["chunk_index"],
                content=row["content"],
                score=0.0,
                doc_type=row["doc_type"],
            )
            _rrf_add(fused, hit, "chunk", row["id"], rank)

        escaped = _escape_like(q)
        menu_rows = (
            (
                await session.execute(
                    text(_MENU_SQL),
                    {
                        "tenant_id": tenant_id,
                        "store_id": store_id,
                        "prefix": f"{escaped}%",
                        "like": f"%{escaped}%",
                        "limit": top_k,
                    },
                )
            )
            .mappings()
            .all()
        )
        for rank, row in enumerate(menu_rows):
            name = row["name"]
            category = row["category"]
            price = row["price"]
            content = f"菜品：{name}" + (f"（{category}）" if category else "") + f"，{price}元"
            hit = Hit(
                id=row["id"],
                document_id=None,
                chunk_index=None,
                content=content,
                score=0.0,
                doc_type="menu_price",
            )
            _rrf_add(fused, hit, "menu", row["id"], rank)

    hits = sorted(fused.values(), key=lambda h: h.score, reverse=True)
    return hits[:top_k]


async def search_menu_items(
    tenant_id: int,
    store_id: int,
    query: str,
    limit: int = 5,
) -> list[MenuItem]:
    """菜单结构化精确匹配（spec 03 §5.1：菜名模糊/首字匹配，available 过滤）。

    用法语义：名称按前缀优先排序（首字匹配 > 模糊包含）。
    """
    if not query or not query.strip():
        return []
    escaped = _escape_like(query.strip())
    prefix = f"{escaped}%"
    like = f"%{escaped}%"
    async with AsyncSessionFactory() as session:
        stmt = (
            select(MenuItem)
            .where(
                MenuItem.tenant_id == tenant_id,
                MenuItem.store_id == store_id,
                MenuItem.is_available.is_(True),
                or_(MenuItem.name.ilike(prefix), MenuItem.name.ilike(like)),
            )
            .order_by(MenuItem.name.ilike(prefix).desc(), MenuItem.name)
            .limit(limit)
        )
        return list((await session.scalars(stmt)).all())
