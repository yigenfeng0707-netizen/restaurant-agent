"""门店模板化导入（spec 03 §5.5 / §5.6）：CSV 模板解析 + 结构化同步 + 版本发布 + 切片入库。

导入流程：必填列校验（行级 errors）→ menu 同步写 menu_items（UPSERT by tenant+store+name）
→ script 同步写 scripts（版本递增）→ 写 KbImportBatch（success/partial/failed）
→ 发布版本 + 切片入库（embed 失败不阻断导入回执）。

话术库兜底前提：script 导入必然保证每店至少一条 fallback 场景话术（缺失时自动补入）。
"""

from __future__ import annotations

import csv
import io
import json

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.core.logging import get_logger
from app.db.session import AsyncSessionFactory
from app.models.kb import KbImportBatch, MenuItem, Script
from app.rag.index import embed_store_docs
from app.rag.splitter import _to_bool, chunk_doc
from app.rag.version import get_or_create_document, publish_store, use_tenant

__all__ = ["DEFAULT_TEMPLATES", "import_store_template", "parse_csv_template"]

logger = get_logger("app.rag.importer")

# 话术场景白名单（与 scripts 表 scene 约束一致）
_SCRIPT_SCENES = frozenset(
    {
        "greeting",
        "recommend",
        "order_confirm",
        "complaint",
        "refund",
        "delivery",
        "closing",
        "promo",
        "fallback",
    }
)

# CSV 模板列头 → 标准字段（spec 03 §5.6 三张表固定列头）
_TEMPLATE_COLUMNS: dict[str, dict[str, str]] = {
    "menu_price": {
        "菜品名称": "name",
        "分类": "category",
        "价格": "price",
        "描述": "desc",
        "是否在售": "available",
    },
    "faq": {"问题": "question", "答案": "answer", "场景标签": "scene"},
    "policy": {"标题": "title", "内容": "content", "生效日期": "effective_from"},
}

# 各类文档必填字段
_REQUIRED: dict[str, tuple[str, ...]] = {
    "menu_price": ("name", "price"),
    "faq": ("question", "answer"),
    "policy": ("title", "content"),
}

# content 字典中条目列表的键
_CONTENT_LIST_KEYS: dict[str, tuple[str, ...]] = {
    "menu_price": ("menu", "items", "dishes"),
    "script": ("scripts", "items", "scenes"),
    "faq": ("faq", "faqs", "items"),
    "policy": ("policy", "policies", "items", "sections"),
}

# 门店开业默认模板（单店适配 10 分钟载体）：menu/faq/policy 各含示例数据，script 含四场景兜底话术
DEFAULT_TEMPLATES: dict[str, list[dict]] = {
    "menu": [
        {
            "name": "招牌酸菜鱼",
            "category": "招牌菜",
            "price": 68.0,
            "desc": "老坛酸菜，鱼片鲜嫩",
            "available": True,
        },
        {
            "name": "宫保鸡丁",
            "category": "川菜",
            "price": 38.0,
            "desc": "花生鸡丁，微辣下饭",
            "available": True,
        },
        {
            "name": "番茄炒蛋",
            "category": "家常菜",
            "price": 22.0,
            "desc": "酸甜可口，老少皆宜",
            "available": True,
        },
        {"name": "米饭", "category": "主食", "price": 3.0, "desc": "东北大米，无限续碗", "available": True},
    ],
    "faq": [
        {
            "question": "你们营业时间是几点到几点？",
            "answer": "我们每天 10:00-22:00 营业，欢迎光临。",
            "scene": "consult",
        },
        {
            "question": "可以预订座位吗？",
            "answer": "可以，请您告诉我到店时间和人数，我帮您预留。",
            "scene": "reserve",
        },
        {"question": "支持哪些支付方式？", "answer": "支持微信、支付宝和现金支付。", "scene": "consult"},
    ],
    "policy": [
        {
            "title": "退换货政策",
            "content": "菜品质量问题可现场退换；打包菜品未拆封 30 分钟内可联系门店退换。",
            "effective_from": "2026-12-01",
        },
        {
            "title": "投诉处理政策",
            "content": "顾客投诉 10 分钟内响应，餐饮问题优先重做或退款，由店长确认后执行。",
            "effective_from": "2026-12-01",
        },
    ],
    "script": [
        {
            "scene": "greeting",
            "trigger_keys": ["你好", "欢迎"],
            "content": "您好，欢迎光临{store_name}！请问需要点什么？",
            "variables": ["store_name"],
        },
        {
            "scene": "complaint",
            "trigger_keys": ["投诉", "难吃", "差评"],
            "content": "非常抱歉给您带来不好的体验，我马上反馈给店长为您处理，请稍等。",
            "variables": [],
        },
        {
            "scene": "refund",
            "trigger_keys": ["退款", "退钱"],
            "content": "好的，您的退款申请我已记录，店长确认后会原路退回，请您放心。",
            "variables": [],
        },
        {
            "scene": "fallback",
            "trigger_keys": [],
            "content": "这个问题我帮您确认一下，稍后请店主为您解答。",
            "variables": [],
        },
    ],
}


