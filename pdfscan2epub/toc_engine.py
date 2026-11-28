# -*- coding: utf-8 -*-
"""toc_engine — 分栏感知 OCR 目录页 → (模块/章节, 逻辑页码)。

用于 MinerU 输出缺少可靠目录层级时，用书前目录页的 OCR 结果把正文块按
"逻辑页码 → 物理页偏移"归入章节（见 :func:`group_blocks`）。

依赖 ``rapidocr-onnxruntime``（可选依赖；未安装时 ``group_blocks`` 自动回退到
按"模块号/章标题"的启发式归组）。
"""
import re

import numpy as np
import pypdfium2 as pdfium

_MOD = re.compile(r'^\s*模块\s*(\d+)\s*\.\s*(\d+)\s*(.*?)\s*(\d{1,3})\s*$')
# 章节名：目录里"第X章 <名称> <页码>"（可能是跨行，宽限匹配）
_CHA = re.compile(r'^\s*(第\s*[零一二三四五六七八九十百\d]+\s*章)\s*(.*?)\s*(\d{1,3})\s*$')
# 标题(如"神经细胞和神经冲动")后常跟页码，跨行；这里先按"模块"主条目提取，章节名从 TOC 顶部标题推断。

def _ocr_lines(doc, pidx, ocr, scale=1.6):
    arr = np.array(doc[pidx].render(scale=scale).to_pil().convert("RGB"))
    res, _ = ocr(arr)
    items = []
    for li in res or []:
        box, txt = li[0], (li[1] or "").strip()
        if not txt: continue
        xs=[p[0] for p in box]; ys=[p[1] for p in box]
        items.append((min(ys), min(xs), max(xs), txt))
    return items

def extract_toc_structure(pdf_path=None, page_lo=11, page_hi=20):
    if not pdf_path:
        raise ValueError("extract_toc_structure() 需要传入 pdf_path")
    from rapidocr_onnxruntime import RapidOCR  # 延迟导入：未安装时由调用方回退

    ocr = RapidOCR()
    doc = pdfium.PdfDocument(pdf_path)
    mods = []          # [(chapter_no, sub_no, title, logical_page)]
    chap = []          # [(label, title, logical_page)]
    for pidx in range(page_lo, min(page_hi, len(doc))):
        items = _ocr_lines(doc, pidx, ocr)
        if not items: continue
        left = [it for it in items if (it[1]+it[2])/2 < 500]
        right = [it for it in items if (it[1]+it[2])/2 >= 500]
        for col in (left, right):
            col.sort(key=lambda a: a[0])
            for y,x,x2,t in col:
                m = _MOD.match(t)
                if m:
                    mods.append((int(m.group(1)), int(m.group(2)), m.group(3).strip(), int(m.group(4))))
                    continue
                c = _CHA.match(t)
                if c:
                    chap.append((c.group(1).replace(" ",""), c.group(2).strip(), int(c.group(3))))
    doc.close()
    return mods, chap


# ---- 偏移检测（逻辑页 → 物理页）：用"首个模块标题块的物理页" - "TOC 该模块逻辑页" ----
# 正文模块标题（无页码）：模块N.M <标题>
_MOD_BODY = re.compile(r'^\s*模块\s*(\d+)\s*\.\s*(\d+)\s*(\S.*?)\s*$')


def detect_offset(blocks, toc_mods, fallback=19):
    cands = []
    for b in blocks:
        t = (b.get("text") or "")
        m = _MOD_BODY.match(t) if b.get("type") in ("h1", "h2") else None
        if m:
            ch, sub = int(m.group(1)), int(m.group(2))
            for c, s, _tt, pg in toc_mods:
                if c == ch and s == sub:
                    page = b.get("page")
                    if page is None:
                        break       # 物理页未知 → 该块不参与偏移推断（D-0004）
                    cands.append(int(page) - pg)
                    break
    if cands:
        cands.sort()
        return cands[len(cands) // 2]   # 中位数，滤掉异常值
    return fallback


# ---- 按 TOC 页码把块归到章：物理页 → 逻辑页 → 查模块区间 → 归章 ----
def assign_by_toc(blocks, toc_mods, offset):
    if not toc_mods:
        return None
    from .doc_common import _cn_num
    sm = sorted(toc_mods, key=lambda x: x[3])
    ranges = [(sm[i][0], sm[i][3], (sm[i+1][3] if i+1 < len(sm) else 99999)) for i in range(len(sm))]
    groups = {}
    order = []
    for b in blocks:
        lp = int(b.get("page", 0) or 0) - offset
        target = None
        for c, st, en in ranges:
            if st <= lp < en:
                target = c
                break
        if target is None:
            target = 0
        if target not in groups:
            groups[target] = []
            order.append(target)
        groups[target].append(b)
    chapters = []
    for c in order:
        ch_blocks = groups[c]
        cont_text = "第" + _cn_num(c) + "章" if c > 0 else ""
        normed = []
        for b in ch_blocks:
            if b.get("type") == "h1" and b.get("text") != cont_text:
                nb = dict(b)
                nb["type"] = "h2"          # 章内"模块N.M"/"第X章 名称"等 → 降为 h2 小节
                normed.append(nb)
            else:
                normed.append(b)
        if c == 0:
            chapters.append(normed)
        else:
            chapters.append([{"type": "h1", "text": cont_text}] + normed)
    chapters = [c for c in chapters if len(c) >= 2 or any(b.get("type") in ("h1","h2","image") for b in c)]
    return chapters or None


_TOC_CACHE = {}


def group_blocks(blocks, file_path, options=None):
    """优先用排版目录归章；失败/无目录时回退到"模块号归章"。"""
    if not options or options.get("toc_grouping", True):
        try:
            if file_path not in _TOC_CACHE:
                _TOC_CACHE[file_path] = extract_toc_structure(file_path)
            toc_mods, _ = _TOC_CACHE[file_path]
            if toc_mods:
                offset = detect_offset(blocks, toc_mods)
                chapters = assign_by_toc(blocks, toc_mods, offset)
                if chapters:
                    print(f"  [TOC] 目录归章：{len(chapters)} 章，offset={offset}")
                    return chapters
        except Exception as e:
            print(f"  [TOC] 目录归章失败（{e}），回退模块号归章")
    from .doc_common import _group_mineru_chapters
    return _group_mineru_chapters(blocks)

if __name__ == "__main__":
    import sys
    if len(sys.argv) < 2:
        print("用法: python -m pdfscan2epub.toc_engine <book.pdf>")
        raise SystemExit(2)
    mods, chap = extract_toc_structure(sys.argv[1])
    print("章节数:", len(chap), " 模块数:", len(mods))
    print("--- 章节（含姓名+页）---")
    for label, title, pg in chap:
        print(f"  {label} {title[:26]:28s} 页{pg}")
    print("--- 模块（ch.sub 标题 页）---")
    for c, s, title, pg in mods:
        print(f"  模块{c}.{s} {title[:22]:24s} 页{pg}")
