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


def _make_text_pdf(path):
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Chapter 1 CLI", fontsize=18)
    for i in range(10):
        page.insert_text((72, 130 + i * 16), f"Line {i + 1}: hello world text.", fontsize=10)
    doc.save(str(path))
    doc.close()


def test_quality_report_sidecar(tmp_path):
    import json

    pdf = tmp_path / "book.pdf"
    _make_text_pdf(pdf)
    out = tmp_path / "book.epub"
    proc = _run(str(pdf), "-o", str(out), "--max-pages", "2")
    assert proc.returncode == 0, proc.stderr
    report_path = str(out) + ".report.json"
    assert os.path.exists(report_path)
    with open(report_path, "r", encoding="utf-8") as f:
        report = json.load(f)
    assert report["status"] in ("ok", "warnings")
    assert report["epub"]["chapters"] >= 1
    assert "质量报告" in proc.stdout


def test_custom_report_path_and_no_report(tmp_path):
    pdf = tmp_path / "book2.pdf"
    _make_text_pdf(pdf)
    out = tmp_path / "custom.epub"
    report = tmp_path / "custom-report.json"
    proc = _run(str(pdf), "-o", str(out), "--max-pages", "2",
                "--report", str(report))
    assert proc.returncode == 0, proc.stderr
    assert report.exists()

    out2 = tmp_path / "noreport.epub"
    proc = _run(str(pdf), "-o", str(out2), "--max-pages", "2", "--no-report")
    assert proc.returncode == 0, proc.stderr
    assert not os.path.exists(str(out2) + ".report.json")


def test_chapters_archive_inspect_and_rebuild(tmp_path):
    """转换自动保存 chapters.json → inspect 查看 → --from-chapters-json 重建。"""
    import json

    pdf = tmp_path / "archive_book.pdf"
    _make_text_pdf(pdf)
    out = tmp_path / "archive_book.epub"
    proc = _run(str(pdf), "-o", str(out), "--max-pages", "2")
    assert proc.returncode == 0, proc.stderr

    cache_root = os.environ.get("PDF2EPUB_CACHE_DIR") or os.path.join(
        REPO_ROOT, ".pytest-cache")
    archive = os.path.join(cache_root, "ocr", "archive_book.pdf.chapters.json")
    assert os.path.exists(archive), f"未保存章节归档：{archive}"

    proc = _run("inspect", archive, "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["kind"] == "chapters"
    assert data["chapter_count"] >= 1

    rebuilt = tmp_path / "rebuilt.epub"
    proc = _run("--from-chapters-json", archive, "-o", str(rebuilt))
    assert proc.returncode == 0, proc.stderr
    assert rebuilt.exists()

    proc = _run("inspect", str(rebuilt), "--json")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["kind"] == "epub"
    assert data["chapters"] >= 1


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