def detect_doc_type(header: list[str]) -> str | None:
    """按 CSV 表头识别模板类型（menu_price/faq/policy），无法识别返回 None。"""
    normalized = [str(col).strip() for col in header]
    for doc_type, columns in _TEMPLATE_COLUMNS.items():
        if any(col in normalized for col in columns):
            return doc_type
    return None


def _coerce_row(doc_type: str, row: dict) -> dict:
    """行值类型转换；转换失败抛 ValueError（调用方记行级错误）。"""
    if doc_type == "menu_price":
        raw_price = row.get("price")
        try:
            row["price"] = float(raw_price)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"价格无法解析：{raw_price!r}") from exc
        row["available"] = _to_bool(row.get("available"), default=True)
    elif doc_type == "faq":
        row["scene"] = (row.get("scene") or "consult").strip() or "consult"
    return row


def parse_csv_template(csv_text: str) -> tuple[list[dict], list[dict]]:
    """解析门店 CSV 模板（首行表头，列名见 spec 03 §5.6）。

    - 表头自动识别模板类型；列名映射为标准字段（name/question/title 等）；
    - 必填列缺失或类型解析失败的行记入 errors（``{"row_no": 行号, "reason": 原因"}``）；
    - 空行跳过；返回 (有效行字典列表, 错误列表)。
    """
    if not csv_text or not csv_text.strip():
        return [], [{"row_no": 0, "reason": "CSV 内容为空"}]

    reader = csv.DictReader(io.StringIO(csv_text.lstrip("﻿")))  # 去掉 UTF-8 BOM
    header = list(reader.fieldnames or [])
    doc_type = detect_doc_type(header)
    if doc_type is None:
        return [], [{"row_no": 0, "reason": "无法识别模板表头（缺少 菜品名称/问题/标题 等固定列）"}]

    columns = _TEMPLATE_COLUMNS[doc_type]
    required = _REQUIRED[doc_type]
    rows: list[dict] = []
    errors: list[dict] = []
    for row_no, raw in enumerate(reader, start=1):
        row: dict = {}
        for cn, en in columns.items():
            value = raw.get(cn)
            row[en] = value.strip() if isinstance(value, str) else value
        # 空行跳过
        if all(value is None or (isinstance(value, str) and not value.strip()) for value in row.values()):
            continue
        missing = [
            en
            for en in required
            if row.get(en) is None or (isinstance(row.get(en), str) and not row[en].strip())
        ]
        if missing:
            errors.append({"row_no": row_no, "reason": "缺少必填列：" + "、".join(missing)})
            continue
        try:
            rows.append(_coerce_row(doc_type, row))
        except ValueError as exc:
            errors.append({"row_no": row_no, "reason": str(exc)})
    return rows, errors


def _extract_items(doc_type: str, content: dict) -> list[dict]:
    """从 content 字典抽取条目列表（容忍多种键命名）。"""
    if not isinstance(content, dict):
        return []
    for key in _CONTENT_LIST_KEYS.get(doc_type, ("items",)):
        value = content.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _validate_item(doc_type: str, item: dict) -> str | None:
    """单行校验：返回错误原因字符串，None 表示通过。"""

    def missing(*fields: str) -> str | None:
        for field in fields:
            value = item.get(field)
            if value is None or (isinstance(value, str) and not str(value).strip()):
                return "缺少必填列：" + field
        return None

    if doc_type == "menu_price":
        err = missing("name", "price")
        if err:
            return err
        try:
            float(item["price"])
        except (TypeError, ValueError):
            return f"价格无法解析：{item['price']!r}"
        return None
    if doc_type == "script":
        err = missing("scene", "content")
        if err:
            return err
        scene = str(item.get("scene")).strip()
        if scene not in _SCRIPT_SCENES:
            return f"不支持的话术场景：{scene}"
        return None
    if doc_type == "faq":
        return missing("question", "answer")
    if doc_type == "policy":
        return missing("title", "content")
    return "不支持的文档类型：" + doc_type


