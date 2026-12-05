"""``pdf2epub inspect``：查看章节归档或 EPUB 的结构摘要。

用法::

    pdf2epub inspect <缓存>/ocr/书名.chapters.json
    pdf2epub inspect 已生成.epub
    pdf2epub inspect 已生成.epub --json
"""

from __future__ import annotations

import argparse
import json
import os
import sys


def _load_chapters(path: str):
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    if isinstance(data, list):
        return {}, data
    if not isinstance(data, dict):
        raise ValueError("chapters JSON 结构异常（期望对象或章节数组）")
    return data, data.get("chapters") or []


def _summarize_chapters(meta: dict, chapters: list) -> dict:
    total_blocks = 0
    total_chars = 0
    headings = {"h1": 0, "h2": 0, "h3": 0}
    empty_chapters = []
    items = []
    for i, chapter in enumerate(chapters):
        blocks = [b for b in chapter if isinstance(b, dict)]
        total_blocks += len(blocks)
        chars = sum(len(str(b.get("text") or "")) for b in blocks)
        total_chars += chars
        title = ""
        for b in blocks:
            if str(b.get("type")) in ("h1", "h2", "h3", "h4"):
                headings[str(b["type"])] = headings.get(str(b["type"]), 0) + 1
                if not title:
                    title = str(b.get("text") or "")
        if not title:
            title = f"（无标题章节 {i + 1}）"
        if chars < 20:
            empty_chapters.append(i + 1)
        items.append({"index": i + 1, "title": title,
                      "blocks": len(blocks), "chars": chars})
    return {
        "kind": "chapters",
        "book_name": meta.get("book_name") or "",
        "source_file": meta.get("source_file") or "",
        "chapter_count": len(chapters),
        "block_count": total_blocks,
        "text_chars": total_chars,
        "headings": headings,
        "empty_chapters": empty_chapters,
        "chapters": items,
    }


def _summarize_epub(path: str) -> dict:
    from .quality import inspect_epub

    insp = inspect_epub(path)
    return {
        "kind": "epub",
        "path": os.path.abspath(path),
        "ok": insp["ok"],
        "chapters": insp.get("chapters", 0),
        "toc_entries": insp.get("toc_entries", 0),
        "toc_titles": insp.get("toc_titles", []),
        "images": insp.get("images", 0),
        "text_chars": insp.get("text_chars", 0),
        "empty_chapters": insp.get("empty_chapters", []),
        "missing_images": insp.get("missing_images", []),
        "errors": insp.get("errors", []),
        "warnings": insp.get("warnings", []),
        "size_bytes": insp.get("size_bytes", 0),
    }


def _print_chapters(summary: dict, limit: int) -> None:
    print(f"类型: 章节归档")
    if summary["book_name"]:
        print(f"书名: {summary['book_name']}")
    print(f"章节: {summary['chapter_count']}  块: {summary['block_count']}  "
          f"文本: {summary['text_chars']} 字")
    h = summary["headings"]
    print(f"标题: h1={h.get('h1', 0)}  h2={h.get('h2', 0)}  h3={h.get('h3', 0)}")
    if summary["empty_chapters"]:
        print(f"空章节: {summary['empty_chapters']}")
    print("\n章节列表（前 %d 章）：" % limit)
    for item in summary["chapters"][:limit]:
        print(f"  {item['index']:>3}. {item['title']}  "
              f"({item['blocks']} 块, {item['chars']} 字)")
    if len(summary["chapters"]) > limit:
        print(f"  ... 其余 {len(summary['chapters']) - limit} 章省略")
    print("\n重建: pdf2epub --from-chapters-json <此文件> -o 书名.epub")


def _print_epub(summary: dict, limit: int) -> None:
    print("类型: EPUB")
    print(f"路径: {summary['path']}")
    print(f"结构: {'OK' if summary['ok'] else '有错误'}  "
          f"章节: {summary['chapters']}  目录: {summary['toc_entries']}  "
          f"图片: {summary['images']}  文本: {summary['text_chars']} 字")
    if summary["errors"]:
        print("错误: " + "；".join(summary["errors"][:5]))
    if summary["empty_chapters"]:
        print(f"空章节: {summary['empty_chapters']}")
    if summary["toc_titles"]:
        print(f"\n目录（前 {limit} 项）：")
        for title in summary["toc_titles"][:limit]:
            print(f"  - {title}")
        if len(summary["toc_titles"]) > limit:
            print(f"  ... 其余 {len(summary['toc_titles']) - limit} 项省略")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(prog="pdf2epub inspect",
                                description="查看章节归档（*.chapters.json）或 EPUB 的结构摘要")
    p.add_argument("input", help="*.chapters.json 或 *.epub")
    p.add_argument("--json", action="store_true", help="输出 JSON")
    p.add_argument("--limit", type=int, default=20, help="最多显示多少章/目录项（默认 20）")
    args = p.parse_args(argv)

    path = args.input
    if not os.path.exists(path):
        print(f"错误：文件不存在：{path}", file=sys.stderr)
        return 2
    try:
        if path.lower().endswith(".json"):
            meta, chapters = _load_chapters(path)
            if not chapters:
                print("错误：JSON 中没有章节数据", file=sys.stderr)
                return 1
            summary = _summarize_chapters(meta, chapters)
        elif path.lower().endswith(".epub"):
            summary = _summarize_epub(path)
        else:
            print("错误：inspect 支持 *.chapters.json 或 *.epub", file=sys.stderr)
            return 2
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"错误：无法读取：{exc}", file=sys.stderr)
        return 2

    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    elif summary["kind"] == "chapters":
        _print_chapters(summary, max(1, args.limit))
    else:
        _print_epub(summary, max(1, args.limit))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
