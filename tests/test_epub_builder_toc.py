# -*- coding: utf-8 -*-
"""``build_epub`` 端到端 TOC 回归测试：真实组装 EPUB 后解析 nav.xhtml / toc.ncx。

覆盖 TOC 修复在组装器侧的用户可见问题（单元测试见 ``tests/test_epub_toc.py``）：

- 章没有节标题时旧版 nav 出现「父 Section + 同名子 Link」重复项（现在章只出现一次）；
- 旧版只收 h2、漏掉 h3 的节标题（现在更深层的 h2/h3/h4 都收为节，最多两级）；
- 图/表题注（``图4.1 …``）、教材盒状标题（``学习目标`` 等重复标题）混进目录；
- 条目爆炸（>250）时没有收窄（现在 strict 收窄，超硬上限再降级 chapters-only）；
- nav.xhtml / toc.ncx 必须是合法 XML、目录一致，且每个 href 都指向 zip 内真实文件、
  每个 ``#锚点`` 都真实存在于目标 XHTML。
"""

import posixpath
import zipfile

import lxml.etree as ET

from pdfscan2epub.epub_builder import build_epub

XHTML = "http://www.w3.org/1999/xhtml"
OPS = "http://www.idpf.org/2007/ops"
NCX = "http://www.daisy.org/z3986/2005/ncx/"


# ============================================================
# 解析辅助
# ============================================================

def _parse(xml):
    """解析 XML 字符串（lxml 不接受 str 里的 encoding 声明，先编码）。"""
    if isinstance(xml, str):
        xml = xml.encode("utf-8")
    return ET.fromstring(xml)


def _flatten_nav(nav_xml):
    """从 ``nav.xhtml`` 文本提取 [(depth, title, href), ...]（按先序）。"""
    root = _parse(nav_xml)
    nav = root.find(".//{%s}nav" % XHTML)
    assert nav is not None, "nav.xhtml 缺少 <nav>"
    assert nav.get("{%s}type" % OPS) == "toc", "nav 缺少 epub:type=toc"
    out = []

    def walk(ol, depth):
        for li in ol:
            if not isinstance(li.tag, str) or not li.tag.endswith("}li"):
                continue
            a = li.find("{%s}a" % XHTML)
            if a is not None:
                title = "".join(a.itertext())
                href = a.get("href") or ""
            else:  # 无 href 节点渲染为 span
                span = li.find("{%s}span" % XHTML)
                title = "".join(span.itertext()) if span is not None else ""
                href = ""
            out.append((depth, title, href))
            for child in li:
                if isinstance(child.tag, str) and child.tag.endswith("}ol"):
                    walk(child, depth + 1)

    for ol in nav:
        if isinstance(ol.tag, str) and ol.tag.endswith("}ol"):
            walk(ol, 1)
    return out


def _flatten_ncx(ncx_xml):
    """从 ``toc.ncx`` 文本提取 [(depth, title, src), ...]（按先序）。"""
    root = _parse(ncx_xml)
    assert root.tag == "{%s}ncx" % NCX, "NCX 根节点命名空间/标签错误"
    nav_map = root.find("{%s}navMap" % NCX)
    assert nav_map is not None, "NCX 缺少 navMap"
    out = []

    def walk(parent, depth):
        for np in parent:
            if not isinstance(np.tag, str) or not np.tag.endswith("}navPoint"):
                continue
            text = np.find("{%s}navLabel/{%s}text" % (NCX, NCX))
            content = np.find("{%s}content" % NCX)
            assert content is not None, "navPoint 缺少 content"
            out.append((depth, "".join(text.itertext()) if text is not None else "",
                        content.get("src") or ""))
            walk(np, depth + 1)

    walk(nav_map, 1)
    return out


def _zip_nav_path(z):
    """在 zip 内定位 nav.xhtml 的完整路径。"""
    candidates = [n for n in z.namelist() if n.endswith("nav.xhtml")]
    assert candidates, "EPUB 内没有 nav.xhtml"
    return candidates[0]


def _zip_content_opf(z):
    """定位 OPF 文件路径。"""
    candidates = [n for n in z.namelist() if n.endswith(".opf")]
    assert candidates, "EPUB 内没有 OPF"
    return candidates[0]


