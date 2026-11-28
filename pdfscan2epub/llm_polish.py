"""
llm_polish.py — 可选 AI 精修（DeepSeek，OpenAI 兼容，复用 llm_client）。

在 epub_engine 确定性版面重建之后，把章节块分批交给 LLM 做“排版级”精修：
- 修复 OCR 错别字（如 “进人”→“进入”、“自标”→“目标”）
- 修正段落边界（合并断行、拆分粘连段落）
- 识别/修正标题层级
- 清理残余页眉页脚、栏外注、学习目标等杂讯

原则：只修排版与 OCR 错字，**不改写、不删减、不翻译正文**。

成本参考：整本书约 60–120 次调用（每块 ≤ 4500 字），并发 4 时约 20–40 分钟。
结果按书缓存到 <缓存目录>/ocr/{safe}.llm/，重复导出秒回。
"""

import os
import re
import json
import time
import glob as _glob
from concurrent.futures import ThreadPoolExecutor

# 每块输入字符上限（兼顾 token 成本与截断风险）
_CHUNK_CHARS = 4500
# 并发数（llm_client 内部按线程轮转 API Key 池）
_CONCURRENCY = 4
# 标题/结构上下文标记
_H1_MARK = "\n【章标题】"
_H2_MARK = "\n【节标题】"
_H3_MARK = "\n【小节标题】"
_LIST_SEP = "\n【列表项】"
_PRE = "\n【正文】"
_FN = "\n【脚注】"
_FC = "\n【图注】"

from .doc_common import _OCR_CACHE_DIR

_SYSTEM_PROMPT = """你是资深的中文图书排版工程师，负责把 OCR 扫描书的重建结果精修为可出版的电子书内容。

你将收到一段按块标记的中文书籍文本（【章标题】【节标题】【小节标题】【正文】【列表项】【脚注】【图注】标记每一块）。
这段文本来自扫描版 OCR，存在以下问题：
1. OCR 错别字（如“进人”应为“进入”、“自标”应为“目标”、“幵始”应为“开始”、“己”与“自己”混淆等）
2. 断行错乱、句子被截断、段落粘连或错误断开
3. 残余的页眉页脚、页码、栏外注等杂讯
4. 标题层级标注错误

请输出**结构化的 JSON 修复结果**，要求：
- 结构：{"blocks": [{"type": "p"|"h1"|"h2"|"h3"|"list"|"footnote"|"figcaption", "text": "..."}]}
- list 块：多个列表项用换行分隔（每行一项）
- 必须保留全部正文内容：只修复错字、合并断行、划分正确段落、纠正标题层级；
  严禁删减内容、严禁改写原意、严禁翻译、严禁编造、严禁添加任何原文不存在的内容
- 修复后的正文段落应流畅通顺，每段一个 p 块
- 只输出 JSON，不要输出任何解释文字"""

# 论文幻觉过滤：LLM 精修可能把书内容幻觉成毕业论文段落（“第一章 绪论”“1.1 研究背景”…）
_THESIS_H1_RE = re.compile(r'^第[一二三四五六七八九十百\d]+章\s*(?:绪论|摘要|结论|引言|文献综述|研究背景)')
_THESIS_NUM_RE = re.compile(r'^\d+\.\d+\s*\S')


def _filter_hallucination(blocks: list) -> list:
    """删除 LLM 幻觉的论文章节（h1“第X章 绪论”起头，1.x 编号段延续）。"""
    out = []
    skipping = False
    for b in blocks:
        t = (b.get("text") or "")
        if b.get("type") == "h1" and _THESIS_H1_RE.search(t):
            skipping = True
            continue
        if skipping:
            if b.get("type") == "h1":
                skipping = False  # 下一个正常章标题
            elif b.get("type") == "h2" and not _THESIS_NUM_RE.match(t):
                skipping = False  # 非论文编号节 → 恢复
            elif b.get("type") == "image":
                skipping = False
            else:
                continue  # 幻觉段内容（论文编号节/正文/图注）跳过
        out.append(b)
    return out


def _blocks_to_prompt(blocks: list) -> str:
    parts = []
    for b in blocks:
        btype = b.get("type", "p")
        text = (b.get("text") or "").strip()
        if not text:
            continue
        if btype == "h1":
            parts.append(f"{_H1_MARK}{text}")
        elif btype == "h2":
            parts.append(f"{_H2_MARK}{text}")
        elif btype == "h3":
            parts.append(f"{_H3_MARK}{text}")
        elif btype == "list":
            parts.append(_LIST_SEP + text.replace("\n", _LIST_SEP))
        elif btype == "footnote":
            parts.append(f"{_FN}{text}")
        elif btype == "figcaption":
            parts.append(f"{_FC}{text}")
        else:
            parts.append(f"{_PRE}{text}")
    return "\n".join(parts)


