"""
epub_builder.py — 规范 EPUB 组装器（EPUB 组装）。

把 epub_engine 输出的结构化块（[{type, text}]）组装为高质量 EPUB：
- 每个章节 XHTML + 中文排版 CSS（首行缩进、行高、两端对齐）
- 大章节自动按体积拆分文件（阅读器分页/内存友好，避免单个 1MB 文件）
- NCX + EPUB3 nav 目录（章 → 节 两级）
- 书名页 + 元数据
- 兼容 epub_engine 的 list/footnote/figcaption 块类型

本模块只依赖 ebooklib + 标准库，可在任何安装了 ebooklib 的环境运行。
"""

import os
import re
import hashlib
import html as _html

from . import epub_toc

# ============================================================
# 排版样式
# ============================================================

_STYLE_CSS = """\
@namespace epub "http://www.idpf.org/2007/ops";

body {
  font-family: "Source Han Serif SC", "Noto Serif CJK SC", "Songti SC",
               "SimSun", serif;
  line-height: 1.85;
  font-size: 1em;
  margin: 0;
  padding: 0 0.4em;
  text-align: justify;
}

h1 {
  font-size: 1.7em;
  text-align: center;
  margin: 2.2em 0 1.2em;
  line-height: 1.5;
  font-weight: bold;
  page-break-before: always;
}
h1.first { page-break-before: auto; }
h2 {
  font-size: 1.4em;
  text-align: center;
  margin: 1.8em 0 1em;
  line-height: 1.5;
  font-weight: bold;
  page-break-before: always;
}
h2.first { page-break-before: auto; }
h3 {
  font-size: 1.1em;
  text-align: left;
  margin: 1.3em 0 0.6em;
  line-height: 1.5;
  font-weight: bold;
}
h3.center { text-align: center; }
h4 {
  font-size: 0.95em;
  text-align: left;
  margin: 1.1em 0 0.4em;
  line-height: 1.5;
  font-weight: bold;
}
h4.center { text-align: center; }

p {
  text-indent: 2em;
  margin: 0.4em 0;
  text-align: justify;
}
p.center { text-align: center; text-indent: 0; }
p.footnote {
  font-size: 0.82em;
  color: #555;
  text-indent: 0;
  margin: 0.3em 0 0.3em 1.5em;
}
p.figcaption {
  font-size: 0.88em;
  color: #444;
  text-indent: 0;
  text-align: center;
  margin: 0.5em 0;
}

ul {
  margin: 0.5em 0;
  padding-left: 1.6em;
}
li { margin: 0.28em 0; }

/* 引用/栏外注（HunyuanOCR 的 blockquote 输出） */
blockquote {
  margin: 0.8em 1.2em;
  padding: 0.4em 0.8em;
  border-left: 3px solid #bbb;
  background: #f6f6f6;
  font-size: 0.92em;
  color: #444;
}

/* 表格（HunyuanOCR 的 table 输出） */
table {
  width: 100%;
  border-collapse: collapse;
  margin: 0.8em 0;
  font-size: 0.9em;
}
th, td {
  border: 1px solid #999;
  padding: 0.3em 0.5em;
  text-align: left;
  vertical-align: top;
}
th { background: #eee; font-weight: bold; }

/* 历史年表：无边框两列表格（时间加粗，参考版 noline 样式） */
table.timeline {
  width: 100%;
  border-collapse: collapse;
  margin: 0.8em 0;
  font-size: 0.92em;
}
table.timeline td {
  border: none;
  padding: 0.3em 0.5em;
  text-align: left;
  vertical-align: top;
}
table.timeline td.tl-time {
  width: 22%;
  font-weight: bold;
  white-space: nowrap;
}

/* 插图：按原书比例缩放（块内 style 宽度 = 原书图宽/页宽），居中显示 */
.illustration { text-align: center; margin: 0.9em 0; }
.illustration img {
  max-width: 100%;
  max-height: 88vh;
  height: auto;
  margin: 0 auto;
  box-shadow: 0 1px 4px rgba(0,0,0,0.18);
}

/* 图连图（相邻无文字间隔的图片）横向排列 */
.img-row { display: flex; flex-wrap: wrap; gap: 0.5em; align-items: flex-start; justify-content: center; }
.img-row .illustration { flex: 1 1 0; min-width: 0; margin: 0; }
.img-row .illustration img { max-height: 46vh; }

hr.divider { border: none; border-top: 1px solid #ccc; margin: 1.2em 0; }
p.divider { text-align: center; text-indent: 0; margin: 1.2em 0; color: #444; }

/* 书名页 */
.titlepage { text-align: center; margin-top: 28%; }
.titlepage .book-title {
  font-size: 1.7em; font-weight: bold; line-height: 1.6;
}
.titlepage .book-sub { margin-top: 2em; font-size: 0.95em; color: #555; }
"""