def _batch_status(total: int, ok: int, failed: int) -> str:
    """批次状态：success（无失败）/ partial（部分成功）/ failed（全部失败）。"""
    if failed == 0:
        return "success"
    return "failed" if ok == 0 else "partial"


def _publish_content(doc_type: str, items: list[dict]) -> dict:
    """构造发布到 KbVersion.content 的字典（chunk_doc 按对应键读取）。"""
    key = {"menu_price": "menu", "script": "scripts", "faq": "faq", "policy": "policy"}[doc_type]
    return {key: items}


async def _upsert_menu_items(session, tenant_id: int, store_id: int, items: list[dict]) -> None:
    """menu 同步写 menu_items：UPSERT by (tenant_id, store_id, name)。"""
    for item in items:
        name = str(item.get("name")).strip()
        if not name:
            continue
        values = {
            "tenant_id": tenant_id,
            "store_id": store_id,
            "name": name,
            "category": item.get("category") or None,
            "price": float(item["price"]),
            "cost": item.get("cost") if item.get("cost") is not None else None,
            "is_available": _to_bool(item.get("available"), default=True),
            "shelf_life_days": item.get("shelf_life_days"),
        }
        stmt = pg_insert(MenuItem).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["tenant_id", "store_id", "name"],
            set_={
                "category": stmt.excluded.category,
                "price": stmt.excluded.price,
                "cost": stmt.excluded.cost,
                "is_available": stmt.excluded.is_available,
                "shelf_life_days": stmt.excluded.shelf_life_days,
            },
        )
        await session.execute(stmt)


async def _upsert_scripts(session, tenant_id: int, store_id: int, items: list[dict]) -> None:
    """script 同步写 scripts：同场景旧版本置灰，新版本递增入库（is_active=True）。"""
    for item in items:
        scene = str(item.get("scene")).strip()
        body = str(item.get("content") or "").strip()
        if not scene or not body:
            continue
        trigger_keys = item.get("trigger_keys") or []
        variables = item.get("variables") or []
        existing_stmt = (
            select(Script)
            .where(
                Script.tenant_id == tenant_id,
                Script.store_id == store_id,
                Script.scene == scene,
                Script.is_active.is_(True),
            )
            .order_by(Script.version_no.desc())
            .limit(1)
        )
        existing = (await session.scalars(existing_stmt)).first()
        version_no = (existing.version_no + 1) if existing else 1
        if existing is not None:
            existing.is_active = False
        session.add(
            Script(
                tenant_id=tenant_id,
                store_id=store_id,
                scene=scene,
                trigger_keys=[str(key) for key in trigger_keys],
                content=body,
                variables=[str(var) for var in variables] if isinstance(variables, list) else [],
                version_no=version_no,
                is_active=True,
            )
        )


async def _link_menu_document(tenant_id: int, store_id: int, doc_id: int) -> None:
    """把门店菜单行回链到当前知识库文档（便于运营反查来源）。"""
    async with AsyncSessionFactory() as session:
        await session.execute(
            text(
                """
                UPDATE menu_items SET kb_document_id = :doc_id, updated_at = now()
                WHERE tenant_id = :tenant_id AND store_id = :store_id
                """
            ),
            {"doc_id": doc_id, "tenant_id": tenant_id, "store_id": store_id},
        )
        await session.commit()


