"""EPUBCheck 规范校验（需要 Java + EPUBCheck jar，CI 专用）。

本地跳过；CI 的 ``epubcheck`` job 会设置 ``EPUBCHECK_JAR`` 后运行：

    EPUBCHECK_JAR=/path/epubcheck.jar pytest -m epubcheck
"""

import os
import shutil
import subprocess

import pytest

from pdfscan2epub.epub_builder import build_epub

EPUBCHECK_JAR = os.environ.get("EPUBCHECK_JAR", "")

pytestmark = [
    pytest.mark.epubcheck,
    pytest.mark.skipif(
        not EPUBCHECK_JAR or not os.path.exists(EPUBCHECK_JAR) or not shutil.which("java"),
        reason="需要 Java 与 EPUBCHECK_JAR 环境变量（CI epubcheck job）"),
]


def _build(tmp_path, chapters, name="epubcheck.epub"):
    out = tmp_path / name
    assert build_epub("EPUBCheck 测试书", chapters, str(out), {})
    return out


def _run_epubcheck(path):
    proc = subprocess.run(
        ["java", "-jar", EPUBCHECK_JAR, "-q", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=240)
    return proc


def test_epubcheck_basic(tmp_path):
    chapters = [[
        {"type": "h1", "text": "第1章 绪论"},
        {"type": "h2", "text": "1.1 背景"},
        {"type": "p", "text": "这是一段用于 EPUBCheck 的正文。" * 8},
        {"type": "footnote", "text": "脚注：测试注释。"},
    ]]
    epub = _build(tmp_path, chapters)
    proc = _run_epubcheck(epub)
    assert proc.returncode == 0, f"EPUBCheck 失败：\n{proc.stdout}\n{proc.stderr}"


def test_epubcheck_rich_structure(tmp_path):
    chapters = [
        [
            {"type": "h1", "text": "第1章 表与图注"},
            {"type": "p", "text": "章节正文。" * 20},
            {"type": "table", "text": "| 列A | 列B |\n|---|---|\n| 1 | 2 |"},
            {"type": "figcaption", "text": "图1-1 示例图注"},
            {"type": "h2", "text": "1.2 小节"},
            {"type": "p", "text": "小节正文。" * 20},
        ],
        [
            {"type": "h1", "text": "第2章 结论"},
            {"type": "p", "text": "结论正文。" * 20},
        ],
    ]
    epub = _build(tmp_path, chapters)
    proc = _run_epubcheck(epub)
    assert proc.returncode == 0, f"EPUBCheck 失败：\n{proc.stdout}\n{proc.stderr}"
