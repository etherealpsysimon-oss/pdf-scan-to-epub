"""inspect / 章节归档 / from-chapters 重建测试。"""

import json

import pytest

from pdfscan2epub.inspect_cmd import main as inspect_main


def _chapters_payload():
    return {
        "book_name": "测试书",
        "source_file": "测试书.pdf",
        "chapters": [
            [
                {"type": "h1", "text": "第1章 绪论"},
                {"type": "p", "text": "正文内容。" * 20},
            ],
            [
                {"type": "h1", "text": "第2章 方法"},
                {"type": "h2", "text": "2.1 小节"},
                {"type": "p", "text": "方法正文。" * 20},
            ],
        ],
    }


def test_inspect_chapters_json(tmp_path, capsys):
    path = tmp_path / "book.chapters.json"
    path.write_text(json.dumps(_chapters_payload(), ensure_ascii=False),
                    encoding="utf-8")
    code = inspect_main([str(path), "--json"])
    assert code == 0
    data = json.loads(capsys.readouterr().out)
    assert data["kind"] == "chapters"
    assert data["chapter_count"] == 2
    assert data["headings"]["h1"] == 2
    assert data["book_name"] == "测试书"


def test_inspect_chapters_text(tmp_path, capsys):
    path = tmp_path / "book2.chapters.json"
    path.write_text(json.dumps(_chapters_payload(), ensure_ascii=False),
                    encoding="utf-8")
    assert inspect_main([str(path)]) == 0
    out = capsys.readouterr().out
    assert "章节: 2" in out
    assert "第1章 绪论" in out
    assert "--from-chapters-json" in out


def test_inspect_epub(tmp_path, capsys):
    from pdfscan2epub.epub_builder import build_epub

    epub = tmp_path / "q.epub"
    assert build_epub("测试书", _chapters_payload()["chapters"], str(epub), {})
    assert inspect_main([str(epub), "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["kind"] == "epub"
    assert data["chapters"] == 2
    assert any("第1章" in t for t in data["toc_titles"])


def test_inspect_missing_file(tmp_path, capsys):
    assert inspect_main([str(tmp_path / "nope.json")]) == 2
    assert "不存在" in capsys.readouterr().err


def test_rebuild_from_chapters(tmp_path):
    from pdfscan2epub.converter import convert_from_chapters_json

    src = tmp_path / "book.chapters.json"
    src.write_text(json.dumps(_chapters_payload(), ensure_ascii=False),
                   encoding="utf-8")
    out = tmp_path / "rebuilt.epub"
    assert convert_from_chapters_json(str(src), str(out), book_name="测试书")
    assert out.exists()
    assert out.stat().st_size > 1000