# ============================================================
# 块 → HTML
# ============================================================

def _esc(s: str, quote: bool = False) -> str:
    return _html.escape(s, quote=quote)


def _heading_anchor(btype: str, text: str) -> str:
    """为标题生成稳定锚点 id，供 TOC 小节链接定位（text/chap_00XX.xhtml#sec-xxx）。

    块里有 ``_anchor`` 优先（见 :func:`_assign_heading_anchors`）；否则按标题文本生成短哈希，
    避免中文长标题直接进 URL。
    """
    return f"sec-{hashlib.md5((btype + '|' + text).encode('utf-8')).hexdigest()[:10]}"


def _assign_heading_anchors(chapters_blocks: list) -> None:
    """为全书标题块分配**唯一**的 ``_anchor`` id（原地写入块字典）。

    旧实现每个标题各自按 "类型+文本" 哈希：同一章里出现两个同名标题
    （如两个"本章小结"/"思考题"）会生成相同 ``id``，导致 EPUB/XHTML 里 id 重复、
    目录链接跳到错误位置、EPUBCheck 报错。这里用全书去重表兜底，重复时追加 ``-2``/``-3``。
    """
    used = set()
    for blocks in chapters_blocks or []:
        for b in blocks or []:
            if b.get("type") not in ("h1", "h2", "h3", "h4"):
                continue
            text = (b.get("text") or "").strip()
            if not text:
                continue
            base = _heading_anchor(b["type"], text)
            anchor = base
            n = 2
            while anchor in used:
                anchor = f"{base}-{n}"
                n += 1
            used.add(anchor)
            b["_anchor"] = anchor


def blocks_to_html(blocks: list, first_file: bool = False) -> str:
    """结构化块列表 → XHTML body 片段。

    first_file: 该文件是否为章节拆分后的首个文件（决定 h1 分页行为）。
    """
    parts = []
    seen_first_heading = False
    _skip_to = -1
    for idx, b in enumerate(blocks):
        if idx <= _skip_to:
            continue
        btype = b.get("type", "p")
        text = b.get("text") or ""

        if btype == "image":
            # 收集连续 image 块（相邻无文字/其它块）。≥2 张 → 横向 flex 排列。
            run = [b]
            k = idx + 1
            while k < len(blocks) and blocks[k].get("type") == "image":
                run.append(blocks[k]); k += 1
            cells = []
            for b in run:
                src = (b.get("src") or "").strip()
                if not src:
                    continue
                if not src.startswith("../"):
                    src = "../" + src
                cap = (b.get("caption") or "").strip()
                cap_html = f'<p class="figcaption">{_esc(cap)}</p>' if cap else ""
                bw = float(b.get("x1") or 0) - float(b.get("x0") or 0)
                pw = float(b.get("page_w") or 0)
                if bw > 0 and pw > 0:
                    pct = max(0.35, min(0.92, bw / pw))
                    width_style = f' style="width:{pct * 100:.0f}%"'
                else:
                    width_style = ""
                cells.append(
                    f'<div class="illustration"><img src="{_esc(src, quote=True)}" '
                    f'alt="插图"{width_style}/>{cap_html}</div>')
            if len(run) > 1 and len(cells) > 1:
                parts.append('<div class="img-row">' + "".join(cells) + '</div>')
            else:
                parts.extend(cells)
            _skip_to = k - 1  # 跳过已处理的连续图块
            continue

        if btype == "table" and b.get("rows"):
            # 历史年表两列表格：rows=[{"time":..., "event":...}]（无 text 字段，需在空文本判断前处理）
            trs = []
            for r in b["rows"]:
                trs.append(f'<tr><td class="tl-time">{_esc(r.get("time", ""))}</td>'
                           f'<td>{_esc(r.get("event", ""))}</td></tr>')
            parts.append(f'<table class="timeline"><tbody>{"".join(trs)}</tbody></table>')
            continue

        if not text.strip():
            continue

        if btype in ("h1", "h2"):
            cls = "first" if (first_file and not seen_first_heading) else ""
            seen_first_heading = True
            _anchor = b.get("_anchor") or _heading_anchor(btype, text)
            if _anchor:
                tag = f'<{btype} id="{_anchor}"' + (f' class="{cls}"' if cls else "") + ">"
            else:
                tag = f'<{btype} class="{cls}">' if cls else f"<{btype}>"
            parts.append(f"{tag}{_esc(text)}</{btype}>")
        elif btype == "h3":
            _anchor = b.get("_anchor") or _heading_anchor(btype, text)
            _id = f' id="{_anchor}"' if _anchor else ""
            if b.get("center"):
                parts.append(f'<h3{_id} class="center">{_esc(text)}</h3>')
            else:
                parts.append(f"<h3{_id}>{_esc(text)}</h3>")
        elif btype == "h4":
            _anchor = b.get("_anchor") or _heading_anchor(btype, text)
            _id = f' id="{_anchor}"' if _anchor else ""
            if b.get("center"):
                parts.append(f'<h4{_id} class="center">{_esc(text)}</h4>')
            else:
                parts.append(f"<h4{_id}>{_esc(text)}</h4>")
        elif btype == "list":
            items = [ln for ln in text.split("\n") if ln.strip()]
            lis = "\n".join(f"<li>{_esc(ln.strip())}</li>" for ln in items)
            parts.append(f"<ul>\n{lis}\n</ul>")
        elif btype == "footnote":
            parts.append(f'<p class="footnote">{_esc(text)}</p>')
        elif btype == "figcaption":
            parts.append(f'<p class="figcaption">{_esc(text)}</p>')
        elif btype == "divider":
            parts.append('<p class="divider">* * *</p>')
        elif btype == "blockquote":
            parts.append(f'<blockquote>{_esc(text)}</blockquote>')
        elif btype == "table":
            parts.append(_table_to_html(text))
        else:  # p
            # 所有段落统一首行缩进 2em（CSS p{text-indent:2em}）；图注用 p.figcaption 不缩进
            if b.get("center"):
                parts.append(f'<p class="center">{_esc(text)}</p>')
            else:
                parts.append(f"<p>{_esc(text)}</p>")
    return "\n".join(parts)


