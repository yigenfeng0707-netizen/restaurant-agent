"""知识库应用服务（spec 01 §2.3 kb_svc）。

薄封装：组合 rag/ 的模板导入、版本快照/回滚与混合检索，
供 api/routers/admin/kb 与技能层调用。
"""

from __future__ import annotations

from app.rag.importer import import_store_template, parse_csv_template
from app.rag.index import hybrid_search, search_menu_items
from app.rag.version import publish_store, rollback_version

__all__ = [
    "import_doc",
    "publish_version",
    "rollback_version",
    "search",
    "search_menu",
]


async def import_doc(
    tenant_id: int, store_id: int, csv_text: str, file_name: str | None = None
) -> dict:
    """模板化导入（首行表头自动识别 doc_type），返回导入回执。"""
    rows, _errors = parse_csv_template(csv_text)
    doc_type = "menu_price"
    # parse_csv_template 不回传类型；按表头再识别一次
    from app.rag.importer import detect_doc_type

    header = csv_text.splitlines()[0].split(",") if csv_text else []
    detected = detect_doc_type([h.strip() for h in header])
    if detected:
        doc_type = detected
    return await import_store_template(
        store_id, tenant_id, doc_type, {"items": rows}, file_name=file_name
    )


async def publish_version(
    tenant_id: int, store_id: int, doc_type: str, content: dict
) -> int:
    """发布新版本（快照 + 嵌入重建），返回新版本 id。"""
    return await publish_store(store_id, doc_type, content, tenant_id)


async def search(
    tenant_id: int, store_id: int, query: str, top_k: int = 5
) -> list:
    """混合检索（向量 + 全文 + 菜单精确匹配，RRF 融合），强制租户过滤。"""
    return await hybrid_search(tenant_id, store_id, query, top_k=top_k)


async def search_menu(tenant_id: int, store_id: int, query: str, limit: int = 5) -> list:
    """菜单结构化精确匹配（菜名模糊/首字匹配，在售过滤）。"""
    return await search_menu_items(tenant_id, store_id, query, limit=limit)
