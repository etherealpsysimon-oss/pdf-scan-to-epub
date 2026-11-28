"""文档/版面处理通用底层工具（叶子模块）。

本模块只依赖标准库与 numpy（+ `paths`），不导入任何业务模块，用于打破
PDF/OCR 子系统之间的循环依赖：

- ``pdf_processor`` / ``mineru_engine`` / ``vlm_engine`` / ``toc_engine`` 等
  都可以从这里共享底层辅助函数，而不产生导入环；
- OCR 缓存目录的唯一来源是 :mod:`pdfscan2epub.paths`（可用环境变量
  ``PDF2EPUB_CACHE_DIR`` 覆盖），各模块统一从这里再导出 ``_OCR_CACHE_DIR``，
  不再各自用 ``__file__`` 相对推导（模块一移动缓存就会静默漂移）。
"""

import re

import numpy as np

# OCR 缓存目录（唯一来源）。此前在 pdf_processor/epub_engine/hunyuan_ocr/
# llm_polish/paddlex_layout/mineru_engine/vlm_engine 各重复定义一份；统一到叶子
# 层后各模块从本模块取值，避免散落的魔法常量与潜在漂移。
from .paths import OCR_CACHE_DIR as _OCR_CACHE_DIR  # noqa: F401


def _page_gray_bands(arr):
    """从渲染页 numpy 计算"跨页横幅"灰底背景带（返回 1x 坐标块列表）。"""
    h, w, _ = arr.shape
    r = arr[:, :, 0].astype(int); g = arr[:, :, 1].astype(int); b = arr[:, :, 2].astype(int)
    m = (abs(r - g) < 14) & (abs(g - b) < 14) & (r > 140) & (r < 225)
    rows = m.mean(axis=1)
    bands = []
    inb = False; ys = 0
    for y in range(h):
        if rows[y] > 0.25:
            if not inb:
                inb = True; ys = y
        else:
            if inb and y - ys >= 12:
                seg = m[ys:y]; xs = np.where(seg.sum(axis=0) > 0)[0]
                x0, x1 = (int(xs[0]), int(xs[-1]) + 1) if len(xs) else (0, 0)
                bands.append({'x0': x0, 'y0': ys, 'x1': x1, 'y1': y})
            inb = False
    if inb:
        seg = m[ys:]; xs = np.where(seg.sum(axis=0) > 0)[0]
        x0, x1 = (int(xs[0]), int(xs[-1]) + 1) if len(xs) else (0, 0)
        bands.append({'x0': x0, 'y0': ys, 'x1': x1, 'y1': h})
    return bands


# ---------------------------------------------------------------------------
# MinerU 章节分组辅助（原 mineru_engine 私有函数，抽出以打破 mineru<->toc 循环）
# ---------------------------------------------------------------------------
_PART_HEAD_RE = re.compile(
    r'(第\s*[零一二三四五六七八九十百\d]+\s*(?:部分|集|编|篇|卷|章)|'
    r'(?:part|unit|chapter)\b)', re.IGNORECASE)

_CN_NUM = "零一二三四五六七八九十"

# 模块号 → 所属章：模块N.M → 第N章
_MODULE_RE = re.compile(r'^\s*模块\s*(\d+)\s*\.\s*(\d+)')


def _cn_num(n: int) -> str:
    """数字 → 中文（1..99），用于"第N章"。"""
    if n < 10:
        return _CN_NUM[n]
    if n < 20:
        return "十" + (_CN_NUM[n - 10] if n - 10 else "")
    if n < 100:
        t, u = divmod(n, 10)
        return _CN_NUM[t] + "十" + (_CN_NUM[u] if u else "")
    return str(n)


