# -*- coding: utf-8 -*-
"""vlm_engine.py —— VLM 混合版面-内容引擎（DeepSeek-VL 结构 + MinerU 裁图）。

设计（相对 mineru_engine）：
- **结构/文字**来自逐页 VLM（hunyuan_ocr mode=deepseek）：阅读顺序、标题层级、
  "首字下沉"归位、说明性多段图注的绑定、漫画/复杂内容按整图处理，都由语义模型天然给出，
  从而消除 MinerU 几何启发式在首字/图注/多栏上的丢字、错配、断裂。
- **图**来自 MinerU 裁图（裁图干净、带 bbox）：按 VLM 的 `!图N` 占位符 + 阅读序匹配挂载；
  未被 VLM 标出的图（如模块头装饰图）按 bbox 阅读序补齐，绝不丢图。
- **逐字保真**：正文以 VLM 为准；每页做"存在性"校验；VLM 空/过短则回退该页 MinerU 文本，
  保证任何页不为空。
- **护栏**：VLM 空/短输出重试；仍失败回退。
"""
import os
import re
import io
import json
import difflib
import hashlib
import base64

from . import hunyuan_ocr as ho

# OCR 缓存目录：统一取自叶子模块 doc_common（唯一来源）
from .doc_common import _OCR_CACHE_DIR  # noqa: E402

def _text_of_spans(spans) -> str:
    """把 MinerU 的 text span 列表拼成纯文本。"""
    parts = []
    for sp in spans or []:
        c = sp.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, dict) and "content" in c:
            parts.append(str(c["content"]))
    return "".join(parts)


# VLM 提示词：结构 + 图占位 + 完整多段图注 + 漫画按整图
_DEFAULT_PROMPT = (
    "你是图书扫描件的结构化转录引擎，输出 Markdown，严格保持页面阅读顺序（自上而下、"
    "左栏先于右栏）：\n"
    "1. 只输出 Markdown，不要任何开场白/解释/结尾语；\n"
    "2. #/##/### 标记标题层级；列表用 - / 1.；表格用 | 分隔；\n"
    "3. 图：在原位输出占位符 `![图N](fig_N)`（N 用图中编号，如图1.1；无编号用 fig_x）。"
    "**把该图的全部图注**（可能多行、多段，含不以“图N”开头的说明段，例如“功能解释认为…”）"
    "**完整地、紧接着占位符**输出为一个整体，不要与正文混在一起；\n"
    "4. 漫画/连环画/多格图：直接输出一个占位符 `![组合图](comic_x)` 作为一张整图，"
    "**不要提取其中文字**；\n"
    "5. 删除页眉、页脚、页码、装饰线；\n"
    "6. 保留全部正文，含“首字下沉”的段落（放大首字并入句子，作为正常段落文字），"
    "不要删减、改写或翻译，除层级外的 Markdown 符号（如 ** 加粗）尽量省略；\n"
    "7. 不要输出任何 HTML 标签。"
)


def _clean_md(text: str) -> str:
    """去掉行内 Markdown 装饰（**粗** *斜* [文字](链接) `代码`），保留文字。"""
    return ho._strip_inline_md(text) if hasattr(ho, "_strip_inline_md") else text


# ---- 逐字校准：VLM 给结构/阅读顺序，OCR 给逐字字符；仅在高一致处用 OCR 修 VLM 的改写/漏字 ----

def _norm_chars(s: str) -> str:
    """去掉所有空白，只保留 CJK/字母/数字（用于逐字比对）。"""
    return "".join(ch for ch in s if not ch.isspace())


def _norm_to_orig(s: str) -> list:
    """返回 list，长度=规范化后字符数，每个元素=该字符在原串中的下标（含标点被跳过而压缩）。"""
    out = []
    for i, ch in enumerate(s):
        if not ch.isspace():
            out.append(i)
    return out


