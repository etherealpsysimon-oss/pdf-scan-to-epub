#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""批量转换示例：把一个目录里的 PDF 逐个转成 EPUB。

用法::

    python examples/batch_convert.py ./pdfs ./epubs
    python examples/batch_convert.py ./pdfs ./epubs --layout-engine mineru --llm

说明：
- 串行执行（MinerU 很吃内存/显存，并行通常得不偿失）；
- 单本失败不中断，最后打印汇总；
- 已存在的 EPUB 默认跳过，可用 --overwrite 强制重转。
"""

import argparse
import os
import sys
import time


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="批量把目录内 PDF 转成 EPUB")
    parser.add_argument("src", help="PDF 所在目录")
    parser.add_argument("dst", help="EPUB 输出目录")
    parser.add_argument("-r", "--recursive", action="store_true", help="递归子目录")
    parser.add_argument("--overwrite", action="store_true", help="已存在也重转")
    parser.add_argument("--layout-engine", default="mineru",
                        choices=["mineru", "oxr", "hybrid", "vlm"])
    parser.add_argument("--llm", action="store_true", help="启用 LLM 精修")
    parser.add_argument("--max-pages", type=int, default=0, help="只转前 N 页（0=全书）")
    args = parser.parse_args(argv)

    from pdfscan2epub import convert_pdf_to_epub
    from pdfscan2epub.converter import build_book_name

    src = os.path.abspath(args.src)
    dst = os.path.abspath(args.dst)
    os.makedirs(dst, exist_ok=True)

    pdfs = []
    for root, _dirs, files in os.walk(src):
        for name in files:
            if name.lower().endswith(".pdf"):
                pdfs.append(os.path.join(root, name))
        if not args.recursive:
            break
    pdfs.sort()
    if not pdfs:
        print(f"未找到 PDF：{src}")
        return 1

    options = {"layout_engine": args.layout_engine, "llm": args.llm}
    if args.max_pages > 0:
        options.update({"max_pages": args.max_pages, "page_start": 0,
                        "page_end": args.max_pages - 1})

    ok_count = 0
    failed = []
    t_all = time.time()
    for i, pdf in enumerate(pdfs, 1):
        book = os.path.splitext(os.path.basename(pdf))[0]
        out = os.path.join(dst, build_book_name(book) + ".epub")
        print(f"\n[{i}/{len(pdfs)}] {book}")
        if os.path.exists(out) and not args.overwrite:
            print("  已存在，跳过（--overwrite 可强制重转）")
            ok_count += 1
            continue
        t0 = time.time()
        try:
            ok = convert_pdf_to_epub(pdf, out, book_name=book, options=options)
        except Exception as exc:  # noqa: BLE001 - 单本失败不中断批处理
            print(f"  失败：{exc}")
            ok = False
        if ok and os.path.exists(out):
            ok_count += 1
            print(f"  完成：{out}（{time.time() - t0:.0f}s）")
        else:
            failed.append(pdf)
            print("  失败（无有效输出）")

    print(f"\n汇总：成功 {ok_count} / {len(pdfs)}，耗时 {time.time() - t_all:.0f}s")
    if failed:
        print("失败清单：")
        for f in failed:
            print("  -", f)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
