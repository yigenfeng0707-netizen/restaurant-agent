"""文本切分（spec 03 §5.1）：四类知识库文档差异处理 + 自然边界滑窗。

- 模板占位符（``{store_name}``、``{today}`` 等）在切分时按原子保留（哨兵替换），
  保证检索命中与后续渲染不受影响。
- 本模块为纯函数，无 IO 依赖，便于独立测试。
"""

from __future__ import annotations

import re

__all__ = ["chunk_doc", "sliding_window", "split_by_sentence"]

# 模板占位符：{store_name} / {today} / {order_id} 等
_PLACEHOLDER_RE = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")
# 哨兵：\x00 + 序号 + \x00，不含任何自然边界字符，切分时天然不会被标点分开
_SENTINEL = "\x00"
_SENTINEL_RE = re.compile(r"\x00(\d+)\x00")

# 自然句边界（中文标点 + 换行）
_SENT_DELIMITERS = "。；！？\n"
_SENT_SPLIT_RE = re.compile(r"([。；！？\n])")

# 各类文档在 content 字典中的列表键（容忍多种命名）
_MENU_KEYS = ("menu", "items", "dishes")
_SCRIPT_KEYS = ("scripts", "items", "scenes")
_FAQ_KEYS = ("faq", "faqs", "items")
_POLICY_KEYS = ("policy", "policies", "items", "sections")


def _mask_placeholders(text: str) -> tuple[str, list[str]]:
    """把 {placeholder} 替换为不可切分的哨兵，返回 (替换后文本, 占位符表)。"""
    holders: list[str] = []

    def _sub(match: re.Match[str]) -> str:
        holders.append(match.group(0))
        return f"{_SENTINEL}{len(holders) - 1}{_SENTINEL}"

    return _PLACEHOLDER_RE.sub(_sub, text), holders


def _unmask(text: str, holders: list[str]) -> str:
    """把哨兵还原为原始占位符。"""

    def _sub(match: re.Match[str]) -> str:
        idx = int(match.group(1))
        return holders[idx] if 0 <= idx < len(holders) else match.group(0)

    return _SENTINEL_RE.sub(_sub, text)


def _safe_cut(masked: str, cut: int) -> int:
    """硬切位置避开哨兵内部（哨兵两侧的 \\x00 成对出现，前缀计数为奇数即切在了哨兵里）。"""
    if masked.count(_SENTINEL, 0, cut) % 2 == 1:
        nxt = masked.find(_SENTINEL, cut)
        return nxt + 1 if nxt != -1 else len(masked)
    return cut