# ============================================================
# 章节拆分（大章 → 多文件）
# ============================================================

def split_chapter_blocks(blocks: list, target_chars: int = 22000) -> list:
    """把一章的块列表按累计字符数拆成若干份（每份一个 XHTML 文件）。

    优先在 h2/h3 之前拆分（标题归属新文件）；无标题时在段落边界拆分。
    返回 list of (blocks_slice, is_first)。
    """
    total = sum(len((b.get("text") or "")) for b in blocks)
    if total <= target_chars or len(blocks) < 2:
        return [(blocks, True)]

    chunks = []
    cur = []
    cur_chars = 0
    for b in blocks:
        sz = len(b.get("text") or "")
        # 当前块已超目标时开新文件；优先标题块，其次任何块（段落边界）
        if cur and cur_chars >= target_chars:
            chunks.append(cur)
            cur = []
            cur_chars = 0
        cur.append(b)
        cur_chars += sz
    if cur:
        chunks.append(cur)

    # 合并过小尾块（< 40% 目标），避免出现只有几行的文件
    if len(chunks) > 1:
        tail = chunks[-1]
        tail_chars = sum(len((b.get("text") or "")) for b in tail)
        if tail_chars < target_chars * 0.4:
            chunks[-2].extend(tail)
            chunks.pop()

    return [(c, i == 0) for i, c in enumerate(chunks)]


# ============================================================
# EPUB 组装
# ============================================================

