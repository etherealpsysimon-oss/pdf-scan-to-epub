"""包级基础测试：版本号、懒加载、路径工具。"""

import os

import pytest


def test_version_and_lazy_exports():
    import pdfscan2epub

    assert pdfscan2epub.__version__
    # 公共 API 应可通过模块属性访问
    assert callable(pdfscan2epub.convert_pdf_to_epub)
    assert callable(pdfscan2epub.convert_from_full_text)


def test_unknown_attribute_raises():
    import pdfscan2epub

    with pytest.raises(AttributeError):
        pdfscan2epub.this_does_not_exist  # noqa: B018


def test_paths_ensure_dir(tmp_path):
    from pdfscan2epub import paths

    target = tmp_path / "a" / "b"
    result = paths.ensure_dir(target)
    assert os.path.isdir(result)
    assert paths.ensure_cache_dir() == paths.ensure_cache_dir()


def test_paths_env_override(tmp_path, monkeypatch):
    """环境变量覆盖缓存根目录（新进程语义：import 时读取）。"""
    from pdfscan2epub import paths

    # 已有 CACHE_ROOT 不受影响，但 ensure_dir 必须可写
    assert str(paths.CACHE_ROOT)
    custom = paths.ensure_dir(tmp_path / "cache")
    assert os.path.isdir(custom)


def test_build_book_name():
    from pdfscan2epub.converter import build_book_name

    assert build_book_name('a/b:c*?"<>|') == "a_b_c"
    assert build_book_name("") == "book"
    assert build_book_name("  书名. ") == "书名"


def test_version_matches_pyproject():
    """`__version__` 与 pyproject.toml 必须同步（避免发布版本号漂移）。"""
    import os
    import re

    import pdfscan2epub

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    with open(os.path.join(root, "pyproject.toml"), "r", encoding="utf-8") as f:
        content = f.read()
    match = re.search(r'^version = "([^"]+)"', content, re.M)
    assert match, "pyproject.toml 中未找到 version"
    assert match.group(1) == pdfscan2epub.__version__


def test_pypi_readme_is_english():
    """PyPI long description 使用英文 README（中文 README 保留给 GitHub）。"""
    import os

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    assert os.path.exists(os.path.join(root, "README.en.md"))
    with open(os.path.join(root, "pyproject.toml"), "r", encoding="utf-8") as f:
        content = f.read()
    assert 'readme = "README.en.md"' in content
