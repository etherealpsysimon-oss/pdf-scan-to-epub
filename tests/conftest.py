"""Pytest 全局配置：把缓存与 MinerU 环境指向测试专属目录，避免污染用户缓存。

注意：``pdfscan2epub.paths`` 在 import 时读取 ``PDF2EPUB_CACHE_DIR``，因此必须在
导入任何包内模块之前设置（conftest 先于测试模块导入执行）。
"""

import os
import tempfile

import pytest

_TEST_ROOT = tempfile.mkdtemp(prefix="pdfscan2epub-tests-")
os.environ.setdefault("PDF2EPUB_CACHE_DIR", _TEST_ROOT)


@pytest.fixture(autouse=True)
def _isolate_mineru(monkeypatch):
    """测试环境不启动真实 MinerU（本机可能恰好装了 MinerU venv）。"""
    import pdfscan2epub.mineru_engine as me

    monkeypatch.setattr(me, "_venv_dir", lambda: "")
    monkeypatch.setattr(me, "_mineru_cli", lambda: None)
    monkeypatch.setattr(me, "_venv_python", lambda: "python-not-found-for-tests")
