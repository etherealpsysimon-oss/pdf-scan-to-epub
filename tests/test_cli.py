"""CLI 测试（子进程调用，覆盖真实入口与退出码）。"""

import os
import subprocess
import sys

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run(*args, timeout=120):
    env = dict(os.environ)
    env.setdefault("PDF2EPUB_CACHE_DIR", os.path.join(REPO_ROOT, ".pytest-cache"))
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, "-m", "pdfscan2epub", *args],
        cwd=REPO_ROOT, env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


def test_help():
    proc = _run("--help")
    assert proc.returncode == 0
    assert "pdf2epub" in proc.stdout
    assert "--layout-engine" in proc.stdout


def test_version():
    proc = _run("--version")
    assert proc.returncode == 0
    assert "pdfscan2epub" in proc.stdout


def test_missing_input_returns_2(tmp_path):
    proc = _run(str(tmp_path / "not-exist.pdf"))
    assert proc.returncode == 2


def test_bad_pages_argument_returns_2(tmp_path):
    fake = tmp_path / "fake.pdf"
    fake.write_bytes(b"%PDF-1.4\n")
    proc = _run(str(fake), "--pages", "abc")
    assert proc.returncode == 2
    assert "pages" in (proc.stdout + proc.stderr).lower()
