"""离线重建入口测试：BOM 兼容、空内容语义。"""

import json

from pdfscan2epub.converter import convert_from_chapters_json, convert_from_full_text

BOM = "\ufeff"


def test_from_chapters_json_with_bom(tmp_path):
    data = {
        "book_name": "BOM 书",
        "chapters": [
            {"title": "第1章 开始", "text": "这是第一章正文。" * 12},
            {"title": "第2章 继续", "text": "这是第二章正文。" * 12},
        ],
    }
    path = tmp_path / "chapters.json"
    # Windows 记事本保存的 JSON 常带 UTF-8 BOM
    path.write_text(BOM + json.dumps(data, ensure_ascii=False), encoding="utf-8")
    out = tmp_path / "bom.epub"
    assert convert_from_chapters_json(str(path), str(out), book_name="BOM 书") is True
    assert out.exists() and out.stat().st_size > 1000


def test_from_chapters_json_empty_returns_false(tmp_path):
    path = tmp_path / "empty.json"
    path.write_text(json.dumps({"chapters": []}), encoding="utf-8")
    out = tmp_path / "empty.epub"
    assert convert_from_chapters_json(str(path), str(out)) is False
    assert not out.exists()


def test_from_full_text_with_bom(tmp_path):
    path = tmp_path / "book.full.txt"
    path.write_text(BOM + "第1章 开始\n\n" + "正文内容。" * 40
                    + "\n\n第2章 继续\n\n" + "更多正文。" * 40, encoding="utf-8")
    out = tmp_path / "full.epub"
    assert convert_from_full_text(str(path), str(out), book_name="全文书") is True
    assert out.exists() and out.stat().st_size > 1000
