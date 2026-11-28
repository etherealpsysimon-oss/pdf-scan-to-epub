"""端到端集成测试：文字层 PDF → EPUB（不需要 MinerU / OCR / 网络）。

通过打桩 ``mineru_engine.mineru_to_blocks`` 让流程走"文字版"路径，
验证公共 API、进度回调与产物可用性。
"""

import pytest

pymupdf = pytest.importorskip("pymupdf", reason="需要 PyMuPDF 生成测试 PDF")


def _make_pdf(path):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "A Short Test Book", fontsize=20)
    chapters = [
        ("Chapter 1 Introduction", ["This is the first paragraph. " * 5,
                                    "This is the second paragraph. " * 5]),
        ("Chapter 2 Methods", ["The method section explains the procedure. " * 5,
                               "Results show a clear improvement. " * 5]),
    ]
    for head, paras in chapters:
        page = doc.new_page()
        page.insert_text((72, 90), head, fontsize=16)
        y = 130
        for para in paras:
            page.insert_text((72, y), para[:90], fontsize=11)
            y += 30
    doc.save(str(path))
    doc.close()


def test_convert_text_pdf(tmp_path, monkeypatch):
    import pdfscan2epub.mineru_engine as mineru_engine
    from pdfscan2epub import convert_pdf_to_epub

    # 打桩：文字版测试不启动 MinerU
    monkeypatch.setattr(mineru_engine, "mineru_to_blocks", lambda *a, **k: [])

    pdf_path = tmp_path / "sample.pdf"
    _make_pdf(pdf_path)
    out = tmp_path / "sample.epub"

    events = []
    ok = convert_pdf_to_epub(
        str(pdf_path), str(out),
        book_name="A Short Test Book", author="Test Author",
        options={"layout_engine": "mineru"},
        progress_callback=lambda stage, cur, tot, msg: events.append(stage),
    )

    assert ok is True
    assert out.exists() and out.stat().st_size > 1000
    assert "meta" in events
    assert "build" in events or "done" in events


def test_convert_missing_input_raises(tmp_path):
    from pdfscan2epub import convert_pdf_to_epub

    with pytest.raises(Exception):
        convert_pdf_to_epub(str(tmp_path / "missing.pdf"), str(tmp_path / "o.epub"))


def test_convert_from_full_text(tmp_path):
    from pdfscan2epub.converter import convert_from_full_text

    txt = tmp_path / "full.txt"
    txt.write_text("第1章 开始\n\n" + "这是第一段正文。" * 20
                   + "\n\n第2章 继续\n\n" + "这是第二段正文。" * 20, encoding="utf-8")
    out = tmp_path / "full.epub"
    assert convert_from_full_text(str(txt), str(out), book_name="Full Text Book")
    assert out.exists() and out.stat().st_size > 1000
