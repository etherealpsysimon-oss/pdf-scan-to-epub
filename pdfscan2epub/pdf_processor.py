"""
PDF 智能处理器：PyMuPDF 文本提取 + OCR 回退 + 章节拆分 + 参考文献提取。

PDF→EPUB 管线的 PDF 处理层，支持：
1. 文本型 PDF：PyMuPDF 布局感知提取（多栏、页眉页脚过滤）
2. 扫描版 PDF：MinerU 版面-内容解析（默认），可选 OXR API / VLM 后端
3. 自动检测：根据文本密度判断是否需要 OCR
4. 章节拆分：利用 PDF 书签/大纲 + 标题模式检测
5. 参考文献提取：定位参考文献章节并解析条目

依赖：PyMuPDF、pypdfium2、pdfplumber、ebooklib、lxml、numpy（可选依赖缺失时自动降级）。
"""
from __future__ import annotations  # 延迟注解求值：缺 PyMuPDF 时 import 不因 fitz 注解失败

import os
import re
import json
import time
import numpy as np
from typing import Optional

# 底层图像辅助 + OCR 缓存目录（叶子模块，依赖倒置：mineru/vlm 等亦从此处取用）
from .doc_common import _OCR_CACHE_DIR, _page_gray_bands


# ============================================================
# 0. 参考文献条目解析（跨模块共享）
# ============================================================

# 年份特征：支持 ASCII/全角括号与方括号，如 (2019)、（2019）、[2020]、2020a
from .reference_parser import (  # noqa: F401  (重导出：pdf_processor 内部与外部调用方均依赖)
    _YEAR_PATTERN, _NUMBERED_REF_PATTERN, _normalize_ref_text, _parse_reference_entries,
    _JUNK_ENTRY_RE, _JUNK_ISBN_RE, _filter_junk_entries, _REF_LEADING_RE,
    _first_author_initial, analyze_ref_alphabet, _STRUCT_ANCHORS, _STRUCT_VENUE_RES,
    _is_ref_anchor, _valid_struct_entry, extract_refs_structural, _norm_ref_key,
    _merge_structural, _parse_numbered_references, _parse_apa_references,
    _parse_loose_references, _AUTHOR_START_RE, _split_loose_by_author, _split_loose_by_year,
)

# PyMuPDF 可选依赖（轻量安装可以只装 pypdfium2/pdfplumber；有 PyMuPDF 时文字版质量更好）
try:
    import pymupdf as fitz
    _has_fitz = True
except ImportError:
    _has_fitz = False


# ============================================================
# 1. 文本提取（PyMuPDF）
# ============================================================

def _is_scanned_page(page: fitz.Page, text_threshold: int = 80) -> bool:
    """判断页面是否为扫描版（文本量极少）"""
    text = page.get_text().strip()
    return len(text) < text_threshold


def _extract_page_blocks(page: fitz.Page) -> str:
    """
    从单页提取文本，按阅读顺序排序（处理双栏布局）。
    
    策略：
    - 获取 blocks（含位置信息）
    - 自动检测双栏布局：左右半区各有 >= 3 个有效文本块
    - 双栏时：左栏从上到下 → 右栏从上到下
    - 单栏时：按 y 坐标排序，同一行按 x 排序
    - 过滤页眉页脚（页面顶部/底部 12% 区域）
    """
    page_height = page.rect.height
    page_width = page.rect.width
    header_zone = page_height * 0.05  # 顶部 5%（保留章节标题）
    footer_zone = page_height * 0.95  # 底部 5%

    blocks = page.get_text("blocks")  # (x0, y0, x1, y1, text, block_no, block_type)
    if not blocks:
        return ""

    # 过滤页眉页脚和极短文本
    valid_blocks = []
    for b in blocks:
        y0, y1 = b[1], b[3]
        text = b[4].strip()
        if not text:
            continue
        # 跳过页眉页脚
        if y1 < header_zone or y0 > footer_zone:
            continue
        # 跳过单行短文本（页码等）
        if len(text) < 3 and (y1 < header_zone * 2 or y0 > footer_zone - 20):
            continue
        valid_blocks.append(b)

    if not valid_blocks:
        return page.get_text().strip()

    # ── 自动检测双栏布局 ──
    mid_x = page_width * 0.45  # 略偏左的分界线，避免中缝误判
    left_blocks = [b for b in valid_blocks if b[0] < mid_x]
    right_blocks = [b for b in valid_blocks if b[0] >= mid_x]

    # 判断标准：左右两侧都有 >= 3 个文本较长的块
    has_left = sum(1 for b in left_blocks if len(b[4].strip()) > 20) >= 3
    has_right = sum(1 for b in right_blocks if len(b[4].strip()) > 20) >= 3

    if has_left and has_right:
        # 双栏模式：左栏从上到下，然后右栏从上到下
        left_blocks.sort(key=lambda b: b[1])
        right_blocks.sort(key=lambda b: b[1])
        left_text = "\n".join(b[4].strip() for b in left_blocks)
        right_text = "\n".join(b[4].strip() for b in right_blocks)
        return left_text + "\n" + right_text
    else:
        # 单栏模式：按 y 坐标排序，同一行按 x 排序
        def _block_key(b):
            return (round(b[1] / 20) * 20, b[0])  # 20px 为一行

        valid_blocks.sort(key=_block_key)
        return "\n".join(b[4].strip() for b in valid_blocks)


def parse_pdf_text(file_path: str) -> str:
    """
    使用 PyMuPDF 提取 PDF 全文，带布局感知。
    
    Args:
        file_path: PDF 文件路径
    
    Returns:
        提取的全文文本
    """
    doc = fitz.open(file_path)
    pages_text = []
    scanned_count = 0

    for i, page in enumerate(doc):
        if _is_scanned_page(page):
            scanned_count += 1
        text = _extract_page_blocks(page)
        if text:
            pages_text.append(text)

    total_pages = len(doc)
    doc.close()

    scan_ratio = scanned_count / max(total_pages, 1)

    full_text = "\n\n".join(pages_text)

    if scan_ratio > 0.5:
        print(f"  [PDF] 警告：{scanned_count}/{total_pages} 页疑似扫描版，文本量不足，建议使用 OCR 模式")

    print(f"  [PDF] PyMuPDF 提取完成：{len(pages_text)} 页，{len(full_text)} 字符"
          f"（扫描页占比 {scan_ratio:.0%}）")
    return full_text


# ============================================================
# 2. OCR 回退（PaddleOCR）
# ============================================================

def parse_pdf_ocr(file_path: str, lang: str = 'ch') -> str:
    """
    使用 PaddleOCR 对扫描版 PDF 进行中文 OCR。
    
    Args:
        file_path: PDF 文件路径
        lang: 语言 ('ch' 中文, 'en' 英文)
    
    Returns:
        OCR 提取的全文文本
    """
    try:
        from pdf2image import convert_from_path
        from paddleocr import PaddleOCR
    except ImportError as e:
        raise ImportError(
            f"OCR 模式需要额外依赖: {e}\n"
            "请安装: pip install pdf2image paddleocr\n"
            "PaddleOCR 首次运行会自动下载模型。"
        )

    print("  [PDF] 启动 PaddleOCR 扫描版识别...")
    # PaddleOCR 版本差异：2.5/2.6 支持 show_log/use_angle_cls，2.7+ 移除（"Unknown argument"），
    # 3.x 改为 use_textline_orientation。逐级降级构造，避免旧参数在新版本上直接崩溃。
    try:
        ocr = PaddleOCR(use_angle_cls=True, lang=lang, show_log=False)
    except Exception:
        try:
            ocr = PaddleOCR(use_angle_cls=True, lang=lang)
        except Exception:
            ocr = PaddleOCR(lang=lang)
    images = convert_from_path(file_path, dpi=300)

    pages_text = []
    for i, img in enumerate(images):
        img_array = np.array(img)
        result = ocr.ocr(img_array, cls=True)
        
        if not result or not result[0]:
            pages_text.append("")
            continue

        # 按 y 坐标排序行
        lines = []
        for line_info in result[0]:
            if line_info is None:
                continue
            box, (text, confidence) = line_info
            y_center = (box[0][1] + box[2][1]) / 2
            lines.append((y_center, text))

        lines.sort(key=lambda x: x[0])
        page_text = "\n".join(t for _, t in lines)
        pages_text.append(page_text)

        if (i + 1) % 10 == 0:
            print(f"  [PDF] OCR 进度: {i + 1}/{len(images)} 页")

    full_text = "\n\n".join(pages_text)
    print(f"  [PDF] PaddleOCR 完成：{len(images)} 页，{len(full_text)} 字符")
    return full_text


# ============================================================
# 3. 智能解析（自动选择策略）
# ============================================================

def parse_pdf_smart(file_path: str, force_ocr: bool = False) -> str:
    """
    智能 PDF 解析：先用 PyMuPDF 提取，文本量不足时自动回退 OCR。
    
    Args:
        file_path: PDF 文件路径
        force_ocr: 强制使用 OCR 模式
    
    Returns:
        提取的全文文本
    """
    if force_ocr:
        return parse_pdf_ocr(file_path)

    text = parse_pdf_text(file_path)

    # 判断文本质量：如果平均每页字符数很低，说明是扫描版
    page_count = max(_get_page_count(file_path), 1)
    avg_chars = len(text) / page_count

    if avg_chars < 100:
        print(f"  [PDF] 文本密度过低（{avg_chars:.0f} 字符/页），切换为 OCR 模式...")
        try:
            return parse_pdf_ocr(file_path)
        except Exception as e:
            # 兜底任何 OCR 失败（缺依赖 / PaddleOCR 版本不兼容 / 运行崩溃），
            # 绝不让全文 OCR 的失败向上抛、拖垮参考文献解析等调用方
            print(f"  [PDF] OCR 不可用（{e}），回退到 PyMuPDF 原始提取结果")

    return text


# ============================================================
# 4. 章节拆分
# ============================================================

def _extract_pdf_outline(doc: fitz.Document) -> list:
    """提取 PDF 书签/大纲作为章节结构"""
    toc = doc.get_toc()  # list of [level, title, page]
    if not toc:
        return []
    
    # 过滤顶层标题（level 1），只保留有意义的章节
    chapters = []
    for level, title, page in toc:
        if level <= 2 and len(title.strip()) >= 2:
            chapters.append({
                "title": title.strip(),
                "page": page - 1,  # 转为 0-based
                "level": level
            })
    return chapters


# 英文章号单词（"CHAPTER ONE" 常见于英文书，含序数词）；
# 按长度降序排列，避免正则交替优先匹配短前缀（"EIGHTEEN" 被 "EIGHT" 吃掉）
_ENG_NUM_WORDS = '|'.join(sorted((
    'ONE|TWO|THREE|FOUR|FIVE|SIX|SEVEN|EIGHT|NINE|TEN|ELEVEN|TWELVE|'
    'THIRTEEN|FOURTEEN|FIFTEEN|SIXTEEN|SEVENTEEN|EIGHTEEN|NINETEEN|TWENTY|'
    'FIRST|SECOND|THIRD|FOURTH|FIFTH|SIXTH|SEVENTH|EIGHTH|NINTH|TENTH'
).split('|'), key=len, reverse=True))

# 英文数字单词 → 阿拉伯（供章号归一化）
_EN_WORD_NUM = {
    'one': 1, 'two': 2, 'three': 3, 'four': 4, 'five': 5, 'six': 6, 'seven': 7,
    'eight': 8, 'nine': 9, 'ten': 10, 'eleven': 11, 'twelve': 12, 'thirteen': 13,
    'fourteen': 14, 'fifteen': 15, 'sixteen': 16, 'seventeen': 17, 'eighteen': 18,
    'nineteen': 19, 'twenty': 20,
    'first': 1, 'second': 2, 'third': 3, 'fourth': 4, 'fifth': 5, 'sixth': 6,
    'seventh': 7, 'eighth': 8, 'ninth': 9, 'tenth': 10,
}


def _roman_to_int(s: str):
    """罗马数字 → 整数（I..XX 量级即可）；非罗马返回 None。"""
    s = s.strip().upper()
    if not s or not re.fullmatch(r'[IVXLCDM]+', s):
        return None
    vals = {'I': 1, 'V': 5, 'X': 10, 'L': 50, 'C': 100, 'D': 500, 'M': 1000}
    total = 0
    prev = 0
    for ch in reversed(s):
        v = vals[ch]
        if v < prev:
            total -= v
        else:
            total += v
            prev = v
    return total


def _chapter_num_key(raw: str, kind: str) -> str:
    """把章节标记行规整成章号 key（第X章→数字；Chapter 数字/罗马/单词→数字）。"""
    if kind == 'c':
        body = re.sub(r'^第\s*', '', raw)
        body = re.sub(r'[章节部篇].*$', '', body)
        s = re.sub(r'\s+', '', body)
        if s.isdigit():
            return str(int(s))
        cn = {'零': 0, '一': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6,
              '七': 7, '八': 8, '九': 9, '十': 10}
        if '十' in s:
            a, _, b = s.partition('十')
            tens = cn.get(a, 1) if a else 1
            ones = cn.get(b, 0) if b else 0
            return str(tens * 10 + ones)
        return str(cn.get(s, 0))
    body = re.sub(r'^%s\s*' % kind, '', raw.strip().lower()).strip()
    # 只取前导章号词：OCR 粘连 "chaptersevenemotion and personality" → "seven"；
    # 用受限单词表避免贪婪吞掉标题（"nineteendisordersof..." → "nineteen" 而非整串）
    mlead = re.match(r'[\dIVXLCDM]+|(?:' + _ENG_NUM_WORDS + r')', body, re.IGNORECASE)
    body = mlead.group(0) if mlead else ""
    if body.isdigit():
        return str(int(body))
    r = _roman_to_int(body)
    if r is not None:
        return str(r)
    w = _EN_WORD_NUM.get(body)
    return str(w) if w is not None else '0'


def _detect_heading_patterns(text: str) -> list:
    """
    检测文本中的章节标题模式。

    支持：
    - 第X章 / 第X节
    - Chapter X / Chapter ONE / Section X / Part I（英文，大小写不敏感）
    - 1. 标题 / 1.1 标题
    - 一、二、三、...
    """
    patterns = [
        r'(?:^|\n)\s*(第[零一二三四五六七八九十百千\d]+[章节部篇])\s*(.*?)(?:\n|$)',
        r'(?:^|\n)\s*(Chapter\s+(?:\d+|[IVXLCDM]+|' + _ENG_NUM_WORDS + r')'
        r'|Section\s+[\d\.]+'
        r'|Part\s+[IVXLCDM\d]+)\s*(.*?)(?:\n|$)',
        r'(?:^|\n)\s*(\d+\.\d*)\s+([^\d\n]{3,50})(?:\n|$)',
        r'(?:^|\n)\s*([一二三四五六七八九十]+)[、，]\s*(.{3,50})(?:\n|$)',
    ]

    headings = []
    for pattern in patterns:
        # 英文模式需忽略大小写（CHAPTER ONE）；中文模式不受大小写影响
        for m in re.finditer(pattern, text, re.MULTILINE | re.IGNORECASE):
            heading = m.group(0).strip()
            if len(heading) <= 2:
                continue
            # 正文伪标题过滤：Chapter/Part 模式的"标题"以 标点 或 纯功能词/动词 开头
            # （正文句子如 "Chapter Four). The dream of true success"、
            #  "Chapter Ten of this book will show that"）→ 非真实章节标题。
            # 注意：the/a/an 可合法开头（"The Myth"），不能进过滤列表
            title = m.group(2).strip() if m.lastindex >= 2 else ""
            if title and re.match(r'^[\)\]\)，,;:!?.\-—–]', title):
                continue
            if title and re.match(
                    r'^(of|in|and|will|would|should|that|this|is|are|see|show|'
                    r'shows|discuss|discusses|examine|examines|to|for|on|at|by)\b',
                    title, re.I):
                continue
            headings.append({
                "title": heading,
                "pos": m.start()
            })

    # 按位置排序，去重
    headings.sort(key=lambda x: x["pos"])
    seen = set()
    unique = []
    for h in headings:
        # 位置太近的视为重复
        key = (h["title"], h["pos"] // 500)
        if key not in seen:
            seen.add(key)
            unique.append(h)

    return unique


def parse_pdf_chapters(file_path: str, force_ocr: bool = False,
                       cache_key: str = "") -> list:
    """
    将 PDF 拆分为章节列表。
    
    优先使用 PDF 书签/大纲，其次使用标题模式检测，
    最后回退为按页拆分。
    
    Args:
        file_path: PDF 文件路径
        force_ocr: 是否强制 OCR
        cache_key: 原文件名（扫描版整本 OCR 结果缓存用，重复上传秒回）
    
    Returns:
        list of {"title": str, "text": str}
    """
    doc = fitz.open(file_path)
    total_pages = len(doc)

    # 扫描版判定：扫描页占比 > 50% 且文字层总量不足 → 文字层章节不可信
    # （背面目录/零星文字层会产出 TOC 伪章节），直接整本 OCR 拆章（一次性、可缓存）
    scanned_count = 0
    text_chars = 0
    for page in doc:
        if _is_scanned_page(page):
            scanned_count += 1
        else:
            text_chars += len(page.get_text() or "")
    scan_ratio = scanned_count / max(total_pages, 1)
    if scan_ratio > 0.5 and text_chars < 50000:
        print(f"  [PDF] 扫描版（{scanned_count}/{total_pages} 页，文字层 {text_chars} 字符），"
              f"整本 OCR 拆章（首次较慢，之后缓存秒回）...")
        doc.close()
        return _chapters_from_ocr_full(file_path, cache_key=cache_key)

    # 1. 尝试提取 PDF 书签
    outline = _extract_pdf_outline(doc)
    
    if outline and len(outline) >= 2:
        print(f"  [PDF] 从书签识别到 {len(outline)} 个章节")
        chapters = []
        for i, ch in enumerate(outline):
            start_page = ch["page"]
            end_page = outline[i + 1]["page"] if i + 1 < len(outline) else total_pages
            
            text_parts = []
            for p in range(start_page, min(end_page, total_pages)):
                page = doc[p]
                if _is_scanned_page(page):
                    continue
                t = _extract_page_blocks(page)
                if t:
                    text_parts.append(t)
            
            text = "\n\n".join(text_parts)
            if len(text) >= 200:
                chapters.append({"title": ch["title"], "text": text})
        
        if len(chapters) >= 2:
            doc.close()
            return chapters

    # 2. 标题模式检测
    # 提取全文用于标题检测
    full_text = ""
    page_texts = []
    for i, page in enumerate(doc):
        if not _is_scanned_page(page):
            t = _extract_page_blocks(page)
            page_texts.append(t)
        else:
            page_texts.append("")
    full_text = "\n\n".join(page_texts)

    headings = _detect_heading_patterns(full_text)
    
    if headings and len(headings) >= 2:
        print(f"  [PDF] 从标题模式识别到 {len(headings)} 个章节")
        chapters = []
        # 首个标题之前的内容（前置/序言/开篇正文）不能丢——旧逻辑从 headings[0] 起切，
        # 会整段丢掉首标题前的正文（实测某书因此只覆盖 65%）。
        lead = full_text[:headings[0]["pos"]].strip()
        if len(lead) >= 200:
            chapters.append({"title": "前置内容", "text": lead})

        for i, h in enumerate(headings):
            start = h["pos"]
            end = headings[i + 1]["pos"] if i + 1 < len(headings) else len(full_text)
            text = full_text[start:end].strip()
            if len(text) >= 200:
                chapters.append({"title": h["title"], "text": text})

        # 碎片小章节（正文 "2." 脚注行、目录 Part 行等误匹配）**并入前一章**而非丢弃——
        # 丢弃会连带丢正文，导致拆解漏掉大量内容。合并保证正文全覆盖。
        merged: list = []
        for c in chapters:
            if merged and len(c["text"]) < 2000:
                merged[-1]["text"] = merged[-1]["text"] + "\n\n" + c["text"]
            else:
                merged.append(dict(c))
        chapters = merged

        if len(chapters) >= 2:
            # 防御性告警：单章占比过大（如伪标题吞掉半本书）→ 提醒检查
            total_text = sum(len(c["text"]) for c in chapters)
            for c in chapters:
                if total_text and len(c["text"]) / total_text > 0.35:
                    print(f"  [PDF] 警告：章节「{c['title'][:40]}」占全书文本 "
                          f"{len(c['text']) / total_text:.0%}，可能标题识别异常"
                          f"（伪标题/粘连标题未被过滤）")
            doc.close()
            return chapters

    # 3. 回退：按页拆分（学术论文模式）
    # 将全文作为一个大章节，或者按页分组
    print(f"  [PDF] 未检测到章节结构，按连续内容拆分")
    all_text = parse_pdf_smart(file_path, force_ocr=force_ocr)
    doc.close()

    if len(all_text) < 5000:
        # 短文本：作为单个章节
        return [{"title": "全文", "text": all_text}]

    # 长文本：按段落边界拆分
    paragraphs = [p.strip() for p in all_text.split("\n\n") if p.strip()]
    chapters = []
    current_title = ""
    current_text = []
    char_count = 0
    
    heading_pattern = re.compile(
        r'^(\d+\.?\s*|第[零一二三四五六七八九十百千\d]+[章节部篇]|'
        r'Chapter\s+(?:\d+|[IVXLCDM]+|' + _ENG_NUM_WORDS + r')|Section\s+[\d\.]+|'
        r'Part\s+[IVXLCDM\d]+|'
        r'[一二三四五六七八九十]+[、，]|'
        r'(?:Abstract|Introduction|Method|Result|Discussion|Conclusion|'
        r'摘要|引言|方法|结果|讨论|结论|参考文献|Reference))',
        re.IGNORECASE
    )

    for para in paragraphs:
        is_heading = bool(heading_pattern.match(para)) and len(para) < 200
        
        if is_heading and char_count > 2000:
            if current_text:
                chapters.append({
                    "title": current_title or "未命名章节",
                    "text": "\n\n".join(current_text)
                })
            current_title = para
            current_text = []
            char_count = 0
        else:
            if not current_title and is_heading:
                current_title = para
            elif not current_title:
                current_title = para[:50] + "..." if len(para) > 50 else para
            current_text.append(para)
            char_count += len(para)

    if current_text:
        chapters.append({
            "title": current_title or "未命名章节",
            "text": "\n\n".join(current_text)
        })

    if not chapters:
        chapters = [{"title": "全文", "text": all_text}]

    print(f"  [PDF] 章节拆分完成：{len(chapters)} 个章节")
    return chapters


# ============================================================
# 5. 参考文献章节定位（PDF 与 EPUB 共享）
# ============================================================

# 强标记（标题行定位用）；弱标记（notes/注释 等）仅作书末兜底。
# 繁简并存：仅收简体曾让繁体书整本解析不到文献（实测《我們為何工作》的
# 「參考文獻及推薦讀物」章 9,180 字、密度 34%，因词表只有简体而 0 命中）。
_STRONG_REF_MARKERS = [
    "references", "bibliography", "works cited", "sources cited",
    "参考文献", "引用文献", "参考书目", "主要参考文献", "参考文献表",
    "参考資料", "引用資料",  # 日式/港台常见写法
    "參考文獻", "引用文獻", "參考書目", "主要參考文獻", "參考文獻表",  # 繁体
    "英文注释",  # 外文教科书"英文注释"= 逐章编号的文献注释
]
_WEAK_REF_MARKERS = [
    "notes", "endnotes", "footnotes",
    "注释", "注解", "尾注", "脚注",          # 简体
    "注釋", "註釋", "註解", "尾註", "腳註",   # 繁体
]


def _marker_heading_positions(text: str, markers) -> list:
    """返回文本中所有"含指定标记的标题行"的起始偏移（按出现顺序）。

    标题行特征：短行（≤60 字符）、包含标记、前缀不含句子结束标点、
    标记后仅剩空白/冒号/括号/短页码区间等（不夹带正文句子）。

    抽成接受 `markers` 参数的通用函数，是为了让弱标记（notes/注释/注解…）
    也能用同一套"标题行"判据——弱标记被正文提及的概率高得多，判据本身不能放宽。
    """
    pos = []
    for m in re.finditer(r'(?im)^[^\n]{0,60}$', text):
        low = m.group(0).strip().lower()
        if len(low) < 2:
            continue
        for marker in markers:
            idx = low.find(marker)
            if idx < 0:
                continue
            prefix = low[:idx]
            if re.search(r'[.!?。！？]', prefix):
                continue
            if idx > 30:
                continue
            tail = low[idx + len(marker):].strip(" \t:：-—–()（）[]【】")
            # 尾部若还夹带正文性长句则跳过（如"参考文献见后文说明"）
            if tail and len(tail) > 12:
                continue
            pos.append(m.start())
            break
    return pos


def _ref_heading_positions(text: str) -> list:
    """强标记标题行（参考文献 / References / …）。"""
    return _marker_heading_positions(text, _STRONG_REF_MARKERS)


def _weak_ref_heading_positions(text: str) -> list:
    """弱标记标题行（notes / 注释 / 注解 / …），仅用于书脊末尾文档的兜底。"""
    return _marker_heading_positions(text, _WEAK_REF_MARKERS)


def _ref_line_ratio(text: str) -> float:
    """参考文献条目密度：含年份或编号开头的行占非空行的比例（0~1）"""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if not lines:
        return 0.0
    hits = 0
    for ln in lines:
        if _YEAR_PATTERN.search(ln) or re.match(r'^[\[\(（【〔]?\d+\s*[\]\)）】〕\.、．:]', ln):
            hits += 1
    return hits / len(lines)


def _ref_dense_window(text: str, k: int = 150):
    """参考文献"窗口密度"：取开头 k 个非空行，返回 (密度, 命中行数)。

    正文段落行几乎不含年份/编号，而参考文献条目行几乎每行都含年份 →
    用窗口密度区分"参考文献首页"与"正文里提到 References 的位置"。
    """
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()][:k]
    if not lines:
        return 0.0, 0
    hits = sum(1 for ln in lines
               if _YEAR_PATTERN.search(ln) or re.match(r'^[\[\(（【〔]?\d+\s*[\]\)）】〕\.、．:]', ln))
    return hits / len(lines), hits


