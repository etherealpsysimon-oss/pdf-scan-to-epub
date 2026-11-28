"""运行路径锚点与运行时配置（零依赖叶子模块）。

本模块是 ``pdfscan2epub`` 的**唯一**路径来源，只依赖标准库，不得 import
任何业务模块（避免导入环）。

缓存目录解析顺序（首个命中生效）：

1. 环境变量 ``PDF2EPUB_CACHE_DIR``（推荐：容器/多实例部署时显式指定）；
2. Windows：``%LOCALAPPDATA%\\pdfscan2epub\\cache``；
3. 其它平台：``$XDG_CACHE_HOME/pdfscan2epub`` 或 ``~/.cache/pdfscan2epub``。

缓存内容：MinerU 版面输出、OCR 全文/逐页结果、LLM 精修结果、封面与插图、
EPUB 中间产物等；可安全删除，代价是下次转换重新计算。
"""

from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "pdfscan2epub"
"""应用名（用于缓存目录与日志前缀）。"""


def _default_cache_root() -> Path:
    """按平台惯例给出默认可写缓存根目录。"""
    env = os.environ.get("PDF2EPUB_CACHE_DIR", "").strip()
    if env:
        return Path(env).expanduser().resolve()

    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return Path(base) / APP_NAME / "cache"

    base = os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")
    return Path(base) / APP_NAME


CACHE_ROOT: Path = _default_cache_root()
"""缓存根目录（由 ``PDF2EPUB_CACHE_DIR`` 覆盖）。"""

OCR_CACHE_DIR: str = str(CACHE_ROOT / "ocr")
"""OCR/版面解析缓存目录（doc_common 再导出为 ``_OCR_CACHE_DIR``）。"""

REPORTS_DIR: str = str(CACHE_ROOT / "reports")
"""转换产物与中间报告目录。"""

MINERU_TMP_DIR: str = str(CACHE_ROOT / "mineru_tmp")
"""MinerU 子进程的 ``TMP/TEMP`` 根目录（Windows MAX_PATH 护栏依赖它）。"""

WORK_DIR: str = str(CACHE_ROOT / "web")
"""Web UI 的工作目录（上传文件 / 生成的 EPUB / 任务报告）。"""


def ensure_dir(path: str | os.PathLike[str]) -> str:
    """确保目录存在并返回其字符串路径。"""
    p = Path(path)
    p.mkdir(parents=True, exist_ok=True)
    return str(p)


def ensure_cache_dir() -> str:
    """确保 OCR 缓存目录存在并返回其路径。"""
    return ensure_dir(OCR_CACHE_DIR)


__all__ = [
    "APP_NAME",
    "CACHE_ROOT",
    "OCR_CACHE_DIR",
    "REPORTS_DIR",
    "MINERU_TMP_DIR",
    "WORK_DIR",
    "ensure_dir",
    "ensure_cache_dir",
]
