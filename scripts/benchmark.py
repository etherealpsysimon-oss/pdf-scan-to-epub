#!/usr/bin/env python
"""结构质量基准（benchmark）：合成/真实 PDF → 转换 → 质量报告指标汇总。

用法::

    python scripts/benchmark.py --synthetic --json benchmark.json
    python scripts/benchmark.py --books D:/books --out D:/out/bench
    python scripts/benchmark.py --synthetic --epubcheck C:/tools/epubcheck.jar

指标来自转换 sidecar ``<out>.epub.report.json``（pdfscan2epub.quality）：
章节数、目录项、图片数、文本字数、warnings/errors、耗时、EPUB 体积。

说明：这是**结构质量**基准，不是 OCR 字符准确率（CER）基准；后者需要带标注的
扫描样本，且需配置 OXR/MinerU 引擎（见 docs/QUALITY.md）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


def make_text_pdf(path: Path, pages: int = 3) -> Path:
    import pymupdf

    doc = pymupdf.open()
    for i in range(pages):
        page = doc.new_page()
        page.insert_text((72, 90), f"第{i + 1}章 合成章节", fontsize=18)
        for j in range(12):
            page.insert_text((72, 130 + j * 18),
                             f"这是第 {i + 1} 页第 {j + 1} 行正文，用于结构基准测试。" * 2,
                             fontsize=10)
    doc.save(str(path))
    doc.close()
    return path


def make_scanned_pdf(path: Path, pages: int = 2) -> Path:
    """无文本层的"扫描版"PDF（整页图片）。"""
    import pymupdf
    from PIL import Image, ImageDraw

    tmp_img = path.with_suffix(".png")
    img = Image.new("RGB", (900, 1200), "white")
    draw = ImageDraw.Draw(img)
    for i in range(20):
        draw.text((60, 100 + i * 40), "SCANNED PAGE TEXT " * 3, fill="black")
    img.save(tmp_img)

    doc = pymupdf.open()
    for _ in range(pages):
        page = doc.new_page(width=900, height=1200)
        page.insert_image(page.rect, filename=str(tmp_img))
    doc.save(str(path))
    doc.close()
    tmp_img.unlink(missing_ok=True)
    return path


def scan_engine_available() -> tuple:
    """返回 (可用?, 说明)。扫描版需要 OXR 或本地 MinerU，否则基准跳过。"""
    if os.environ.get("OXR_API_BASE", "").strip():
        return True, "OXR"
    try:
        from pdfscan2epub.mineru_engine import mineru_available
        if mineru_available():
            return True, "MinerU"
    except Exception:  # noqa: BLE001
        pass
    return False, "未配置 OXR_API_BASE 且无本地 MinerU"


def run_case(pdf: Path, out_dir: Path, options: dict) -> dict:
    from pdfscan2epub import convert_pdf_to_epub

    out_dir.mkdir(parents=True, exist_ok=True)
    epub = out_dir / (pdf.stem + ".epub")
    started = time.time()
    ok = convert_pdf_to_epub(str(pdf), str(epub), book_name=pdf.stem,
                             options=options)
    elapsed = round(time.time() - started, 1)
    report = {}
    rp = Path(str(epub) + ".report.json")
    if rp.exists():
        try:
            report = json.loads(rp.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            report = {}
    ep = report.get("epub") or {}
    return {
        "file": pdf.name,
        "ok": bool(ok),
        "status": report.get("status", "no-report"),
        "chapters": ep.get("chapters", 0),
        "toc_entries": ep.get("toc_entries", 0),
        "images": ep.get("images", 0),
        "text_chars": ep.get("text_chars", 0),
        "empty_chapters": len(ep.get("empty_chapters") or []),
        "missing_images": len(ep.get("missing_images") or []),
        "warnings": len(report.get("warnings") or []),
        "errors": len(report.get("errors") or []),
        "size_bytes": (report.get("output") or {}).get("size_bytes", 0),
        "elapsed_s": elapsed,
        "epub": str(epub),
    }


def epubcheck_validate(epub: Path, jar: str) -> dict:
    import subprocess

    try:
        proc = subprocess.run(["java", "-jar", jar, "-q", str(epub)],
                              capture_output=True, text=True, timeout=240)
        return {"epubcheck_rc": proc.returncode,
                "epubcheck_ok": proc.returncode == 0}
    except Exception as exc:  # noqa: BLE001
        return {"epubcheck_rc": -1, "epubcheck_ok": False, "epubcheck_error": str(exc)}


def print_table(results: list) -> None:
    headers = ["file", "ok", "status", "chapters", "toc", "images", "text",
               "empty", "miss_img", "warn", "err", "size_kb", "sec"]
    rows = []
    for r in results:
        rows.append([
            r["file"], "Y" if r["ok"] else "N", r["status"], r["chapters"],
            r["toc_entries"], r["images"], r["text_chars"], r["empty_chapters"],
            r["missing_images"], r["warnings"], r["errors"],
            round(r["size_bytes"] / 1024, 1), r["elapsed_s"],
        ])
    widths = [max(len(str(h)), *(len(str(row[i])) for row in rows)) if rows else len(str(h))
              for i, h in enumerate(headers)]
    line = "  ".join(str(h).ljust(widths[i]) for i, h in enumerate(headers))
    print(line)
    print("-" * len(line))
    for row in rows:
        print("  ".join(str(v).ljust(widths[i]) for i, v in enumerate(row)))


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="PDF→EPUB 结构质量基准")
    p.add_argument("--synthetic", action="store_true",
                   help="使用合成语料（文字版 3 页 + 可选扫描版 2 页）")
    p.add_argument("--include-scans", action="store_true",
                   help="合成语料中包含扫描版（需已配置 OXR/MinerU）")
    p.add_argument("--books", default="", help="真实 PDF 目录（*.pdf）")
    p.add_argument("--out", default="", help="输出目录（默认临时目录）")
    p.add_argument("--json", default="", help="汇总 JSON 输出路径")
    p.add_argument("--max-pages", type=int, default=0, help="每个 PDF 最多转换页数")
    p.add_argument("--epubcheck", default="", help="EPUBCheck jar 路径（可选）")
    args = p.parse_args(argv)

    out_dir = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="p2e-bench-"))
    out_dir.mkdir(parents=True, exist_ok=True)
    options = {}
    if args.max_pages > 0:
        options["max_pages"] = args.max_pages

    jobs = []
    if args.books:
        books = Path(args.books)
        jobs = sorted(books.glob("*.pdf"))
        if not jobs:
            print(f"目录中没有 PDF：{books}")
            return 1
    else:
        synth = out_dir / "_synthetic"
        synth.mkdir(exist_ok=True)
        jobs.append(make_text_pdf(synth / "text-3p.pdf", pages=3))
        if args.include_scans:
            available, why = scan_engine_available()
            if available:
                jobs.append(make_scanned_pdf(synth / "scan-2p.pdf", pages=2))
                print(f"[bench] 扫描版引擎：{why}")
            else:
                print(f"[bench] 跳过扫描版：{why}（--include-scans 需要 OXR/MinerU）")

    results = [run_case(pdf, out_dir, dict(options)) for pdf in jobs]
    if args.epubcheck:
        for r in results:
            if r["ok"]:
                r.update(epubcheck_validate(Path(r["epub"]), args.epubcheck))

    print(f"\n[bench] 输出目录：{out_dir}")
    print_table(results)
    print(f"\n[bench] 汇总：{sum(1 for r in results if r['ok'])}/{len(results)} 成功，"
          f"warnings={sum(r['warnings'] for r in results)}，"
          f"errors={sum(r['errors'] for r in results)}")
    if args.epubcheck:
        print("[bench] EPUBCheck: " +
              ", ".join(("PASS" if r.get("epubcheck_ok") else "FAIL") for r in results))
    if args.json:
        Path(args.json).write_text(
            json.dumps({"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                        "out_dir": str(out_dir), "results": results},
                       ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"[bench] JSON：{args.json}")
    return 0 if all(r["ok"] for r in results) else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