def _calibrate_paragraph(vlm_text: str, ocr_text: str, min_ratio: float = 0.82) -> str:
    """逐字校准单段：OCR 与 VLM 高度一致时，只把 VLM 的局部改写/漏字换成 OCR 的字（保留标点）。

    规则：字典完整性比对。若 OCR 与 VLM 整段相似度 >= min_ratio（说明在“读同一段”，OCR 作为
    字形保真源），则用 OCR 的字替换 VLM 的 sub-region 改写（replace）并补回漏字（delete）；
    若相似度低（OCR 明显花字，如首字下沉），保留 VLM 干净阅读。不校 insert（VLM 多出的保留）。
    """
    nv, no = _norm_chars(vlm_text), _norm_chars(ocr_text)
    if not nv or not no:
        return vlm_text
    sm = difflib.SequenceMatcher(None, nv, no, autojunk=False)
    if sm.ratio() < min_ratio:
        return vlm_text
    vm = _norm_to_orig(vlm_text)
    om = _norm_to_orig(ocr_text)
    result = vlm_text
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "replace" and i1 < i2 and j1 < j2:
            vsub = vlm_text[vm[j1]:vm[j2 - 1] + 1]
            osub = ocr_text[om[i1]:om[i2 - 1] + 1]
            if vsub and osub and vsub != osub:
                result = result.replace(vsub, osub, 1)
        elif tag == "delete" and i1 < i2:
            osub = ocr_text[om[i1]:om[i2 - 1] + 1]
            if osub:
                pos = vm[j1] if j1 < len(vm) else len(vlm_text)
                result = result[:pos] + osub + result[pos:]
                # 后续映射下标不再精确，但用于单段内一次 delete，通常安全
    return result


def _page_ocr_text(file_path, page_idx, cache_dir) -> str:
    """渲染物理页 -> RapidOCR -> 按阅读序拼接的逐字文本（带缓存）。失败返回 "". """
    safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', os.path.basename(file_path))
    cp = os.path.join(cache_dir, f"{safe}_p{page_idx + 1:04d}_ocr.txt")
    if os.path.exists(cp):
        return open(cp, encoding="utf-8").read()
    try:
        import numpy as np
        import pypdfium2 as pdfium
        from rapidocr_onnxruntime import RapidOCR
        pdf = pdfium.PdfDocument(file_path)
        arr = np.array(pdf[page_idx].render(scale=1.0).to_pil().convert("RGB"))
        pdf.close()
        res, _ = RapidOCR()(arr)
        items = []
        for li in res or []:
            box, txt = li[0], (li[1] or "").strip()
            if not txt:
                continue
            xs = [p[0] for p in box]; ys = [p[1] for p in box]
            items.append((min(ys), min(xs), txt))
        items.sort(key=lambda a: (round(a[0] / 40), a[1]))
        lines = [it[2] for it in items]
        text = "\n".join(lines)
        with open(cp, "w", encoding="utf-8") as f:
            f.write(text)
        return text
    except Exception:
        return ""


def _best_ocr_window(nv, ocr_lines):
    """在 OCR 行序列里找与某段最匹配的连续行窗口（返回 (ratio, 原文窗口)）。"""
    best_ratio, best_win = 0.0, None
    for i in range(len(ocr_lines)):
        acc = ""
        for j in range(i, min(len(ocr_lines), i + 8)):
            acc += ocr_lines[j]
            na = _norm_chars(acc)
            if len(na) > len(nv) * 1.6:
                break
            r = difflib.SequenceMatcher(None, nv, na).ratio()
            if r > best_ratio:
                best_ratio, best_win = r, acc
    return best_ratio, best_win


def _calibrate_page(page_blocks, ocr_text):
    """逐字校准（安全版）：整段用 OCR 行匹配；仅当 VLM↔OCR 高一致(>=0.82)时用 OCR 修 VLM
    的局部改写/漏字，否则保留 VLM（不引入 OCR 花字、不破坏干净阅读）。标题/图注不校。"""
    if not page_blocks or not ocr_text:
        return page_blocks
    ocr_lines = [ln for ln in ocr_text.split("\n") if ln.strip()]
    if not ocr_lines:
        return page_blocks
    for b in page_blocks:
        if b.get("type") in ("p", "blockquote", "list") and (b.get("text") or "").strip():
            nv = _norm_chars(b["text"])
            if len(nv) < 8:
                continue
            ratio, win = _best_ocr_window(nv, ocr_lines)
            if win and ratio >= 0.80:
                b["text"] = _calibrate_paragraph(b["text"], win)
    return page_blocks


# ============================================================
# 工具：VLM 逐页（带缓存） + 页面解析
# ============================================================

def _vlm_cache_dir(options):
    d = options.get("vlm_cache_dir") or os.path.join(_OCR_CACHE_DIR, "_vlm")
    os.makedirs(d, exist_ok=True)
    return d


