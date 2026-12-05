"""命令行入口：``pdf2epub`` / ``python -m pdfscan2epub``。

示例::

    pdf2epub 扫描书.pdf -o 扫描书.epub
    pdf2epub 扫描书.pdf -o 扫描书.epub --llm                  # DeepSeek 精修 OCR 错字
    pdf2epub 扫描书.pdf -o 试转.epub --max-pages 12           # 先试转前 12 页
    pdf2epub 扫描书.pdf -o 扫描书.epub --layout-engine oxr   # 可选 OXR API 解析后端
    pdf2epub --from-chapters-json 缓存.chapters.json -o out.epub
"""

from __future__ import annotations

import argparse
import os
import sys

from . import __version__


def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="pdf2epub",
        description="扫描版/文字版 PDF → 高质量 EPUB（自动识别；默认 OXR 优先、MinerU 回退，可显式指定引擎）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""常用示例:
  pdf2epub book.pdf -o book.epub                       # 自动：已配 OXR 则 OXR 优先，否则 MinerU
  pdf2epub doctor                                      # 环境自检：能否跑 MinerU / 需要哪些 API
  pdf2epub inspect <缓存>/ocr/book.chapters.json       # 查看章节结构；--json 机器可读
  pdf2epub --from-chapters-json <缓存>/ocr/book.chapters.json -o book.epub  # 秒级重建
  pdf2epub book.pdf -o book.epub --layout-engine oxr --oxr-api-base URL
  pdf2epub book.pdf -o book.epub --layout-engine mineru   # 强制本地 MinerU（快）
  pdf2epub book.pdf -o book.epub --llm
  pdf2epub book.pdf -o book.epub --max-pages 10
  pdf2epub --from-chapters-json <缓存目录>/ocr/book.chapters.json -o book.epub

环境变量（也可写在 .env 中）:
  PDF2EPUB_CACHE_DIR       缓存根目录（默认见 pdfscan2epub.paths）
  PDF2EPUB_LAYOUT_ENGINE   默认版面引擎（mineru/oxr/hybrid/vlm；不设则自适应）
  MINERU_VENV              安装了 MinerU 的 venv 路径（或把 mineru 放进 PATH）
  DEEPSEEK_API_KEY         --llm / --ocr-engine deepseek 所需（可选，基础转换不需要）
  OXR_API_BASE / OXR_API_KEY   配置后默认走 OXR 主路线（准确但慢；失败回退 MinerU）