def _locate_ref_section(text: str):
    """定位参考文献章节文本。

    策略（依次尝试）：
    1. 在所有"参考文献标题行"中，取"其后内容能解析出最多条目"的位置
       ——参考文献常每页带页眉标题，取解析量最大的（即参考文献首页）；
       同时天然规避目录（TOC）里的"参考文献"条目行（其后解析不出真实条目）；
    2. 候选标题需通过**窗口密度门控**（开头 150 行内条目密度 ≥0.25 且命中
       ≥3 行）——否则正文里提到 "References" 的位置会被宽松年份锚定解析
       误当成"条目最多的位置"（正文行也含年份），英文书尤其常见；
    3. 兜底：最后一个标题行之后的文本；
    4. 兜底：整篇条目密度 ≥0.4 且命中行数 ≥5（门槛避免短文档编号正文误判）。
    返回章节文本，未定位到返回 None。
    """
    if not text or len(text) < 100:
        return None
    headings = _ref_heading_positions(text)
    if headings:
        best_pos, best_count = None, -1
        for pos in headings:
            sec = text[pos:]
            ratio, hits = _ref_dense_window(sec)
            if hits < 3 or ratio < 0.25:
                continue
            cnt = len(_parse_reference_entries(sec))
            if cnt > best_count:
                best_count, best_pos = cnt, pos
        if best_pos is not None:
            if best_count >= 2:
                return text[best_pos:]
            return text[headings[-1]:]
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    hits = sum(1 for ln in lines
               if _YEAR_PATTERN.search(ln) or re.match(r'^[\[\(（【〔]?\d+\s*[\]\)）】〕\.、．:]', ln))
    if hits >= 5 and hits / len(lines) >= 0.4:
        # 索引文档守卫：无 References 标题时整篇密度兜底可能命中书末索引
        # （索引条目含年份页码），索引标题行开头 → 判为非参考文献
        first_line = next((ln for ln in lines), "")
        if re.match(r'^(index|subject index|name index|author index|index of authors|索引|主题索引|人名索引)\b',
                    first_line, re.IGNORECASE):
            return None
        return text
    return None


# ============================================================
# 6. 参考文献提取（PDF）
# ============================================================

def _grobid_extract_references(file_path: str, grobid_url: str) -> dict:
    """使用 GROBID 服务提取参考文献（需 Docker 启动 lfoppiano/grobid:0.8.0）。"""
    import requests
    from lxml import etree

    refs = {}
    try:
        with open(file_path, "rb") as f:
            files = {"input": f}
            params = {
                "consolidateHeader": "0",
                "consolidateCitations": "0",
            }
            print("  [GROBID] 正在处理 PDF...")
            response = requests.post(grobid_url, files=files, data=params, timeout=300)
            response.raise_for_status()
    except requests.exceptions.Timeout:
        print("  [GROBID] 请求超时（300s），PDF 可能过大")
        return {}
    except Exception as e:
        print(f"  [GROBID] 请求失败: {e}")
        return {}

    try:
        xml_content = response.text
        root = etree.fromstring(xml_content.encode("utf-8"))
        ns = {"tei": "http://www.tei-c.org/ns/1.0"}

        # 提取参考文献列表
        for bibl in root.findall(".//tei:listBibl/tei:biblStruct", ns):
            ref_parts = []
            ref_num = str(len(refs) + 1)

            authors = bibl.findall(".//tei:author/tei:persName", ns)
            author_strs = []
            for author in authors:
                forename = author.findtext('./tei:forename[@type="first"]', default="", namespaces=ns)
                surname = author.findtext("./tei:surname", default="", namespaces=ns)
                if surname:
                    name = f"{surname}, {forename}" if forename else surname
                    author_strs.append(name)
            if author_strs:
                ref_parts.append(" & ".join(author_strs))

            title = bibl.findtext('.//tei:title[@type="article-title"]', default="", namespaces=ns)
            if not title:
                title = bibl.findtext('.//tei:title', default="", namespaces=ns)
            if title:
                ref_parts.append(title)

            journal = bibl.findtext(".//tei:monogr/tei:title", default="", namespaces=ns)
            if journal:
                ref_parts.append(journal)

            year = bibl.findtext('.//tei:date[@type="published"]', default="", namespaces=ns)
            if year:
                ref_parts.append(year)

            volume = bibl.findtext('.//tei:biblScope[@unit="volume"]', default="", namespaces=ns)
            issue = bibl.findtext('.//tei:biblScope[@unit="issue"]', default="", namespaces=ns)
            pages = bibl.findtext('.//tei:biblScope[@unit="page"]', default="", namespaces=ns)
            extra = []
            if volume:
                extra.append(volume)
            if issue:
                extra.append(f"({issue})")
            if pages:
                extra.append(pages)
            if extra:
                ref_parts.append(", ".join(extra))

            ref_text = ". ".join(part for part in ref_parts if part)
            if ref_text and len(ref_text) > 10:
                refs[ref_num] = ref_text

        # 也提取简单格式的引用
        for bibl in root.findall(".//tei:listBibl/tei:bibl", ns):
            ref_num = str(len(refs) + 1)
            ref_text = "".join(bibl.itertext()).strip()
            ref_text = re.sub(r"\s+", " ", ref_text)
            if ref_text and len(ref_text) > 10 and ref_num not in refs:
                refs[ref_num] = ref_text

    except Exception as e:
        print(f"  [GROBID] XML 解析失败: {e}")
        import traceback
        traceback.print_exc()
        return {}

    print(f"  [GROBID] 参考文献提取完成：{len(refs)} 条")
    return refs


def _ocr_page_to_text(ocr, arr) -> str:
    """OCR 一页并做分栏重构（参考文献常为 2-3 栏排布）。

    利用 RapidOCR 文本框坐标：按 x 中心聚类分栏（大间隙即栏间空白），
    每栏按 y 排序后 左栏→中栏→右栏 拼接，得到正确的阅读顺序。
    页眉/页脚的纯页码行会被过滤。
    """
    result, _elapse = ocr(arr)
    if not result:
        return ""
    boxes = []
    for line_info in result:
        box, text, score = line_info[0], line_info[1], line_info[2]
        if not text:
            continue
        xs = [p[0] for p in box]
        ys = [p[1] for p in box]
        boxes.append((sum(xs) / 4, sum(ys) / 4, text.strip()))
    if not boxes:
        return ""

    # 过滤纯页码（孤立短数字）
    boxes = [b for b in boxes if not (len(b[2]) <= 5 and b[2].strip().isdigit())]
    if not boxes:
        return ""

    w = arr.shape[1]
    # 按 x 中心聚类分栏（大间隙 = 栏间空白）
    centers = sorted(set(round(b[0]) for b in boxes))
    cols = []
    cur = [centers[0]]
    for c in centers[1:]:
        if c - cur[-1] > w * 0.12:
            cols.append(cur)
            cur = [c]
        else:
            cur.append(c)
    cols.append(cur)
    cols.sort(key=lambda col: col[0])  # 左 → 右

    # 每个文本框的 x 必须落在其栏内；取栏的 x 区间
    col_ranges = []
    for col in cols:
        lo = min(col) - w * 0.06
        hi = max(col) + w * 0.06
        col_ranges.append((lo, hi))

    out_lines = []
    for lo, hi in col_ranges:
        items = [b for b in boxes if lo <= b[0] <= hi]
        items.sort(key=lambda b: b[1])  # 栏内按 y 自上而下
        out_lines.append("\n".join(b[2] for b in items))
    return "\n".join(out_lines)


def _ocr_page_has_refs(page_text: str) -> bool:
    """单页是否含参考文献内容（用于向前探测定位参考文献起始页）。"""
    if not page_text:
        return False
    sec = _locate_ref_section(page_text)
    return len(_parse_reference_entries(sec)) >= 1 if sec else False


# ============================================================
# 章节化原文保存 + EPUB 导出（保留处理好的书原文，方便分享）
# ============================================================
def save_chapters_archive(file_path: str, chapters: list, source_name: str = "") -> str:
    """将拆章后的章节化原文保存为 JSON（<缓存目录>/ocr/{safe}.chapters.json）。

    供"保留处理好的书原文 / 导出 EPUB"使用：扫描版 OCR 或文字层拆章后调用一次。
    返回保存路径；无章节或失败返回 ""。
    """
    if not chapters:
        return ""
    name = source_name or os.path.basename(file_path)
    safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', name)
    os.makedirs(_OCR_CACHE_DIR, exist_ok=True)
    path = os.path.join(_OCR_CACHE_DIR, f"{safe}.chapters.json")
    data = {
        "format": "blocks",          # chapters 为"已重建块列表"，重建时直接组装
        "book_name": os.path.splitext(name)[0],
        "source_file": name,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "chapter_count": len(chapters),
        "chapters": chapters,
    }
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        print(f"  [原文] 章节化原文已保存: {path}（{len(chapters)} 章）")
        return path
    except Exception as e:
        print(f"  [原文] 保存失败: {e}")
        return ""


