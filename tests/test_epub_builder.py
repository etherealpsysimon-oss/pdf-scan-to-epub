"""EPUB 组装器测试：合成章节块 → 合法 EPUB（mimetype/目录/正文）。"""

import zipfile

from pdfscan2epub.epub_builder import build_epub

CHAPTERS = [
    [
        {"type": "h1", "text": "第一章 引言"},
        {"type": "p", "text": "这是第一段正文。" * 3},
        {"type": "p", "text": "这是第二段正文。" * 3},
        {"type": "h2", "text": "1.1 背景"},
        {"type": "p", "text": "背景介绍。" * 5},
    ],
    [
        {"type": "h1", "text": "第二章 方法"},
        {"type": "p", "text": "方法描述。" * 5},
        {"type": "blockquote", "text": "引用的一段话。"},
    ],
]


def test_build_epub_structure(tmp_path):
    out = tmp_path / "book.epub"
    assert build_epub("测试书", CHAPTERS, str(out), {"author": "测试作者"})

    assert out.exists() and out.stat().st_size > 1000
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        # EPUB 规范要求 mimetype 是第一个条目且不压缩
        assert names[0] == "mimetype"
        assert z.read("mimetype") == b"application/epub+zip"
        assert any(n.endswith(".opf") for n in names)
        assert any(n.endswith("nav.xhtml") for n in names)
        assert any(n.endswith(".ncx") for n in names)

        html = "\n".join(
            z.read(n).decode("utf-8", "replace")
            for n in names if n.endswith((".xhtml", ".html"))
        )
        assert "引言" in html
        assert "方法描述" in html

        opf = z.read(next(n for n in names if n.endswith(".opf"))).decode("utf-8", "replace")
        assert "测试作者" in opf


def test_build_epub_split_large_chapter(tmp_path):
    """超过 split_chars 的大章应拆成多个 XHTML 文件。"""
    big = [{"type": "h1", "text": "大章"}]
    big += [{"type": "p", "text": "测试内容" * 200} for _ in range(8)]
    out = tmp_path / "big.epub"
    assert build_epub("大书", [big], str(out), {"split_chars": 3000})
    with zipfile.ZipFile(out) as z:
        xhtml = [n for n in z.namelist() if n.endswith(".xhtml") and "nav" not in n]
        assert len(xhtml) >= 2


def test_duplicate_heading_anchors_are_unique(tmp_path):
    """同一章内两个同名标题必须得到不同 id（旧实现会生成重复 id）。"""
    import re

    chapters = [[
        {"type": "h1", "text": "第一章"},
        {"type": "p", "text": "正文"},
        {"type": "h2", "text": "本章小结"},
        {"type": "p", "text": "小结一"},
        {"type": "h2", "text": "本章小结"},
        {"type": "p", "text": "小结二"},
    ]]
    out = tmp_path / "dup_anchor.epub"
    assert build_epub("重复标题书", chapters, str(out))
    with zipfile.ZipFile(out) as z:
        ids = []
        for name in z.namelist():
            if name.endswith((".xhtml", ".html")):
                ids += re.findall(r'id="(sec-[^"]+)"', z.read(name).decode("utf-8", "replace"))
    assert ids, "未生成任何标题锚点"
    assert len(ids) == len(set(ids)), f"存在重复 id: {ids}"
    assert any(i.endswith("-2") for i in ids)


def test_atomic_write_leaves_no_tmp_file(tmp_path):
    out = tmp_path / "atomic.epub"
    assert build_epub("原子写", [[{"type": "h1", "text": "章"}, {"type": "p", "text": "文"}]],
                      str(out))
    assert out.exists()
    assert not (tmp_path / "atomic.epub.tmp").exists()


def test_split_chapter_blocks():
    from pdfscan2epub.epub_builder import split_chapter_blocks

    blocks = [{"type": "h1", "text": "章"}] + [
        {"type": "p", "text": "字" * 500} for _ in range(10)
    ]
    parts = split_chapter_blocks(blocks, target_chars=1200)
    assert len(parts) >= 2
    # 返回 [(blocks_slice, is_first), ...]
    assert parts[0][1] is True
    assert parts[0][0][0]["text"] == "章"
