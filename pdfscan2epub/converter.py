"""高层转换 API：一份 PDF → 一个 EPUB。

对外的稳定入口只有 :func:`convert_pdf_to_epub`；它负责：

1. 加载 ``.env``（可选，用于 DeepSeek / OXR 等服务凭据）；
2. 确保缓存目录可写；
3. 归一化 ``options``（书名/作者/引擎/页码范围等，详见 docs/OPTIONS.md）；
4. 调用 ``pdf_processor.build_book_epub`` 并返回成功/失败。

典型用法::

    from pdfscan2epub import convert_pdf_to_epub

    ok = convert_pdf_to_epub(
        "book.pdf", "book.epub",
        book_name="示例书", author="作者",
        options={"layout_engine": "mineru"},
        progress_callback=lambda stage, cur, total, msg: print(stage, cur, total, msg),
    )
"""

from __future__ import annotations

import os
from typing import Callable, Optional

#: 进度回调签名：(阶段名, 当前值, 总量, 说明文字)
ProgressCallback = Callable[[str, int, int, str], None]


def _load_env() -> None:
    """加载当前目录 / 包目录下的 ``.env``（python-dotenv 缺失时静默跳过）。"""
    try:
        from dotenv import load_dotenv
    except ImportError:  # pragma: no cover - 基础依赖已包含 python-dotenv
        return
    load_dotenv()  # 当前工作目录的 .env
    pkg_env = os.path.join(os.path.dirname(os.path.dirname(__file__)), ".env")
    if os.path.exists(pkg_env):
        load_dotenv(pkg_env, override=False)


def convert_pdf_to_epub(pdf_path: str, output_path: str, book_name: str = "",
                        author: Optional[str] = None, options: Optional[dict] = None,
                        progress_callback: Optional[ProgressCallback] = None) -> bool:
    """把一份 PDF（扫描版/文字版自动识别）转换成 EPUB。

    Args:
        pdf_path: 输入 PDF 路径。
        output_path: 输出 EPUB 路径（父目录会自动创建）。
        book_name: 书名；缺省取 PDF 文件名。
        author: 作者；缺省从 PDF 前置页自动提取。
        options: 透传给 ``build_book_epub`` 的选项字典，兼容字段见
            :mod:`pdfscan2epub.pdf_processor` 的 ``build_book_epub`` docstring。
        progress_callback: 可选进度回调 ``(stage, current, total, message)``。

    Returns:
        True 表示产出成功；False 表示没有可导出的内容（异常会向上抛出）。
    """
    _load_env()

    # 延迟导入：``import pdfscan2epub`` 保持轻量，也允许调用方先设置
    # PDF2EPUB_CACHE_DIR 等环境变量。
    from . import paths
    from .pdf_processor import build_book_epub

    pdf_path = os.fspath(pdf_path)
    if not os.path.isfile(pdf_path):
        raise FileNotFoundError(f"输入 PDF 不存在: {pdf_path}")

    output_path = os.path.abspath(os.fspath(output_path))
    out_dir = os.path.dirname(output_path)
    if out_dir:
        paths.ensure_dir(out_dir)
    paths.ensure_cache_dir()

    opts = dict(options or {})
    if author and not opts.get("author"):
        opts["author"] = author

    return bool(build_book_epub(
        os.fspath(pdf_path), output_path,
        book_name=book_name, options=opts, progress_callback=progress_callback,
    ))


def convert_from_chapters_json(chapters_json_path: str, output_path: str = "",
                               book_name: str = "", author: Optional[str] = None,
                               options: Optional[dict] = None) -> bool:
    """跳过 PDF 解析，直接由已拆章的缓存 JSON 重新导出 EPUB。

    ``chapters.json`` 结构为 ``{"book_name": "...", "chapters": [[block, ...], ...]}``；
    由正常转换自动保存到 `<cache>/ocr/<书名>.chapters.json`，可用
    ``pdf2epub inspect <该文件>`` 查看结构后，用本函数/CLI 秒级重建。
    读取时兼容带 BOM 的 UTF-8（Windows 记事本保存的 JSON 常见）。
    """
    import json

    _load_env()
    from . import paths
    from .pdf_processor import generate_epub

    with open(chapters_json_path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    chapters = data.get("chapters") or []
    if not chapters:
        return False

    book_name = book_name or data.get("book_name") or os.path.splitext(
        os.path.basename(chapters_json_path))[0]
    output_path = output_path or os.path.join(
        os.path.dirname(os.path.abspath(chapters_json_path)), build_book_name(book_name) + ".epub")
    opts = dict(options or {})
    if author:
        opts["author"] = author
    paths.ensure_dir(os.path.dirname(os.path.abspath(output_path)))
    return bool(generate_epub(book_name, chapters, output_path, opts))


def convert_from_full_text(full_text_path: str, output_path: str = "",
                           book_name: str = "", author: Optional[str] = None,
                           options: Optional[dict] = None,
                           progress_callback: Optional[ProgressCallback] = None) -> bool:
    """跳过 PDF 解析，由整本 OCR 文本（``*.full.txt``）重建 EPUB。"""
    _load_env()
    from . import paths
    from .epub_builder import build_epub
    from .epub_engine import clean_full_book_text, split_blocks_into_chapters

    with open(full_text_path, "r", encoding="utf-8-sig") as f:
        text = f.read()
    book_name = book_name or os.path.splitext(os.path.basename(full_text_path))[0]
    output_path = output_path or os.path.join(os.getcwd(), build_book_name(book_name) + ".epub")
    paths.ensure_dir(os.path.dirname(os.path.abspath(output_path)))

    blocks = clean_full_book_text(text)
    chapters_blocks = split_blocks_into_chapters(blocks)
    opts = dict(options or {})
    if author:
        opts["author"] = author
    if opts.get("llm"):
        try:
            from .llm_polish import polish_chapters_blocks
            if progress_callback:
                progress_callback("reflow", 0, 1, "LLM 精修")
            chapters_blocks = polish_chapters_blocks(chapters_blocks, book_name)
        except Exception as exc:  # noqa: BLE001 - 精修失败不阻断导出
            print(f"  [EPUB] LLM 精修失败（回退未精修结果）: {exc}")
    return bool(build_epub(book_name, chapters_blocks, output_path, opts))


def build_book_name(book_name: str) -> str:
    """把书名清理成安全的文件名（保留中日韩字符与常用标点）。"""
    import re
    safe = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", book_name or "book").strip(" ._")
    return safe or "book"


__all__ = [
    "ProgressCallback",
    "convert_pdf_to_epub",
    "convert_from_chapters_json",
    "convert_from_full_text",
    "build_book_name",
]