def _assert_hrefs_resolve(z, entries, base_path):
    """每个 TOC href 都指向 zip 内真实文件；带 ``#锚点`` 时锚点 id 必须存在。"""
    names = set(z.namelist())
    base_dir = posixpath.dirname(base_path)
    for _, title, href in entries:
        assert href, "TOC 条目缺少 href: %r" % title
        file_part, _, anchor = href.partition("#")
        target = posixpath.normpath(posixpath.join(base_dir, file_part))
        assert target in names, "TOC href 指向不存在的文件: %r -> %r" % (title, href)
        if anchor:
            doc = _parse(z.read(target))
            ids = {el.get("id") for el in doc.iter() if isinstance(el.tag, str)}
            assert anchor in ids, "TOC 锚点不存在: %r -> %r" % (title, href)


def _assert_no_parent_child_duplicates(entries):
    """顶层条目后面紧跟的子条目不得与父条目同名（旧版 Section+Link 重复的回归）。"""
    for idx, (depth, title, _) in enumerate(entries):
        if depth != 1:
            continue
        next_idx = idx + 1
        if next_idx < len(entries) and entries[next_idx][0] > depth:
            assert entries[next_idx][1] != title, "父/子同名目录项: %r" % title


# ============================================================
# 端到端：build_epub 生成的 EPUB 的 nav / ncx
# ============================================================

SAMPLE_CHAPTERS = [
    [
        {"type": "h1", "text": "第1章现代生活中的心理调适"},
        {"type": "h2", "text": "学习目标"},
        {"type": "h2", "text": "1.1 心理学的科学方法"},
        {"type": "h3", "text": "1.1.1 实验研究"},
        {"type": "p", "text": "正文。"},
    ],
    [
        {"type": "h2", "text": "第2章 人格理论"},
        {"type": "h3", "text": "2.1 弗洛伊德的精神分析"},
        {"type": "h3", "text": "2.2 人本主义理论"},
        {"type": "h2", "text": "图4.1 人类神经系统"},
        {"type": "p", "text": "正文。"},
    ],
    [
        {"type": "h1", "text": "第3章 压力及其影响"},
        {"type": "p", "text": "正文。"},
    ],
]


def test_build_epub_end_to_end_toc(tmp_path):
    out = tmp_path / "toc_test.epub"
    ok = build_epub("测试书 & 副标题", SAMPLE_CHAPTERS, str(out), {"identifier": "urn:test:42"})
    assert ok and out.exists()

    z = zipfile.ZipFile(str(out))
    names = z.namelist()
    nav_path = _zip_nav_path(z)
    opf_path = _zip_content_opf(z)
    ncx_path = next(n for n in names if n.endswith("toc.ncx"))

    # OPF：nav 的 manifest properties 与 spine toc 指向 ncx
    opf_root = _parse(z.read(opf_path))
    opf_ns = "http://www.idpf.org/2007/opf"
    nav_items = [
        it for it in opf_root.findall(".//{%s}item" % opf_ns)
        if (it.get("properties") or "") == "nav"
    ]
    assert len(nav_items) == 1
    spine = opf_root.find("{%s}spine" % opf_ns)
    assert spine is not None and spine.get("toc") == "ncx"

    nav_entries = _flatten_nav(z.read(nav_path))
    ncx_entries = _flatten_ncx(z.read(ncx_path))
    titles = [t for _, t, _ in nav_entries]
    ncx_titles = [t for _, t, _ in ncx_entries]

    # nav 与 ncx 一致（层级 + 标题 + href）
    assert [(d, t) for d, t, _ in nav_entries] == [(d, t) for d, t, _ in ncx_entries]
    assert [h for _, _, h in nav_entries] == [h for _, _, h in ncx_entries]

    # 章只出现一次（根因 (a) 回归）：无「父 + 同名子」重复；h1-only 的章也必须只出现一次
    for chapter_title in (
        "第1章 现代生活中的心理调适",
        "第2章 人格理论",
        "第3章 压力及其影响",
    ):
        assert titles.count(chapter_title) == 1, "章在 nav 中出现多次: %r" % chapter_title
        assert ncx_titles.count(chapter_title) == 1, "章在 ncx 中出现多次: %r" % chapter_title
    assert len(titles) == len(set(titles)), "目录存在重复标题: %r" % titles
    _assert_no_parent_child_duplicates(nav_entries)
    _assert_no_parent_child_duplicates(ncx_entries)

    # 节标题正确：h3 被收为节；噪声被过滤（根因 (b)(c)）
    assert "1.1 心理学的科学方法" in titles
    assert "1.1.1 实验研究" in titles
    assert "2.1 弗洛伊德的精神分析" in titles
    assert "2.2 人本主义理论" in titles
    assert "学习目标" not in titles
    assert "图4.1 人类神经系统" not in titles

    # 所有 href 都指向 zip 内真实文件；锚点 id 必须存在于目标 XHTML（nav + ncx 各校验一遍）
    _assert_hrefs_resolve(z, nav_entries, nav_path)
    _assert_hrefs_resolve(z, ncx_entries, ncx_path)

    # NCX dtb:uid 必须等于 OPF 的 unique-identifier 值
    ncx_root = _parse(z.read(ncx_path))
    ncx_uid = ncx_root.find(".//{%s}meta[@name='dtb:uid']" % NCX)
    assert ncx_uid is not None
    unique_id = opf_root.get("unique-identifier")
    dc_ids = [
        el.text for el in opf_root.findall(".//{http://purl.org/dc/elements/1.1/}identifier")
    ]
    assert unique_id and dc_ids and ncx_uid.get("content") == dc_ids[0]