def _vlm_page_md(file_path, page_idx, prompt, keys, cache_dir, timeout=180):
    """渲染物理页 -> DeepSeek-VL -> markdown（按页缓存到磁盘）。失败返回 ""。"""
    safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', os.path.basename(file_path))
    ph = hashlib.md5((prompt or "").encode("utf-8")).hexdigest()[:8]
    cp = os.path.join(cache_dir, f"{safe}_p{page_idx + 1:04d}_{ph}.md")
    if os.path.exists(cp):
        return open(cp, encoding="utf-8").read()
    try:
        import pypdfium2 as pdfium
        pdf = pdfium.PdfDocument(file_path)
        pil = pdf[page_idx].render(scale=1.6).to_pil().convert("RGB")
        pdf.close()
    except Exception:
        return ""
    bio = io.BytesIO(); pil.save(bio, format="PNG")
    b64 = base64.b64encode(bio.getvalue()).decode("ascii")
    api_base = os.environ.get("DEEPSEEK_API_BASE", "https://api.deepseek.com")
    md = ""
    for attempt in range(3):
        try:
            md = ho.ocr_page_api(api_base, keys[page_idx % len(keys)] if keys else "",
                                 ho._MODEL_DEEPSEEK_VISION, b64, prompt=prompt, timeout=timeout,
                                 max_tokens=12000)
            if len(md.strip()) >= 30:
                break
            md = ""
        except Exception as e:
            print(f"  [VLM] 第{page_idx + 1}页尝试{attempt + 1}失败: {e}", flush=True)
            md = ""
    try:
        if md:
            with open(cp, "w", encoding="utf-8") as f:
                f.write(md)
    except Exception:
        pass
    return md


# ============================================================
# Markdown -> 块（含图占位符），图占位与 MinerU 图匹配 + 多段图注合并
# ============================================================

def _parse_md_blocks(md):
    blocks = []
    blank_before = True
    for raw in md.split("\n"):
        s = raw.strip()
        if not s:
            blank_before = True
            continue
        if re.match(r'^!\[[^\]]*\]\([^)]*\)', s) or re.match(r'^!\[[^\]]*\]$', s):
            m = re.match(r'^!\[([^\]]*)\]', s)
            blocks.append({"type": "image", "alt": (m.group(1) if m else "fig"), "sep": blank_before})
            blank_before = False
            continue
        m = re.match(r'^(#{1,6})\s+(.+)$', s)
        if m:
            blocks.append({"type": f"h{min(len(m.group(1)), 3)}", "text": _clean_md(m.group(2)), "sep": blank_before})
        elif s.startswith("|") or ("|" in s and re.match(r'^\|?[\s\-:|]+\|?$', s)):
            blocks.append({"type": "table", "text": s, "sep": blank_before})
        elif s.startswith(">"):
            blocks.append({"type": "blockquote", "text": _clean_md(re.sub(r'^>\s?', '', s)), "sep": blank_before})
        elif re.match(r'^\s*(?:[-*+•]|\d+[.、)）])[\s　]', s):
            blocks.append({"type": "list", "text": _clean_md(re.sub(r'^\s*(?:[-*+•]|\d+[.、)）])\s*', '', s)), "sep": blank_before})
        else:
            blocks.append({"type": "p", "text": _clean_md(s), "sep": blank_before})
        blank_before = False
    # 图注合并：**只合并"紧接图占位符、且之间无空行"的短文本**（VLM 用空行把图注与正文隔开）。
    out = []
    for b in blocks:
        if b["type"] == "image":
            b["caption"] = ""
        if b["type"] in ("p", "blockquote") and out and out[-1]["type"] == "image":
            # 只有紧贴图占位符(无空行)且较短 → 视为图注；否则是正文，不并入。
            if not b.get("sep") and len(b["text"]) <= 200:
                out[-1]["caption"] += ("" if not out[-1]["caption"] else "\n") + b["text"]
                continue
        out.append(b)
    return out


def _page_figures(content_list_pg, images_dir):
    figs = []
    for b in content_list_pg or []:
        if b.get("type") == "image":
            img = b.get("content", {}).get("image_source", {}) or {}
            path = (img.get("path") or "") if isinstance(img, dict) else ""
            cap = _text_of_spans(b.get("content", {}).get("image_caption", []))
            bb = b.get("bbox") or [0, 0, 0, 0]
            if not path:
                continue
            fn = os.path.basename(path)
            local = os.path.join(images_dir, fn)
            if not os.path.exists(local):
                continue
            figs.append({"cap": cap, "fn": fn, "file": local,
                         "x0": bb[0], "y0": bb[1], "x1": bb[2], "y1": bb[3]})
    # 关键：**保留 MinerU content_list 的阅读顺序**（MinerU 已按"左栏先、再右栏"排好），
    # 不要按 (y,x) 顶到上重排——那样会把右栏顶部图(box 图)排到左栏图前面，导致图注张冠李戴。
    # 仅对每栏内部按 y 做稳定微调（防个别偏离），但栏序不变。
    if not figs:
        return figs
    # 分栏：按 x 中心聚成 1~2 栏；栏内按 y 排序；栏间按 x0 排序（左栏先）
    # 简化：直接保留 content_list 顺序（它已是最靠谱的阅读序）。
    return figs