def _to_bool(value: object, default: bool = True) -> bool:
    """宽松的真值解析（支持 是/否、Y/N、true/false、1/0）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("是", "y", "yes", "true", "1", "在售"):
        return True
    if text in ("否", "n", "no", "false", "0", "停售"):
        return False
    return default


def _first_list(content: dict, keys: tuple[str, ...]) -> list:
    """按候选键取第一个列表值。"""
    for key in keys:
        value = content.get(key)
        if isinstance(value, list):
            return value
    return []


def split_by_sentence(text: str, max_len: int = 300, min_len: int = 20) -> list[str]:
    """按自然边界（。；！？\\n）切句并尽量闭合。

    - 短句向相邻片段合并，避免碎片段污染向量检索；
    - 超长片段在 ``max_len`` 处硬切（避开占位符哨兵）；
    - ``text`` 为空或纯空白时返回空列表。
    """
    if not text or not text.strip():
        return []
    masked, holders = _mask_placeholders(text)

    # 1) 按自然边界切成原子句（标点保留在句尾）
    atoms: list[str] = [piece for piece in _SENT_SPLIT_RE.split(masked) if piece]

    # 2) 超长原子句按 max_len 硬切
    hard: list[str] = []
    for atom in atoms:
        while len(atom) > max_len:
            cut = _safe_cut(atom, max_len)
            hard.append(atom[:cut])
            atom = atom[cut:]
        if atom:
            hard.append(atom)

    # 3) 贪心合并：达到 min_len 且以边界结尾则闭合；累计超过 max_len 也闭合
    merged: list[str] = []
    buf = ""
    for piece in hard:
        if buf and ((len(buf) >= min_len and buf[-1] in _SENT_DELIMITERS) or len(buf) + len(piece) > max_len):
            merged.append(buf)
            buf = ""
        buf += piece
    if buf:
        merged.append(buf)

    # 4) 过短尾部并入前一条
    if len(merged) > 1 and len(merged[-1]) < min_len:
        merged[-2] += merged[-1]
        merged.pop()

    return [_unmask(fragment, holders).strip() for fragment in merged if fragment.strip()]


def sliding_window(
    text: str,
    chunk: int = 256,
    overlap: int = 64,
    boundaries: tuple[str, ...] = ("\n\n", "。", "；"),
) -> list[str]:
    """字符级近似 token 的滑窗切分（自然边界优先）。

    - 窗口大小 ``chunk`` 个字符（中文场景近似 token 数），相邻窗口重叠 ``overlap``；
    - 窗口末端优先落在 ``boundaries`` 指定的自然边界上（搜索范围取窗口末段），
      没有边界时按 ``chunk`` 硬切（避开占位符哨兵）；
    - 要求 ``0 <= overlap < chunk``，否则抛 ValueError。
    """
    if not text or not text.strip():
        return []
    if chunk <= 0:
        raise ValueError("chunk 必须为正整数")
    if overlap < 0 or overlap >= chunk:
        raise ValueError("overlap 必须满足 0 <= overlap < chunk")

    masked, holders = _mask_placeholders(text)
    total = len(masked)
    windows: list[str] = []
    start = 0
    while start < total:
        end = min(start + chunk, total)
        if end < total:
            # 在窗口末段（chunk - overlap 起）找最后一个自然边界闭合
            lo = start + max(chunk - overlap, 1)
            best = -1
            for boundary in boundaries:
                idx = masked.rfind(boundary, lo, end)
                if idx != -1:
                    best = max(best, idx + len(boundary))
            if best > start:
                end = best
        windows.append(masked[start:end])
        if end >= total:
            break
        start = max(end - overlap, start + 1)

    return [_unmask(window, holders).strip() for window in windows if window.strip()]


def _chunk_menu(content: dict) -> list[str]:
    """菜单价格：每个菜品生成一条描述文本（语义检索用；精确查询走 menu_items 表）。"""
    chunks: list[str] = []
    for item in _first_list(content, _MENU_KEYS):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("菜品名称") or "").strip()
        if not name:
            continue
        category = str(item.get("category") or item.get("分类") or "").strip()
        price = item.get("price")
        price_text = f"{price}元" if price is not None and price != "" else ""
        desc = str(item.get("desc") or item.get("description") or item.get("描述") or "").strip()
        available = _to_bool(item.get("available", item.get("是否在售", True)))
        parts = [part for part in (name, category, price_text, desc, "在售" if available else "停售") if part]
        chunks.append("/".join(parts))
    return chunks


def _chunk_script(content: dict) -> list[str]:
    """话术库：按条切，单条超 300 字按自然句再切。"""
    texts: list[str] = []
    items = _first_list(content, _SCRIPT_KEYS)
    if items:
        for item in items:
            if not isinstance(item, dict):
                continue
            body = str(item.get("content") or item.get("话术") or "").strip()
            if not body:
                continue
            scene = str(item.get("scene") or "").strip()
            texts.append(f"【{scene}】{body}" if scene else body)
    elif isinstance(content.get("content"), str) and content["content"].strip():
        texts.append(content["content"].strip())

    chunks: list[str] = []
    for text in texts:
        chunks.extend(split_by_sentence(text, max_len=300, min_len=20))
    return [chunk for chunk in chunks if chunk]


def _chunk_faq(content: dict) -> list[str]:
    """常见问答：问/答合一为一条 chunk，按问句相似度即可取到答案。"""
    chunks: list[str] = []
    for item in _first_list(content, _FAQ_KEYS):
        if not isinstance(item, dict):
            continue
        question = str(item.get("question") or item.get("问题") or "").strip()
        answer = str(item.get("answer") or item.get("答案") or "").strip()
        if not question or not answer:
            continue
        chunks.append(f"问：{question}\n答：{answer}")
    return chunks


def _chunk_policy(content: dict) -> list[str]:
    """经营政策：按标题+段落滑窗切分（256 字、重叠 64）。"""
    chunks: list[str] = []
    items = _first_list(content, _POLICY_KEYS)
    if items:
        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or item.get("标题") or "").strip()
            body = str(item.get("content") or item.get("内容") or "").strip()
            if not title and not body:
                continue
            text = f"{title}\n{body}" if title else body
            windows = sliding_window(text, chunk=256, overlap=64)
            chunks.extend(windows if windows else [text])
    else:
        raw = content.get("content")
        if isinstance(raw, str) and raw.strip():
            windows = sliding_window(raw, chunk=256, overlap=64)
            chunks.extend(windows if windows else [raw.strip()])
    return [chunk for chunk in chunks if chunk]


def chunk_doc(doc_type: str, content: dict) -> list[str]:
    """四类文档差异切分入口（spec 03 §5.1）。

    - menu_price：菜单价格，每菜一条描述文本（不切块；精确查询走 menu_items 表）；
    - script：话术库，按条切（≤300 字，超长按句切）；
    - faq：``问：{q}\\n答：{a}`` 合一；
    - policy：滑窗 256/64；
    - 未知类型按内容文本退化滑窗。
    """
    if not isinstance(content, dict):
        return []
    if doc_type == "menu_price":
        return _chunk_menu(content)
    if doc_type == "script":
        return _chunk_script(content)
    if doc_type == "faq":
        return _chunk_faq(content)
    if doc_type == "policy":
        return _chunk_policy(content)
    # 未知类型：退化滑窗
    raw = content.get("content")
    if not isinstance(raw, str):
        return []
    return sliding_window(raw, chunk=256, overlap=64) if raw.strip() else []
