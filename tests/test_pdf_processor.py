"""编排层纯函数测试：版面引擎自适应选择策略。"""

from pdfscan2epub import pdf_processor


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