def _match_fig(alt, figs, used):
    norm = re.sub(r'\s', '', alt or "")
    for i, f in enumerate(figs):
        if i in used:
            continue
        if norm and norm in re.sub(r'\s', '', f["cap"] or ""):
            used.add(i)
            return f
    for i, f in enumerate(figs):
        if i in used:
            continue
        used.add(i)
        return f
    return None


def _page_to_blocks(md, figs, page, page_w):
    # 装饰图 = 面积远小于本页最大图的图（通常是模块开头的小配图，无图注）。
    # 规则：**不参与图注匹配，单独放置、不配图注**（就地放下，别把内容图的图注给它）。
    content, decorative = [], []
    if figs:
        max_area = max((f["x1"] - f["x0"]) * (f["y1"] - f["y0"]) for f in figs)
        for f in figs:
            area = (f["x1"] - f["x0"]) * (f["y1"] - f["y0"])
            if area < 0.4 * max_area:
                decorative.append(f)
            else:
                content.append(f)
    else:
        content = []

    used = set()
    out = []
    for b in _parse_md_blocks(md):
        t = b["type"]
        if t == "image":
            f = _match_fig(b.get("alt", ""), content, used)
            if f:
                cap = (b.get("caption") or "").strip() or (f["cap"] or "").strip()
                out.append({"type": "image", "src": "images/" + f["fn"], "file": f["file"],
                            "caption": cap, "x0": f["x0"], "x1": f["x1"],
                            "y0": f["y0"], "y1": f["y1"], "page": page, "page_w": page_w})
            else:
                out.append({"type": "p", "text": "[图占位 %s，无裁图]" % b.get("alt", "fig"), "page": page})
            continue
        if t.startswith("h"):
            out.append({"type": t, "text": b.get("text", ""), "page": page})
        elif t == "table":
            rows = [x for x in b["text"].split("\n") if x.strip()]
            cells = []
            for row in rows:
                cells.append([c.strip() for c in row.strip().strip("|").split("|")])
            if cells and len(cells[0]) >= 2:
                out.append({"type": "table",
                            "rows": [{"time": r[0], "event": r[1]} for r in cells if len(r) >= 2],
                            "page": page})
            elif cells:
                out.append({"type": "blockquote", "text": " | ".join(cells[0]), "page": page})
            continue
        elif t == "list":
            out.append({"type": "blockquote", "text": b.get("text", ""), "page": page})
        elif t == "blockquote":
            out.append({"type": "blockquote", "text": b.get("text", ""), "page": page})
        else:
            out.append({"type": "p", "text": b.get("text", ""), "page": page})

    # 装饰图（无图注）+ 未匹配的内容图（保留其自身 MinerU 图注）：按阅读序插到合适位置。
    placed = {o.get("file") for o in out if o.get("type") == "image"}
    unmatched = [f for f in figs if f["file"] not in placed]
    if unmatched:
        # 依 VLM 图占位顺序，把未匹配图按阅读序(内容图顺序)插入到对应内容图之前；
        # 简化：先确定"内容图"在 out 中的阅读位置，再在合适处插每个未匹配图。
        # 这里用"紧随其后内容图"的阅读位置：把未匹配图插到它之前最近的内容图前面。
        def _insert_reading_order(fig):
            # 找阅读序里它后面第一个内容图在 out 中的下标
            after = None
            for f2 in content:
                if (f2["y0"] > fig["y0"]) or (f2["y0"] == fig["y0"] and f2["x0"] >= fig["x0"]):
                    after = f2
                    break
            idx = None
            if after is not None:
                for i, o in enumerate(out):
                    if o.get("type") == "image" and o.get("file") == after["file"]:
                        idx = i
                        break
            img = {"type": "image", "src": "images/" + fig["fn"], "file": fig["file"],
                   "caption": ("" if fig in decorative else (fig["cap"] or "").strip()),
                   "x0": fig["x0"], "x1": fig["x1"], "y0": fig["y0"], "y1": fig["y1"],
                   "page": page, "page_w": page_w}
            out.insert(idx if idx is not None else len(out), img)
        for fig in unmatched:
            _insert_reading_order(fig)
    return out