def build_epub(book_name: str, chapters_blocks: list, out_path: str,
               options: dict = None) -> bool:
    """把结构化章节块组装为 EPUB 文件。

    Args:
        book_name: 书名
        chapters_blocks: list of list of blocks（每章一个块列表）
        out_path: 输出 .epub 路径
        options: dict，可含
            author: 作者（默认留空）
            language: 语言（默认 zh）
            description: 描述
            identifier: 自定义 ID
            split_chars: 大章拆分的字符阈值（默认 22000）

    Returns:
        是否成功
    """
    options = options or {}
    try:
        from ebooklib import epub
    except ImportError:
        print("  [EPUB] 缺少 ebooklib 依赖（pip install ebooklib）")
        return False

    split_chars = int(options.get("split_chars", 22000))
    author = options.get("author") or ""
    language = options.get("language") or "zh"

    try:
        book = epub.EpubBook()
        ident = options.get("identifier") or hashlib.md5(
            (book_name + str(len(chapters_blocks))).encode("utf-8")).hexdigest()[:16]
        book.set_identifier(ident)
        # 完整书名：主书名 + 副标题（如“人类简史：从动物到上帝”）
        full_title = book_name
        if options.get("subtitle"):
            sub = str(options["subtitle"]).strip()
            if sub and sub not in book_name:
                full_title = f"{book_name}：{sub}"
        book.set_title(full_title)
        book.set_language(language)
        if author:
            book.add_author(author)
        if options.get("description"):
            book.add_metadata("DC", "description", options["description"])
        if options.get("publisher"):
            book.add_metadata("DC", "publisher", options["publisher"])
        if options.get("isbn"):
            # ebooklib 的 others dict 属性名含冒号会抛 Invalid attribute name，
            # 需用 Clark 命名空间格式 {OPF-NS}scheme 才能正确写出 opf:scheme="ISBN"
            from ebooklib.epub import NAMESPACES as _EPUB_NS
            book.add_metadata("DC", "identifier", options["isbn"],
                              {"{%s}scheme" % _EPUB_NS["OPF"]: "ISBN"})
        if options.get("date"):
            book.add_metadata("DC", "date", options["date"])

        # ---- 封面图（扫描版第 1 页提取，参考版 meta name="cover" 同款）----
        cover_path = options.get("cover") or ""
        if cover_path and os.path.exists(cover_path):
            try:
                with open(cover_path, "rb") as f:
                    cover_bytes = f.read()
                book.set_cover("images/cover.jpeg", cover_bytes, create_page=False)
            except Exception as e:
                print(f"  [EPUB] 封面写入失败: {e}")

        # ---- 样式 ----
        css_item = epub.EpubItem(
            uid="style",
            file_name="css/style.css",
            media_type="text/css",
            content=_STYLE_CSS.encode("utf-8"),
        )
        book.add_item(css_item)

        # ---- 书名页 ----
        title_html = (
            '<div class="titlepage">'
            f'<p class="book-title">{_esc(book_name)}</p>'
            f'<p class="book-sub">{_esc(author)}</p>'
            "</div>"
        )
        title_item = epub.EpubHtml(
            title="书名页", file_name="text/title.xhtml", lang=language)
        title_item.content = _xhtml_doc(title_html)
        # HTML 在 text/ 子目录，CSS 链接需 ../ 前缀（ebooklib 默认用 file_name 作 href 会解析错）
        title_item.add_link(href="../css/style.css", rel="stylesheet", type="text/css")
        book.add_item(title_item)

        # ---- 章节 ----
        spine_items = [title_item]
        file_no = 0
        img_no = 0
        # 预收集插图：所有 image 块的 src（EPUB 内路径）→ 本地文件
        image_files = {}
        for blocks in chapters_blocks:
            for b in blocks or []:
                if b.get("type") == "image" and b.get("src") and b.get("file"):
                    image_files[b["src"]] = b["file"]

        # 标题锚点预分配（全书唯一；避免同名标题产生重复 id，TOC 与正文共用同一份）
        _assign_heading_anchors(chapters_blocks)

        # 目录树（两级：章 → 节）。章标题取组内首个 h1/h2/h3 标题块（清洗后作为目录名）；
        # 章内更深层的 h2/h3/h4 作为节候选，统一交给 epub_toc 清洗/去噪/限额，
        # 由 to_ebooklib_toc 转成 ebooklib 目录（无节标题的章只输出一个 Link，
        # 不再出现「父 Section + 同名子 Link」的重复目录项）。
        toc_nodes = []
        for ci, blocks in enumerate(chapters_blocks):
            if not blocks:
                continue
            # 章标题：组内第一个 h1/h2/h3 标题块；找不到（纯图片/无标题块）用"第N章"兜底
            chap_block = None
            for b in blocks:
                if b.get("type") in ("h1", "h2", "h3") and (b.get("text") or "").strip():
                    chap_block = b
                    break
            raw_chap_title = (chap_block.get("text") or "").strip() if chap_block else ""
            chap_title = epub_toc.normalize_title(raw_chap_title) or f"第{ci + 1}章"
            chap_level = int(chap_block.get("type")[1]) if chap_block else 0
            node = {"title": chap_title, "href": "", "children": []}

            chunks = split_chapter_blocks(blocks, target_chars=split_chars)
            for k, (slice_blocks, is_first) in enumerate(chunks):
                file_no += 1
                fname = f"text/chap_{file_no:04d}.xhtml"
                item = epub.EpubHtml(
                    title=chap_title if k == 0 else f"{chap_title}（续）",
                    file_name=fname,
                    lang=language,
                )
                body = blocks_to_html(slice_blocks, first_file=is_first)
                item.content = _xhtml_doc(body)
                # HTML 在 text/ 子目录，CSS 链接需 ../ 前缀
                item.add_link(href="../css/style.css", rel="stylesheet", type="text/css")
                book.add_item(item)
                spine_items.append(item)
                if k == 0:
                    node["href"] = fname
                # 收集本文件内的节标题候选：比章标题更深的 h2/h3/h4。
                # 锚点 id 与 blocks_to_html 里的 _heading_anchor 保持一致，href 用 文件#锚点
                # 让 TOC 小节真正定位到正文，而非一律跳到章首页。
                for _b in slice_blocks:
                    _btype = _b.get("type")
                    if _btype not in ("h2", "h3", "h4") or _b is chap_block:
                        continue
                    _raw_text = _b.get("text") or ""
                    if not _raw_text.strip():
                        continue
                    _lv = int(_btype[1])
                    if _lv <= chap_level:
                        continue
                    node["children"].append({
                        "title": _raw_text,
                        "href": f"{fname}#{_b.get('_anchor') or _heading_anchor(_btype, _raw_text)}",
                        "children": [],
                        "level": _lv,
                        "kind": "section",
                    })
            toc_nodes.append(node)

        # 清洗目录树：规范化标题、去噪（图注/盒状标题/页码残留等）、去重、最多两级；
        # 总条目 > 250 时自动 strict 收窄（保留全部章，只保留编号型节）。
        tree = epub_toc.clean_tree(toc_nodes)
        if not tree:
            # 全书没有可用标题（空章节/纯图片）：至少给正文一个入口，避免空 nav。
            fallback_title = epub_toc.normalize_title(book_name) or "正文"
            tree = [{"title": fallback_title, "href": "text/title.xhtml", "children": []}]
        book.toc = epub_toc.to_ebooklib_toc(tree)
        book.add_item(epub.EpubNcx())
        book.add_item(epub.EpubNav(title="目录"))

        # ---- 插图：写入 EPUB（manifest 注册，供 <img src> 引用）----
        for src, fpath in image_files.items():
            try:
                with open(fpath, "rb") as f:
                    content = f.read()
                media = "image/jpeg" if src.lower().endswith((".jpg", ".jpeg")) else "image/png"
                img_no += 1
                book.add_item(epub.EpubImage(
                    uid=f"img-{img_no:04d}",
                    file_name=src,
                    media_type=media,
                    content=content,
                ))
            except Exception as e:
                print(f"  [EPUB] 插图写入失败 {src}: {e}")

        book.spine = ["nav"] + spine_items

        # 原子写：先写临时文件，成功后 os.replace 覆盖目标。
        # 这样中途崩溃/中断不会留下损坏的 .epub，也不会破坏上一次的成品。
        tmp_path = out_path + ".tmp"
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            epub.write_epub(tmp_path, book, {"raise_exceptions": True})
            if not os.path.exists(tmp_path):
                print(f"  [EPUB] 写入失败（临时文件未生成）: {tmp_path}")
                return False
            os.replace(tmp_path, out_path)
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        return True
    except Exception as e:
        print(f"  [EPUB] 生成失败: {e}")
        import traceback
        traceback.print_exc()
        return False


