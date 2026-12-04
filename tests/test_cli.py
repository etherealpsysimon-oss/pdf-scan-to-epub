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


def test_pages_and_max_pages_conflict_returns_2(tmp_path):
    fake = tmp_path / "fake.pdf"
    fake.write_bytes(b"%PDF-1.4\n")
    proc = _run(str(fake), "--pages", "0-5", "--max-pages", "3")
    assert proc.returncode == 2
    assert "不能同时" in (proc.stdout + proc.stderr)


def test_doctor():
    proc = _run("doctor")
    assert proc.returncode == 0
    assert "环境自检" in proc.stdout
    assert "MinerU" in proc.stdout


def test_doctor_json():
    import json

    proc = _run("doctor", "--json")
    assert proc.returncode == 0
    data = json.loads(proc.stdout)
    assert "capabilities" in data
    assert "dependencies" in data


def test_from_chapters_failure_does_not_print_output(tmp_path):
    """空章节 JSON 应返回 1，且不能打印“输出:”（此前会误报成功路径）。"""
    empty = tmp_path / "empty.json"
    empty.write_text('{"chapters": []}', encoding="utf-8")
    out = tmp_path / "out.epub"
    proc = _run("--from-chapters-json", str(empty), "-o", str(out))
    assert proc.returncode == 1
    assert "输出:" not in proc.stdout
    assert "没有有效章节" in (proc.stdout + proc.stderr)
    assert not out.exists()


def test_from_chapters_missing_file_returns_2(tmp_path):
    proc = _run("--from-chapters-json", str(tmp_path / "nope.json"),
                "-o", str(tmp_path / "out.epub"))
    assert proc.returncode == 2
    assert "无法读取" in (proc.stdout + proc.stderr)