# ============================================================
# 主入口
# ============================================================

def vlm_to_blocks(file_path: str, options: dict, progress_callback=None) -> list:
    """VLM 混合：DeepSeek-VL 结构 + MinerU 裁图 -> 全书块列表。"""
    from .mineru_engine import run_mineru, _group_mineru_chapters
    from .epub_engine import split_reference_blocks

    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass

    out_root = options.get("mineru_out_root", "")
    if not out_root:
        out_root = os.path.join(_OCR_CACHE_DIR, "_mineru_out")

    print("  [VLM] 运行 MinerU（取裁图）...", flush=True)
    res = run_mineru(file_path, out_root, options, progress_callback=progress_callback)
    content_list = res["content_list"]
    images_dir = res["images_dir"]
    start = int(options.get("page_start") or 0)
    end = int(options.get("page_end") or (len(content_list) - 1))
    end = min(end, len(content_list) - 1)

    keys = ho._deepseek_api_keys()
    if not keys:
        print("  [VLM] 未找到 DEEPSEEK_API_KEY，返回空", flush=True)
        return []
    prompt = options.get("prompt") or os.environ.get("HUNYUAN_PROMPT") or _DEFAULT_PROMPT
    cache_dir = _vlm_cache_dir(options)

    all_blocks = []
    for i in range(start, end + 1):
        page = i + 1
        pg_size = None
        if i < len(res["pdf_info"]):
            pg_size = res["pdf_info"][i].get("page_size")
        page_w = float(pg_size[0]) if pg_size else 0
        if progress_callback:
            try:
                progress_callback("ocr", i - start + 1, end - start + 1, f"VLM 结构识别 {i - start + 1}/{end - start + 1}")
            except Exception:
                pass
        md = _vlm_page_md(file_path, i, prompt, keys, cache_dir)
        figs = _page_figures(content_list[i] if i < len(content_list) else [], images_dir)
        if len(md.strip()) < 30:
            print(f"  [VLM] 第{page}页空/过短，回退该页 MinerU 文本", flush=True)
            blk = []
            for b in (content_list[i] if i < len(content_list) else []):
                t = b.get("type")
                if t == "paragraph":
                    txt = _text_of_spans(b.get("content", {}).get("paragraph_content", [])).strip()
                    if txt:
                        blk.append({"type": "p", "text": txt, "page": page})
                elif t == "title":
                    txt = _text_of_spans(b.get("content", {}).get("title_content", [])).strip()
                    if txt and re.match(r'^\s*第\s*[零一二三四五六七八九十百\d]+\s*[章节篇编部分]', txt):
                        blk.append({"type": "h1", "text": txt, "page": page})
                    elif txt:
                        blk.append({"type": "h2", "text": txt, "page": page})
            for f in figs:
                blk.append({"type": "image", "src": "images/" + f["fn"], "file": f["file"],
                            "caption": (f["cap"] or "").strip(), "x0": f["x0"], "x1": f["x1"],
                            "y0": f["y0"], "y1": f["y1"], "page": page, "page_w": page_w})
            all_blocks.extend(blk)
            continue
        page_blocks = _page_to_blocks(md, figs, page, page_w)
        # 逐字校准：VLM 给结构/阅读顺序，OCR 给逐字字符；高一致处用 OCR 修 VLM 的改写/漏字
        if options.get("vlm_verbatim", True):
            try:
                ocr_txt = _page_ocr_text(file_path, i, cache_dir)
                page_blocks = _calibrate_page(page_blocks, ocr_txt)
            except Exception as _ve:
                print(f"  [VLM] 第{page}页逐字校准失败（{_ve}），跳过", flush=True)
        all_blocks.extend(page_blocks)

    from .toc_engine import group_blocks
    blocks_list = group_blocks(all_blocks, file_path, options)
    blocks_list = [split_reference_blocks(ch) for ch in blocks_list]
    print(f"  [VLM] 转换完成：{len(all_blocks)} 块，{len(blocks_list)} 章")
    return blocks_list


# ============================================================
# 级联引擎：MinerU 全本先跑 + 每页完整性质量门 + 不完整页 VLM 重做
# ============================================================