def _long_book_chapters(chapters=8, unnumbered_per_chapter=40):
    """构造 8 章 × (40 个非编号节 + 2 个编号节 + 重复盒状标题) 的「长目录」书。

    原始候选条目 = 8 + 8 × 44 = 360 条，远超 strict 阈值 250。
    """
    chapters_blocks = []
    for i in range(chapters):
        ch = i + 1
        blocks = [{"type": "h1", "text": "第%d章 主题%d" % (ch, ch)}]
        blocks += [
            {"type": "h2", "text": "分析话题%d-%d" % (ch, j + 1)}
            for j in range(unnumbered_per_chapter)
        ]
        blocks += [
            {"type": "h2", "text": "模块%d.1 核心概念" % ch},
            {"type": "h2", "text": "%d.1 编号小节" % ch},
        ]
        # 每章重复出现的教材盒状标题 / 图注：应被清洗，不得进目录
        blocks += [
            {"type": "h2", "text": "学习目标"},
            {"type": "h2", "text": "图4.1 本章示意图"},
            {"type": "p", "text": "正文。"},
        ]
        chapters_blocks.append(blocks)
    return chapters_blocks


def test_build_epub_long_toc_strict_shrinks(tmp_path):
    """条目 > 250 的长目录：strict 收窄为「章 + 编号节」，非编号节/噪声不进目录。"""
    out = tmp_path / "long_toc.epub"
    chapters = _long_book_chapters()
    assert build_epub("长目录书", chapters, str(out), {"identifier": "urn:test:long"})

    z = zipfile.ZipFile(str(out))
    nav_path = _zip_nav_path(z)
    ncx_path = next(n for n in z.namelist() if n.endswith("toc.ncx"))
    nav_entries = _flatten_nav(z.read(nav_path))
    ncx_entries = _flatten_ncx(z.read(ncx_path))
    titles = [t for _, t, _ in nav_entries]

    # strict：8 章 + 8 × 2 个编号节 = 24 条（原始候选 360 条，未收窄时远超 250）
    assert len(nav_entries) == 24, "strict 收窄结果不符: %r" % titles
    assert len(titles) < 250
    assert [(d, t) for d, t, _ in nav_entries] == [(d, t) for d, t, _ in ncx_entries]

    for ch in range(1, 9):
        chapter_title = "第%d章 主题%d" % (ch, ch)
        assert titles.count(chapter_title) == 1
        assert "模块%d.1 核心概念" % ch in titles
        assert "%d.1 编号小节" % ch in titles

    # 非编号节被 strict 丢弃；重复盒状标题 / 图注被噪声规则丢弃
    assert not any(t.startswith("分析话题") for t in titles)
    assert "学习目标" not in titles
    assert not any("图4.1" in t for t in titles)
    _assert_no_parent_child_duplicates(nav_entries)
    _assert_hrefs_resolve(z, nav_entries, nav_path)
    _assert_hrefs_resolve(z, ncx_entries, ncx_path)


def test_build_epub_without_any_heading_does_not_crash(tmp_path):
    out = tmp_path / "no_heading.epub"
    chapters = [
        [{"type": "p", "text": "只有正文，没有标题。"}],
        [],
        [{"type": "image", "src": "images/x.png", "file": str(tmp_path / "x.png")}],
    ]
    (tmp_path / "x.png").write_bytes(
        # 1x1 PNG
        bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"
            "0000000a49444154789c6360000002000154a24f5f0000000049454e44ae426082"
        )
    )
    assert build_epub("无标题书", chapters, str(out), {}) is True
    z = zipfile.ZipFile(str(out))
    nav_entries = _flatten_nav(z.read(_zip_nav_path(z)))
    # 兜底标题：无标题块 → "第N章"
    assert [t for _, t, _ in nav_entries] == ["第1章", "第3章"]
    assert build_epub("空书", [], str(tmp_path / "empty.epub"), {}) is True
