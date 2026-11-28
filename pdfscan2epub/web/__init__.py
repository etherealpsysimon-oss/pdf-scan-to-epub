"""提交式 Web UI（Flask）：上传 PDF → 后台转换 → 轮询进度 → 下载 EPUB。

本地单机使用；默认只监听 ``127.0.0.1``。

启动::

    pdf2epub-web            # 等价于 python -m pdfscan2epub.web
    # 浏览器打开 http://127.0.0.1:8080
"""

from __future__ import annotations

from .app import create_app

__all__ = ["create_app"]
