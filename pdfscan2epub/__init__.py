"""pdfscan2epub — 扫描版 PDF → 高质量 EPUB 转换工具。

把扫描版/文字版 PDF 自动识别并重排为规范 EPUB：MinerU（或可选 OXR/VLM 后端）
负责版面-内容解析，本地管线负责章节归组、图注绑定、表格/脚注处理与 EPUB 组装。

快速开始::

    from pdfscan2epub import convert_pdf_to_epub
    convert_pdf_to_epub("scan.pdf", "scan.epub")

命令行::

    pdf2epub scan.pdf -o scan.epub
    python -m pdfscan2epub.web        # 提交式 Web UI

公共 API 采用**延迟导入**，因此 ``import pdfscan2epub`` 不会触发任何重型依赖加载。
"""

from __future__ import annotations

__version__ = "1.1.0"
__all__ = ["__version__", "convert_pdf_to_epub", "convert_from_chapters_json",
           "convert_from_full_text"]


def __getattr__(name: str):
    """按需导出转换函数（避免 ``import`` 时加载 PyMuPDF 等重依赖）。"""
    if name in __all__[1:]:
        from . import converter
        return getattr(converter, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
