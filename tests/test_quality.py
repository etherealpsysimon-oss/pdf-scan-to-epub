"""质量报告 / EPUB 结构检查测试。"""

import json
import zipfile

from pdfscan2epub.epub_builder import build_epub
from pdfscan2epub.quality import (build_conversion_report, format_summary,
                                  inspect_epub, report_path_for, write_report)


def _make_epub(tmp_path, name="q.epub"):
    chapters = [[
        {"type": "h1", "text": "第1章 测试"},
        {"type": "h2", "text": "1.1 小节"},
        {"type": "p", "text": "这是一段正文内容，用于质量检查。" * 10},
    ], [
        {"type": "h1", "text": "第2章 测试"},
        {"type": "p", "text": "第二章正文。" * 10},
    ]]
    out = tmp_path / name
    assert build_epub("质量测试书", chapters, str(out), {})
    return out


def _make_broken_epub(path):
    """manifest 指向不存在的文件：结构检查应报 error。"""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        z.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container" version="1.0">'
            '<rootfiles><rootfile full-path="EPUB/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>')
        z.writestr(
            "EPUB/content.opf",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:title>Broken</dc:title><dc:language>zh</dc:language></metadata>'
            '<manifest><item id="c1" href="missing.xhtml" '
            'media-type="application/xhtml+xml"/></manifest>'
            '<spine><itemref idref="c1"/></spine></package>')


def test_inspect_epub_ok(tmp_path):
    epub = _make_epub(tmp_path)
    insp = inspect_epub(str(epub))
    assert insp["ok"] is True
    assert insp["chapters"] == 2
    assert insp["toc_entries"] >= 3
    assert insp["text_chars"] > 0
    assert not insp["errors"]
    assert "content.opf" in insp["opf_path"]


def test_report_roundtrip(tmp_path):
    epub = _make_epub(tmp_path)
    report = build_conversion_report(
        str(tmp_path / "src.pdf"), str(epub),
        conversion={"engine": "text", "elapsed_s": 0.5, "scan_ratio": 0.0})
    assert report["status"] in ("ok", "warnings")
    assert report["generator"] == "pdf-scan-to-epub"
    assert report["epub"]["chapters"] == 2
    rp = report_path_for(str(epub))
    write_report(rp, report)
    with open(rp, "r", encoding="utf-8") as f:
        loaded = json.load(f)
    assert loaded["schema"] == 1
    assert "epub" in loaded and "warnings" in loaded
    summary = format_summary(loaded, rp)
    assert "质量报告" in summary


def test_inspect_broken_manifest(tmp_path):
    epub = tmp_path / "broken.epub"
    _make_broken_epub(epub)
    insp = inspect_epub(str(epub))
    assert insp["ok"] is False
    assert any("missing.xhtml" in e for e in insp["errors"])


def test_inspect_missing_file(tmp_path):
    insp = inspect_epub(str(tmp_path / "nope.epub"))
    assert insp["ok"] is False
    assert insp["errors"]