def _table_to_html(text: str) -> str:
    """Markdown 表格块（多行，`|` 分隔，首行表头）→ 简易 HTML 表格。"""
    rows = []
    for ln in text.split("\n"):
        ln = ln.strip()
        if not ln or re.match(r'^\|?[\s\-:|]+\|?$', ln) and "-" in ln:
            continue  # 分隔行
        cells = [c.strip() for c in ln.strip("|").split("|")]
        rows.append(cells)
    if not rows:
        return ""
    head = rows[0]
    body = rows[1:]
    thead = "".join(f"<th>{_esc(c)}</th>" for c in head)
    trs = []
    for r in body:
        tds = "".join(f"<td>{_esc(c)}</td>" for c in r)
        trs.append(f"<tr>{tds}</tr>")
    return f"<table><thead><tr>{thead}</tr></thead><tbody>{''.join(trs)}</tbody></table>"


def _xhtml_doc(body: str) -> str:
    """包一个完整 XHTML 文档（不带 XML 声明：lxml 解析 str 时拒绝 encoding 声明）。"""
    return (
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops" lang="zh" xml:lang="zh">\n'
        "<head>\n"
        '<meta charset="utf-8"/>\n'
        "<title>Chapter</title>\n"
        "</head>\n"
        f"<body>\n{body}\n</body>\n</html>"
    )
