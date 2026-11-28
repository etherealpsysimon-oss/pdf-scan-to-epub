"""文本清理/章节切分辅助函数测试（纯函数，不依赖外部服务）。"""

from pdfscan2epub import doc_common, epub_engine


def test_cn_num():
    assert doc_common._cn_num(3) == "三"
    assert doc_common._cn_num(12) == "十二"
    assert doc_common._cn_num(20) == "二十"
    assert doc_common._cn_num(99) == "九十九"


def test_clean_chapter_title():
    assert doc_common.clean_chapter_title("第3章 测试12") == "第3章测试"
    assert doc_common.clean_chapter_title("第 3 章  章 章") == "第3章"


def test_split_blocks_into_chapters():
    blocks = [
        {"type": "h1", "text": "A"},
        {"type": "p", "text": "x"},
        {"type": "h2", "text": "B"},
        {"type": "p", "text": "y"},
        {"type": "p", "text": "z"},
    ]
    chapters = doc_common.split_blocks_into_chapters(blocks)
    assert len(chapters) == 2
    assert chapters[0][0]["text"] == "A"
    assert chapters[1][0]["text"] == "B"


def test_group_mineru_chapters_module_style():
    blocks = [
        {"type": "p", "text": "序言"},
        {"type": "h2", "text": "模块1.1 概述"},
        {"type": "p", "text": "正文"},
        {"type": "h2", "text": "模块2.1 方法"},
        {"type": "p", "text": "正文"},
    ]
    chapters = doc_common._group_mineru_chapters(blocks)
    assert len(chapters) == 2


def test_fix_english_spacing():
    assert epub_engine._fix_english_spacing("HelloWorld") == "Hello World"
    assert epub_engine._fix_english_spacing("ofHumankind") == "of Humankind"
    assert epub_engine._fix_english_spacing("中文正常") == "中文正常"


def test_smart_join_removes_cjk_spaces():
    joined = epub_engine._smart_join("中文 English 混排")
    assert " " not in joined
    assert "中文" in joined and "English" in joined


def test_clean_full_book_text():
    blocks = epub_engine.clean_full_book_text("第一段。\n\n第二段。")
    assert blocks
    assert all("type" in b and "text" in b for b in blocks)
