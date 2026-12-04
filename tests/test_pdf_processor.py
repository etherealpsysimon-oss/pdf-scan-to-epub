"""PDF 处理器底层测试：版面引擎选择 + 扫描版判定（PyMuPDF / pypdfium2 双路径）。"""

import sys

import pytest

from pdfscan2epub import pdf_processor

# ============================================================
# 版面引擎自适应选择
# ============================================================


def _select(options=None):
    return pdf_processor._select_layout_engine(options or {})


def test_explicit_engine_wins(monkeypatch):
    monkeypatch.setenv("OXR_API_BASE", "http://oxr.example/api/v1")
    monkeypatch.setenv("PDF2EPUB_LAYOUT_ENGINE", "vlm")
    # 显式 options 优先级最高
    assert _select({"layout_engine": "mineru"}) == "mineru"
    assert _select({"layout_engine": "vlm"}) == "vlm"
    assert _select({"layout_engine": "hybrid"}) == "hybrid"


def test_deprecated_aliases_map_to_mineru(monkeypatch):
    monkeypatch.delenv("PDF2EPUB_LAYOUT_ENGINE", raising=False)
    monkeypatch.delenv("OXR_API_BASE", raising=False)
    assert _select({"layout_engine": "rules"}) == "mineru"
    assert _select({"layout_engine": "paddlex"}) == "mineru"


def test_env_default_engine(monkeypatch):
    monkeypatch.delenv("OXR_API_BASE", raising=False)
    monkeypatch.setenv("PDF2EPUB_LAYOUT_ENGINE", "hybrid")
    assert _select({}) == "hybrid"


def test_adaptive_oxr_when_configured(monkeypatch):
    monkeypatch.delenv("PDF2EPUB_LAYOUT_ENGINE", raising=False)
    # 环境变量配置 → OXR 优先
    monkeypatch.setenv("OXR_API_BASE", "http://oxr.example/api/v1")
    assert _select({}) == "oxr"
    # 仅通过 options 配置 → 同样 OXR 优先
    monkeypatch.delenv("OXR_API_BASE", raising=False)
    assert _select({"oxr_api_base": "http://local:8000/api/v1"}) == "oxr"


def test_adaptive_mineru_without_oxr(monkeypatch):
    monkeypatch.delenv("PDF2EPUB_LAYOUT_ENGINE", raising=False)
    monkeypatch.delenv("OXR_API_BASE", raising=False)
    monkeypatch.delenv("oxr_api_base", raising=False)
    assert _select({}) == "mineru"


def test_unknown_engine_falls_back_to_adaptive(monkeypatch):
    monkeypatch.delenv("PDF2EPUB_LAYOUT_ENGINE", raising=False)
    monkeypatch.delenv("OXR_API_BASE", raising=False)
    assert _select({"layout_engine": "no-such-engine"}) == "mineru"
    monkeypatch.setenv("OXR_API_BASE", "http://oxr.example/api/v1")
    assert _select({"layout_engine": "no-such-engine"}) == "oxr"


# ============================================================
# 扫描版判定（base 轻量安装没有 PyMuPDF 时用 pypdfium2）
# ============================================================

pymupdf = pytest.importorskip("pymupdf", reason="需要 PyMuPDF 生成测试 PDF")


def _make_text_pdf(path):
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Chapter 1 Text PDF", fontsize=16)
    for i in range(8):
        page.insert_text((72, 130 + i * 18), f"This is line {i + 1} of real text.", fontsize=11)
    doc.save(str(path))
    doc.close()


def _make_blank_pdf(path):
    doc = pymupdf.open()
    doc.new_page()
    doc.save(str(path))
    doc.close()


def test_detect_scan_ratio_text_pdf(tmp_path):
    pdf = tmp_path / "text.pdf"
    _make_text_pdf(pdf)
    ratio, chars = pdf_processor._detect_scan_ratio(str(pdf))
    assert ratio == 0.0
    assert chars > 0


def test_detect_scan_ratio_pypdfium_text(tmp_path):
    pdf = tmp_path / "text2.pdf"
    _make_text_pdf(pdf)
    ratio, chars = pdf_processor._detect_scan_ratio_pypdfium(str(pdf))
    assert ratio == 0.0
    assert chars > 0


def test_detect_scan_ratio_pypdfium_blank(tmp_path):
    pdf = tmp_path / "blank.pdf"
    _make_blank_pdf(pdf)
    ratio, chars = pdf_processor._detect_scan_ratio_pypdfium(str(pdf))
    assert ratio == 1.0
    assert chars == 0


def test_detect_scan_ratio_falls_back_without_pymupdf(tmp_path, monkeypatch):
    """轻量安装（无 PyMuPDF）时应使用 pypdfium2 做扫描判定，而不是直接抛错。"""
    pdf = tmp_path / "text3.pdf"
    _make_text_pdf(pdf)
    # 模拟没装 PyMuPDF：让两个 import 都失败
    monkeypatch.setitem(sys.modules, "pymupdf", None)
    monkeypatch.setitem(sys.modules, "fitz", None)
    ratio, chars = pdf_processor._detect_scan_ratio(str(pdf))
    assert ratio == 0.0
    assert chars > 0