async def import_store_template(
    store_id: int,
    tenant_id: int,
    doc_type: str,
    content: dict,
    file_name: str | None = None,
    operator_id: int | None = None,
) -> dict:
    """门店模板化导入入口（单店适配 10 分钟载体，spec 03 §5.5）。

    流程：必填校验（行级 errors）→ 结构化表同步（menu/script）→ 写 KbImportBatch
    → 发布版本 → 切片入库（embed 失败记 ``embed_error``，不阻断回执）。

    返回回执字典：batch_id/status/total_rows/ok_rows/failed_rows/errors/version_id/chunk_count。
    """
    logger.info(
        "知识库模板导入开始",
        tenant_id=tenant_id,
        store_id=store_id,
        doc_type=doc_type,
        file_name=file_name,
    )

    items = _extract_items(doc_type, content)
    total = len(items)
    errors: list[dict] = []
    ok_items: list[dict] = []
    for row_no, item in enumerate(items, start=1):
        reason = _validate_item(doc_type, item)
        if reason:
            errors.append({"row_no": row_no, "reason": reason})
        else:
            ok_items.append(item)

    # fallback 兜底话术强制每店至少一条（话术库直答兜底的前提，spec 03 §8.2）
    if doc_type == "script" and not any(str(item.get("scene")) == "fallback" for item in ok_items):
        ok_items.append(dict(DEFAULT_TEMPLATES["script"][-1]))
        logger.info("导入内容缺少 fallback 兜底话术，已自动补入", tenant_id=tenant_id, store_id=store_id)

    ok = len(ok_items)
    failed = total - ok
    status = _batch_status(total, ok, failed)

    batch_id: int | None = None
    with use_tenant(tenant_id, store_id):
        async with AsyncSessionFactory() as session:
            if doc_type == "menu_price":
                await _upsert_menu_items(session, tenant_id, store_id, ok_items)
            elif doc_type == "script":
                await _upsert_scripts(session, tenant_id, store_id, ok_items)
            batch = KbImportBatch(
                tenant_id=tenant_id,
                store_id=store_id,
                doc_type=doc_type,
                file_name=file_name or f"{doc_type}_import_{store_id}",
                total_rows=total,
                ok_rows=ok,
                failed_rows=failed,
                failed_detail={"errors": errors} if errors else {},
                status=status,
                operator_id=operator_id,
            )
            session.add(batch)
            await session.flush()
            batch_id = batch.id
            await session.commit()

    result: dict = {
        "batch_id": batch_id,
        "doc_type": doc_type,
        "status": status,
        "total_rows": total,
        "ok_rows": ok,
        "failed_rows": failed,
        "errors": errors,
        "version_id": None,
        "chunk_count": 0,
    }

    # 发布版本 + 切片入库（失败不阻断导入回执）
    try:
        publish_content = _publish_content(doc_type, ok_items)
        version_id = await publish_store(store_id, doc_type, publish_content, tenant_id)
        result["version_id"] = version_id
        if doc_type == "menu_price":
            doc_id = await get_or_create_document(store_id, doc_type, tenant_id)
            await _link_menu_document(tenant_id, store_id, doc_id)
        chunks = chunk_doc(doc_type, publish_content)
        try:
            result["chunk_count"] = await embed_store_docs(
                store_id=store_id,
                doc_id=await get_or_create_document(store_id, doc_type, tenant_id),
                version_id=version_id,
                doc_type=doc_type,
                chunks=chunks,
                tenant_id=tenant_id,
            )
        except Exception as exc:  # noqa: BLE001 - 切片入库失败不阻断导入回执
            logger.error("切片入库失败（不影响导入回执）", tenant_id=tenant_id, error=str(exc))
            result["embed_error"] = str(exc)
    except Exception as exc:  # noqa: BLE001
        logger.error("知识库发布失败（不影响已落库的结构化数据与批次）", tenant_id=tenant_id, error=str(exc))
        result["publish_error"] = str(exc)

    logger.info(
        "知识库模板导入完成",
        tenant_id=tenant_id,
        store_id=store_id,
        batch_id=batch_id,
        status=status,
        total=total,
        ok=ok,
        failed=failed,
    )
    return result


def render_default_content(doc_type: str) -> dict:
    """把默认模板渲染为导入 content（开业向导调用，便于直接走 import_store_template）。"""
    template_key = {"menu_price": "menu", "script": "script", "faq": "faq", "policy": "policy"}[doc_type]
    content_key = {"menu_price": "menu", "script": "scripts", "faq": "faq", "policy": "policy"}[doc_type]
    return {content_key: json.loads(json.dumps(DEFAULT_TEMPLATES[template_key], ensure_ascii=False))}