def _group_mineru_chapters(blocks: list) -> list:
    """按"模块号归章"分组：本书的模块（模块N.M）才是正文里最大字号的主标题，
    而"第X章"往往只作为**页眉**（running header）出现、并非正文章标题。

    规则：
    - 丢弃"第X章/第X部分"等**页眉式**标题（多半是页眉，非正文章起始）；
    - 以"模块N.M"为主标题（h2），并按 N 归章：模块1.x → 第1章、模块2.x → 第2章…
      每个模块组前生成一个"第N章"h1 作为章容器；
    - 无模块号、但确有"第X章 <名称>"的正文标题（非页眉）仍作为章边界。
    """
    _CH = _PART_HEAD_RE
    # 是否模块制书（存在"模块N.M"标题）→ 章由模块号推导；此时"第X章 名称"这类 h1 是页眉+节混排，
    # 应降为 h2 小节；否则（常规书）"第X章 名称"仍是章边界。
    has_modules = any(_MODULE_RE.match(b.get("text") or "") for b in blocks if b.get("type") in ("h1", "h2"))
    # 1) 非章 h1 降级；模块制书里"第X章 名称"也降为 h2
    for i, b in enumerate(blocks):
        t = b.get("text") or ""
        if b.get("type") == "h1":
            is_heading_chap = bool(_CH.search(t)) and len(re.sub(r'\s', '', t)) > 4
            if has_modules or not is_heading_chap:
                blocks[i] = dict(blocks[i])
                blocks[i]["type"] = "h2"
    # 2) 丢弃"孤立页眉"标题：仅"第X章"（无名称、无后缀数字）且旁边无大量正文 → 视为页眉
    out = []
    for b in blocks:
        t = (b.get("text") or "").strip()
        bare = re.match(r'^第[零一二三四五六七八九十百\d]+章$', t)
        if b.get("type") in ("h1", "h2") and bare:
            continue  # 孤立"第X章"页眉
        out.append(b)
    blocks = out
    # 3) 按模块号归章：+ 无模块号的"有名称第X章"作为章边界
    chapters = []
    cur: list = []
    cur_no = None
    for b in blocks:
        t = (b.get("text") or "")
        m = _MODULE_RE.match(t) if b.get("type") in ("h1", "h2") else None
        mod_ch = int(m.group(1)) if m else None
        if m:
            if cur_no is None:
                # 首个模块（即使 cur 里已有前言/卷首块）→ 另起该章，正确设置 cur_no
                if cur:
                    chapters.append(cur)
                cur = [{"type": "h1", "text": "第" + _cn_num(int(mod_ch)) + "章"}, b]  # type: ignore[arg-type]
                cur_no = mod_ch
            elif mod_ch != cur_no:
                chapters.append(cur)
                cur = [{"type": "h1", "text": "第" + _cn_num(int(mod_ch)) + "章"}, b]  # type: ignore[arg-type]
                cur_no = mod_ch
            else:
                cur.append(b)
        elif b.get("type") == "h1":   # 常规书：有名称的第X章（模块制书时已被降为 h2）
            if cur:
                chapters.append(cur)
            cur = [b]
            cur_no = None
        else:
            cur.append(b)
    if cur:
        chapters.append(cur)
    chapters = [c for c in chapters
                if len(c) >= 2 or any(b.get("type") in ("h1", "h2", "image") for b in c)]
    return chapters or [blocks]


def split_blocks_into_chapters(blocks: list, min_chapter_blocks: int = 3) -> list:
    """把全书块列表按 h1(部分)/h2(章) 切分为多个章节块列表。"""
    chapters = []
    cur: list = []
    for b in blocks:
        if b["type"] in ("h1", "h2") and cur:
            chapters.append(cur)
            cur = [b]
        else:
            cur.append(b)
    if cur:
        chapters.append(cur)
    if len(chapters) < 2:
        return [blocks]
    # 只丢弃"碎片小章"（无标题无图的零散块）；含 h1/h2（部分页/章首页）或 image 的章保留
    return [c for c in chapters
            if len(c) >= min_chapter_blocks
            or any(b.get("type") in ("h1", "h2", "image") for b in c)] or [blocks]


def clean_chapter_title(title: str) -> str:
    """清理章节标题：去空白、去行尾粘连页码、去 OCR 碎片（"第3章\n章\n章"→"第3章"）。"""
    ct = re.sub(r'\s+', '', title or "")
    ct = re.sub(r'\d+$', '', ct)  # 去掉行尾粘连页码
    ct = re.sub(r'^(第[零一二三四五六七八九十百千两\d]+[章节部篇卷])(?:[章节部篇卷]+)$', r'\1', ct)
    return ct