""",
    )

    p.add_argument("input", nargs="?", help="输入 PDF 路径")
    p.add_argument("-o", "--output", help="输出 EPUB 路径（缺省与输入同名）")
    p.add_argument("--book", default="", help="书名（缺省取 PDF 文件名，或自动识别）")
    p.add_argument("--author", default="", help="作者（缺省从 PDF 前置页自动识别）")
    p.add_argument("--language", default="", help="语言代码，如 zh / en（缺省 zh）")
    p.add_argument("--description", default="", help="EPUB 简介")

    g = p.add_argument_group("转换引擎")
    g.add_argument("--layout-engine",
                   choices=["auto", "mineru", "oxr", "hybrid", "vlm", "paddlex", "rules"],
                   default="",
                   help="版面-内容解析引擎。默认（auto/不传）：已配置 OXR 地址则 OXR 优先"
                        "（准确但慢，失败自动回退 MinerU），否则本地 MinerU（快/离线）。"
                        "mineru=本地 MinerU; oxr=SoMark OXR HTTP API; "
                        "hybrid=MinerU+定向 VLM; vlm=全本视觉模型; paddlex/rules=已弃用，按 mineru 处理")
    g.add_argument("--ocr-engine", choices=["", "rapidocr", "hunyuan", "deepseek"],
                   default="",
                   help="扫描版兜底 OCR 引擎（默认 rapidocr；deepseek/hunyuan 为视觉 LLM 通道）")
    g.add_argument("--llm", action="store_true", help="启用 DeepSeek 精修（慢，有缓存，可重复导出）")
    g.add_argument("--force-ocr", action="store_true", help="强制走 OCR/扫描版路径")

    g2 = p.add_argument_group("MinerU（本地引擎 / OXR 失败回退）")
    g2.add_argument("--mineru-venv", default="",
                    help="安装 MinerU 的 venv 目录（等价于环境变量 MINERU_VENV；"
                         "也可把 mineru 可执行文件放进 PATH）")
    g2.add_argument("--mineru-backend", choices=["pipeline", "hybrid-engine", "vlm-engine"],
                    default="", help="MinerU 后端（默认 pipeline，4GB 显存可跑）")
    g2.add_argument("--mineru-device", choices=["auto", "cpu", "cuda"], default="",
                    help="MinerU 运行设备（默认 auto）")
    g2.add_argument("--mineru-method", choices=["auto", "txt", "ocr"], default="",
                    help="MinerU 文本/OCR 模式（默认 ocr）")
    g2.add_argument("--mineru-lang", default="", help="OCR 语言（默认 ch；英文书可用 en）")
    g2.add_argument("--mineru-api-url", default="",
                    help="远程 MinerU FastAPI 服务地址（云 GPU 部署时使用）")
    g2.add_argument("--mineru-timeout", type=float, default=0,
                    help="MinerU 子进程超时秒数（默认 3600；超时会终止并报错，可防挂死）")
    g2.add_argument("--mineru-formula", action="store_true", help="解析公式（更慢）")
    g2.add_argument("--mineru-table", action="store_true", help="解析表格（更慢）")

    g3 = p.add_argument_group("OXR（API 后端：配置后默认优先）")
    g3.add_argument("--oxr-api-base", default="",
                    help="OXR API base（默认读 OXR_API_BASE；配置后自动 OXR 优先）")
    g3.add_argument("--oxr-api-key", default="", help="OXR API key（默认读 OXR_API_KEY）")
    g3.add_argument("--oxr-timeout", type=float, default=0,
                    help="OXR 任务等待超时秒数（默认 1800）")
    g3.add_argument("--no-oxr-fallback", action="store_true",
                    help="OXR 失败时不回退 MinerU（默认回退）")

    g4 = p.add_argument_group("视觉 LLM 通道（--ocr-engine deepseek/hunyuan 时生效）")
    g4.add_argument("--hunyuan-mode", choices=["api", "local", "deepseek"], default="",
                    help="视觉 OCR 运行模式（默认 deepseek 官方 API）")
    g4.add_argument("--hunyuan-endpoint", default="", help="OpenAI 兼容端点 base_url")
    g4.add_argument("--hunyuan-model", default="", help="模型名/ID")
    g4.add_argument("--hunyuan-key", default="", help="API key")

    g5 = p.add_argument_group("范围与输出")
    g5.add_argument("--max-pages", type=int, default=0, help="只处理前 N 页（调试/试跑用）")
    g5.add_argument("--pages", default="",
                    help="页范围 START-END（0-based，含端点），如 0-19")
    g5.add_argument("--split-chars", type=int, default=22000, help="大章拆分阈值（字符数）")
    g5.add_argument("--report", default="",
                    help="质量报告 JSON 路径（默认：<输出>.epub.report.json）")
    g5.add_argument("--strict", action="store_true",
                    help="质量门禁：报告中存在错误/警告时判定转换失败（EPUB 保留）")
    g5.add_argument("--no-report", action="store_true", help="不生成质量报告")
    g5.add_argument("--cache-dir", default="",
                    help="缓存根目录（等价于环境变量 PDF2EPUB_CACHE_DIR）")
    g5.add_argument("--from-chapters-json", default="",
                    help="跳过 PDF 解析：由已拆章的缓存 JSON 重新导出 EPUB")
    g5.add_argument("--from-full-text", default="",
                    help="跳过 PDF 解析：由整本 OCR 文本（*.full.txt）重建 EPUB")
    g5.add_argument("-q", "--quiet", action="store_true", help="减少日志输出")

    p.add_argument("--version", action="version", version=f"pdfscan2epub {__version__}")
    return p


def _apply_env(args: argparse.Namespace) -> None:
    """把 CLI 参数写入环境变量（必须在导入转换模块之前调用）。"""
    if args.cache_dir:
        os.environ["PDF2EPUB_CACHE_DIR"] = os.path.abspath(args.cache_dir)
    if args.mineru_venv:
        os.environ["MINERU_VENV"] = os.path.abspath(args.mineru_venv)


def _parse_pages(spec: str) -> tuple:
    """``"0-19"`` → ``(0, 19)``；非法输入抛 ValueError。"""
    spec = (spec or "").strip()
    if not spec:
        return None, None
    if "-" not in spec:
        raise ValueError(f"--pages 需要 START-END 形式，收到 {spec!r}")
    a, b = spec.split("-", 1)
    start, end = int(a), int(b)
    if start < 0 or end < start:
        raise ValueError(f"--pages 范围非法：{spec!r}")
    return start, end


def _build_options(args: argparse.Namespace) -> dict:
    opts: dict = {
        "llm": bool(args.llm),
        "force_ocr": bool(args.force_ocr),
        "author": args.author or None,
        "split_chars": int(args.split_chars),
    }
    if args.language:
        opts["language"] = args.language
    if args.description:
        opts["description"] = args.description

    layout = args.layout_engine
    if layout in ("rules", "paddlex"):
        print(f"  [警告] --layout-engine {layout} 已弃用，按 mineru 处理")
        opts["layout_engine"] = "mineru"
    elif layout and layout != "auto":
        opts["layout_engine"] = layout

    if args.ocr_engine:
        opts["ocr_engine"] = args.ocr_engine
        if args.ocr_engine in ("hunyuan", "deepseek"):
            opts["mode"] = args.hunyuan_mode or (
                "deepseek" if args.ocr_engine == "deepseek" else "api")
            if args.hunyuan_endpoint:
                opts["api_base"] = args.hunyuan_endpoint
            if args.hunyuan_key:
                opts["api_key"] = args.hunyuan_key
            if args.hunyuan_model:
                opts["model"] = args.hunyuan_model

    mineru_map = {
        "mineru_backend": args.mineru_backend,
        "mineru_device": args.mineru_device,
        "mineru_method": args.mineru_method,
        "mineru_lang": args.mineru_lang,
        "mineru_api_url": args.mineru_api_url,
    }
    for key, val in mineru_map.items():
        if val:
            opts[key] = val
    if args.mineru_formula:
        opts["mineru_formula"] = True
    if args.mineru_table:
        opts["mineru_table"] = True
    if args.mineru_timeout:
        opts["mineru_timeout"] = float(args.mineru_timeout)

    if args.oxr_api_base:
        opts["oxr_api_base"] = args.oxr_api_base
    if args.oxr_api_key:
        opts["oxr_api_key"] = args.oxr_api_key
    if args.oxr_timeout:
        opts["oxr_timeout"] = args.oxr_timeout
    if args.no_oxr_fallback:
        opts["oxr_fallback"] = False

    # 页范围：MinerU/OXR 用 page_start/page_end（0-based）；max_pages 用于兼容旧路径
    if (args.pages or "").strip() and args.max_pages > 0:
        raise ValueError("--pages 与 --max-pages 不能同时使用（前者是页区间 START-END，后者是前 N 页）")
    start, end = _parse_pages(args.pages)
    if args.max_pages > 0:
        opts["max_pages"] = int(args.max_pages)
        start = 0 if start is None else start
        end = int(args.max_pages) - 1 if end is None else end
    if start is not None:
        opts["page_start"] = int(start)
        opts["page_end"] = int(end)
    if getattr(args, "strict", False):
        opts["strict"] = True
    if getattr(args, "report", ""):
        opts["report_path"] = os.path.abspath(args.report)
    if getattr(args, "no_report", False):
        opts["report"] = False
    return opts


def _progress_printer(quiet: bool):
    if quiet:
        return None
    last = {"stage": None}

    def _cb(stage, current, total, message):
        if stage != last["stage"]:
            last["stage"] = stage
            print(f"  [{stage}] {message or ''}", flush=True)
        elif message:
            print(f"  [{stage}] {message}", flush=True)

    return _cb


def main(argv=None) -> int:
    # 子命令：pdf2epub doctor（环境自检）/ inspect（章节归档/EPUB 结构）
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "doctor":
        from .doctor import main as doctor_main
        return doctor_main(argv[1:])
    if argv and argv[0] == "inspect":
        from .inspect_cmd import main as inspect_main
        return inspect_main(argv[1:])

    args = _build_parser().parse_args(argv)
    _apply_env(args)

    from . import paths
    paths.ensure_cache_dir()
    if not args.quiet:
        print(f"pdfscan2epub {__version__}  |  缓存: {paths.CACHE_ROOT}")

    # 1) 由缓存 JSON 重新导出
    if args.from_chapters_json:
        from .converter import convert_from_chapters_json
        book = args.book or None
        out = args.output or ""
        # 缺省输出：与 JSON 同目录、同书名
        if not out:
            stem = os.path.splitext(os.path.basename(args.from_chapters_json))[0]
            out = os.path.join(os.path.dirname(os.path.abspath(args.from_chapters_json)),
                               f"{book or stem}.epub")
        try:
            ok = convert_from_chapters_json(
                args.from_chapters_json, out, book_name=book or "",
                author=args.author or None,
                options={"llm": args.llm, "author": args.author or None,
                         "split_chars": args.split_chars})
        except (ValueError, OSError, UnicodeError) as exc:
            print(f"错误：无法读取 chapters JSON：{exc}", file=sys.stderr)
            return 2
        except Exception as exc:  # noqa: BLE001 - CLI 兜底：不向用户抛 traceback
            print(f"错误：重建失败：{exc}", file=sys.stderr)
            return 1
        if ok:
            print("输出:", out)
            return 0
        print("错误：chapters JSON 中没有有效章节，未生成 EPUB", file=sys.stderr)
        return 1

    # 2) 由整本 OCR 文本重建
    if args.from_full_text:
        from .converter import convert_from_full_text
        out = args.output or ""
        if not out:
            book = args.book or os.path.splitext(os.path.basename(args.from_full_text))[0]
            out = os.path.join(os.getcwd(), f"{book}.epub")
        try:
            ok = convert_from_full_text(
                args.from_full_text, out, book_name=args.book or "",
                author=args.author or None,
                options={"llm": args.llm, "author": args.author or None,
                         "split_chars": args.split_chars},
                progress_callback=_progress_printer(args.quiet))
        except (ValueError, OSError, UnicodeError) as exc:
            print(f"错误：无法读取文本文件：{exc}", file=sys.stderr)
            return 2
        except Exception as exc:  # noqa: BLE001 - CLI 兜底：不向用户抛 traceback
            print(f"错误：重建失败：{exc}", file=sys.stderr)
            return 1
        if ok:
            print("输出:", out)
            return 0
        print("错误：文本没有有效内容，未生成 EPUB", file=sys.stderr)
        return 1

    # 3) 常规 PDF 转换
    if not args.input:
        _build_parser().print_help()
        return 2
    if not os.path.exists(args.input):
        print(f"输入文件不存在: {args.input}", file=sys.stderr)
        return 2
    out = args.output or os.path.splitext(args.input)[0] + ".epub"
    book_name = args.book or os.path.splitext(os.path.basename(args.input))[0]

    from .converter import convert_pdf_to_epub
    try:
        opts = _build_options(args)
    except ValueError as exc:
        print(f"参数错误: {exc}", file=sys.stderr)
        return 2
    ok = convert_pdf_to_epub(args.input, out, book_name=book_name,
                             author=args.author or None, options=opts,
                             progress_callback=_progress_printer(args.quiet))
    print("输出:", out)
    if ok and opts.get("report", True) is not False:
        rp = opts.get("report_path") or out + ".report.json"
        if os.path.exists(rp):
            print("质量报告:", rp)
    return 0 if ok else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
