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


def test_text_pdf_skips_layout_engine(tmp_path, monkeypatch):
    """文字版 PDF 默认不应调用版面引擎（MinerU/OXR）。"""
    import pdfscan2epub.mineru_engine as mineru_engine
    from pdfscan2epub import convert_pdf_to_epub

    called = {"v": False}

    def _probe(*_args, **_kwargs):
        called["v"] = True
        return []

    monkeypatch.setattr(mineru_engine, "mineru_to_blocks", _probe)
    pdf = tmp_path / "text.pdf"
    _make_pdf(pdf)
    out = tmp_path / "text.epub"
    assert convert_pdf_to_epub(str(pdf), str(out), book_name="Text Book")
    assert out.exists()
    assert called["v"] is False, "文字版 PDF 不应启动版面引擎"


def test_text_pdf_with_explicit_engine_still_uses_engine(tmp_path, monkeypatch):
    """显式 --layout-engine 时仍应调用引擎（尊重用户选择）。"""
    import pdfscan2epub.mineru_engine as mineru_engine
    from pdfscan2epub import convert_pdf_to_epub

    called = {"v": False}

    def _probe(*_args, **_kwargs):
        called["v"] = True
        return []

    monkeypatch.setattr(mineru_engine, "mineru_to_blocks", _probe)
    pdf = tmp_path / "text2.pdf"
    _make_pdf(pdf)
    out = tmp_path / "text2.epub"
    # 引擎返回空 → 仍回落文字版路径，但调用发生
    assert convert_pdf_to_epub(str(pdf), str(out), book_name="Text Book",
                               options={"layout_engine": "mineru"})
    assert called["v"] is True


def _make_scanned_pdf(path):
    """生成无文字层的"扫描版"PDF（整页图片），用于测试扫描版预检。"""
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (600, 800), "white")
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 560, 200], fill=(220, 220, 220))
    draw.text((60, 60), "SCANNED PAGE", fill="black")
    png = path.with_suffix(".png")
    img.save(png)
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.insert_image(page.rect, filename=str(png))
    doc.save(str(path))
    doc.close()
    png.unlink(missing_ok=True)


def test_scanned_pdf_without_mineru_fails_fast(tmp_path):
    """扫描版且找不到 MinerU 时，应在引擎启动前快速失败（而不是跑一段再报错）。"""
    import time

    from pdfscan2epub import convert_pdf_to_epub

    pdf = tmp_path / "scan.pdf"
    _make_scanned_pdf(pdf)
    out = tmp_path / "scan.epub"
    started = time.time()
    ok = convert_pdf_to_epub(str(pdf), str(out), book_name="Scan Book")
    assert ok is False
    assert time.time() - started < 60
    assert not out.exists()