def _chunk_blocks(blocks: list, max_chars: int = _CHUNK_CHARS) -> list:
    """按块边界切块（避免把段落/列表切到两块）。"""
    chunks = []
    cur = []
    cur_chars = 0
    for b in blocks:
        sz = len(b.get("text") or "")
        if cur and cur_chars + sz > max_chars:
            chunks.append(cur)
            cur = []
            cur_chars = 0
        cur.append(b)
        cur_chars += sz
    if cur:
        chunks.append(cur)
    return chunks or [blocks]


def _parse_llm_blocks(raw: str, fallback: list) -> list:
    """解析 LLM 返回的 JSON；失败回退原块。"""
    try:
        raw = raw.strip()
        if raw.startswith("```"):
            lines = raw.split("\n")
            raw = "\n".join(lines[1:-1] if lines[-1].strip() == "```" else lines[1:])
        data = json.loads(raw)
        out = []
        for b in data.get("blocks", []):
            t = (b.get("text") or "").strip()
            if not t:
                continue
            typ = b.get("type", "p")
            if typ not in ("p", "h1", "h2", "h3", "list", "footnote", "figcaption"):
                typ = "p"
            out.append({"type": typ, "text": t})
        if out:
            return out
    except Exception:
        pass
    return fallback


def _polish_chunk(chunk_blocks: list) -> list:
    """单块 LLM 精修（带重试，失败回退原块）。"""
    try:
        from .llm_client import call_deepseek
    except Exception:
        return chunk_blocks
    prompt = _blocks_to_prompt(chunk_blocks)
    try:
        result = call_deepseek(_SYSTEM_PROMPT, {"text": prompt},
                               retry_count=2, max_tokens=8192, temperature=0.1)
        if isinstance(result, dict):
            return _parse_llm_blocks(json.dumps(result, ensure_ascii=False), chunk_blocks)
    except Exception as e:
        print(f"  [LLM] 精修块失败（回退原文）: {e}")
    return chunk_blocks


def polish_chapters_blocks(chapters_blocks: list, book_name: str = "",
                           cache_key: str = "") -> list:
    """对所有章节做 LLM 精修（并发），带章节级缓存。

    Args:
        chapters_blocks: [[{type,text}], ...]
        book_name: 书名（缓存目录命名用）
        cache_key: 可选，缓存文件名（默认用 book_name）
    Returns:
        精修后的 chapters_blocks（失败章节保持原文）
    """
    if not chapters_blocks:
        return chapters_blocks
    safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', cache_key or book_name or "book")
    cache_dir = os.path.join(_OCR_CACHE_DIR, f"{safe}.llm")
    os.makedirs(cache_dir, exist_ok=True)

    def work(idx: int, blocks: list) -> list:
        # 缓存按"章节内容指纹"校验：split/拆章调整后旧缓存不套用到错位的章
        import hashlib
        sig = hashlib.md5(json.dumps(blocks, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]
        cache_path = os.path.join(cache_dir, f"{idx:03d}-{sig}.json")
        try:
            if os.path.exists(cache_path):
                with open(cache_path, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                if isinstance(cached, list) and cached:
                    print(f"  [LLM] 第{idx + 1}章精修缓存命中")
                    return cached
        except Exception:
            pass
        # 清理旧指纹缓存（内容已变）
        try:
            for old in _glob.glob(os.path.join(cache_dir, f"{idx:03d}-*.json")):
                if old != cache_path:
                    os.remove(old)
        except Exception:
            pass
        # 插图块与 h1 标题块不参与 LLM 精修：抽出，精修后按原位置插回
        # （标题块如“第一部分 认知革命”会被 LLM 误当装饰删除）
        keep_blocks = [(i, b) for i, b in enumerate(blocks)
                       if b.get("type") in ("image", "h1")]
        text_blocks = [b for b in blocks if b.get("type") not in ("image", "h1")]
        chunks = _chunk_blocks(text_blocks)
        polished_text = []
        for ck in chunks:
            polished_text.extend(_polish_chunk(ck))
        polished_text = _filter_hallucination(polished_text)
        if not polished_text:
            polished_text = text_blocks
        out = []
        pi = 0
        keep_pos = {i for i, _b in keep_blocks}
        for i in range(len(blocks)):
            if i in keep_pos:
                out.append(blocks[i])
            elif pi < len(polished_text):
                out.append(polished_text[pi])
                pi += 1
        if pi < len(polished_text):
            out.extend(polished_text[pi:])
        if not out:
            out = blocks
        try:
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(out, f, ensure_ascii=False)
        except Exception:
            pass
        return out

    results = [None] * len(chapters_blocks)
    with ThreadPoolExecutor(max_workers=min(_CONCURRENCY, len(chapters_blocks))) as ex:
        futures = {ex.submit(work, i, b): i for i, b in enumerate(chapters_blocks)}
        for fut in futures:
            i = futures[fut]
            try:
                results[i] = fut.result()
            except Exception as e:
                print(f"  [LLM] 第{i + 1}章精修异常（保留原文）: {e}")
                results[i] = chapters_blocks[i]
    return results