def _page_needs_vlm(content_page) -> bool:
    """完整性质量门：从 MinerU 免费结果判断这页处理得是否"完整"。

    判据（命中任一即低完整 → 送 VLM）：
    - 空段落占比 > 4%（文字丢失：para_split 丢字 / 图注说明段被并）；
    - 有图且 >50% 的图无图注（说明性"非图n"图注被吞）。
    纯图/图版页（少文多图）不送（MinerU 保留整页图即可）。
    """
    total_p = empty = fig = capless = 0
    for b in content_page:
        t = b.get("type")
        if t == "paragraph":
            total_p += 1
            if not _text_of_spans(b.get("content", {}).get("paragraph_content", [])).strip():
                empty += 1
        elif t == "image":
            fig += 1
            if not _text_of_spans(b.get("content", {}).get("image_caption", [])).strip():
                capless += 1
    if total_p == 0 and fig == 0:
        return False
    if total_p <= 2 and fig >= 1:      # 封面/图版页：以图为主，保留即可
        return False
    if total_p > 0 and empty / total_p > 0.04:
        return True
    if fig > 0 and total_p > 0 and capless / fig > 0.5:
        return True
    return False


def hybrid_to_blocks(file_path: str, options: dict, progress_callback=None) -> list:
    """级联：MinerU 全本先跑（快/免费/可缓存）→ 每页完整性质量门 → 不完整页单独 VLM 重做。

    常规书：大多数页完整性高，走 MinerU（省 80% VLM 成本/时间）；复杂书（多数页面完整度低）
    则大部分页送 VLM。质量门用 MinerU 免费结果（空段落/图注覆盖率），不增加额外开销。
    """
    from .mineru_engine import run_mineru, _mineru_per_page, _group_mineru_chapters
    from .epub_engine import split_reference_blocks

    try:
        from dotenv import load_dotenv
        load_dotenv()
    except Exception:
        pass

    out_root = options.get("mineru_out_root", "")
    if not out_root:
        out_root = os.path.join(_OCR_CACHE_DIR, "_mineru_out")
    print("  [HYBRID] 先跑 MinerU（全本）...", flush=True)
    res = run_mineru(file_path, out_root, options, progress_callback=progress_callback)
    content_list = res["content_list"]
    images_dir = res["images_dir"]
    per_page, _dropped = _mineru_per_page(res, file_path, options, progress_callback)
    start = int(options.get("page_start") or 0)

    keys = ho._deepseek_api_keys()
    prompt = options.get("prompt") or os.environ.get("HUNYUAN_PROMPT") or _DEFAULT_PROMPT
    cache_dir = _vlm_cache_dir(options)

    vlm_count = 0
    for pg in per_page:
        idx = pg["page"] - 1   # page = content_list 全本索引 + 1
        if not (0 <= idx < len(content_list)):
            continue
        if not (_page_needs_vlm(content_list[idx]) and keys):
            continue
        if progress_callback:
            try:
                progress_callback("ocr", 0, 1, f"VLM 重做不完整页 {pg['page']}")
            except Exception:
                pass
        md = _vlm_page_md(file_path, idx, prompt, keys, cache_dir)
        figs = _page_figures(content_list[idx], images_dir)
        pg_size = None
        if idx < len(res["pdf_info"]):
            pg_size = res["pdf_info"][idx].get("page_size")
        page_w = float(pg_size[0]) if pg_size else 0
        if len(md.strip()) >= 30:
            blocks = _page_to_blocks(md, figs, pg["page"], page_w)
            if options.get("vlm_verbatim", True):
                try:
                    blocks = _calibrate_page(blocks, _page_ocr_text(file_path, idx, cache_dir))
                except Exception:
                    pass
            pg["blocks"] = blocks
            vlm_count += 1
        else:
            print(f"  [HYBRID] 第{pg['page']}页 VLM 空/短，保留 MinerU 结果", flush=True)

    all_blocks = [b for pg in per_page for b in pg["blocks"]]
    from .toc_engine import group_blocks
    blocks_list = group_blocks(all_blocks, file_path, options)
    blocks_list = [split_reference_blocks(ch) for ch in blocks_list]
    print(f"  [HYBRID] MinerU 完整页：{len(per_page) - vlm_count} 页；VLM 重做：{vlm_count} 页；"
          f"共 {len(all_blocks)} 块 / {len(blocks_list)} 章")
    return blocks_list