def load_chapters_archive(source_name: str) -> dict | None:
    """读取已保存的章节化原文（按原文件名匹配 <缓存目录>/ocr/{safe}.chapters.json）。"""
    safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', source_name)
    path = os.path.join(_OCR_CACHE_DIR, f"{safe}.chapters.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"  [原文] 读取失败: {e}")
        return None


def generate_epub(book_name: str, chapters: list, out_path: str, options: dict = None) -> bool:
    """将章节化原文打包为 EPUB 文件（新排版引擎）。返回是否成功。

    升级说明（2026 版）：不再“整段原文 + <br/>”打包，而是经 epub_engine
    版面重建（分页哨兵清理、页眉页脚/页码剔除、TOC 页剔除、中文段落重排、
    标题层级识别）后，由 epub_builder 组装为带 CSS/NCX/nav 的规范 EPUB。

    Args:
        book_name: 书名
        chapters: 两种格式：
            * ``[[block, ...], ...]``（已重建块列表，来自 chapters.json 归档时直接组装，
              保留标题层级/图片/表格）；
            * ``[{"title", "text"}, ...]``（旧格式原始文本，经 epub_engine 重新排版）。
        out_path: 输出路径
        options: 透传 epub_builder.build_epub 的选项（author/language/identifier/
                 description/split_chars）；也可含 {"llm": True} 启用 DeepSeek 精修
    """
    try:
        from .epub_builder import build_epub
        from html import escape  # noqa: F401  (保留兼容引用)
    except ImportError:
        print("  [EPUB] 缺少新排版引擎（epub_engine.py / epub_builder.py 应位于项目根目录）")
        return False
    try:
        chapters = list(chapters or [])
        block_mode = bool(chapters) and all(
            isinstance(ch, list) and all(isinstance(b, dict) and "type" in b for b in ch)
            for ch in chapters)
        if block_mode:
            blocks_list = [list(ch) for ch in chapters]
        else:
            from .epub_engine import chapters_to_blocks
            blocks_list = chapters_to_blocks(chapters)
        if not blocks_list:
            return False
        opts = dict(options or {})
        if opts.pop("llm", False):
            try:
                from .llm_polish import polish_chapters_blocks
                blocks_list = polish_chapters_blocks(blocks_list, book_name)
            except Exception as e:
                print(f"  [EPUB] LLM 精修失败（回退未精修结果）: {e}")
        return build_epub(book_name, blocks_list, out_path, opts)
    except Exception as e:
        print(f"  [EPUB] 生成失败: {e}")
        import traceback
        traceback.print_exc()
        return False


_ENGINE_ALIASES = {"rules": "mineru", "paddlex": "mineru"}
_KNOWN_LAYOUT_ENGINES = ("mineru", "oxr", "hybrid", "vlm")


def _select_layout_engine(options: dict) -> str:
    """决定版面-内容解析引擎（未显式指定时的自适应策略）。

    优先级：
      1. ``options["layout_engine"]``（用户显式指定；``rules``/``paddlex`` 已弃用，按 mineru）；
      2. 环境变量 ``PDF2EPUB_LAYOUT_ENGINE``；
      3. 自适应：已配置 OXR（``options["oxr_api_base"]`` 或 ``OXR_API_BASE``）→ ``oxr``
         （准确但慢，失败默认回退 MinerU）；否则本地 ``mineru``（快、离线、可缓存）。

    说明：扫描版以 OXR 为主、MinerU 为备时，无需再手动传 ``--layout-engine oxr``，
    只要配置好 OXR 地址即可。
    """
    raw = str(options.get("layout_engine")
              or os.environ.get("PDF2EPUB_LAYOUT_ENGINE") or "").strip().lower()
    if raw in _ENGINE_ALIASES:
        print(f"  [PDF] layout_engine={raw} 已弃用，按 mineru 处理")
        return _ENGINE_ALIASES[raw]
    if raw in _KNOWN_LAYOUT_ENGINES:
        return raw
    if raw:
        print(f"  [PDF] 未知 layout_engine={raw!r}，按自适应策略选择")
    oxr_configured = bool(str(options.get("oxr_api_base")
                             or os.environ.get("OXR_API_BASE") or "").strip())
    return "oxr" if oxr_configured else "mineru"


def _detect_scan_ratio_pypdfium(file_path: str) -> tuple:
    """pypdfium2 版扫描判定（PyMuPDF 未安装时的回退，base 安装自带 pypdfium2）。

    判定口径与 PyMuPDF 版本一致：逐页文本层字符 <80 视为扫描页。
    """
    import pypdfium2 as pdfium

    pdf = pdfium.PdfDocument(file_path)
    try:
        n = max(len(pdf), 1)
        scanned = 0
        text_chars = 0
        for i in range(len(pdf)):
            try:
                text = pdf[i].get_textpage().get_text_range() or ""
            except Exception:  # noqa: BLE001 - 单页文本层异常按扫描页处理
                text = ""
            if len(text.strip()) < 80:
                scanned += 1
            else:
                text_chars += len(text)
        return scanned / n, text_chars
    finally:
        pdf.close()


def _detect_scan_ratio(file_path: str) -> tuple:
    """判定 PDF 是否扫描版：扫描页占比 + 文字层总量。返回 (scan_ratio, text_chars)。"""
    try:
        try:
            import pymupdf as fitz   # PyMuPDF ≥1.24：fitz 迁移到 pymupdf（无弃用警告）
        except ImportError:
            import fitz              # 旧版仍提供 fitz 别名
        doc = fitz.open(file_path)
        n = max(len(doc), 1)
        scanned = 0
        text_chars = 0
        for page in doc:
            t = page.get_text() or ""
            if len(t.strip()) < 80:
                scanned += 1
            else:
                text_chars += len(t)
        doc.close()
        return scanned / n, text_chars
    except ImportError:
        # PyMuPDF 未安装（轻量安装）：用 pypdfium2 做同样的文本层判定，
        # 保证"扫描版 + OXR"在 base 安装下仍能被正确识别，不会被误当文字版。
        return _detect_scan_ratio_pypdfium(file_path)
    except Exception as e:
        print(f"  [PDF] 扫描判定失败（按扫描版处理）: {e}")
        return 1.0, 0


def _extract_book_meta(file_path: str, book_name: str = "") -> dict:
    """从前置页 OCR 文本提取书籍元数据（ISBN / 出版社 / 副标题），供 EPUB 元数据对齐。"""
    meta = {}
    try:
        import pypdfium2 as pdfium
        from rapidocr_onnxruntime import RapidOCR
    except ImportError:
        return meta
    import numpy as np
    try:
        ocr = RapidOCR()
        pdf = pdfium.PdfDocument(file_path)
        n = min(len(pdf), 12)
        text = ""
        for i in range(n):
            try:
                bmp = pdf[i].render(scale=1.5)
                arr = np.array(bmp.to_pil().convert("RGB"))
                result, _elapse = ocr(arr)
                for li in result or []:
                    t = (li[1] or "").strip()
                    if t:
                        text += t + "\n"
            except Exception:
                continue
        pdf.close()
    except Exception:
        return meta
    m = re.search(r'ISBN\s*[:\s]*([\d\-Xx]{10,20})', text)
    if m:
        meta["isbn"] = m.group(1).strip()
    # 出版社：多种版式——“出版发行：中信出版集团股份有限公司”“中信出版社CHINACITICPRESS”
    m = re.search(r'(?:出版[社者]|发行)[:：\s]*([\u4e00-\u9fff]{2,20}(?:出版集团|出版社)[\u4e00-\u9fff]{0,10})', text)
    if not m:
        m = re.search(r'([\u4e00-\u9fff]{2,20}(?:出版社|出版集团))(?:CHINA|CITIC|[A-Z]|·)', text, re.IGNORECASE)
    if not m:
        m = re.search(r'([\u4e00-\u9fff]{2,20}出版社)[^\u4e00-\u9fffA-Za-z]', text)
    if m:
        meta["publisher"] = m.group(1).strip()
    # 版次日期（“版次：2014年11月第1版”→ 2014-11）
    m = re.search(r'版\s*次[:：\s]*(\d{4})\s*年\s*(\d{1,2})\s*月', text)
    if m:
        meta["date"] = f"{m.group(1)}-{int(m.group(2)):02d}"
    # 副标题：CIP 数据/书名页的“主书名：副标题”（“人类简史：从动物到上帝”）
    if book_name:
        bn = re.escape(book_name.strip())
        m = re.search(bn + r'\s*[:：]\s*([\u4e00-\u9fff]{2,20})', text)
        if m:
            meta["subtitle"] = m.group(1).strip()
    return meta


def _dedup_headers(blocks_list: list) -> list:
    """清理精修可能保留的页眉残留：同章内重复的 h1/h2 标题文本只保留第一个，其余降级为段落。"""
    for ch in blocks_list:
        seen = set()
        for b in ch or []:
            if b.get("type") in ("h1", "h2"):
                t = (b.get("text") or "").strip()
                if t and t in seen:
                    b["type"] = "p"  # 重复标题（页眉残留）降级为正文
                elif t:
                    seen.add(t)
    return blocks_list


# ============================================================
# 缓存版本控制：缓存键（文件头）加入文件哈希 + 管线/模型版本，避免误用旧结果。
# 以后凡是改变 OCR/版面/合并语义的代码改动，请把版本号 +1。
# ============================================================
_OCR_CACHE_VERSION = "v3"           # OCR pages.json 缓存版本
_LAYOUT_CACHE_VERSION = "v12"      # 版面 LAYOUT 缓存版本（彩色"答疑/探究"框检测：框内容独立为 blockquote）
_LAYOUT_MODEL_TAG = "PP-DocLayoutV3@r2-caps2"  # 版面模型+后处理版本标签
_calc_sha_memo = {}


def _normalize_page_order(imgs: list, caps: list) -> None:
    """给图片/图注区补齐阅读顺序 order：模型有 order 用模型的；缺失的按
    (y,x) 排在已有 order 之后，保证所有块都有可比对的数值。"""

    def _o(x):
        o = x.get("order")
        return o if isinstance(o, (int, float)) and not isinstance(o, bool) else None

    max_o = 0
    for it in list(imgs) + list(caps):
        o = _o(it)
        if o is not None:
            max_o = max(max_o, int(o))
    nxt = max_o + 1
    miss = sorted([it for it in list(imgs) + list(caps) if _o(it) is None],
                  key=lambda it: (it["y0"], it["x0"]))
    for it in miss:
        it["order"] = nxt
        nxt += 1


def _file_fingerprint(file_path: str, size: int = 0) -> str:
    """PDF 文件 SHA-256 前 16 位（进程内缓存、流式读取，大文件也快）。"""
    try:
        if file_path in _calc_sha_memo:
            return _calc_sha_memo[file_path]
        import hashlib
        h = hashlib.sha256()
        with open(file_path, "rb") as f:
            while True:
                b = f.read(1 << 20)
                if not b:
                    break
                h.update(b)
        _calc_sha_memo[file_path] = h.hexdigest()[:16]
        return _calc_sha_memo[file_path]
    except Exception:
        return f"size{size}"


def _cap_in_box(im: dict, cap: dict) -> bool:
    """图注区（cap）是否被图块（im）整体吞并（落在块内，稍许容差）。

    图7.4/7.5 这类页：PP-Doc 把「图 + 图注」混检成一大块，块内同时含
    figure_title 区。360 给的是更紧的图块（不含图注），用这个信号来
    确定该图块确实过大、应被 360 更紧的图块替换。
    """
    try:
        return (im["x0"] - 10 <= cap["x0"] and im["y0"] - 10 <= cap["y0"]
                and im["x1"] + 10 >= cap["x1"] and im["y1"] + 10 >= cap["y1"])
    except Exception:
        return False


def _apply_paddlex_layout(file_path: str, pages: list, cache_key: str = "",
                           progress_callback=None) -> list:
    """用 PP-DocLayoutV3 版面分析替换手写区域检测（images 字段）。

    - 逐页渲染 → PP-DocLayoutV3 → 区域（image/table/formula/图注/页眉...）
    - 更新 pages[i]["images"]（手写检测结果被替换）
    - 缓存 <缓存目录>/ocr/{safe}.layout.json（校验 size+页数）
    """
    try:
        from .paddlex_layout import detect_layout_page, regions_to_images, detect_layout_page_360
    except ImportError as e:
        print(f"  [版面] paddlex_layout 不可用（{e}），保留手写检测")
        return pages

    _engine = (os.environ.get("LAYOUT_ENGINE") or "").strip()  # 默认 PP-Doc（既往修复全部生效）
    _use360 = ("360" in _engine)
    # 模型标签按引擎区分，缓存头据此隔离，避免 PP-Doc 与 360 串缓存。
    _mtag = "360@jiaocai-8n" if _use360 else _LAYOUT_MODEL_TAG
    safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', cache_key or os.path.basename(file_path))
    cache_path = os.path.join(_OCR_CACHE_DIR, f"{safe}.layout.json")
    size = os.path.getsize(file_path)
    sha = _file_fingerprint(file_path, size)
    try:
        if os.path.exists(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                head = f.readline().strip()
            if head == (f"# LAYOUT {_LAYOUT_CACHE_VERSION} {_mtag} "
                        f"{sha} {size} {len(pages)}"):
                with open(cache_path, "r", encoding="utf-8") as f:
                    f.readline()
                    cached = json.load(f)
                for pg, cp in zip(pages, cached):
                    pg["images"] = cp.get("imgs", [])
                    pg["captions"] = cp.get("caps", [])
                    pg["_titles"] = cp.get("titles", [])
                    pg["_paras"] = cp.get("paras", [])
                    pg["_boxes"] = cp.get("boxes", [])
                    _normalize_page_order(pg["images"], pg["captions"])
                print(f"  [版面] 布局缓存命中（{len(pages)} 页，含图注区）")
                return pages
    except Exception:
        pass

    try:
        import pypdfium2 as pdfium
        import numpy as np
    except ImportError:
        return pages

    print("  [版面] PP-DocLayoutV3 整本版面分析（1x 渲染，约 10s/页；首次 30-60s 加载模型）...")
    pdf = pdfium.PdfDocument(file_path)
    out_pages = []
    _CAP_LABELS = {"figure_title", "table_title"}
    for i, pg in enumerate(pages):
        pno = pg.get("page", 1) - 1
        images = pg.get("images") or []
        caps = []
        try:
            bmp = pdf[pno].render(scale=1.0)
            arr = np.array(bmp.to_pil().convert("RGB"))
            # 整版彩色"答疑/探究"框检测（如"大脑如何工作"框）：2x 坐标，供 reflow 隔离。
            _boxes = _detect_callout_boxes(arr)
            for _bx in _boxes:
                _bx["x0"] *= 2.0; _bx["y0"] *= 2.0
                _bx["x1"] *= 2.0; _bx["y1"] *= 2.0
            # 引擎（默认 360，含区域阅读顺序；失败在 detect_layout_page 内回落 PP-Doc）。
            regions = detect_layout_page(arr, scale=1.0, engine=_engine)
            images = regions_to_images(regions)
            # 1x 坐标 → 2x 坐标系（与 OCR lines 一致）
            for im in images:
                im["x0"] *= 2.0
                im["y0"] *= 2.0
                im["x1"] *= 2.0
                im["y1"] *= 2.0
            for r in regions:
                if r.get("label") in _CAP_LABELS:
                    caps.append({"x0": r["x0"] * 2.0, "y0": r["y0"] * 2.0,
                                 "x1": r["x1"] * 2.0, "y1": r["y1"] * 2.0,
                                 "label": r["label"],
                                 "order": r.get("order")})
        except Exception as e:
            print(f"  [版面] 第{pno + 1}页失败: {e}")
        _normalize_page_order(images, caps)
        pg["images"] = images
        pg["captions"] = caps
        # 混合：图用 PP-Doc（保图注/完整），另跑一次 360 收集**标题区/段落区**供
        # 标题层级与栏界。注意 label 是 _360_TO_LABEL 映射后的管线标签：
        #   chapter title→doc_title、section/other/subsection title→paragraph_title、
        #   headline→headline、subhead→subhead；正文段落 paragraph（cls=1）→text。
        _titles = []
        _paras = []
        try:
            _r360 = detect_layout_page_360(arr, scale=1.0)
            _TITLE_CLS = {"doc_title", "headline", "paragraph_title", "subhead"}
            for _r in _r360:
                _o = _r.get("order")
                if _r.get("label") in _TITLE_CLS:
                    _titles.append({"label": _r["label"], "order": _o,
                                    "x0": _r["x0"] * 2.0, "y0": _r["y0"] * 2.0,
                                    "x1": _r["x1"] * 2.0, "y1": _r["y1"] * 2.0})
                elif _r.get("_cls") == 1:  # 360 原生 paragraph（正文段落）
                    _paras.append({"order": _o,
                                   "x0": _r["x0"] * 2.0, "y0": _r["y0"] * 2.0,
                                   "x1": _r["x1"] * 2.0, "y1": _r["y1"] * 2.0})
            # 360 亦检出 image/table 区域：既补 PP-Doc 漏检整图（图7.2），也用于
            # 修正 PP-Doc 过粗的图块（把"图+图注"混检成一大块，如 图7.4/7.5 页）。
            _imgs360 = [r for r in _r360 if r.get("label") in ("image", "table")
                        and (r["x1"] - r["x0"]) > 150 and (r["y1"] - r["y0"]) > 150]
            if _imgs360:
                def _ov(a, b):
                    ox = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
                    oy = min(a["y1"], b["y1"]) - max(a["y0"], b["y0"])
                    if ox <= 0 or oy <= 0:
                        return 0.0
                    return ox * oy / (min((a["x1"] - a["x0"]) * (a["y1"] - a["y0"]),
                                          (b["x1"] - b["x0"]) * (b["y1"] - b["y0"])) or 1.0)

                def _area(x):
                    return max(x["x1"] - x["x0"], 0) * max(x["y1"] - x["y0"], 0)

                for r in _imgs360:
                    cand = {"x0": r["x0"] * 2.0, "y0": r["y0"] * 2.0,
                            "x1": r["x1"] * 2.0, "y1": r["y1"] * 2.0,
                            "kind": "img", "score": r.get("score", 0),
                            "order": r.get("order")}
                    replaced = False
                    # 若 360 图块是某 PP-Doc 图块的"紧密子集"，说明 PP-Doc 把
                    # 图+图注/正文混检成一大块，用 360 更紧的图块替换。
                    # 触发条件：PP-Doc 块吞掉了图注区（caps 完全落在块内）→ 强信号，
                    # 用于 图7.4/7.5 这类"图+图注混检"页；或 PP-Doc 块明显更大（>1.7x）。
                    for j, im in enumerate(images):
                        _swallow_cap = any(_cap_in_box(im, c) for c in caps) if caps else False
                        if (_ov(cand, im) >= 0.85
                                and im["x0"] <= cand["x0"] + 10 and im["y0"] <= cand["y0"] + 10
                                and im["x1"] >= cand["x1"] - 10 and im["y1"] >= cand["y1"] - 10
                                and (_area(im) > _area(cand) * 1.7 or _swallow_cap)):
                            images[j] = cand
                            replaced = True
                            break
                    if not replaced and all(_ov(cand, im) < 0.5 for im in images):
                        images.append(cand)
        except Exception as _e:
            _titles = []
            _paras = []
        pg["_titles"] = _titles
        pg["_paras"] = _paras
        pg["_boxes"] = _boxes
        out_pages.append({"imgs": images, "caps": caps, "titles": _titles,
                          "paras": _paras, "boxes": _boxes})
        if (i + 1) % 20 == 0:
            if progress_callback:
                try:
                    progress_callback("layout", i + 1, len(pages), f"版面分析 {i+1}/{len(pages)} 页")
                except Exception:
                    pass
    pdf.close()

    try:
        os.makedirs(_OCR_CACHE_DIR, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            f.write(f"# LAYOUT {_LAYOUT_CACHE_VERSION} {_mtag} "
                    f"{sha} {size} {len(pages)}\n")
            json.dump(out_pages, f, ensure_ascii=False)
        print(f"  [版面] 布局已缓存（含图注区）: {cache_path}")
    except Exception as e:
        print(f"  [版面] 缓存写入失败: {e}")
    return pages


def _filter_annotation_lines(lines, imgs):
    """去掉落在图像框内、属于图内标注的短行（图内文字由图像承载，不重复输出正文）。

    解决像 图7.2/7.3 这类图：PP-Doc 漏检整图时，其图内标注（"肌肉纤维/股四头肌/
    来自于中枢神经系统的α运动神经元轴突"等）会被 OCR 成行、误当正文输出。这里把
    中心落在图像框内、且无句号、短小、非真标题的行过滤掉，避免混进正文。
    """
    if not imgs or not lines:
        return lines
    try:
        from .epub_engine import _is_heading_line
    except Exception:
        return lines
    boxes = [(float(i['x0']), float(i['y0']), float(i['x1']), float(i['y1']))
             for i in imgs if i.get('x0') is not None]
    if not boxes:
        return lines

    def _in(l):
        cx = (l['x0'] + l['x1']) / 2
        cy = (l['y0'] + l['y1']) / 2
        return any(b[0] <= cx <= b[2] and b[1] <= cy <= b[3] for b in boxes)

    out = []
    for l in lines:
        t = (l.get('t') or '').strip()
        if not t:
            out.append(l)
            continue
        if (_in(l) and len(t) <= 20 and not t.endswith(('。', '！', '？', '；', '.', ','))
                and not _is_heading_line(t)):
            continue  # 图内标注，由图像承载
        out.append(l)
    return out


def _detect_callout_boxes(arr):
    """检测整版彩色"答疑/探究"框（装饰底色/边框，如"大脑如何工作"框）。

    扫描书里这类框是实心彩色区域（浅绿/浅灰底、红标题横条），与纯白页底
    明显不同。方法：按行统计"非近白"像素占比（正文页几乎全白，仅文字/图处
    非白），框内因有整面底色所以整行大部分非白；取连续的非白行带（容差跳过
    文字行/嵌图），带宽足够且水平覆盖全版即判为框。返回 1x 坐标块列表
    [{'x0','y0','x1','y1'}]；无框返回 []。
    """
    h, w, _ = arr.shape
    r = arr[:, :, 0].astype(int); g = arr[:, :, 1].astype(int); b = arr[:, :, 2].astype(int)
    lum = (0.299 * r + 0.587 * g + 0.114 * b)
    sat = np.maximum(np.maximum(r, g), b) - np.minimum(np.minimum(r, g), b)
    nonwhite = (lum < 240) | (sat > 15)
    frac = nonwhite.sum(axis=1) / w
    k = 7
    fr = np.convolve(frac, np.ones(k) / k, mode='same')
    on = fr > 0.60
    bands = []
    s = None; last = None
    for i in range(h):
        if on[i]:
            if s is None:
                s = i
            last = i
        else:
            if s is not None and i - last > 60:
                if last - s > 120:
                    bands.append((s, last))
                s = None; last = None
    if s is not None and last - s > 120:
        bands.append((s, last))
    out = []
    for (y0, y1) in bands:
        # 水平覆盖：框内容几乎贯穿全宽（排除正文页的偶然大块图）。
        seg = nonwhite[y0:y1 + 1]
        xs = np.where(seg.sum(axis=0) > 0)[0]
        if len(xs) == 0:
            continue
        x0, x1 = int(xs.min()), int(xs.max())
        if (x1 - x0) >= w * 0.55 and (y1 - y0) >= 250:
            out.append({'x0': x0, 'y0': y0, 'x1': x1, 'y1': y1})
    return out


def _detect_cross_spread_pairs(pages, file_path):
    """给 pages 标注原书页码/左右（book_pages），并检测相邻展开页对是否跨页。

    返回 {左页索引: {'right': 右页索引, 'y0': 跨页带宽(2x)}}；无跨页时返回 {}。
    """
    try:
        from .book_pages import annotate_book_page_sides
        from .cross_spread import detect_cross_spread
        import pypdfium2 as pdfium
    except Exception as e:
        print(f"  [版面] 跨页检测不可用（{e}），跳过")
        return {}
    annotate_book_page_sides(pages, infer_gaps=True)
    try:
        pdf = pdfium.PdfDocument(file_path)
        for pg in pages:
            pno = pg.get('page', 1) - 1
            try:
                arr = np.array(pdf[pno].render(scale=1.0).to_pil().convert('RGB'))
                pg['_gray_bands'] = _page_gray_bands(arr)
                pg['_gray_w'] = float(arr.shape[1])  # 灰度带所在渲染页的 1x 页宽
            except Exception:
                pg['_gray_bands'] = []
                pg['_gray_w'] = float(pg.get('w') or 1655)
        pdf.close()
    except Exception as e:
        print(f"  [版面] 跨页灰度渲染失败（{e}），跳过跨页检测")
        return {}
    cross_left = {}
    for i in range(len(pages) - 1):
        a, b = pages[i], pages[i + 1]
        sa, sb = a.get('side'), b.get('side')
        if sa in ('left', 'right') and sb in ('left', 'right') and sa != sb:
            la = a if sa == 'left' else b
            ra = b if sa == 'left' else a
            w = float(la.get('_gray_w') or la.get('w') or 1655)
            crossed, y0, _y1 = detect_cross_spread(la.get('_gray_bands') or [],
                                                   ra.get('_gray_bands') or [], w)
            if crossed:
                left_i = i if sa == 'left' else i + 1
                right_i = i if sa == 'right' else i + 1
                cross_left[left_i] = {'right': right_i, 'y0': y0 * 2.0}
    return cross_left


def build_book_epub(file_path: str, out_path: str, book_name: str = "",
                    options: dict = None, progress_callback=None) -> bool:
    """整本 PDF → 高质量 EPUB（自动识别文字版/扫描版并选择重建路径）。

    文字版：parse_pdf_chapters（书签/标题模式拆章）→ 文本模式重排 → EPUB。
    扫描版：富文本 OCR（pypdfium2 渲染 + RapidOCR，**保留行坐标**）→
            坐标级版面重建（分栏/页眉页脚/首行缩进）→ 按章标题拆章 → EPUB。

    options:
        llm: 启用 DeepSeek 精修
        split_chars: 大章拆分阈值
        author / language / description / identifier
        force_ocr: 强制走 OCR 路径（文字版也 OCR）
    """
    options = dict(options or {})
    _t_start = time.time()
    _engine_fallback = False
    def _emit(stage, current, total, message=""):
        if progress_callback:
            try:
                progress_callback(stage, current, total, message)
            except Exception:
                pass
    book_name = book_name or os.path.splitext(os.path.basename(file_path))[0]
    # 元数据对齐：自动从 PDF 前置页提取 ISBN/出版社/副标题（用户显式传入优先）
    _emit("meta", 0, 1, "提取元数据")
    if (not options.get("isbn") or not options.get("publisher")
            or not options.get("date") or not options.get("subtitle")):
        auto_meta = _extract_book_meta(file_path, book_name=book_name)
        options.setdefault("isbn", auto_meta.get("isbn", ""))
        options.setdefault("publisher", auto_meta.get("publisher", ""))
        options.setdefault("date", auto_meta.get("date", ""))
        options.setdefault("subtitle", auto_meta.get("subtitle", ""))
    _emit("cover", 0, 1, "提取封面")
    # 封面：扫描版 PDF 第 1 页即为封面，渲染保存供 EPUB 封面使用
    if not options.get("cover"):
        safe_name = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', book_name or "book")
        cover_path = os.path.join(_OCR_CACHE_DIR, f"{safe_name}.cover.jpeg")
        try:
            import pypdfium2 as pdfium
            import numpy as np
            pdf = pdfium.PdfDocument(file_path)
            bmp = pdf[0].render(scale=1.5)
            pil = bmp.to_pil().convert("RGB")
            os.makedirs(_OCR_CACHE_DIR, exist_ok=True)
            pil.save(cover_path, "JPEG", quality=90)
            options["cover"] = cover_path
            pdf.close()
            print(f"  [封面] 已提取: {cover_path}")
        except Exception as e:
            print(f"  [封面] 提取失败（跳过）: {e}")
    from .epub_engine import (clean_chapter_text, merge_across_pages,
                             reflow_rich_page, split_blocks_into_chapters,
                             chapters_to_blocks, _typical_line_len,
                             split_reference_blocks)
    from .epub_builder import build_epub as _build

    force_ocr = options.pop("force_ocr", False)
    ocr_engine = options.pop("ocr_engine", "")  # "" | rapidocr | hunyuan | deepseek
    try:
        scan_ratio, text_chars = _detect_scan_ratio(file_path)
    except Exception as e:  # noqa: BLE001
        # 判定不了的时候不要臆断成"扫描版"（缺 PyMuPDF 会让整库 PDF 都被推去 OCR）；
        # 退到文字版路径，由后续提取结果自己说话。
        print(f"  [PDF] 扫描版判定不可用（{e}）→ 按文字版处理")
        scan_ratio, text_chars = 0.0, 0
    use_ocr = force_ocr or (scan_ratio > 0.5 and text_chars < 50000)

    blocks_list = []
    # 版面-内容提取引擎（显式指定时尊重用户选择；否则自适应）：
    #   oxr     = OXR API 后端（配置了 OXR_API_BASE / oxr_api_base 时的默认：准确但慢，
    #             失败默认回退 MinerU，可用 oxr_fallback=False 关闭）
    #   mineru  = 本地 MinerU（未配置 OXR 时的默认：快/免费/可缓存）
    #   hybrid  = MinerU 全本 + 每页完整性质量门 + 不完整页单独 VLM 重做（成本/质量最优）
    #   vlm     = 全本 VLM 混合（DeepSeek-VL 结构 + MinerU 裁图，质量最高但慢/贵）
    #
    # 重要：文字版 PDF 默认**不跑版面引擎**（直接走原生文本提取）。
    # 旧行为对文字版也无条件启动 MinerU/OXR：既慢（模型+OCR 几分钟到几十分钟），
    # 又可能用 OCR 结果覆盖干净的文本层。需要引擎时显式 --layout-engine 即可。
    _engine_explicit = bool(str(options.get("layout_engine") or "").strip()
                            or str(os.environ.get("PDF2EPUB_LAYOUT_ENGINE") or "").strip())
    _run_engine = bool(use_ocr or _engine_explicit)
    _engine = _select_layout_engine(options) if _run_engine else "text"
    if _run_engine:
        print(f"  [PDF] 版面解析引擎：{_engine}")
    else:
        print("  [PDF] 文字版 PDF：跳过版面引擎，直接走原生文本提取"
              "（需要引擎可显式传 --layout-engine）")

    # 预检：扫描版 + 本地 MinerU 缺失时尽早给出可操作提示（避免跑一段再以"无结果"失败）
    if _run_engine and use_ocr and _engine in ("mineru", "hybrid", "vlm") \
            and not options.get("mineru_api_url"):
        try:
            from .mineru_engine import mineru_available
            if not mineru_available():
                print("  [PDF] 未找到可用的 MinerU（扫描版需要版面引擎，且输出必须有文本层），已提前停止。")
                print("        推荐方案（按优先级）：")
                print("        1) OXR 远程后端（保留文本层、质量高、无需本地算力/GPU）：")
                print("           设置 OXR_API_BASE 后重跑；获取方式见")
                print("           https://docs.somark.cn/en/open-source-tools/oxr#oxr-free-api")
                print("        2) 本地 MinerU：安装后设置 MINERU_VENV（见 docs/ENGINES.md）")
                print("        3) 远程 MinerU：--mineru-api-url <url>")
                print("        运行 `pdf2epub doctor` 可查看本机环境与建议。")
                return False
        except Exception:  # noqa: BLE001 - 预检失败不阻断正常流程
            pass

    if _engine == "text":
        pass  # 文字版：交给下文 parse_pdf_chapters
    elif _engine == "hybrid":
        print("  [PDF] 使用级联引擎（MinerU + 完整性质量门 + 定向 VLM）...")
        try:
            from .vlm_engine import hybrid_to_blocks
            blocks_list = hybrid_to_blocks(file_path, options, progress_callback=_emit)
        except Exception as _me:
            print(f"  [PDF] Hybrid 提取失败（{_me}）")
            blocks_list = []
        if blocks_list:
            print(f"  [PDF] Hybrid 重建拆出 {len(blocks_list)} 个章节")
    elif _engine == "vlm":
        print("  [PDF] 使用 VLM 混合版面-内容提取（layout_engine=vlm）...")
        try:
            from .vlm_engine import vlm_to_blocks
            blocks_list = vlm_to_blocks(file_path, options, progress_callback=_emit)
        except Exception as _me:
            print(f"  [PDF] VLM 提取失败（{_me}）")
            blocks_list = []
        if blocks_list:
            print(f"  [PDF] VLM 重建拆出 {len(blocks_list)} 个章节")
    elif _engine == "oxr":
        # OXR API 后端（配置了 OXR 地址时的主路线：准确但慢）。
        # 通过 SoMark OXR 异步 HTTP API 解析后复用同一套章节归组/EPUB 组装。
        # 失败处理：清晰日志 + 默认回退 MinerU 引擎（oxr_fallback=False 可改为快速失败）。
        print("  [PDF] 使用 OXR API 解析后端（主路线；失败默认回退 MinerU）...")
        try:
            from .oxr_ocr import oxr_to_blocks
            blocks_list = oxr_to_blocks(file_path, options, progress_callback=_emit)
        except Exception as _oe:
            print(f"  [PDF] OXR 解析失败（{_oe}）")
            blocks_list = []
        if blocks_list:
            print(f"  [PDF] OXR 重建拆出 {len(blocks_list)} 个章节")
        elif options.get("oxr_fallback", True):
            _engine_fallback = True
            print("  [PDF] OXR 无结果 → 回退 MinerU 引擎（备选）"
                  "（可用 oxr_fallback=False 关闭回退）...")
            try:
                from .mineru_engine import mineru_to_blocks
                blocks_list = mineru_to_blocks(file_path, options, progress_callback=_emit)
            except Exception as _me:
                print(f"  [PDF] 回退 MinerU 也失败（{_me}）")
                blocks_list = []
            if blocks_list:
                print(f"  [PDF] 回退 MinerU 重建拆出 {len(blocks_list)} 个章节")
    else:
        # 单一引擎收敛：只支持 MinerU。旧 PP-DocLayoutV3 + 手写坐标重排整条链路已弃用
        # （bug 汤，见历程文档），失败快速暴露，绝不落入手写重排。
        options["layout_engine"] = "mineru"
        print("  [PDF] 使用 MinerU 版面-内容提取（layout_engine=mineru）...")
        try:
            from .mineru_engine import mineru_to_blocks
            blocks_list = mineru_to_blocks(file_path, options, progress_callback=_emit)
        except Exception as _me:
            print(f"  [PDF] MinerU 提取失败（{_me}）")
            blocks_list = []
        if blocks_list:
            print(f"  [PDF] MinerU 重建拆出 {len(blocks_list)} 个章节")
        # MinerU 已产出块：跳过后续坐标 OCR / 裁剪管线，直接进入章节清洗与 EPUB 组装。
    if not blocks_list and use_ocr and ocr_engine in ("hunyuan", "deepseek"):
        # 视觉 LLM 通道：结构化 Markdown → 块（版面/表格/栏外注质量最高）
        #   hunyuan：本地模型或自建 vLLM；deepseek：官方 V4-Flash-Vision-Exp API（零安装）
        print(f"  [PDF] 扫描版（扫描页 {scan_ratio:.0%}），"
              f"使用 {'DeepSeek 视觉模型' if ocr_engine == 'deepseek' else 'HunyuanOCR'} 结构化重建...")
        try:
            from .hunyuan_ocr import (ocr_pdf_to_markdown_pages,
                                     markdown_pages_to_blocks)
            opts = dict(options)
            # 注意：ocr_engine 只是"通道选择"（hunyuan/deepseek），hunyuan_ocr 真正认的是
            # mode（api/local/mock/deepseek）。显式传入的 mode（如 CLI --hunyuan-mode api）
            # 优先级更高，否则会被覆盖成 "hunyuan" 这种未知模式而静默失败。
            opts["mode"] = opts.get("mode") or (
                "deepseek" if ocr_engine == "deepseek" else "api")
            md_pages = ocr_pdf_to_markdown_pages(
                file_path, cache_key=os.path.basename(file_path), opts=opts)
            if md_pages:
                all_blocks = markdown_pages_to_blocks(md_pages)
                blocks_list = split_blocks_into_chapters(all_blocks)
                print(f"  [PDF] 视觉 OCR 重建拆出 {len(blocks_list)} 个章节")
        except Exception as e:
            print(f"  [PDF] 视觉 OCR 失败（{e}），回退 RapidOCR 通道...")
            ocr_engine = "rapidocr"
        if not blocks_list and ocr_engine in ("hunyuan", "deepseek"):
            ocr_engine = "rapidocr"

    # 若 MinerU / 视觉 OCR 已产出块（blocks_list 非空），跳过后续坐标 OCR / 文字层重建，
    # 直接进入章节清洗与 EPUB 组装。否则按扫描/文字版走对应通道。
    if blocks_list:
        pass
    elif use_ocr:
        # 单一引擎收敛：扫描版只走 MinerU（或显式视觉 LLM 通道）。MinerU 已失败且非视觉
        # LLM 时，不再回退到手写坐标重排/PP-Doc 混合（bug 汤，已整体移除），直接快速失败——
        # 避免在扫描书上用 parse_pdf_chapters 卡死或产出损坏内容。
        print("  [PDF] 无 MinerU 结果且非视觉 LLM 通道：扫描版不再回退到手写坐标重排（已弃用）。")
        return False
    else:
        print(f"  [PDF] 文字版（扫描页 {scan_ratio:.0%}，文字层 {text_chars} 字符），"
              f"书签/标题拆章 + 文本重排...")
        chapters = parse_pdf_chapters(file_path, cache_key=os.path.basename(file_path))
        blocks_list = chapters_to_blocks(chapters)

    if not blocks_list:
        print("  [EPUB] 无有效章节内容，导出失败")
        return False

    if options.pop("llm", False):
        try:
            from .llm_polish import polish_chapters_blocks
            blocks_list = polish_chapters_blocks(blocks_list, book_name)
        except Exception as e:
            print(f"  [EPUB] LLM 精修失败（回退未精修结果）: {e}")

    blocks_list = _dedup_headers(blocks_list)

    # ---- 参考文献完整提取并作为独立章节附加（默认开启，可 options["include_refs"]=False 关闭）----
    if options.pop("include_refs", True):
        # 仅部分页转换（试跑/分卷/只看前几页）时不做参考文献提取：
        # 参考文献在书末，不在转换范围内；且整本 OCR 尾部会白耗时、可能误加空章。
        _partial = (int(options.get("max_pages") or 0) > 0)
        if "page_start" in options or "page_end" in options:
            _partial = True
        if _partial:
            print("  [EPUB] 仅转换部分页，跳过参考文献提取")
        else:
            try:
                refs = parse_pdf_references(file_path, cache_key=os.path.basename(file_path))
                ref_texts = [t.strip() for t in refs.values() if t and t.strip()]
                if ref_texts:
                    # 去掉已有的空“参考文献”章（reflow 常产出仅一个 h 标题的空章），
                    # 用完整条目章取代，避免空章与满章重复。
                    blocks_list = [
                        ch for ch in blocks_list
                        if not (ch and ch[0].get("type") in ("h1", "h2")
                                and (ch[0].get("text") or "").strip() == "参考文献")
                    ]
                    ref_chapter = [{"type": "h1", "text": "参考文献"}] + [
                        {"type": "p", "text": t} for t in ref_texts]
                    blocks_list.append(ref_chapter)
                    print(f"  [EPUB] 已附加参考文献章节：{len(ref_texts)} 条")
            except Exception as e:
                print(f"  [EPUB] 参考文献提取失败（跳过）: {e}")

    _emit("build", 0, 1, "构建 EPUB")
    ok = _build(book_name, blocks_list, out_path, options)
    # ---- 章节归档：便于 `pdf2epub inspect` 查看、`--from-chapters-json` 秒级重建 ----
    if ok and options.get("save_chapters", True) is not False:
        try:
            save_chapters_archive(file_path, blocks_list)
        except Exception as _se:  # noqa: BLE001 - 归档失败不影响 EPUB
            print(f"  [原文] 章节归档失败（跳过）: {_se}")
    # ---- 质量报告 + 可选 strict 门禁 ----
    if ok and options.get("report", True) is not False:
        try:
            from .quality import (build_conversion_report, format_summary,
                                  report_path_for, write_report)
            report = build_conversion_report(file_path, out_path, conversion={
                "engine": _engine,
                "engine_fallback": _engine_fallback,
                "scan_ratio": round(float(scan_ratio or 0.0), 3),
                "text_chars": int(text_chars or 0),
                "chapters": len(blocks_list or []),
                "elapsed_s": round(time.time() - _t_start, 1),
                "layout_engine_option": options.get("layout_engine") or "auto",
            })
            rp = options.get("report_path") or report_path_for(out_path)
            write_report(rp, report)
            print(format_summary(report, rp))
            if options.get("strict") and report.get("status") != "ok":
                print("  [质量门禁] strict 模式：报告存在错误/警告，转换判定失败"
                      "（EPUB 已保留，便于查看报告）")
                ok = False
        except Exception as _qe:  # noqa: BLE001 - 报告失败不影响已生成的 EPUB
            print(f"  [质量报告] 生成失败（跳过）: {_qe}")
    _emit("done" if ok else "error", 1, 1, "转换完成" if ok else "构建失败")
    return ok


def _ocr_tail_adaptive(file_path: str, chunk: int = 30, max_chunks: int = 6,
                       cache_key: str = "") -> str:
    """从书末分块向前 OCR，自适应覆盖**整个**参考文献章节（含 A 段起始）。

    策略：
    1. 每块只 OCR 边界页（低分辨率）探测该页是否还有参考文献；
       有 → 继续向前扩展；无 → 参考文献起始已在该块内，全量 OCR 该块后结束。
    2. 已有文字层的页（如背面目录）直接用 pdfplumber 文本，避免无谓 OCR。
    3. cache_key 非空时按"原文件名"缓存 OCR 结果（<缓存目录>/ocr/），
       重复上传同一本书秒回（缓存以文件大小+页数校验）。

    返回按页序拼接的文本。
    """
    try:
        import pypdfium2 as pdfium
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as e:
        print(f"  [OCR] 缺少依赖，请安装 pypdfium2 rapidocr_onnxruntime: {e}")
        return ""

    try:
        import pdfplumber
        with pdfplumber.open(file_path) as ppdf:
            n = len(ppdf.pages)
            text_by_page = {}
            for i in range(n):
                t = ppdf.pages[i].extract_text() or ""
                if len(t.strip()) >= 50:
                    text_by_page[i] = t
    except Exception:
        return ""
    if n == 0:
        return ""

    # ---- 缓存（key=原文件名，校验 size+pages） ----
    size = os.path.getsize(file_path)
    cache_path = None
    if cache_key:
        safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', cache_key)
        cache_path = os.path.join(_OCR_CACHE_DIR, f"{safe}.txt")
        try:
            if os.path.exists(cache_path):
                with open(cache_path, "r", encoding="utf-8") as f:
                    head = f.readline().strip()
                if head == f"# OCR {size} {n}":
                    with open(cache_path, "r", encoding="utf-8") as f:
                        f.readline()
                        cached = f.read()
                    print(f"  [OCR] 命中缓存（{len(cached)} 字，{safe}）")
                    return cached
        except Exception:
            pass

    try:
        ocr = RapidOCR()
        pdf = pdfium.PdfDocument(file_path)

        def _ocr_one(i, scale):
            if i in text_by_page:
                return text_by_page[i]
            bmp = pdf[i].render(scale=scale)
            arr = np.array(bmp.to_pil().convert("RGB"))
            return _ocr_page_to_text(ocr, arr)

        # ---- 1) 向前探测，定位参考文献起始页 ----
        start = n
        probed = set()
        for _ in range(max_chunks):
            if start <= 0:
                break
            probe = max(0, start - chunk)
            if probe in probed:
                break
            probed.add(probe)
            try:
                pt = _ocr_one(probe, 1.4)
            except Exception:
                pt = ""
            print(f"  [OCR] 探测第{probe+1}页: {'有文献' if _ocr_page_has_refs(pt) else '无文献'}")
            if _ocr_page_has_refs(pt):
                start = probe
            else:
                start = probe  # 起始位于该块内，全量 OCR 该块即可覆盖
                break

        # ---- 2) 全量 OCR [start, n) ----
        texts = []
        for i in range(start, n):
            if i in text_by_page:
                texts.append(text_by_page[i])
                continue
            try:
                pt = _ocr_one(i, 2.0)
            except Exception as e:
                pt = ""
                print(f"  [OCR] 第{i+1}页失败: {e}")
            texts.append(pt)
            if pt:
                print(f"  [OCR] 第{i+1}页识别 {len(pt)} 字")
        pdf.close()
        ocr_text = "\n".join(texts)

        if cache_path and ocr_text:
            try:
                os.makedirs(_OCR_CACHE_DIR, exist_ok=True)
                with open(cache_path, "w", encoding="utf-8") as f:
                    f.write(f"# OCR {size} {n}\n{ocr_text}")
                print(f"  [OCR] 已缓存: {cache_path}")
            except Exception as e:
                print(f"  [OCR] 缓存写入失败: {e}")
        return ocr_text
    except Exception as e:
        print(f"  [OCR] 尾页识别失败: {e}")
        return ""


def _ocr_full_book(file_path: str, cache_key: str = "", scale: float = 2.0) -> str:
    """扫描版**整本** OCR（pypdfium2 渲染 + RapidOCR），供拆解/章节重建使用。

    - 逐页渲染 OCR，页间以 "===PAGE:n===" 哨兵行分隔（供按页分批回退）；
    - 已有文字层的页（≥50 字符）直接复用文本不 OCR；
    - cache_key 传原文件名时按 size+页数缓存（<缓存目录>/ocr/{safe}.full.txt），
      整本 OCR 一次性、重复上传同一本书秒回。

    **缓存必须排在依赖 import 之前**（2026-10-01 修）：原先 `import pypdfium2 /
    rapidocr_onnxruntime` 在最前面，缺任一依赖就直接 return ""，**连已缓存的 OCR 全文
    都不看**。于是"这台机器没装 OCR 依赖"会让一本早就 OCR 好的书彻底无法重新处理
    （报"整本 OCR 无有效文本"），缓存等于白存 —— 实测《心智的构建》就是这样：
    217,587 字的 OCR 全文明明躺在 `<缓存目录>/ocr/*.full.txt` 里。
    现在只有**缓存未命中**才需要 OCR 依赖。
    """
    try:
        import pdfplumber
        with pdfplumber.open(file_path) as ppdf:
            n = len(ppdf.pages)
            text_by_page = {}
            for i in range(n):
                t = ppdf.pages[i].extract_text() or ""
                if len(t.strip()) >= 50:
                    text_by_page[i] = t
    except Exception:
        return ""
    if n == 0:
        return ""

    # ---- 缓存（key=原文件名，校验 size+pages）----
    size = os.path.getsize(file_path)
    cache_path = None
    if cache_key:
        safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', cache_key)
        cache_path = os.path.join(_OCR_CACHE_DIR, f"{safe}.full.txt")
        try:
            if os.path.exists(cache_path):
                with open(cache_path, "r", encoding="utf-8") as f:
                    head = f.readline().strip()
                if head == f"# OCRFULL {size} {n}":
                    with open(cache_path, "r", encoding="utf-8") as f:
                        f.readline()
                        cached = f.read()
                    print(f"  [OCR] 整本命中缓存（{len(cached)} 字，{safe}）")
                    return cached
        except Exception:
            pass

    # ---- 缓存未命中：这时才需要 OCR 依赖 ----
    try:
        import pypdfium2 as pdfium
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as e:
        print(f"  [OCR] 缺少依赖，请安装 pypdfium2 rapidocr_onnxruntime: {e}")
        return ""

    try:
        ocr = RapidOCR()
        pdf = pdfium.PdfDocument(file_path)
        texts = []
        for i in range(n):
            if i in text_by_page:
                texts.append(text_by_page[i])
                continue
            try:
                bmp = pdf[i].render(scale=scale)
                arr = np.array(bmp.to_pil().convert("RGB"))
                pt = _ocr_page_to_text(ocr, arr)
            except Exception as e:
                pt = ""
                print(f"  [OCR] 第{i + 1}页失败: {e}")
            texts.append(pt)
            if pt and (i + 1) % 10 == 0:
                print(f"  [OCR] 整本进度: {i + 1}/{n} 页")
        pdf.close()
        ocr_text = "\n".join(
            f"===PAGE:{i + 1}===\n{t}" for i, t in enumerate(texts)
        )

        if cache_path and ocr_text:
            try:
                os.makedirs(_OCR_CACHE_DIR, exist_ok=True)
                with open(cache_path, "w", encoding="utf-8") as f:
                    f.write(f"# OCRFULL {size} {n}\n{ocr_text}")
                print(f"  [OCR] 整本已缓存: {cache_path}")
            except Exception as e:
                print(f"  [OCR] 缓存写入失败: {e}")
        return ocr_text
    except Exception as e:
        print(f"  [OCR] 整本识别失败: {e}")
        return ""


def _detect_image_regions(arr, text_boxes, page_w, page_h,
                          min_area_ratio: float = 0.015) -> list:
    """基于“无文字覆盖的大块区域”检测插图（扫描页图文混排）。

    arr: 页面 RGB 数组（仅取尺寸）；text_boxes: [(x0,y0,x1,y1)]（渲染像素坐标）
    返回 [{"x0","y0","x1","y1"}]（与文字框同坐标体系）。
    """
    h, w = arr.shape[:2]
    cell = 20
    gw, gh = max(w // cell, 1), max(h // cell, 1)
    grid = [[False] * gw for _ in range(gh)]
    for (x0, y0, x1, y1) in text_boxes:
        c0, r0 = max(int(x0) // cell, 0), max(int(y0) // cell, 0)
        c1, r1 = min(int(x1) // cell, gw - 1), min(int(y1) // cell, gh - 1)
        for r in range(r0, r1 + 1):
            row = grid[r]
            for c in range(c0, c1 + 1):
                row[c] = True

    # 逐行空白 run → 纵向合并为区域
    # 规则：**文字行切断连通**（有文字的网格行，其上的空白不延续/不开区域，
    # 避免行间距空白把整页连成一片）；空行才允许区域延续。
    active = []  # [c0, c1, r_top]
    regions = []
    for r in range(gh):
        row = grid[r]
        has_text = any(row)
        if has_text:
            for a in active:
                regions.append((a[0], a[1], a[2], r - 1))
            active = []
            continue
        runs = []
        c = 0
        while c < gw:
            if not row[c]:
                c0 = c
                while c < gw and not row[c]:
                    c += 1
                runs.append((c0, c - 1))
            else:
                c += 1
        still = []
        for a in active:
            if any(c0 <= a[1] and c1 >= a[0] for (c0, c1) in runs):
                still.append(a)
            else:
                regions.append((a[0], a[1], a[2], r - 1))
        for (c0, c1) in runs:
            if not any(c0 <= a[1] and c1 >= a[0] for a in still):
                still.append([c0, c1, r])
        active = still
    for a in active:
        regions.append((a[0], a[1], a[2], gh - 1))

    out = []
    for (c0, c1, r0, r1) in regions:
        x0, y0 = c0 * cell, r0 * cell
        x1 = min((c1 + 1) * cell, w)
        y1 = min((r1 + 1) * cell, h)
        rw = x1 - x0
        rh = y1 - y0
        area = rw * rh
        if area < page_w * page_h * min_area_ratio:
            continue
        # 横向分隔线/装饰线（高瘦或矮宽）→ 忽略
        if rh < page_h * 0.025 and rw > page_w * 0.5:
            continue
        if rw < page_w * 0.08 or rh < page_h * 0.06:
            continue
        # 完全落在页眉/页脚带 → 忽略
        if y1 < page_h * 0.06 or y0 > page_h * 0.94:
            continue
        # 双栏中缝窄空白（高瘦条）→ 忽略
        if rw < page_w * 0.12 and rh > page_h * 0.5:
            continue
        # 内容检查：插图区域应有非白像素（照片/图画），纯白空白（段落间距/页边距）剔除
        sub = arr[max(int(y0), 0):min(int(y1), h), max(int(x0), 0):min(int(x1), w)]
        dark_ratio = 0.0
        if sub.size:
            gray = sub.mean(axis=2) if sub.ndim == 3 else sub
            dark_ratio = float((gray < 200).mean())
            if dark_ratio < 0.02:
                continue
        # 横幅装饰线/花纹分隔（全页宽、很矮、暗像素少）→ 忽略
        if rh < page_h * 0.10 and rw > page_w * 0.5 and dark_ratio < 0.08:
            continue
        out.append({"x0": float(x0), "y0": float(y0),
                    "x1": float(x1), "y1": float(y1)})
    return out


def _detect_table_regions(lines, page_w, page_h) -> list:
    """检测表格区域：同一 y 处有多个短行（单元格）且连续多行 → 表格。

    表格行特征：短行（x 跨度 < 30% 页宽）按 y 聚类成行带（gap<60px），
    行带内 ≥2 个单元格；连续 ≥3 个多单元格行带（gap<160px）→ 表格区域。
    返回 [{"x0","y0","x1","y1"}]（渲染像素坐标）。
    """
    shorts = [ln for ln in lines
              if (ln["x1"] - ln["x0"]) < page_w * 0.30 and len(ln["t"]) >= 2]
    if len(shorts) < 6:
        return []
    shorts.sort(key=lambda l: l["y0"])
    bands = []
    for ln in shorts:
        if bands and ln["y0"] - bands[-1][-1]["y0"] < 60:
            bands[-1].append(ln)
        else:
            bands.append([ln])
    multi = [b for b in bands if len(b) >= 2]  # 多单元格行带
    # 连续 ≥3 个多单元格行带（容忍 160px 行距）
    regions = []
    cur = []
    for b in multi:
        if cur and b[0]["y0"] - cur[-1][0]["y0"] < 160:
            cur.append(b)
        else:
            if len(cur) >= 3:
                regions.append(cur)
            cur = [b]
    if len(cur) >= 3:
        regions.append(cur)
    out = []
    for rs in regions:
        items = [ln for b in rs for ln in b]
        if not items:
            continue
        x0 = min(ln["x0"] for ln in items) - 15
        y0 = min(ln["y0"] for ln in items) - 15
        x1 = max(ln["x1"] for ln in items) + 15
        y1 = max(ln["y1"] for ln in items) + 15
        if (x1 - x0) > page_w * 0.35 and (y1 - y0) > page_h * 0.06:
            out.append({"x0": float(x0), "y0": float(y0),
                        "x1": float(x1), "y1": float(y1), "kind": "table"})
    return out


def _merge_regions(regions: list, merge_gap_y: float = 60.0) -> list:
    """合并 y 相邻/重叠且 x 重叠的插图碎片（地图等被图内文字切割的碎片）。"""
    if len(regions) < 2:
        return regions
    regs = sorted(regions, key=lambda r: r["y0"])
    out = [dict(regs[0])]
    for r in regs[1:]:
        last = out[-1]
        if (r["y0"] <= last["y1"] + merge_gap_y
                and max(r["x0"], last["x0"]) <= min(r["x1"], last["x1"])):
            last["x0"] = min(last["x0"], r["x0"])
            last["y0"] = min(last["y0"], r["y0"])
            last["x1"] = max(last["x1"], r["x1"])
            last["y1"] = max(last["y1"], r["y1"])
        else:
            out.append(dict(r))
    return out


def _regions_from_captions(lines, page_h, page_w) -> list:
    """图注辅助定位插图：图注（图N/地图N/表N 开头）**上方**区域作为插图。

    解决“图内有文字”（地图标注/泥板文字）导致无空白区、检测失败或被切碎的问题：
    - 上方取“最近的非图注文字行底部”（或页首 10%）；
    - 下方取图注顶部；
    - 返回 [{"x0","y0","x1","y1","kind":"img"}]。
    """
    try:
        from .epub_engine import _is_figcap_line
    except ImportError:
        return []
    caps = [ln for ln in lines if _is_figcap_line(ln.get("t", ""))]
    if not caps:
        return []
    regions = []
    for cap in caps:
        cap_y0 = cap.get("y0", 0)
        # 上方文字行：只算正文长行（>30% 页宽）——图内文字（地图标注/泥板文字）是短行，
        # 会把区域顶部错误推高
        above = [ln for ln in lines
                 if ln.get("y1", 0) < cap_y0
                 and not _is_figcap_line(ln.get("t", ""))
                 and (ln.get("x1", 0) - ln.get("x0", 0)) > page_w * 0.30]
        top = max((ln.get("y1", 0) for ln in above), default=page_h * 0.10)
        bottom = cap_y0
        if bottom - top < page_h * 0.04:
            continue
        if bottom - top > page_h * 0.72:
            top = max(top, bottom - page_h * 0.60)
        xs = [ln.get("x0", 0) for ln in lines] + [ln.get("x1", 0) for ln in lines]
        if not xs:
            continue
        x0 = max(min(xs) - 10, 0)
        x1 = min(max(xs) + 10, page_w)
        regions.append({"x0": float(x0), "y0": float(top),
                        "x1": float(x1), "y1": float(bottom), "kind": "img"})
    return regions


_MATH_LINE_RE = re.compile(r'[\d+\-×÷=≠≤≥√∑∏∫∂∞μμβγπαθλδφωψηζξρστυχΔΣΠΩ]')
_MATH_ONLY_RE = re.compile(r'^[\d\s+\-×÷=≠≤≥√∑∏∫∂∞μμβγπαθλδφωψηζξρστυχΔΣΠΩ()\[\]{}.,:;\'"!/|_^]+$')


def _detect_formula_regions(lines, page_w, page_h) -> list:
    """公式区域检测：连续短行且几乎不含中文（数学公式/符号碎片）。

    公式行特征：短（≤40 字）、含数学符号、无中文。连续 ≥3 行（y gap<90）→ 区域。
    返回 [{"x0","y0","x1","y1","kind":"formula"}]。
    """
    def is_math_line(ln):
        t = ln.get("t", "").strip()
        if not t or len(t) > 40:
            return False
        if any('\u4e00' <= ch <= '\u9fff' for ch in t):
            return False  # 含中文 → 正文
        return bool(_MATH_LINE_RE.search(t))
    math_lines = [ln for ln in lines if is_math_line(ln)]
    if len(math_lines) < 3:
        return []
    math_lines.sort(key=lambda l: l["y0"])
    regions = []
    cur = [math_lines[0]]
    for ln in math_lines[1:]:
        if ln["y0"] - cur[-1]["y0"] < 90:
            cur.append(ln)
        else:
            regions.append(cur)
            cur = [ln]
    regions.append(cur)
    out = []
    for rs in regions:
        if len(rs) < 3:
            continue
        x0 = min(ln["x0"] for ln in rs) - 15
        y0 = min(ln["y0"] for ln in rs) - 15
        x1 = max(ln["x1"] for ln in rs) + 15
        y1 = max(ln["y1"] for ln in rs) + 15
        if (x1 - x0) > page_w * 0.2 and (y1 - y0) > page_h * 0.04:
            out.append({"x0": float(x0), "y0": float(y0),
                        "x1": float(x1), "y1": float(y1), "kind": "formula"})
    return out


def _refill_ocr_gaps(arr, lines, pw, ph, ocr, gap_factor: float = 1.7,
                     img_boxes: list = None):
    """OCR 漏检行补检：按行距空洞（> gap_factor×中位行距）裁剪区域放大重 OCR。

    RapidOCR 在整页 2x 渲染时偶发漏行（浅色/复杂字形/行首符号），表现为相邻行
    间距异常（约 2× 正常行距）。对空洞区域裁剪放大 3x 重新识别并插回 lines。

    - 跳过与图片/表格区域重叠的空洞（图内文字本应由图片块承载）；
    - 只保留“足够长且含中文”的行（≥10 字符），避免把页码/图内标注等噪声补回。

    返回 (lines, added)：lines 已按 y 排序，added 为新增行（供调用方同步 boxes）。
    """
    if len(lines) < 4:
        return lines, []
    img_boxes = img_boxes or []
    _ib = []
    for _img in img_boxes:
        try:
            _ib.append((float(_img["x0"]), float(_img["y0"]),
                        float(_img["x1"]), float(_img["y1"])))
        except (KeyError, TypeError, ValueError):
            continue
    heights = sorted(ln["y1"] - ln["y0"] for ln in lines)
    med_h = heights[len(heights) // 2]
    if med_h <= 0:
        return lines, []
    # 分栏带：双栏页左右栏各行中心各成一簇；漏行空洞须**按栏**检测——
    # 全局按 y 排序时另一栏的行会填在空洞之间（行距正常），掩盖本栏漏行。
    centers = sorted(set(round((ln["x0"] + ln["x1"]) / 2) for ln in lines
                        if ln["x1"] > ln["x0"]))
    bands = []
    if centers:
        cur = [centers[0]]
        for c in centers[1:]:
            if c - cur[-1] > pw * 0.12:
                bands.append(cur)
                cur = [c]
            else:
                cur.append(c)
        bands.append(cur)
    bands = [b for b in bands if b]
    bands.sort(key=lambda b: b[0])
    col_bands = []
    for b in bands:
        xs0 = [ln["x0"] for ln in lines
               if b[0] <= (ln["x0"] + ln["x1"]) / 2 <= b[-1]]
        xs1 = [ln["x1"] for ln in lines
               if b[0] <= (ln["x0"] + ln["x1"]) / 2 <= b[-1]]
        if xs0:
            col_bands.append((min(xs0) - 12, max(xs1) + 12))
    if not col_bands:
        col_bands = [(0, pw)]

    added = []
    for (bx0, bx1) in col_bands:
        # 该栏行按 y 排序找空洞
        col_lines = sorted((ln for ln in lines
                            if bx0 - 1 <= (ln["x0"] + ln["x1"]) / 2 <= bx1 + 1
                            and ln["x1"] > ln["x0"]),
                           key=lambda ln: ln["y0"])
        if len(col_lines) < 3:
            continue
        ys = [ln["y0"] for ln in col_lines]
        gaps = sorted(ys[i + 1] - ys[i] for i in range(len(ys) - 1))
        if not gaps:
            continue
        med_gap = gaps[len(gaps) // 2]
        if med_gap <= 0:
            continue
        for i in range(len(ys) - 1):
            gap = ys[i + 1] - ys[i]
            # 行距异常：> gap_factor×中位行距，且空洞能容纳一行（≈中位行高）
            if gap <= med_gap * gap_factor or gap < med_h * 1.3:
                continue
            cur = col_lines[i]
            nxt = col_lines[i + 1]
            y_top = max(0, int(cur["y1"] + med_h * 0.15))
            y_bot = min(int(ph), int(nxt["y0"] - med_h * 0.15))
            if y_bot - y_top < med_h * 0.6:
                continue
            # 与图片/表格区域重叠 → 跳过（图内文字不补）
            gap_cx = (y_top + y_bot) / 2
            if any(b[1] <= gap_cx <= b[3] and b[0] <= (bx0 + bx1) / 2 <= b[2]
                   for b in _ib):
                continue
            cx0 = max(0, int(bx0))
            cx1 = min(int(pw), int(bx1))
            if cx1 - cx0 < 80:
                continue
            crop = arr[y_top:y_bot, cx0:cx1]
            if crop.size == 0:
                continue
            try:
                from PIL import Image
                im = Image.fromarray(crop)
                zoom = 3.0
                big = im.resize((int(im.width * zoom), int(im.height * zoom)),
                                Image.LANCZOS)
                res, _ = ocr(np.array(big.convert("RGB")))
            except Exception:
                continue
            if not res:
                continue
            for line_info in res:
                box, text, score = line_info[0], line_info[1], line_info[2]
                if not text or not text.strip():
                    continue
                # 只补"足够长且含中文"的行（噪声过滤：页码/单字符/图内标注不补）
                if len(text.strip()) < 10 or not re.search(r'[\u4e00-\u9fff]', text):
                    continue
                xs = [p[0] for p in box]
                ys_b = [p[1] for p in box]
                x0 = float(min(xs)) / zoom + cx0
                y0 = float(min(ys_b)) / zoom + y_top
                x1 = float(max(xs)) / zoom + cx0
                y1 = float(max(ys_b)) / zoom + y_top
                # 与既有行防重（坐标重叠）
                dup = False
                for ln in lines:
                    if abs(ln["y0"] - y0) < med_h * 0.5 and abs(ln["x0"] - x0) < pw * 0.3:
                        dup = True
                        break
                if not dup:
                    added.append({"t": text.strip(), "x0": x0, "y0": y0,
                                  "x1": x1, "y1": y1})
    if added:
        lines = lines + added
        lines.sort(key=lambda ln: ln["y0"])
    return lines, added


def _split_bridge_lines(arr, lines, pw, ph, ocr):
    """拆分 OCR 把左右两栏同 y 行合并成的“跨栏行”。

    双栏页偶发：RapidOCR 把同一 y 的两栏正文行并成一个宽框
    （如“…部分是因为认知活动的多因素性和复杂性，部分是因‘认知神经科学’列为
    ‘大类平台课’之一，使来自生”）。整页重排时该宽行中心落在两栏之间，
    会制造假中栏、打乱左右栏顺序并使两栏各缺一行。

    方法：检测宽跨栏行 → 在行带内按像素找栏间空隙 → 裁成左右两半分别放大
    重 OCR → 用两行替换原行。找不到像素空隙时放弃（reflow 端兜底剔除）。

    返回 lines（已替换并按 y 排序）。
    """
    if len(lines) < 6 or arr is None:
        return lines
    try:
        import numpy as _np
        from PIL import Image as _Image
    except Exception:
        return lines
    cands = []
    for ln in lines:
        w = float(ln.get("x1", 0)) - float(ln.get("x0", 0))
        if (w >= pw * 0.62 and float(ln.get("x0", 0)) < pw * 0.35
                and float(ln.get("x1", 0)) > pw * 0.65
                and len(ln.get("t", "") or "") >= 30):
            cands.append(ln)
    if not cands:
        return lines
    cand_ids = {id(c) for c in cands}
    others = [ln for ln in lines if id(ln) not in cand_ids]
    if len(others) < 8:
        return lines
    # 页面是否多栏：其余行按 x 中心聚类（栏间空隙 >12% 页宽）
    cs = sorted(set(round((ln["x0"] + ln["x1"]) / 2) for ln in others
                    if ln["x1"] > ln["x0"]))
    if len(cs) < 2:
        return lines
    cl = [[cs[0]]]
    for c in cs[1:]:
        if c - cl[-1][-1] > pw * 0.12:
            cl.append([c])
        else:
            cl[-1].append(c)
    cl = [g for g in cl if g]
    cl.sort(key=lambda g: g[0])
    if len(cl) < 2:
        return lines

    changed = False
    for cand in cands:
        x0, y0 = int(round(cand["x0"])), int(round(cand["y0"]))
        x1, y1 = int(round(cand["x1"])), int(round(cand["y1"]))
        x0 = max(0, min(x0, arr.shape[1] - 1))
        x1 = max(x0 + 2, min(x1, arr.shape[1] - 1))
        y0 = max(0, min(y0, arr.shape[0] - 1))
        y1 = max(y0 + 2, min(y1, arr.shape[0] - 1))
        if x1 - x0 < 100 or y1 - y0 < 10:
            continue
        # 行带内逐列“暗像素”数 → 栏间空隙 = 最宽的连续近空白列带
        band = arr[y0:y1, x0:x1]
        gray = band.mean(axis=2)
        dark = (gray < 170).sum(axis=0)  # 每列暗像素行数
        thr = max(2, int((y1 - y0) * 0.08))
        runs = []
        cur_s = None
        for i, d in enumerate(dark):
            if d <= thr:
                if cur_s is None:
                    cur_s = i
            else:
                if cur_s is not None:
                    runs.append((cur_s, i - 1))
                    cur_s = None
        if cur_s is not None:
            runs.append((cur_s, len(dark) - 1))
        if not runs:
            continue
        runs.sort(key=lambda r: r[1] - r[0], reverse=True)
        gap = runs[0]
        if gap[1] - gap[0] < 3:
            continue
        split_x = x0 + (gap[0] + gap[1]) // 2
        # 空隙须位于页面中部带（避免把行内字间空隙当栏间空隙）
        if not (pw * 0.3 <= split_x <= pw * 0.7):
            continue
        half_rows = []
        ok = True
        for side in (0, 1):
            if side == 0:
                cx0, cx1 = x0 - 10, split_x + 6
            else:
                cx0, cx1 = split_x - 6, x1 + 24
            cx0 = max(0, cx0)
            cx1 = min(arr.shape[1], cx1)
            cy0 = max(0, y0 - 8)
            cy1 = min(arr.shape[0], y1 + 8)
            if cx1 - cx0 < 40 or cy1 - cy0 < 8:
                ok = False
                break
            try:
                im = _Image.fromarray(arr[cy0:cy1, cx0:cx1].copy())
                zoom = 4.0
                big = im.resize((int(im.width * zoom), int(im.height * zoom)),
                                _Image.LANCZOS)
                res, _ = ocr(_np.array(big.convert("RGB")))
            except Exception:
                ok = False
                break
            if not res:
                ok = False
                break
            found = []
            for line_info in res:
                box, text, score = line_info[0], line_info[1], line_info[2]
                t = (text or "").strip()
                # 放宽长度（尾巴“使来自生”等短残行也要保留）；仅保留含中文的行
                if len(t) < 2 or not re.search(r'[\u4e00-\u9fff]', t):
                    continue
                xs = [p[0] for p in box]
                ys = [p[1] for p in box]
                found.append({
                    "t": t,
                    "x0": float(min(xs)) / zoom + cx0,
                    "y0": float(min(ys)) / zoom + cy0,
                    "x1": float(max(xs)) / zoom + cx0,
                    "y1": float(max(ys)) / zoom + cy0,
                })
            if not found:
                ok = False
                break
            half_rows.append(found)
        if not ok or len(half_rows) != 2:
            continue
        # 每个半带内 OCR 可能把同一行拆成多段（如“…之一，”+“使来自生”），
        # 同一行的多段按 x 从左到右拼接；若带内出现 y 明显分层的多行则拒绝。
        new_rows = []
        valid = True
        for hr in half_rows:
            y0s = [r["y0"] for r in hr]
            if max(y0s) - min(y0s) > 0.6 * (y1 - y0 + 12):
                valid = False
                break
            hr.sort(key=lambda r: r["x0"])
            merged = {
                "t": "".join(r["t"] for r in hr),
                "x0": min(r["x0"] for r in hr),
                "y0": min(r["y0"] for r in hr),
                "x1": max(r["x1"] for r in hr),
                "y1": max(r["y1"] for r in hr),
            }
            new_rows.append(merged)
        if not valid:
            continue
        # 左右两行 y 应大致同处一行带
        if abs(new_rows[0]["y0"] - new_rows[1]["y0"]) > 0.5 * (y1 - y0 + 12):
            continue
        lines = [ln for ln in lines if id(ln) != id(cand)]
        lines.extend(new_rows)
        changed = True
    if changed:
        lines.sort(key=lambda ln: ln["y0"])
    return lines


def _ocr_full_book_pages(file_path: str, cache_key: str = "", scale: float = 2.0,
                          progress_callback=None, max_pages: int = 0,
                          start_page: int = 0) -> list:
    """整本（或指定起始页起）OCR 并**保留每行坐标**（供 epub_engine 富文本排版重建）。

    返回：[{"page": n, "lines": [{"t": str, "x0": y0/y1/x1 像素坐标}, ...]}, ...]

    - 每行记录文本框外接矩形（x0,y0,x1,y1），供分栏/首行缩进/页眉页脚区域判断；
    - 已有文字层的页（≥50 字符）直接用 pdfplumber 文本（坐标为 0，回退启发式）；
    - cache_key 传原文件名时缓存 <缓存目录>/ocr/{safe}.pages.json（校验 size+页数）。
    """
    try:
        import pypdfium2 as pdfium
        from rapidocr_onnxruntime import RapidOCR
    except ImportError as e:
        print(f"  [OCR] 缺少依赖，请安装 pypdfium2 rapidocr_onnxruntime: {e}")
        return []

    try:
        import pdfplumber
        with pdfplumber.open(file_path) as ppdf:
            n = len(ppdf.pages)
            text_by_page = {}
            for i in range(n):
                t = ppdf.pages[i].extract_text() or ""
                if len(t.strip()) >= 50:
                    text_by_page[i] = t
    except Exception:
        return []
    if n == 0:
        return []

    size = os.path.getsize(file_path)
    cache_path = None
    if cache_key and not start_page:
        safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', cache_key)
        cache_path = os.path.join(_OCR_CACHE_DIR, f"{safe}.pages.json")
        try:
            if os.path.exists(cache_path):
                with open(cache_path, "r", encoding="utf-8") as f:
                    head = f.readline().strip()
                if head == (f"# OCRPAGES {_OCR_CACHE_VERSION} "
                            f"{_file_fingerprint(file_path, size)} {size} {n}"):
                    with open(cache_path, "r", encoding="utf-8") as f:
                        f.readline()
                        cached = json.load(f)
                    need = int(max_pages) if max_pages else n
                    if len(cached) >= need:  # 页数不足的缓存不可用，落到重跑
                        print(f"  [OCR] 坐标缓存命中（{len(cached)} 页，{safe}）")
                        if len(cached) > need:
                            cached = cached[:need]
                        return cached
        except Exception:
            pass

    try:
        ocr = RapidOCR()
        pdf = pdfium.PdfDocument(file_path)
        pages = []
        n_limit = (min(n, int(max_pages) + start_page)
                   if max_pages else n)
        for i in range(start_page, n_limit):
            lines = []
            images = []
            pw = ph = 0.0
            if i in text_by_page:
                # 文字层页：无坐标，t 字段照常
                for ln in text_by_page[i].split("\n"):
                    if ln.strip():
                        lines.append({"t": ln.strip(), "x0": 0, "y0": 0, "x1": 0, "y1": 0})
            else:
                try:
                    page = pdf[i]
                    pw = float(page.get_size()[0]) * scale
                    ph = float(page.get_size()[1]) * scale
                    bmp = page.render(scale=scale)
                    arr = np.array(bmp.to_pil().convert("RGB"))
                    result, _elapse = ocr(arr)
                    boxes = []
                    if result:
                        for line_info in result:
                            box, text, score = line_info[0], line_info[1], line_info[2]
                            if not text:
                                continue
                            xs = [p[0] for p in box]
                            ys = [p[1] for p in box]
                            x0, y0 = float(min(xs)), float(min(ys))
                            x1, y1 = float(max(xs)), float(max(ys))
                            lines.append({"t": text.strip(), "x0": x0, "y0": y0,
                                          "x1": x1, "y1": y1})
                            boxes.append((x0, y0, x1, y1))
                    images = _detect_image_regions(arr, boxes, pw, ph)
                    # 表格区域检测（多列短行结构）→ 并入插图列表（作为图片嵌入，视觉保真）
                    try:
                        images.extend(_detect_table_regions(lines, pw, ph))
                    except Exception:
                        pass
                    # 图注辅助定位：图注上方的区域作为插图（图内有文字的图：地图/泥板）
                    try:
                        cap_regions = _regions_from_captions(lines, ph, pw)
                        if cap_regions:
                            images = _merge_regions(images + cap_regions)
                    except Exception:
                        pass
                    # 公式区域检测（无中文的数学符号行）
                    try:
                        images.extend(_detect_formula_regions(lines, pw, ph))
                    except Exception:
                        pass
                    # 合并相邻碎片（地图被图内文字切割）
                    try:
                        images = _merge_regions(images)
                    except Exception:
                        pass
                    # 跨栏合并行拆分：RapidOCR 偶发把双栏页同 y 的左右两行并成
                    # 一个宽框（制造假中栏、两栏各缺一行）。像素定位栏间空隙后
                    # 裁左右半边放大重 OCR，用两行替换。须在补检前执行——
                    # 否则补检会把半边缺行当“漏行”先补入，与拆分结果重复。
                    try:
                        _before = len(lines)
                        lines = _split_bridge_lines(arr, lines, pw, ph, ocr)
                        if len(lines) != _before:
                            print(f"  [OCR] 第{i + 1}页拆分跨栏合并行 "
                                  f"{_before}→{len(lines)} 行")
                    except Exception:
                        pass
                    # OCR 漏检行补检：RapidOCR 偶发漏行（浅色/复杂字形行，如 p176
                    # 的“我们也常说有某些文化比较‘纯正’…”）。按**栏**检测行距
                    # 空洞（双栏页若按全页 y 排序，另一栏的行会掩盖本栏漏行），
                    # 裁剪该栏区域放大重 OCR。放在区域检测后：可跳过与图片/表格
                    # 区域重叠的空洞（图内文字不补）。
                    try:
                        lines, added = _refill_ocr_gaps(arr, lines, pw, ph, ocr,
                                                        img_boxes=images)
                        for ln in added:
                            boxes.append((ln["x0"], ln["y0"], ln["x1"], ln["y1"]))
                        if added:
                            print(f"  [OCR] 第{i + 1}页补检到 {len(added)} 行: "
                                  + " / ".join(l["t"][:12] for l in added[:3]))
                    except Exception:
                        pass
                except Exception as e:
                    print(f"  [OCR] 第{i + 1}页失败: {e}")
            pages.append({"page": i + 1, "w": pw, "h": ph,
                          "lines": lines, "images": images})
            if (i + 1) % 10 == 0:
                if progress_callback:
                    try:
                        progress_callback("ocr", i + 1, n, f"OCR 第 {i+1}/{n} 页")
                    except Exception:
                        pass
        pdf.close()

        if cache_path and pages:
            try:
                os.makedirs(_OCR_CACHE_DIR, exist_ok=True)
                with open(cache_path, "w", encoding="utf-8") as f:
                    f.write(f"# OCRPAGES {_OCR_CACHE_VERSION} "
                            f"{_file_fingerprint(file_path, size)} {size} {n}\n")
                    json.dump(pages, f, ensure_ascii=False)
                print(f"  [OCR] 坐标已缓存: {cache_path}")
            except Exception as e:
                print(f"  [OCR] 坐标缓存写入失败: {e}")
        return pages
    except Exception as e:
        print(f"  [OCR] 坐标整本识别失败: {e}")
        return []


def _absorb_caption_rows(pages: list) -> None:
    """把图/表下方的“图N…/表N…”图注行并入图片区域（整体截取、图注随图），
    并从正文行移除（避免图注文字单独成段或排在图前后）；记录图号供“图随文”。"""
    _cap_re = re.compile(
        r'^[（(]?\s*(?:图|表|Figure|Table)\s*[0-9０-９一二三四五六七八九十]+'
        r'(?:\s*[.\-－．·]\s*[0-9０-９]+)?')
    _num_re = re.compile(r'(?:图|表)\s*(\d+(?:[.\-]\d+)?)', re.IGNORECASE)
    for pg in pages or []:
        lines = [ln for ln in (pg.get("lines") or []) if (ln.get("t") or "").strip()]
        if not lines:
            continue
        imgs = [it for it in (pg.get("images") or [])
                if it.get("x0") is not None and it.get("x1") is not None]
        if not imgs:
            continue
        lines_sorted = sorted(lines, key=lambda ln: (ln["y0"], ln["x0"]))
        removed = set()
        for im in sorted(imgs, key=lambda r: (r["y0"], r["x0"])):
            bottom = im["y1"]
            picks = []
            for ln in lines_sorted:
                if id(ln) in removed:
                    continue
                t = (ln.get("t") or "").strip()
                if not _cap_re.match(t):
                    continue
                # 水平须与图有重叠
                if ln["x1"] < im["x0"] or ln["x0"] > im["x1"]:
                    continue
                dy = ln["y0"] - bottom
                if 0 <= dy <= 320:  # 图注在图下方
                    picks.append((dy, ln))
            if picks:
                picks.sort(key=lambda p: p[0])
                dy0, cap = picks[0]
                bottom = max(bottom, cap["y1"] + 8)
                im["_cap"] = cap["t"]
                m = _num_re.search(cap["t"])
                if m:
                    im["_fig"] = m.group(1).replace("-", ".")
                removed.add(id(cap))
                # 图注续行（通常紧贴下方、水平重叠），最多再并入 3 行
                for _ in range(3):
                    nxt = None
                    for ln in lines_sorted:
                        if id(ln) in removed:
                            continue
                        if ln["x1"] < im["x0"] or ln["x0"] > im["x1"]:
                            continue
                        gap = ln["y0"] - bottom
                        if 0 <= gap <= 55:
                            nxt = ln
                            break
                    if nxt is None:
                        break
                    bottom = max(bottom, nxt["y1"] + 6)
                    removed.add(id(nxt))
                im["y1"] = max(im["y1"], bottom)
        if removed:
            pg["lines"] = [ln for ln in (pg.get("lines") or [])
                           if id(ln) not in removed]


def _absorb_caption_boxes(pages: list) -> None:
    """首选方案：用版面模型输出的 figure_title/table_title **图注区域框**配对。

    - 每个图注框找“四面中最近的一张图”（下/上/右/左，法向间隙最小、正交投影
      重叠 ≥15%），把图片矩形扩展为 image ∪ 图注框（只扩该方向即可，取并集）；
    - 图注框内的 OCR 行（中心在框内）从正文移除，避免图注文字另成段落；
    - 记下第一行文字作为 _cap、图号作为 _fig（供后续“图随文”）；
    - 无任何图在其附近的图注框不处理（无图注的图也不扩展）。
    不依赖“图+数字”文字特征，模型判为 figure_title 的纯描述性图注同样生效。
    """
    _fig_re = re.compile(r'(?:图|表)\s*(\d+(?:[.\-]\d+)?)', re.IGNORECASE)
    for pg in pages or []:
        caps = [c for c in (pg.get("captions") or []) if c.get("x0") is not None]
        imgs = [im for im in (pg.get("images") or []) if im.get("x0") is not None]
        if not caps or not imgs:
            continue
        lines = [ln for ln in (pg.get("lines") or []) if (ln.get("t") or "").strip()]
        removed = set()
        # 真实图注数（宽 ≥100 的图/表题注框，排除 (a)(b)/箭头等窄标签）：供后续
        # “单图注页整版收拢”判定——仅当页内恰好一个真实图注才把整页无编号子块
        # 归并成一幅多面板图（如 图9.13 的左注+2×3 竖排+右上调图+右下肖像）。
        _nreal = sum(1 for c in caps
                     if c.get("label") in ("figure_title", "table_title")
                     and (c["x1"] - c["x0"]) >= 100)
        pg["_ncap"] = _nreal
        for _im in imgs:
            _im["_ncap"] = _nreal

        def _assoc(cap):
            # 若图注框与任何图有面积重叠（常为图内图注/子图标签(a)(b)/模型把图注
            # 并进了图框）：不额外吸收——图框本身已裁入该区域，其文字行也会被
            # reflow 的“图内文字”规则隐藏。
            for im in imgs:
                if (cap["x0"] < im["x1"] - 1 and cap["x1"] > im["x0"] + 1
                        and cap["y0"] < im["y1"] - 1 and cap["y1"] > im["y0"] + 1):
                    return None
            best_im, best_gap, best_face, best_od = None, float("inf"), None, 0
            _co = cap.get("order")
            _co = _co if isinstance(_co, (int, float)) else 0

            def _od(im):
                o = im.get("order")
                o = o if isinstance(o, (int, float)) else 0
                return abs(float(o) - float(_co))
            # 注：侧边图注按“单图自身与图注的纵向重叠”判定——不能用相邻列并集
            # （并集会把上图也算进去，导致图注错误归给上方图、进而把两幅独立图并了）
            _any_below = False
            for im in imgs:
                ox = min(im["x1"], cap["x1"]) - max(im["x0"], cap["x0"])
                oy = min(im["y1"], cap["y1"]) - max(im["y0"], cap["y0"])
                iw = im["x1"] - im["x0"]; ih = im["y1"] - im["y0"]
                cw = cap["x1"] - cap["x0"]; chh = cap["y1"] - cap["y0"]
                if iw <= 0 or ih <= 0 or cw <= 0:
                    continue
                cands = []
                # 图注在图下方（最常规）：图注顶部须落在图底沿线（允许轻微重叠），
                # 绝不能用 max(...,0) 把负间隙钳成 0——否则高处大跨度图注(如整幅侧栏)
                # 会被误判为“上图下方/上方”而并入错误图片。
                _d_below = cap["y0"] - im["y1"]
                if (ox / min(iw, cw) >= 0.15 and -20 <= _d_below <= 120):
                    cands.append(("below", max(_d_below, 0)))
                    _any_below = True
                # 图注在图上方（表注/个别图注在上方）
                _d_above = im["y0"] - cap["y1"]
                if (ox / min(iw, cw) >= 0.15 and -20 <= _d_above <= 120):
                    cands.append(("above", max(_d_above, 0)))
                # 图注在左/右侧（竖排/侧边图注）：单图自身纵向重叠 ≥25%、横向间隙 ≤90
                # （90 而非 60：图9.16 左侧整幅图注与面孔网格间隙 66px，仍属同图）
                if (ih > 0 and chh > 0 and oy / min(ih, chh) >= 0.25
                        and 0 <= max(im["x0"] - cap["x1"],
                                     cap["x0"] - im["x1"], 0) <= 90):
                    cands.append(("side", max(im["x0"] - cap["x1"],
                                              cap["x0"] - im["x1"], 0)))
                for face, gap in cands:
                    od = _od(im)
                    better = False
                    if gap < best_gap:
                        better = True
                    elif gap == best_gap:
                        if face == "below" and best_face != "below":
                            better = True
                        elif face == best_face and od < best_od:
                            better = True
                    if better:
                        best_gap, best_face, best_im, best_od = gap, face, im, od
            # 本教材图注统一放在图下方（图注属于上方图）。若同一图注既检出“下方图”
            # （上方图，below）又检出“上方图”（下方图，above），优先归给下方图（上方图）
            # 的 below 关联，避免像 图7.4 的整幅图注被下图（7.5 右侧浮图）以更小"上方
            # 间隙"抢走，导致上图丢 _fig、两幅独立图被裁成一张整页图。
            if best_face in ("above", "side") and _any_below:
                best_face = "below"
                # re-pick best below among images (smallest below gap)
                _bb = None
                for im in imgs:
                    ox = min(im["x1"], cap["x1"]) - max(im["x0"], cap["x0"])
                    iw = im["x1"] - im["x0"]; cw = cap["x1"] - cap["x0"]
                    if iw <= 0 or cw <= 0:
                        continue
                    _db = cap["y0"] - im["y1"]
                    if (ox / min(iw, cw) >= 0.15 and -20 <= _db <= 120):
                        if _bb is None or max(_db, 0) < _bb[1]:
                            _bb = (im, max(_db, 0), _od(im))
                if _bb:
                    best_im, best_gap, best_od = _bb[0], _bb[1], _bb[2]
            return best_im, best_face

        for cap in sorted(caps, key=lambda c: (c["y0"], c["x0"])):
            # 图注框必须“像图注”：含 图/表 头行、框内行数受控、框高受控
            # （模型 figure_title/table_title 允许更高更长——多行/侧边整幅图注；
            #  过大或无编号的框多为正文/标签区域，一律跳过，正文不受影响）
            lines = [ln for ln in (pg.get("lines") or []) if (ln.get("t") or "").strip()]
            _hhs = sorted((ln["y1"] - ln["y0"]) for ln in lines)
            _medh = _hhs[len(_hhs) // 2] if _hhs else 36.0
            _is_model_cap = cap.get("label") in ("figure_title", "table_title")
            _hcap = max(_medh * 16.0, 520.0) if _is_model_cap else _medh * 5.5
            if cap["y1"] - cap["y0"] > _hcap:
                continue
            _cap_start = re.compile(
                r'^\s*(?:[（(]?\s*(?:图|表|Figure|Table)\s*[0-9０-９一二三四五六七八九十])',
                re.IGNORECASE)
            inside = [ln for ln in lines
                      if cap["x0"] - 6 <= (ln["x0"] + ln["x1"]) / 2 <= cap["x1"] + 6
                      and cap["y0"] - 6 <= (ln["y0"] + ln["y1"]) / 2 <= cap["y1"] + 6]
            if not inside or (len(inside) > 24 if _is_model_cap else len(inside) > 8):
                continue
            if not any(_cap_start.match((ln.get("t") or "").strip()) for ln in inside):
                continue
            im, best_info = None, None
            _assoc_res = _assoc(cap)
            if _assoc_res is not None and _assoc_res[0] is not None:
                im, best_info = _assoc_res
            if im is None:
                continue
            # 图注夹在两图之间（下方吸收带内还有另一张与其重叠的图）→ 跳过，
            # 避免把上图的图注区域扩进下图、导致两幅独立图被误并
            if best_info and best_info[1] in ("below", "above"):
                _band_lo = im["y1"] if best_info[1] == "below" else cap["y1"]
                _band_hi = cap["y1"] if best_info[1] == "below" else im["y0"]
                _bridge = False
                for q in imgs:
                    if q is im:
                        continue
                    if (q["y0"] <= _band_hi + 4 and q["y1"] >= _band_lo - 4
                            and min(q["x1"], cap["x1"]) - max(q["x0"], cap["x0"]) > 0):
                        _bridge = True
                        break
                if _bridge:
                    continue
            # 并集（图注在哪个方向就扩哪个方向；并集包含全部）
            im["x0"] = min(im["x0"], cap["x0"])
            im["y0"] = min(im["y0"], cap["y0"])
            im["x1"] = max(im["x1"], cap["x1"])
            im["y1"] = max(im["y1"], cap["y1"])
            for ln in inside:
                removed.add(id(ln))
                if "_cap" not in im:
                    im["_cap"] = ln["t"]
                    m = _fig_re.search(ln["t"])
                    if m:
                        im["_fig"] = m.group(1).replace("-", ".")
        if removed:
            pg["lines"] = [ln for ln in (pg.get("lines") or [])
                           if id(ln) not in removed]


def _anchor_figures_to_mentions(pages: list, chapters_blocks: list) -> None:
    """把插图移动到文中首次提到它的段落之后（如“…（图1.9）。[图1.9] 正文…”）。

    - 图号以“图注并入图时所记的图号”为准（无图注的图才按页内 y 与“（图N）”
      提及就近配对）；
    - 同一段提及多个图时（“…（图1.11）…（图1.12）…”），按段内提及先后排序；
    - 匹配正文提及时用数字边界（“图2”不会误配“图1.2”/“图2.7”）。
    无法可靠配对的图保持原位。
    """
    try:
        import re as _re
    except ImportError:
        return

    # 每个 image 块的图号（id -> base）
    img_num = {}
    for ch in chapters_blocks:
        for b in ch or []:
            if b.get("type") != "image" or not b.get("page"):
                continue
            fig = b.get("_fig") or ""
            if fig:
                img_num[id(b)] = fig.replace("－", ".").replace("-", ".")
    # 无图注的图：按页内 y 与“（图N）”提及就近配对（只在同页仍有提及时）
    if len(img_num) < sum(1 for ch in chapters_blocks
                          for b in ch or [] if b.get("type") == "image"):
        _mention_re = _re.compile(r'[（(]\s*图\s*(\d+(?:[.\-－]\d+)?)\s*[A-Za-z]?\s*[）)]')
        page_mentions = {}
        for pg in pages or []:
            pno = int(pg.get("page") or 0)
            if not pno:
                continue
            ms = []
            for ln in pg.get("lines") or []:
                t = (ln.get("t") or "")
                if _re.match(r'^\s*图\s*\d', t):
                    continue
                for m in _mention_re.finditer(t):
                    base = m.group(1).replace('－', '.').replace('-', '.')
                    ms.append((float(ln.get("y0") or 0), base))
            if ms:
                page_mentions[pno] = ms
        _by_page = {}
        for ch in chapters_blocks:
            for b in ch or []:
                if b.get("type") == "image" and b.get("page") and id(b) not in img_num:
                    _by_page.setdefault(int(b["page"]), []).append(b)
        for pno, imgs in _by_page.items():
            ms = page_mentions.get(pno)
            if not ms:
                continue
            ms_sorted = sorted(ms, key=lambda m: m[0])
            used = set()
            for it in sorted(imgs, key=lambda x: (x["y0"], x["x0"])):
                cands = [k for k, m in enumerate(ms_sorted)
                         if k not in used and m[0] < it["y0"]]
                if cands:
                    k = max(cands)
                else:
                    k = next((kk for kk in range(len(ms_sorted)) if kk not in used), None)
                if k is not None:
                    used.add(k)
                    img_num[id(it)] = ms_sorted[k][1]

    # 章节内移动（按提及段内先后排序）
    for ch in chapters_blocks:
        if not isinstance(ch, list) or not ch:
            continue
        attach = {}  # 目标段 index -> [(图块 index, 提及起始位)]
        for i, b in enumerate(ch):
            if b.get("type") != "image":
                continue
            base = img_num.get(id(b))
            if not base:
                continue
            pat = _re.compile(r'[（(]\s*图\s*' + _re.escape(base) + r'(?![0-9.\-])')
            jt = None
            pos = -1
            for j, cand in enumerate(ch):
                if cand.get("type") != "p":
                    continue
                mm = pat.search(cand.get("text") or "")
                if mm:
                    jt, pos = j, mm.start()
                    break
            if jt is None:
                continue
            if i == jt + 1 or i == jt:
                continue
            attach.setdefault(jt, []).append((i, pos))
        if not attach:
            continue
        moved = {ti for vals in attach.values() for ti, _ in vals}
        res = []
        done = set()
        for i, b in enumerate(ch):
            if i in done or i in moved:
                continue
            res.append(b)
            for ti, _pos in sorted(attach.get(i, []), key=lambda x: x[1]):
                if ti != i and ti not in done:
                    res.append(ch[ti])
                    done.add(ti)
        ch[:] = res


def _crop_book_images(file_path: str, chapters_blocks: list, book_name: str,
                      options: dict) -> None:
    """把重建块中的插图 bbox 从扫描页裁剪为 JPEG，写回块的 src/file。

    - 复用 OCR 同款渲染（scale=2.0），坐标一致；
    - 图片输出到 <缓存目录>/ocr/{safe}.images/；
    - 过滤过小/纯白裁片，避免把页边留白当插图。
    """
    try:
        import pypdfium2 as pdfium
        from PIL import Image
    except ImportError:
        return
    import numpy as np

    def _unio(boxes):
        u = {"x0": min(m["x0"] for m in boxes),
             "y0": min(m["y0"] for m in boxes),
             "x1": max(m["x1"] for m in boxes),
             "y1": max(m["y1"] for m in boxes)}
        # 保留图号：仅当组内所有成员图号一致才带 _fig，否则清空——这样两幅各自
        # 编号的独立图（图7.4 / 图7.5）并集后仍能被 _near 的 `_fig != _fig` 拦住，
        # 不会被合并裁成一张整页图。
        _fs = {m.get("_fig") for m in boxes if m.get("_fig")}
        if len(_fs) == 1:
            u["_fig"] = next(iter(_fs))
        return u

    def _near(a, b, pw):
        """两框同属一个视觉图版才合并（同版去重 / 上下子图 / 左右并排子图）。
        正文/图注夹在中间不影响几何判定——内含重复框和分图都会在这里消掉。"""
        wa = a["x1"] - a["x0"]; ha = a["y1"] - a["y0"]
        wb = b["x1"] - b["x0"]; hb = b["y1"] - b["y0"]
        if min(wa, wb, ha, hb) <= 0:
            return False
        # 两框属于**不同编号图** → 各自独立（图注吸收会把上图下缘扩进下图区域）
        _fa = a.get("_fig"); _fb = b.get("_fig")
        if _fa and _fb and _fa != _fb:
            return False
        ox = min(a["x1"], b["x1"]) - max(a["x0"], b["x0"])
        oy = min(a["y1"], b["y1"]) - max(a["y0"], b["y0"])
        # 嵌套/大面积重叠（同一区域被版面模型拆成多框）→ 去重
        if ox / min(wa, wb) >= 0.45 and oy / min(ha, hb) >= 0.45:
            return True
        # 上下相邻（同一图版内 (a)(b)(c) 纵向排）：有间隙、间隙 ≤26px、水平重叠足
        dy = max(a["y0"] - b["y1"], b["y0"] - a["y1"], 0)
        if 0 < dy <= 26.0 and ox / min(wa, wb) >= 0.35:
            return True
        # 左右并排（同一行 (a)(b) 横向排）：竖直投影重叠 ≥25%、间隙 ≤70px
        dx = max(a["x0"] - b["x1"], b["x0"] - a["x1"], 0)
        if oy > 0 and dx <= 70.0 and oy / min(ha, hb) >= 0.25:
            return True
        return False

    def _cover(g):
        """矩形覆盖率：组并集矩形被成员覆盖的比例。低 = L/T 形镂空 → 不合并
        （几何合并只合并能构成紧凑矩形的组合）。"""
        U = _unio(g)
        uw = U["x1"] - U["x0"]; uh = U["y1"] - U["y0"]
        if uw <= 0 or uh <= 0:
            return 1.0
        nx = 14; ny = 14
        hit = 0
        tot = nx * ny
        for i in range(nx):
            px = U["x0"] + uw * (i + 0.5) / nx
            for j in range(ny):
                py = U["y0"] + uh * (j + 0.5) / ny
                for m in g:
                    if m["x0"] <= px <= m["x1"] and m["y0"] <= py <= m["y1"]:
                        hit += 1
                        break
        return hit / tot

    def _gridlike(g, pw):
        """网格型版面（≥3 块、至少 2 行 × 2 列）：结构完整，允许放宽覆盖率门禁
        （多面板跨栏大图，中缝/留白多，覆盖率虽偏低但确属同一张图）。"""
        if len(g) < 3:
            return False

        def _bands(vals):
            vs = sorted(set(round(v) for v in vals))
            if len(vs) < 2:
                return 1
            bands = 1
            prev = vs[0]
            for v in vs[1:]:
                if v - prev > pw * 0.12:
                    bands += 1
                prev = v
            return bands

        xs = [(m["x0"] + m["x1"]) / 2 for m in g]
        ys = [(m["y0"] + m["y1"]) / 2 for m in g]
        return _bands(xs) >= 2 and _bands(ys) >= 2

    # 按页收集全部图片块
    _by_page = {}
    for _ch in chapters_blocks:
        for _b in _ch:
            if _b.get("type") == "image" and _b.get("page"):
                _by_page.setdefault(_b["page"], []).append(_b)

    _skip_ids = set()
    for _pno, _imgs in _by_page.items():
        _pw = float(_imgs[0].get("page_w") or 0) or 1600.0
        _imgs.sort(key=lambda it: (it["y0"], it["x0"]))
        # 1) 包含去重：某图几乎完全落在另一同页图框内 → 只保留大框（正文流是否
        #    被段落隔开都去重，避免“合并图+分图同时出现”）
        _keep = []
        for it in _imgs:
            if any(o is not it
                   and o["x0"] - 8 <= it["x0"] and o["y0"] - 8 <= it["y0"]
                   and it["x1"] <= o["x1"] + 8 and it["y1"] <= o["y1"] + 8
                   for o in _imgs):
                _skip_ids.add(id(it))
                continue
            _keep.append(it)
        # 2) 邻近聚类（并集矩形与候选图近邻判定，聚类宽度限一版）
        _groups = []
        for it in _keep:
            _placed = False
            for _g in _groups:
                if len(_g) >= 8:
                    continue
                _U = _unio(_g)
                _uw = max(_U["x1"], it["x1"]) - min(_U["x0"], it["x0"])
                if (_uw <= _pw * 0.98 and _near(_U, it, _pw)
                        and _cover(_g + [it]) >= 0.72):
                    _g.append(it)
                    _placed = True
                    break
            if not _placed:
                _groups.append([it])
        # 2b) 组间再合并直到稳定（连续聚类可能漏掉并排第 3 块，如 (a)(b)(c)）
        _changed = True
        while _changed:
            _changed = False
            for _i in range(len(_groups)):
                for _j in range(_i + 1, len(_groups)):
                    if len(_groups[_i]) + len(_groups[_j]) > 8:
                        continue
                    _U = _unio(_groups[_i])
                    _V = _unio(_groups[_j])
                    _uw = max(_U["x1"], _V["x1"]) - min(_U["x0"], _V["x0"])
                    if (_uw <= _pw * 0.98 and _near(_U, _V, _pw)
                            and _cover(_groups[_i] + _groups[_j]) >= 0.72):
                        _groups[_i] = _groups[_i] + _groups[_j]
                        del _groups[_j]
                        _changed = True
                        break
                if _changed:
                    break
        # 2c) 编号图收拢无编号子块：仅当“整组无编号”且“完全落在带编号的整图
        #     组矩形内”（如多面板大图里的 SM 小块/重复检测框）才并入；两幅带
        #     各自编号的独立图绝不并入。
        _changed = True
        while _changed:
            _changed = False
            for _i in range(len(_groups)):
                for _j in range(len(_groups)):
                    if _i == _j or len(_groups[_i]) + len(_groups[_j]) > 8:
                        continue
                    _A = _unio(_groups[_i])
                    _B = _unio(_groups[_j])
                    _Aarea = (_A["x1"] - _A["x0"]) * (_A["y1"] - _A["y0"])
                    _Barea = (_B["x1"] - _B["x0"]) * (_B["y1"] - _B["y0"])
                    _bigA, _bigi = _Aarea >= _Barea, _i
                    _bi, _sj = (_i, _j) if _bigA else (_j, _i)
                    _big = _A if _bigA else _B
                    _small = _B if _bigA else _A
                    _has_fig = any(m.get("_fig") for m in _groups[_bi])
                    _small_no_fig = all(not m.get("_fig") for m in _groups[_sj])
                    if (not (_has_fig and _small_no_fig)
                            or not (_small["x0"] >= _big["x0"] - 8
                                    and _small["y0"] >= _big["y0"] - 8
                                    and _small["x1"] <= _big["x1"] + 8
                                    and _small["y1"] <= _big["y1"] + 8)):
                        continue
                    _groups[_bi] = _groups[_bi] + _groups[_sj]
                    del _groups[_sj]
                    _changed = True
                    break
                if _changed:
                    break
                if _changed:
                    break
        # 2d) 单图注页整版收拢：页内恰好一个真实图注（_ncap==1）时，该页所有
        # 无编号子块都属于这一幅多面板图（如 图9.13 左注+2×3竖排+右上调图+右下
        # 肖像；图9.15 的 (a)fMRI+(b)调图+(c)(d)(e)；图9.16 的 (a)+(b) 多行面孔）。
        # 版面模型因列/大间隙把它们拆成多组——仅当整版并集宽度限一版且覆盖率足够
        # 才收拢成一张。**不要求 _fig 主人**：图注框在页面底部（如 图9.15/9.16）
        # 或未被 _absorb 吸收时子块可能都无 _fig，仍需收拢。多图注(≥2)页绝不受影响。
        _ncap = _imgs[0].get("_ncap") if _imgs else None
        if (_ncap == 1 and len(_groups) > 1):
            # 竖直间隙：各组并集按 y 排序，相邻两组若被大段正文隔开（gap 大）说明是
            # 两幅独立图（如 图2.1 顶部 + 图2.2 底部，中间正文），绝不整版收拢；
            # 只有各组在纵向上重叠/紧邻（同一幅多面板图）才收拢。阈值约 0.15×页宽。
            _srt = sorted(_groups, key=lambda g: min(m["y0"] for m in g))
            _max_gap = 0.0
            for _k in range(len(_srt) - 1):
                _low = max(m["y1"] for m in _srt[_k])
                _nxt = min(m["y0"] for m in _srt[_k + 1])
                _max_gap = max(_max_gap, max(0.0, _nxt - _low))
            _all = [m for _g in _groups for m in _g]
            _U = _unio(_all)
            if ((_U["x1"] - _U["x0"]) <= _pw * 0.98
                    and _cover(_all) >= 0.5
                    and _max_gap <= _pw * 0.15):
                _groups = [_all]
        # 3) 组内合并为并集单框（保留组内最靠前的一块）
        for _g in _groups:
            if len(_g) < 2:
                continue
            _rep = min(_g, key=lambda m: (
                m.get("order") if isinstance(m.get("order"), (int, float))
                else 1e9, m["y0"], m["x0"]))
            _U = _unio(_g)
            _rep["x0"], _rep["y0"] = _U["x0"], _U["y0"]
            _rep["x1"], _rep["y1"] = _U["x1"], _U["y1"]
            _caps = [m.get("caption") for m in _g
                     if (m.get("caption") or "").strip()]
            if _caps:
                _rep["caption"] = " ".join(c.strip() for c in _caps if c.strip())
            for m in _g:
                if m is not _rep:
                    _skip_ids.add(id(m))
    # 重建章节块列表（丢弃被合并/被包含的图块）
    for _ch in chapters_blocks:
        if not isinstance(_ch, list):
            continue
        _ch[:] = [b for b in _ch
                  if not (b.get("type") == "image" and id(b) in _skip_ids)]
    chapters_blocks = [ch for ch in chapters_blocks if ch]

    crops = []
    for blocks in chapters_blocks:
        for b in blocks or []:
            if b.get("type") == "image" and b.get("page"):
                crops.append(b)
    if not crops:
        return

    safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', book_name or "book")
    img_dir = os.path.join(_OCR_CACHE_DIR, f"{safe}.images")
    os.makedirs(img_dir, exist_ok=True)

    try:
        pdf = pdfium.PdfDocument(file_path)
    except Exception as e:
        print(f"  [图片] 打开 PDF 失败: {e}")
        return
    scale = 2.0
    page_cache = {}
    saved = 0
    for idx, b in enumerate(crops):
        pno = b.get("page", 1)
        try:
            if pno not in page_cache:
                bmp = pdf[pno - 1].render(scale=scale)
                page_cache[pno] = bmp.to_pil().convert("RGB")
            img = page_cache[pno]
            box = (int(b["x0"]), int(b["y0"]), int(b["x1"]), int(b["y1"]))
            w = box[2] - box[0]
            h = box[3] - box[1]
            if w < 30 or h < 30:
                continue
            crop = img.crop(box)
            # 纯白裁片（页边留白）过滤：几乎无暗像素才视为空白
            # （浅色线条图/示意图暗像素少，不能用均值 245 阈值）
            gray = np.asarray(crop.convert("L"), dtype=np.float32)
            if gray.size and float((gray < 200).mean()) < 0.005:
                continue
            fname = f"img_{saved + 1:04d}.jpeg"
            crop.save(os.path.join(img_dir, fname), "JPEG", quality=90)
            b["src"] = f"images/{fname}"
            b["file"] = os.path.join(img_dir, fname)
            # 注意：不清空 caption（保留 attach_captions 关联的图注）
            saved += 1
        except Exception as e:
            print(f"  [图片] 第{pno}页裁剪失败: {e}")
    pdf.close()
    print(f"  [图片] 已裁剪 {saved} 张插图 -> {img_dir}")



def _chapters_from_ocr_full(file_path: str, cache_key: str = "") -> list:
    """整本 OCR 后拆章：优先按强章节标记（第X章/Chapter X/Part X）拆，
    标记不足时按页分批（40 页/章）兜底，保证扫描版拆解仍可进行。

    注意：扫描版书**每页页眉**都重复印"第X章 标题"+页码（OCR 常粘成
    "第X章：标题21"），直接按标题切会拆出数百个碎片章节。因此：
    1. 只认短行（≤45 字符）章节标记；标记**按章号归一化**（去标点/行尾页码、
       中文数字转阿拉伯）后去重；
    2. 同一章号只保留一个出现——取"到下一个不同章号的跨度最大"的
       （正文起点 > 目录行/页眉）；
    3. 章节文本在首个独立"参考文献"行截断，避免末章吞掉参考文献。
    """
    ocr_text = _ocr_full_book(file_path, cache_key=cache_key)
    if not ocr_text or len(ocr_text) < 5000:
        print("  [PDF] 整本 OCR 无有效文本，返回空章节")
        return []

    # ---- 强章节标记：行首、仅 第X章/Chapter X/Part X ----
    # Chapter 支持 数字/罗马/英文单词数字（CHAPTER ONE、Chapter IV、Chapter 3、
    # CHAPTERTHIRTEENEmotion... —— OCR 常把 CHAPTER 与数字/标题粘连无空格）；
    # 标题尾（可选）须以大写/数字/**汉字**开头（正文句 "Chapter 4 discusses..." 不匹配）。
    #
    # **标题尾必须允许汉字**（2026-10-01 修）：原先是 `[A-Z0-9]`，只认拉丁大写/数字，
    # 于是「第1章来自受损脑的线索」这种**中文标题与章号同一行**的写法全被拒掉。
    # 实测《心智的构建》：正文里 92 行 `第X章…` 一行都没匹配上，只有注释区那种
    # 裸的「第1章」（标题在下一行）匹配成功 —— 结果把**注释区**当成了正文章节，
    # 喂给参考文献提取的是引文清单，整本书以"未能识别理论单元"被跳过。
    # 防误判靠的是"行首 + 尾巴 ≤50 字 + 行尾结束"，而不是"尾巴必须是大写拉丁"。
    _MARK_RE = re.compile(
        r'(?im)^\s*(?:第\s*[零一二三四五六七八九十百千\d]+\s*[章节部篇]'
        r'|Chapter\s*(?:\d+|[IVXLCDM]+|' + _ENG_NUM_WORDS + r')'
        r'|Part\s*[IVXLCDM\d]+)'
        r'(?:\s*[:：]?\s*[A-Z0-9\u4e00-\u9fff][^\n]{0,50})?$'
    )

    _CN_NUM = {'零': 0, '一': 1, '二': 2, '三': 3, '四': 4, '五': 5,
               '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}

    def _num_key(s: str) -> str:
        """章号归一化：中文数字转阿拉伯（"十六"→16），返回纯数字串。"""
        s = re.sub(r'\s+', '', s)
        if s.isdigit():
            return str(int(s))
        if '十' in s:
            a, _, b = s.partition('十')
            tens = _CN_NUM.get(a, 1) if a else 1
            ones = _CN_NUM.get(b, 0) if b else 0
            return str(tens * 10 + ones)
        return str(_CN_NUM.get(s, 0))

    occ = []  # (pos, kind, num_key, raw_line)
    for m in _MARK_RE.finditer(ocr_text):
        raw = m.group(0).strip()
        low = raw.lower()
        if low.startswith('chapter'):
            # 章号后的内容判定（用原文大小写）：伪标记如 "(see Chapter 7). The use of..."、
            # "Chapter 8,including..."、"Chapter 4 discusses..." → 编号后紧跟
            # 右括号/逗号/句点 或 小写开头的正文 → 非真实标题
            mnum = re.match(r'chapter\s*(?:[\dIVXLCDM]+|' + _ENG_NUM_WORDS + r')',
                            raw, re.IGNORECASE)
            after = raw[mnum.end():].lstrip(" :：") if mnum else ""
            if after and (after[0] in ')]）】,，.' or after[0].islower()):
                continue
            occ.append((m.start(), 'ch', _chapter_num_key(raw, 'chapter'), raw))
        elif low.startswith('part'):
            mnum = re.match(r'part\s*[IVXLCDM\d]+', raw, re.IGNORECASE)
            after = raw[mnum.end():].lstrip(" :：") if mnum else ""
            if after and (after[0] in ')]）】,，.' or after[0].islower()):
                continue
            occ.append((m.start(), 'p', _chapter_num_key(raw, 'part'), raw))
        else:
            mnum = re.search(r'[章节部篇]', raw)
            after = raw[mnum.end():] if mnum else ""
            if after and after[0] in ')]）】,，.':
                continue
            body = re.sub(r'^第\s*', '', raw)
            body = re.sub(r'[章节部篇].*$', '', body)
            occ.append((m.start(), 'c', _num_key(body), raw))

    # 同一（kind, 章号）保留"到下一个不同章号跨度最大"的出现（正文起点）
    spans = {}
    for i, (pos, kind, num, raw) in enumerate(occ):
        nxt = len(ocr_text)
        for j in range(i + 1, len(occ)):
            if occ[j][1] != kind or occ[j][2] != num:
                nxt = occ[j][0]
                break
        span = nxt - pos
        key = (kind, num)
        if key not in spans or span > spans[key][0]:
            title = re.sub(r'[：:、，,．.]?\s*\d+$', '', raw)  # 标题去掉行尾页码
            spans[key] = (span, pos, title)

    heads = [{"title": t, "pos": p} for span, p, t in spans.values()]
    heads.sort(key=lambda h: h["pos"])

    if len(heads) >= 2:
        # 首个独立"参考文献"行（正文之后的文献段起点），截断末章（中英文标题）
        ref_pos = None
        for m in re.finditer(r'(?im)^\s*(?:参考文献|References|Bibliography'
                             r'|References\s+and\s+Notes)\s*$', ocr_text):
            ref_pos = m.start()
            break
        chapters = []
        for i, h in enumerate(heads):
            start = h["pos"]
            end = heads[i + 1]["pos"] if i + 1 < len(heads) else len(ocr_text)
            if ref_pos is not None and ref_pos > start:
                end = min(end, ref_pos)
            text = ocr_text[start:end].strip()
            if len(text) >= 200:
                chapters.append({"title": h["title"], "text": text})
        # 丢弃碎片小章节（页眉误匹配残留），除非会导致章节数 < 2
        big = [c for c in chapters if len(c["text"]) >= 2000]
        if len(big) >= 2:
            chapters = big
        if len(chapters) >= 2:
            # 防御性告警：单章占比过大（如伪标题吞掉半本书）→ 提醒检查
            total_text = sum(len(c["text"]) for c in chapters)
            for c in chapters:
                if total_text and len(c["text"]) / total_text > 0.35:
                    print(f"  [PDF] 警告：章节「{c['title'][:40]}」占全书文本 "
                          f"{len(c['text']) / total_text:.0%}，可能标题识别异常"
                          f"（伪标题/粘连标题未被过滤）")
            print(f"  [PDF] 整本 OCR 按章节标记拆出 {len(chapters)} 个章节")
            return chapters

    # 按页分批兜底（OCR 文本以 ===PAGE:n=== 哨兵分隔）
    blocks = [b for b in re.split(r'\n===PAGE:\d+===\n', ocr_text) if b.strip()]
    pages_per_chunk = 40
    chapters = []
    for i in range(0, len(blocks), pages_per_chunk):
        chunk = "\n\n".join(blocks[i:i + pages_per_chunk])
        chapters.append({
            "title": f"第{i // pages_per_chunk + 1}部分（扫描页 {i + 1}–{min(i + pages_per_chunk, len(blocks))}）",
            "text": chunk,
        })
    if not chapters:
        chapters = [{"title": "全文", "text": ocr_text}]
    print(f"  [PDF] 整本 OCR 按页分批拆出 {len(chapters)} 个章节")
    return chapters


def _parse_pdf_references_local(file_path: str, force_ocr: bool = False,
                                cache_key: str = "") -> dict:
    """本地解析 PDF 参考文献（不依赖 GROBID）。

    流程：提取全文 → 定位参考文献章节（标题行/条目密度）→ 统一条目解析；
    文本定位失败或解析不出条目时（如扫描版 PDF）自动 OCR 尾部页面
    （自适应覆盖整个参考文献章节）再定位。
    """
    try:
        # 参考文献定位只需文字层：直接提取文本（PDF 文字版秒出；扫描版文本为空时
        # 走下方 RapidOCR 尾部路径），**不触发 parse_pdf_smart 的整本 PaddleOCR**
        # （扫描书整本 OCR 极慢且无缓存，且旧版 PaddleOCR 参数会直接崩溃）
        text = (parse_pdf_smart(file_path, force_ocr=True) if force_ocr
                else parse_pdf_text(file_path))
    except Exception as e:
        # 全文提取（含 PaddleOCR）失败时不让异常向上抛——
        # 扫描版继续走 RapidOCR 尾部自适应路径
        print(f"  [PDF] 全文提取失败（{e}），直接尝试 OCR 尾部页面...")
        text = ""
    section = _locate_ref_section(text) if text and len(text) >= 100 else None
    refs = _parse_reference_entries(section) if section else {}
    ocr_text = ""

    # 扫描版判定：文字层平均 <100 字符/页 → 文本层不可信
    # （Anna's Archive/DuXiu 等扫描件常在首页带 JSON 元数据文字层，
    #   会被误解析成参考文献；必须强制走 OCR 尾部并以 OCR 结果为准）
    scanned_thin = False
    page_count = 0
    try:
        page_count = max(_get_page_count(file_path), 1)
        scanned_thin = len(text) / page_count < 100
    except Exception:
        pass

    if not refs or scanned_thin:
        if scanned_thin:
            print(f"  [PDF] 扫描版（文字层 {len(text)} 字符/{page_count} 页），"
                  f"忽略文本层结果，强制 OCR 尾部页面...")
        else:
            print("  [PDF] 文本定位章节未解析出条目，尝试 OCR 尾部页面（扫描版）...")
        ocr_text = _ocr_tail_adaptive(file_path, cache_key=cache_key)
        if ocr_text:
            section2 = _locate_ref_section(ocr_text)
            if section2:
                ocr_refs = _parse_reference_entries(section2)
                if scanned_thin:
                    refs = ocr_refs   # 扫描版：OCR 结果为准（替换文本层垃圾）
                    print(f"  [PDF] 扫描版以 OCR 尾部为准：{len(refs)} 条")
                elif ocr_refs:
                    refs = ocr_refs

    # ---- 结构识别保底：主流程结果可疑（过少 / A-Z 覆盖不足）时，
    #      对书末尾部按学术引文结构兜底扫描并合并 ----
    try:
        alpha = analyze_ref_alphabet(refs)
        suspicious = len(refs) < 30 or not alpha["complete"]
        if suspicious:
            tail = ""
            if ocr_text and len(ocr_text) >= 200:
                tail = ocr_text                      # 扫描版：OCR 尾部即文献区
            elif text and len(text) >= 200:
                tail = text[len(text) * 3 // 4:]     # 文字版：书末 25%
            if tail:
                struct = extract_refs_structural(tail, strict=len(refs) >= 30)
                if struct:
                    merged, added = _merge_structural(refs, struct)
                    print(f"  [PDF] 结构识别保底：主流程 {len(refs)} 条"
                          f"（{alpha['note']}），书末结构扫描 {len(struct)} 条"
                          f" → 新增 {added} 条，合并后 {len(merged)} 条")
                    refs = merged
    except Exception as e:
        print(f"  [PDF] 结构识别保底失败（忽略）: {e}")

    if not refs:
        print("  [PDF] 未定位到参考文献章节（含 OCR 与结构识别尝试）；若仍失败可手动上传参考文献文件")
        return {}
    print(f"  [PDF] 本地参考文献解析完成：{len(refs)} 条")
    return refs


def parse_pdf_references(file_path: str, force_ocr: bool = False,
                         cache_key: str = "") -> dict:
    """从 PDF 提取参考文献。

    优先使用 GROBID（学术排版最准）；GROBID 不可用或结果为空时，
    自动回退本地解析（提取文本 → 定位参考文献章节 → 统一条目解析，
    扫描版自动 OCR 并可缓存）。

    cache_key: 原文件名（用于缓存扫描版 OCR 结果，重复上传秒回）。
    """
    import requests
    # GROBID 地址（可选增强；未启动服务时自动回退本地解析）
    grobid_url = os.environ.get(
        "GROBID_URL", "http://localhost:8070/api/processFulltextDocument")
    grobid_ok = False
    try:
        health = requests.get("http://localhost:8070/api/isalive", timeout=5)
        if health.status_code == 200 and health.text.strip() == "true":
            grobid_ok = True
    except Exception as e:
        print(f"  [GROBID] 不可用（{e}），改用本地解析")

    if grobid_ok:
        refs = _grobid_extract_references(file_path, grobid_url)
        if refs:
            return refs
        print("  [GROBID] 未提取到条目，改用本地解析")
    return _parse_pdf_references_local(file_path, force_ocr=force_ocr,
                                       cache_key=cache_key)


# ============================================================
# 6. LLM 辅助解析（复杂格式）
# ============================================================

def parse_pdf_references_with_llm(file_path: str, call_llm_fn, force_ocr: bool = False) -> dict:
    """
    使用 LLM 从 PDF 中提取参考文献，处理复杂/非标准格式。
    
    先用正则解析，如果结果不理想（条目太少或格式混乱），
    再用 LLM 做结构化提取。
    
    Args:
        file_path: PDF 文件路径
        call_llm_fn: LLM 调用函数，签名为 fn(prompt, context, **kwargs) -> dict
        force_ocr: 是否强制 OCR
    
    Returns:
        dict: {ref_number: ref_text} 映射
    """
    # 先用正则提取
    refs = parse_pdf_references(file_path, force_ocr=force_ocr)
    
    if len(refs) >= 3:
        return refs

    # 正则结果不理想，用 LLM
    text = parse_pdf_smart(file_path, force_ocr=force_ocr)
    
    # 找参考文献区域
    text_lower = text.lower()
    ref_keywords = ['bibliography', 'references', 'reference', '参考文献', '引用文献']
    ref_start = -1
    for kw in ref_keywords:
        pos = text_lower.rfind(kw)
        if pos > len(text) * 0.5:
            ref_start = text.rfind('\n', 0, pos) + 1
            break
    
    if ref_start < 0:
        ref_start = max(0, len(text) - 5000)  # 取最后 5000 字符

    ref_text = text[ref_start:ref_start + 8000]

    prompt = """你是一个参考文献解析器。请从以下文本中提取所有参考文献条目。

对每条参考文献，提取：
- ref_number: 编号（如 "1", "2" 等，如果没有编号则按顺序从 1 开始）
- ref_text: 完整的引用文本（作者、标题、期刊、年份等）

请以 JSON 格式返回：
{"refs": [{"ref_number": "1", "ref_text": "..."}, ...]}

如果文本中没有参考文献，返回 {"refs": []}。"""

    try:
        result = call_llm_fn(prompt, {"text": ref_text}, max_tokens=4096, temperature=0.1)
        llm_refs = result.get("refs", [])
        parsed = {}
        for r in llm_refs:
            num = str(r.get("ref_number", "")).strip()
            txt = r.get("ref_text", "").strip()
            if num and txt and len(txt) > 15:
                parsed[num] = txt
        
        if parsed:
            print(f"  [PDF] LLM 辅助解析完成：{len(parsed)} 条")
            return parsed
    except Exception as e:
        print(f"  [PDF] LLM 解析失败: {e}")

    return refs


# ============================================================
# 7. 便捷函数：获取 PDF 元信息
# ============================================================

def get_pdf_info(file_path: str) -> dict:
    """获取 PDF 的基本信息"""
    if _has_fitz:
        doc = fitz.open(file_path)
        info = {
            "page_count": len(doc),
            "has_outline": len(doc.get_toc()) > 0,
            "metadata": doc.metadata or {},
            "file_size_mb": round(os.path.getsize(file_path) / 1024 / 1024, 2),
        }
        doc.close()
        return info
    else:
        # pdfplumber 回退
        try:
            import pdfplumber
            with pdfplumber.open(file_path) as pdf:
                page_count = len(pdf.pages)
        except Exception:
            page_count = 0
        return {
            "page_count": page_count,
            "has_outline": False,
            "metadata": {},
            "file_size_mb": round(os.path.getsize(file_path) / 1024 / 1024, 2),
            "fallback": "pdfplumber（PyMuPDF 未安装）"
        }


# ============================================================
# 8. pdfplumber 回退（PyMuPDF 不可用时）
# ============================================================

def _parse_pdf_fallback(file_path: str) -> str:
    """使用 pdfplumber 提取 PDF 文本（PyMuPDF 不可用时的回退方案）"""
    try:
        import pdfplumber
        parts = []
        with pdfplumber.open(file_path) as pdf:
            for page in pdf.pages:
                t = page.extract_text()
                if t:
                    parts.append(t)
        return "\n".join(parts)
    except ImportError:
        from PyPDF2 import PdfReader
        reader = PdfReader(file_path)
        return "\n".join([p.extract_text() or "" for p in reader.pages])


def _get_page_count(file_path: str) -> int:
    """获取 PDF 页数（兼容 PyMuPDF 和 pdfplumber）"""
    if _has_fitz:
        doc = fitz.open(file_path)
        count = len(doc)
        doc.close()
        return count
    try:
        import pdfplumber
        with pdfplumber.open(file_path) as pdf:
            return len(pdf.pages)
    except Exception:
        return 0


# ============================================================
# 9. 更新入口函数，加入回退逻辑
# ============================================================

# 如果 PyMuPDF 不可用，用 pdfplumber 替代所有函数
if not _has_fitz:
    # 重写核心函数
    def parse_pdf_text(file_path: str) -> str:
        return _parse_pdf_fallback(file_path)

    def parse_pdf_smart(file_path: str, force_ocr: bool = False) -> str:
        text = _parse_pdf_fallback(file_path)
        print(f"  [PDF] pdfplumber 提取完成：{len(text)} 字符（PyMuPDF 未安装，无法 OCR）")
        return text

    def parse_pdf_chapters(file_path: str, force_ocr: bool = False, cache_key: str = "") -> list:
        """pdfplumber 回退：按页拆分"""
        text = _parse_pdf_fallback(file_path)
        if len(text) < 5000:
            return [{"title": "全文", "text": text}]
        # 按段落边界拆分
        paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]
        chapters = []
        current_text = []
        char_count = 0
        chapter_idx = 1
        heading_pattern = re.compile(
            r'^(\d+\.?\s*|第[零一二三四五六七八九十百千\d]+[章节部篇]|'
            r'Chapter\s+(?:\d+|[IVXLCDM]+|' + _ENG_NUM_WORDS + r')|Section\s+[\d\.]+|'
            r'Part\s+[IVXLCDM\d]+|'
            r'[一二三四五六七八九十]+[、，]|'
            r'(?:Abstract|Introduction|Method|Result|Discussion|Conclusion|'
            r'摘要|引言|方法|结果|讨论|结论|参考文献|Reference))',
            re.IGNORECASE
        )
        for para in paragraphs:
            is_heading = bool(heading_pattern.match(para)) and len(para) < 200
            if is_heading and char_count > 2000:
                if current_text:
                    chapters.append({"title": f"第{chapter_idx}章", "text": "\n\n".join(current_text)})
                    chapter_idx += 1
                current_text = [para]
                char_count = len(para)
            else:
                current_text.append(para)
                char_count += len(para)
        if current_text:
            chapters.append({"title": f"第{chapter_idx}章", "text": "\n\n".join(current_text)})
        if not chapters:
            chapters = [{"title": "全文", "text": text}]
        print(f"  [PDF] pdfplumber 章节拆分：{len(chapters)} 个章节")
        return chapters

    # parse_pdf_references 无需覆盖：主函数已自带本地回退（GROBID 不可用 →
    # 提取文本 → 定位参考文献章节 → 统一条目解析），不依赖 PyMuPDF

    def parse_pdf_references_with_llm(file_path: str, call_llm_fn, force_ocr: bool = False) -> dict:
        text = _parse_pdf_fallback(file_path)
        refs = _parse_reference_entries(text)
        if len(refs) >= 3:
            return refs
        return refs