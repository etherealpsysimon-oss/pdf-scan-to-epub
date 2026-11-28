"""oxr_ocr.py — SoMark OXR API **可选**解析后端（默认流程仍为本地 MinerU）。

定位
----
在保留现有 PDF→EPUB 流程（默认 MinerU）的前提下，新增一个"用 OXR HTTP API 解析"
的可选后端：把 OXR 的逐页块结果（``pages[].blocks[]``）映射成块模型，
再复用既有 ``toc_engine.group_blocks`` / ``epub_engine.split_reference_blocks``
做章节归组，最后交给 ``epub_builder.build_epub`` 组装 EPUB。
**不改动默认 MinerU 路径的任何行为**：只有在 ``layout_engine="oxr"`` 时才会进入本模块。

对外契约（与 ``mineru_engine.mineru_to_blocks`` 一致）::

    oxr_to_blocks(file_path, options=None, progress_callback=None) -> list[list[dict]]

其中 ``blocks_list`` 为"章节列表"，每章是块列表；块字段见 ``epub_builder.blocks_to_html``
（``type/text``、图片块 ``src/file/caption/x0/x1/page_w/page``、表格块 ``text`` 为
Markdown 管道表、脚注块 ``type="footnote"``）。

配置（options 优先，其次环境变量）
--------------------------------
====================================  ===========================  ==================================
options 键                            env                          默认
====================================  ===========================  ==================================
``oxr_api_base``                      ``OXR_API_BASE``             必填（自建服务形如 ``http://127.0.0.1:8000/api/v1``）
``oxr_api_key``                       ``OXR_API_KEY``              ``dummy``（无鉴权的自建服务可直接用 dummy）
``oxr_timeout``                       ``OXR_TIMEOUT``              1800（任务总等待秒数）
``oxr_poll_interval``                 ``OXR_POLL_INTERVAL``        3（轮询间隔秒数）
``oxr_request_timeout``               ``OXR_REQUEST_TIMEOUT``      120（单次 HTTP 超时秒数）
``oxr_retries``                       ``OXR_RETRIES``              2（网络/5xx 重试次数）
``oxr_cache``                         ``OXR_CACHE``                1（是否复用本地缓存）
``oxr_image_download``                ``OXR_IMAGE_DOWNLOAD``       1（是否下载图片并生成图块）
``oxr_cross_page_merge``              ``OXR_CROSS_PAGE_MERGE``     1（跨页段落启发式合并）
``oxr_keep_header_footer``            —                            False（页眉页脚交给 API 默认过滤）
``oxr_cache_dir``                     —                            ``<缓存根>/ocr``（缓存根目录）
====================================  ===========================  ==================================

缓存
----
``<缓存根>/<PDF 文件名 safe>.oxr/``：``result.json``（原始 API 结果：pages/markdown/
warnings/task_id）+ ``imgs/``（下载的图片）+ ``images.json``（URL→本地文件名）。
校验口径：源文件大小 + PDF 页数 + API base + keep_header_footer；命中直接复用，
不再调用 API。图片单独复用：文件还在就不重下（服务端图片 URL 常有时效）。

已知限制
--------
* OXR 开源版无标题层级：Title → h1/h2/h3 只能按"第X章 / 1.2.3 / （一）"等编号启发式推断；
* 无跨页合并：这里做"段落末尾无终止标点 + 同栏"的保守文本合并；
* 表格为 HTML（转 Markdown 管道表）、公式为 LaTeX（本工具 EPUB 无 MathML，按文本段呈现）；
* 图注绑定依赖相邻 Caption 块或"图/表 n-n"文本启发式（开源版 ``captions`` 字段常为空）；
* bbox 口径兼容：公共服务 实测为 150 DPI 页面像素坐标，部分部署/文档为 1000×1000 归一化
  （自动按 page_size 换算到页面像素坐标）；
* 整份 PDF 一次性解析，页范围只做"映射后过滤"（缓存仍是整本结果）。
"""

import html as _html
import json
import os
import re
import shutil
import time
import urllib.parse
from html.parser import HTMLParser

try:  # 运行环境可能没装 requests：缺依赖时给出清晰错误，而不是 ImportError 栈
    import requests
except ImportError:  # pragma: no cover - 依赖缺失分支由 _require_requests 覆盖
    requests = None

# ============================================================
# 常量
# ============================================================

_DEFAULT_API_BASE = ""      # 必须由调用方显式配置：options["oxr_api_base"] 或 OXR_API_BASE
_DEFAULT_API_KEY = "dummy"  # 无鉴权服务可直接用 dummy
_CACHE_VERSION = 1          # 映射/缓存结构变化时 +1，旧缓存自动失效

_SUCCESS_STATUS = {"SUCCESS", "SUCCEEDED", "DONE", "FINISHED"}
_FAILED_STATUS = {"FAILED", "FAIL", "ERROR", "CANCELLED", "CANCELED"}
_PENDING_STATUS = {"QUEUING", "QUEUED", "PROCESSING", "PARSING", "PENDING", "RUNNING", "WAITING"}

# 纯页码标题（"15"、" - 16 - "、"（17）"）与罗马数字页码
_PAGE_NUM_RE = re.compile(r'^[\s\-—–·.．()（）\[\]【】]*\d{1,4}[\s\-—–·.．()（）\[\]【】]*$')
_ROMAN_NUM_RE = re.compile(r'^[\s\-—–·.．()（）\[\]【】]*(?:[ivxlcdm]{1,7})[\s\-—–·.．()（）\[\]【】]*$', re.I)

# 标题层级启发式正则
_CHAP_HEAD_RE = re.compile(
    r'^\s*(?:第\s*[零一二三四五六七八九十百千两\d]+\s*(?:章|篇|部|卷|集|编)'
    r'|(?:chapter|part|unit|section)\s+(?:\d+|[ivxlcdm]+)\b)', re.I)
_MODULE_HEAD_RE = re.compile(r'^\s*(?:模块|module)\s*\d+\s*[.．]\s*\d+', re.I)
_NUM3_HEAD_RE = re.compile(r'^\s*\d+\s*(?:[.．]\s*\d+){2,}')
_NUM2_HEAD_RE = re.compile(r'^\s*\d+\s*[.．]\s*\d+')
_PAREN_CN_HEAD_RE = re.compile(r'^\s*[（(]\s*[一二三四五六七八九十百]+\s*[）)]')
_CN_NUM_HEAD_RE = re.compile(r'^\s*[一二三四五六七八九十百]+\s*[、.．]\s*\S')
_PAREN_ARABIC_HEAD_RE = re.compile(r'^\s*[（(]\s*\d+\s*[）)]')
_NUM1_HEAD_RE = re.compile(r'^\s*\d+\s*[.．、]\s*\S')

# 图注启发式（"图1-1 ..." / "表 2.3 ..." / "Figure 1.2 ..."）
_CAPTION_START_RE = re.compile(
    r'^\s*(?:图|表|附表|插图|figure|fig\.?|table|photo|chart)\s*[\d一二三四五六七八九十]+'
    r'(?:\s*[-–—.．]\s*\d+)*', re.I)
_IMAGE_MD_RE = re.compile(r'!\[[^\]]*\]\(\s*([^)\s]+)\s*\)')

# 行内 Markdown 装饰（映射纯文本时去掉）
_INLINE_MD_PATTERNS = [
    (re.compile(r'!\[([^\]]*)\]\([^)]*\)'), r'\1'),          # ![alt](url) → alt
    (re.compile(r'\[([^\]]+)\]\([^)]*\)'), r'\1'),           # [text](url) → text
    (re.compile(r'!\[([^\]]*)\]\[[^\]]*\]'), r'\1'),         # ![alt][ref] → alt
    (re.compile(r'\[([^\]]+)\]\[[^\]]*\]'), r'\1'),          # [text][ref] → text
    (re.compile(r'\*\*([^*]+)\*\*'), r'\1'),
    (re.compile(r'__([^_]+)__'), r'\1'),
    (re.compile(r'\*([^*\n]+)\*'), r'\1'),
    (re.compile(r'`([^`\n]+)`'), r'\1'),
]
_HTML_TAG_RE = re.compile(r'</?[a-zA-Z][^>]*>')
_CJK_RE = re.compile(r'[\u4e00-\u9fff]')
_IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp")
_MAX_MERGED_PARA_CHARS = 6000


class OxrError(RuntimeError):
    """OXR 后端错误（网络/接口/结果结构/配置）。调用方捕获后应给出清晰日志。"""


# ============================================================
# 基础工具
# ============================================================

def _require_requests():
    if requests is None:
        raise OxrError("缺少 requests 库（pip install requests），无法调用 OXR HTTP API")


def _pick(options, key, env, default):
    """options 优先，其次环境变量，最后默认值（空串视为未设置）。"""
    v = (options or {}).get(key)
    if v not in (None, ""):
        return v
    v = os.environ.get(env)
    if v not in (None, ""):
        return v
    return default


def _as_float(value, default, name):
    try:
        return float(value)
    except (TypeError, ValueError):
        print(f"  [OXR][配置] {name}={value!r} 无效，使用默认 {default}")
        return float(default)


def _as_flag(value, default=True, name=""):
    """把 True/False/1/0/"true"/"false" 统一成 bool。"""
    if value is None or value == "":
        return bool(default)
    if isinstance(value, bool):
        return value
    s = str(value).strip().lower()
    if s in ("1", "true", "yes", "on", "y"):
        return True
    if s in ("0", "false", "no", "off", "n"):
        return False
    print(f"  [OXR][配置] {name}={value!r} 不是布尔值，使用默认 {default}")
    return bool(default)


def resolve_config(options=None):
    """options/env → 归一化配置字典。任何非法 base 都抛 OxrError（不静默连错服务）。"""
    opts = dict(options or {})
    cfg = {
        "api_base": str(_pick(opts, "oxr_api_base", "OXR_API_BASE", _DEFAULT_API_BASE)).strip().rstrip("/"),
        "api_key": str(_pick(opts, "oxr_api_key", "OXR_API_KEY", _DEFAULT_API_KEY)).strip(),
        "timeout": _as_float(_pick(opts, "oxr_timeout", "OXR_TIMEOUT", 1800),
                             1800, "OXR_TIMEOUT"),
        "poll_interval": max(0.2, _as_float(
            _pick(opts, "oxr_poll_interval", "OXR_POLL_INTERVAL", 3), 3,
            "OXR_POLL_INTERVAL")),
        "request_timeout": max(5.0, _as_float(
            _pick(opts, "oxr_request_timeout", "OXR_REQUEST_TIMEOUT", 120), 120,
            "OXR_REQUEST_TIMEOUT")),
        "retries": max(0, int(_as_float(
            _pick(opts, "oxr_retries", "OXR_RETRIES", 2), 2, "OXR_RETRIES"))),
        "keep_header_footer": _as_flag(opts.get("oxr_keep_header_footer", False),
                                       False, "oxr_keep_header_footer"),
        "cache": _as_flag(opts.get("oxr_cache", os.environ.get("OXR_CACHE", "1")),
                          True, "oxr_cache"),
        "download_images": _as_flag(
            opts.get("oxr_image_download", os.environ.get("OXR_IMAGE_DOWNLOAD", "1")),
            True, "oxr_image_download"),
    }
    if not cfg["api_key"]:
        cfg["api_key"] = _DEFAULT_API_KEY
    if not cfg["api_base"]:
        raise OxrError(
            "未配置 OXR API 地址：请设置 OXR_API_BASE 环境变量或 options['oxr_api_base']，"
            "例如自建服务 http://127.0.0.1:8000/api/v1。"
            "（OXR 后端会把整本 PDF 上传到该服务，请确认服务可信并遵守其条款。）")
    if not re.match(r'^https?://', cfg["api_base"]):
        raise OxrError(
            f"OXR_API_BASE 必须以 http(s):// 开头（当前：{cfg['api_base']!r}）。"
            f"自建服务形如 http://127.0.0.1:8000/api/v1")
    return cfg


def _safe_name(name):
    return re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', str(name or "book")) or "book"


def _short(text, n=90):
    s = str(text or "").replace("\n", " ")
    return s if len(s) <= n else s[:n] + "…"


def _atomic_write_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def _pdf_page_count(file_path):
    """本地 PDF 页数（用于缓存校验/结果完整性检查）；失败返回 0（不阻断流程）。"""
    try:
        import pypdfium2 as pdfium
    except Exception:
        return 0
    doc = None
    try:
        doc = pdfium.PdfDocument(file_path)
        return len(doc)
    except Exception:
        return 0
    finally:
        try:
            if doc is not None:
                doc.close()
        except Exception:
            pass


def _emit(progress_callback, stage, current, total, message=""):
    if not progress_callback:
        return
    try:
        progress_callback(stage, current, total, message)
    except Exception:
        pass


# ============================================================
# 文本/表格/公式清洗
# ============================================================

def _clean_text(text):
    """块内容 → 块纯文本：反转义 HTML、按中英文差异处理硬换行、压缩空白。"""
    s = _html.unescape(str(text or "")).replace("\r", "")
    if not s.strip():
        return ""
    if _CJK_RE.search(s):
        s = re.sub(r'[ \t\u3000]*\n\s*', "", s)      # 中文段落：硬换行直接拼
    else:
        s = re.sub(r'[ \t]*\n\s*', " ", s)            # 英文段落：换行变空格
    s = re.sub(r'[ \t\u3000]+', " ", s)
    return s.strip()


def _strip_inline_md(text):
    """去掉行内 Markdown/HTML 装饰，保留文字（与 hunyuan_ocr 同口径）。"""
    s = _HTML_TAG_RE.sub("", str(text or ""))
    for pat, repl in _INLINE_MD_PATTERNS:
        s = pat.sub(repl, s)
    return s.strip()


def html_table_to_markdown(html_text):
    """OXR 表格（HTML 默认输出）→ 项目 epub_builder 认识的 Markdown 管道表。

    ``epub_builder`` 的 table 块只支持 "| a | b |" 管道表（会转成 <table>），
    因此这里把 OXR 的 ``<table>`` HTML 转成管道表。解析失败返回空串，由调用方兜底。
    """
    raw = str(html_text or "")
    if "<table" not in raw.lower():
        return ""

    class _TableParser(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.rows = []
            self._row = None
            self._cell = None

        def handle_starttag(self, tag, attrs):
            tag = (tag or "").lower()
            if tag == "tr":
                self._row = []
            elif tag in ("td", "th"):
                if self._row is None:
                    self._row = []
                self._cell = []
            elif tag == "br" and self._cell is not None:
                self._cell.append(" ")

        def handle_data(self, data):
            if self._cell is not None:
                self._cell.append(data)

        def handle_endtag(self, tag):
            tag = (tag or "").lower()
            if tag in ("td", "th"):
                if self._cell is not None and self._row is not None:
                    cell = re.sub(r'\s+', " ", "".join(self._cell)).strip()
                    self._row.append(cell)
                self._cell = None
            elif tag == "tr":
                if self._row:
                    self.rows.append(self._row)
                self._row = None

    parser = _TableParser()
    try:
        parser.feed(raw)
        parser.close()
        if parser._row:                     # 兼容缺失 </tr> 的脏 HTML
            parser.rows.append(parser._row)
    except Exception:
        return ""
    rows = [[c for c in r] for r in parser.rows if any(c.strip() for c in r)]
    if not rows:
        return ""
    ncol = max(len(r) for r in rows)
    rows = [r + [""] * (ncol - len(r)) for r in rows]

    def _fmt(row):
        cells = [(c or " ").replace("|", "｜") for c in row]
        return "| " + " | ".join(cells) + " |"

    lines = [_fmt(rows[0]), "| " + " | ".join("---" for _ in range(ncol)) + " |"]
    lines.extend(_fmt(r) for r in rows[1:])
    return "\n".join(lines)


def clean_latex(text):
    """公式内容 → 纯 LaTeX 文本（去掉 $/$$/\\(\\)/\\[\\] 包裹；空则返回空串）。"""
    s = str(text or "").strip()
    if not s:
        return ""
    s = re.sub(r'^\$\$?(.*?)\$\$?$', r'\1', s, flags=re.S)
    s = re.sub(r'^\\\[(.*?)\\\]$', r'\1', s, flags=re.S)
    s = re.sub(r'^\\\((.*?)\\\)$', r'\1', s, flags=re.S)
    return s.strip()


def _normalize_title_key(text):
    """标题去空白/装饰，用于"跨页重复页眉"统计。"""
    t = re.sub(r'\s+', "", str(text or ""))
    t = re.sub(r'^[\-—–·.．]+|[\-—–·.．]+$', "", t)
    return t


def is_page_number_title(text):
    """纯页码标题判定（"15"、" - 16 - "、"（17）"、罗马数字页码）。"""
    s = str(text or "").strip()
    if not s or len(s) > 12:
        return False
    if s.isdigit():
        return True
    return bool(_PAGE_NUM_RE.match(s) or _ROMAN_NUM_RE.match(s))


def title_heading_level(text):
    """OXR Title（开源版无 level）→ 本工具标题级别 h1/h2/h3（启发式）。

    规则按"先章后节"匹配：第X章/Chapter N → h1；1.2 → h2；1.2.3 → h3；
    （一）/一、 → h2；（1）→ h3；模块N.M → h2；其余默认 h2（节标题）。
    """
    s = str(text or "").strip()
    if not s:
        return "h2"
    if _CHAP_HEAD_RE.match(s):
        return "h1"
    if _MODULE_HEAD_RE.match(s):
        return "h2"
    if _NUM3_HEAD_RE.match(s):
        return "h3"
    if _NUM2_HEAD_RE.match(s):
        return "h2"
    if _PAREN_CN_HEAD_RE.match(s) or _CN_NUM_HEAD_RE.match(s):
        return "h2"
    if _PAREN_ARABIC_HEAD_RE.match(s):
        return "h3"
    if _NUM1_HEAD_RE.match(s):
        return "h2"
    return "h2"


def parse_markdown_image_urls(content):
    """从 markdown 块内容里抽图片地址（公共服务 是 URL、自建服务是本地路径）。"""
    raw = str(content or "").strip()
    urls = [m.group(1).strip() for m in _IMAGE_MD_RE.finditer(raw)]
    if not urls and "\n" not in raw and len(raw) <= 500:
        # 兼容自建服务直接给裸地址/裸本地路径（而非 markdown 语法）
        if (raw.startswith(("http://", "https://", "file://", "/", "\\\\"))
                or re.match(r'^[A-Za-z]:[\\/]', raw)
                or raw.lower().endswith(_IMG_EXTS)):
            urls = [raw]
    return [u for u in urls if u]


# ============================================================
# OXR HTTP API（异步 submit + 轮询）
# ============================================================

def _ensure_ok(payload, what):
    """校验 OXR 统一响应 {code, message, warnings, data} 的 code==0。"""
    code = payload.get("code", 0)
    try:
        ok = int(code) == 0
    except (TypeError, ValueError):
        ok = code in (None, "")
    if ok:
        return
    msg = payload.get("message") or payload.get("error") or "未知错误"
    warnings = payload.get("warnings") or []
    extra = f"；warnings={_short(warnings, 200)}" if warnings else ""
    raise OxrError(f"{what}失败（code={code}）：{msg}{extra}")


def _post_form_json(url, data, cfg, what, file_path=""):
    """POST（可选 multipart 文件）→ JSON；对网络错误/5xx 做有限次重试。"""
    _require_requests()
    attempts = int(cfg["retries"]) + 1
    last_err = None
    for attempt in range(attempts):
        fh = None
        try:
            files = None
            if file_path:
                fh = open(file_path, "rb")
                files = {"file": (os.path.basename(file_path), fh, "application/pdf")}
            resp = requests.post(url, data=data, files=files,
                                 timeout=cfg["request_timeout"])
            status = resp.status_code
            if status in (429, 500, 502, 503, 504) and attempt < attempts - 1:
                last_err = OxrError(f"HTTP {status}")
                print(f"  [OXR][重试] {what} 收到 HTTP {status}，"
                      f"{attempt + 1}/{attempts - 1} 次重试…")
                time.sleep(min(2.0 * (attempt + 1), 10.0))
                continue
            if status != 200:
                raise OxrError(
                    f"{what}失败：HTTP {status}，响应：{_short(resp.text, 300)}")
            try:
                return resp.json()
            except ValueError as e:
                raise OxrError(
                    f"{what}失败：响应不是 JSON（{e}）：{_short(resp.text, 300)}")
        except requests.RequestException as e:  # 网络/超时
            last_err = e
            if attempt < attempts - 1:
                print(f"  [OXR][重试] {what} 网络错误（{_short(e, 120)}），"
                      f"{attempt + 1}/{attempts - 1} 次重试…")
                time.sleep(min(2.0 * (attempt + 1), 10.0))
        finally:
            if fh is not None:
                try:
                    fh.close()
                except Exception:
                    pass
    raise OxrError(f"{what}失败（网络/HTTP，已重试 {attempts - 1} 次）：{last_err}")


def _submit_task(file_path, cfg):
    """POST /parse/async → task_id。"""
    data = {
        "api_key": cfg["api_key"],
        # requests 对 list 编码为重复字段（与 curl -F 多值一致）
        "output_formats": ["json", "markdown"],
        "feature_config": json.dumps(
            {"keep_header_footer": bool(cfg["keep_header_footer"])}, ensure_ascii=False),
        "element_formats": json.dumps(
            {"table": "html", "formula": "latex", "image": "url"}, ensure_ascii=False),
    }
    payload = _post_form_json(cfg["api_base"] + "/parse/async", data, cfg,
                              "提交 OXR 解析任务", file_path=file_path)
    _ensure_ok(payload, "提交 OXR 解析任务")
    task_id = str(((payload.get("data") or {}).get("task_id")) or "").strip()
    if not task_id:
        raise OxrError(f"提交 OXR 解析任务后未返回 task_id：{_short(payload, 300)}")
    return task_id


def _wait_task(task_id, cfg, progress_callback=None):
    """POST /parse/async_check 轮询，直到 SUCCESS/FAILED/超时，返回 {result, ...}。"""
    url = cfg["api_base"] + "/parse/async_check"
    data = {"task_id": task_id, "api_key": cfg["api_key"]}
    t0 = time.time()
    timeout = float(cfg["timeout"])
    last_status = "UNKNOWN"
    while True:
        payload = _post_form_json(url, data, cfg, "查询 OXR 解析任务")
        _ensure_ok(payload, "查询 OXR 解析任务")
        body = payload.get("data") or {}
        status = str(body.get("status") or "").strip().upper()
        elapsed = time.time() - t0
        if status in _SUCCESS_STATUS:
            result = body.get("result")
            if not isinstance(result, dict):
                # 自建服务可能把 result 平铺在 data（outputs 直挂）——兼容之
                if isinstance(body.get("outputs"), dict):
                    result = body
                else:
                    raise OxrError(
                        f"OXR 解析成功但响应缺少 data.result（task_id={task_id}）："
                        f"{_short(body, 300)}")
            return {
                "task_id": task_id,
                "status": status,
                "result": result,
                "metadata": body.get("metadata") or {},
                "warnings": payload.get("warnings") or [],
            }
        if status in _FAILED_STATUS:
            err = body.get("error") or payload.get("message") or status
            raise OxrError(f"OXR 解析失败（task_id={task_id}，status={status}）：{_short(err, 300)}")
        if status and status not in _PENDING_STATUS:
            print(f"  [OXR][状态] 未识别状态 {status!r}，继续等待…")
        last_status = status or "UNKNOWN"
        _emit(progress_callback, "ocr", min(elapsed, timeout), timeout,
              f"OXR 解析中（{last_status}，已等待 {elapsed:.0f}s）")
        if elapsed >= timeout:
            raise OxrError(
                f"等待 OXR 解析超时（{timeout:.0f}s，task_id={task_id}，最后状态 "
                f"{last_status}）。公共服务 会排队，可调大 OXR_TIMEOUT 或稍后重试；"
                f"多次超时建议改用默认 MinerU。")
        time.sleep(min(float(cfg["poll_interval"]),
                       max(0.05, timeout - elapsed)))


def extract_result_pages(result):
    """从 OXR result 结构里取 (pages, markdown)。

    兼容：``result.outputs.json.pages``（标准）、``result.outputs.json`` 为 JSON 字符串、
    ``result.pages``（自建服务简写）。
    """
    if not isinstance(result, dict):
        raise OxrError(f"OXR 结果格式异常（期望 dict，实际 {type(result).__name__}）")
    outputs = result.get("outputs") or {}
    js = outputs.get("json")
    if isinstance(js, str):
        try:
            js = json.loads(js)
        except ValueError as e:
            raise OxrError(f"OXR outputs.json 不是合法 JSON：{e}")
    pages = None
    if isinstance(js, dict):
        pages = js.get("pages")
    elif isinstance(js, list):
        pages = js
    if not pages:
        pages = result.get("pages")
    if not isinstance(pages, list) or not pages:
        raise OxrError(
            "OXR 响应缺少 outputs.json.pages（请确认 API base 指向 OXR 服务，"
            "且 output_formats 含 json）")
    md = outputs.get("markdown")
    if isinstance(md, dict):
        md = md.get("markdown") or md.get("content") or ""
    return pages, (md if isinstance(md, str) else "")


# ============================================================
# 缓存（原始结果 + 图片）
# ============================================================

def cache_root_dir(options=None):
    """缓存根目录：``options.oxr_cache_dir`` > ``doc_common._OCR_CACHE_DIR`` > 缓存根/ocr。"""
    opts = options or {}
    explicit = opts.get("oxr_cache_dir")
    if explicit:
        return os.path.abspath(str(explicit))
    try:
        from .doc_common import _OCR_CACHE_DIR as _ocr_cache_dir
        if _ocr_cache_dir:
            return os.path.abspath(str(_ocr_cache_dir))
    except Exception:
        pass
    from .paths import OCR_CACHE_DIR
    return OCR_CACHE_DIR


def cache_paths(cache_root, file_path):
    """→ (缓存目录 <root>/<safe>.oxr, result.json 路径)。"""
    cache_dir = os.path.join(cache_root, _safe_name(os.path.basename(file_path)) + ".oxr")
    return cache_dir, os.path.join(cache_dir, "result.json")


def _load_cached_result(cache_dir, file_path, cfg, options=None):
    """缓存命中返回 result dict；未命中/失效返回 None（并打印失效原因）。"""
    result_path = os.path.join(cache_dir, "result.json")
    if not os.path.isfile(result_path):
        return None
    try:
        with open(result_path, encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        print(f"  [OXR][缓存] 读取失败（{e}），重新解析")
        return None
    if not isinstance(data, dict):
        return None
    if int(data.get("cache_version") or 0) != _CACHE_VERSION:
        print("  [OXR][缓存] 结构版本不一致，重新解析")
        return None
    try:
        source_size = os.path.getsize(file_path)
    except OSError:
        return None
    if int(data.get("source_size") or -1) != source_size:
        print(f"  [OXR][缓存] 失效：源文件大小变化（缓存 {data.get('source_size')} ≠ "
              f"当前 {source_size}）")
        return None
    local_pages = _pdf_page_count(file_path)
    cached_pages = int(data.get("page_count") or 0)
    if local_pages and cached_pages and local_pages != cached_pages:
        print(f"  [OXR][缓存] 失效：页数变化（缓存 {cached_pages} ≠ 当前 {local_pages}）")
        return None
    if str(data.get("api_base") or "") != cfg["api_base"]:
        print("  [OXR][缓存] 失效：API base 变化")
        return None
    if bool(data.get("keep_header_footer")) != bool(cfg["keep_header_footer"]):
        print("  [OXR][缓存] 失效：keep_header_footer 配置变化")
        return None
    pages = data.get("pages")
    if not isinstance(pages, list) or not pages:
        return None
    return data


def _save_cached_result(cache_dir, file_path, cfg, task_id, pages, markdown,
                        warnings, page_count):
    """原子写 result.json（供断点/复用）。写失败只告警，不影响本次转换。"""
    try:
        payload = {
            "cache_version": _CACHE_VERSION,
            "source_size": os.path.getsize(file_path),
            "page_count": int(page_count or len(pages)),
            "api_base": cfg["api_base"],
            "keep_header_footer": bool(cfg["keep_header_footer"]),
            "task_id": task_id,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "warnings": list(warnings or []),
            "markdown": markdown or "",
            "pages": pages,
        }
        _atomic_write_json(os.path.join(cache_dir, "result.json"), payload)
    except Exception as e:
        print(f"  [OXR][缓存] 写入失败（不影响本次转换）：{e}")


# ============================================================
# 图片下载（URL / 本地路径 / data:base64）
# ============================================================

def _local_image_path(src):
    """图片地址若是本地路径（自建服务常见），返回存在的绝对路径；否则 None。"""
    s = str(src or "").strip()
    if not s:
        return None
    if s.startswith("file://"):
        path = urllib.parse.unquote(urllib.parse.urlparse(s).path or "")
        if re.match(r'^/[A-Za-z]:/', path):     # Windows: file:///D:/x.png → D:/x.png
            path = path[1:]
        return path if os.path.isfile(path) else None
    if re.match(r'^[A-Za-z]:[\\/]', s) or s.startswith("\\\\"):
        return s if os.path.isfile(s) else None
    if re.match(r'^[a-zA-Z][a-zA-Z0-9+.-]*://', s):
        return None
    # 相对路径：相对当前工作目录
    if os.path.isfile(s):
        return os.path.abspath(s)
    return None


def _looks_like_image(data):
    if not data:
        return False
    head = data[:12]
    return (head.startswith(b"\x89PNG\r\n\x1a\n")
            or head.startswith(b"\xff\xd8\xff")
            or head.startswith(b"GIF87a") or head.startswith(b"GIF89a")
            or head.startswith(b"RIFF") and data[8:12] == b"WEBP"
            or head.startswith(b"BM"))


def download_image(src, dest_dir, stem, timeout=120.0):
    """把一张图片落到本地 dest_dir，返回文件名。

    支持：http(s) URL（公共服务，约 1 小时有效）、本地路径（自建服务）、data:image base64。
    失败抛异常，由调用方决定是否跳过该图块（不影响整本转换）。
    """
    s = str(src or "").strip()
    if not s:
        raise OxrError("图片地址为空")
    os.makedirs(dest_dir, exist_ok=True)

    # data:image/png;base64,...
    m = re.match(r'^data:image/([a-zA-Z0-9.+-]+);base64,(.*)$', s, re.S)
    if m:
        ext = "." + m.group(1).lower().replace("jpeg", "jpg")
        if ext not in _IMG_EXTS:
            ext = ".png"
        import base64
        try:
            data = base64.b64decode(m.group(2), validate=False)
        except Exception as e:
            raise OxrError(f"data:base64 图片解码失败：{e}")
        if not _looks_like_image(data):
            raise OxrError("data:base64 内容不是图片")
        filename = stem + ext
        with open(os.path.join(dest_dir, filename), "wb") as fh:
            fh.write(data)
        return filename

    # 本地路径（自建服务）
    local = _local_image_path(s)
    if local:
        ext = os.path.splitext(local)[1].lower()
        if ext not in _IMG_EXTS:
            ext = ".png"
        filename = stem + ext
        shutil.copyfile(local, os.path.join(dest_dir, filename))
        return filename
    if not re.match(r'^https?://', s):
        raise OxrError(f"图片地址既不是有效 URL 也不是存在的本地路径：{_short(s)}")

    _require_requests()
    parsed = urllib.parse.urlparse(s)
    ext = os.path.splitext(parsed.path or "")[1].lower()
    if ext not in _IMG_EXTS:
        ext = ".png"
    filename = stem + ext
    resp = requests.get(s, timeout=timeout, headers={"User-Agent": "pdfscan2epub/1.0"})
    if resp.status_code != 200:
        raise OxrError(f"HTTP {resp.status_code}（{_short(s)}）")
    data = resp.content
    if not data:
        raise OxrError("响应为空")
    if not _looks_like_image(data):
        raise OxrError(f"响应不是图片（{len(data)} 字节，开头 {data[:16]!r}）")
    # content-type 与实际字节不一致时以字节为准，但修正扩展名
    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "png" in ctype and ext != ".png":
        ext = ".png"
    elif ("jpeg" in ctype or "jpg" in ctype) and ext not in (".jpg", ".jpeg"):
        ext = ".jpg"
    filename = stem + ext
    tmp = os.path.join(dest_dir, filename + ".part")
    with open(tmp, "wb") as fh:
        fh.write(data)
    os.replace(tmp, os.path.join(dest_dir, filename))
    return filename


def make_image_fetcher(cache_dir, cfg, progress_callback=None):
    """构造图片下载器：``fetch(page_no, idx, url) -> {'filename','path'} | None``。

    images.json 记录 URL→本地文件名：缓存复用时文件还在就不重下（公共服务 图片
    URL 只有约 1 小时有效期，重下可能 404）。单图失败只打印警告并返回 None（跳过该图）。
    """
    imgs_dir = os.path.join(cache_dir, "imgs")
    mapping_path = os.path.join(cache_dir, "images.json")
    try:
        with open(mapping_path, encoding="utf-8") as f:
            mapping = json.load(f)
        if not isinstance(mapping, dict):
            mapping = {}
    except Exception:
        mapping = {}
    stats = {"ok": 0, "fail": 0}
    dirty = {"flag": False}

    def fetch(page_no, idx, url):
        filename = mapping.get(url)
        if filename:
            path = os.path.join(imgs_dir, filename)
            if os.path.isfile(path):
                stats["ok"] += 1
                return {"filename": filename, "path": path}
        try:
            filename = download_image(
                url, imgs_dir, f"p{int(page_no):03d}_{int(idx):03d}",
                timeout=cfg["request_timeout"])
        except Exception as e:
            stats["fail"] += 1
            print(f"  [OXR][图片] 第{page_no}页块{idx}下载失败（跳过）：{_short(e, 160)}")
            return None
        mapping[url] = filename
        dirty["flag"] = True
        stats["ok"] += 1
        if stats["ok"] % 5 == 0:
            _emit(progress_callback, "image", stats["ok"], stats["ok"] + stats["fail"],
                  f"OXR 图片下载 {stats['ok']} 张")
        return {"filename": filename, "path": os.path.join(imgs_dir, filename)}

    def flush():
        if not dirty["flag"]:
            return
        try:
            _atomic_write_json(mapping_path, mapping)
        except Exception as e:
            print(f"  [OXR][图片] images.json 写入失败：{e}")

    fetch.flush = flush
    fetch.stats = stats
    return fetch


# ============================================================
# pages/blocks → 块模型
# ============================================================

def _bbox_of(block):
    bbox = block.get("bbox")
    try:
        vals = [float(x) for x in (bbox or [])]
    except (TypeError, ValueError):
        vals = []
    if len(vals) >= 4:
        return vals[:4]
    return [0.0, 0.0, 0.0, 0.0]


def _normalize_pages(pages):
    """排序/补全 pages 结构：每页 {page_num:int, page_size:{w,h}, blocks:[按 idx 排序]}。

    bbox 兼容两种口径（不同 OXR 部署/版本文档不一致）：
    * **公共服务 实测**：150 DPI 页面像素坐标（与 ``page_size`` 同量级）；
    * **部分文档/部署**：1000×1000 归一化坐标。
    统一换算成页面像素坐标，后续"图片宽度比例 / 页眉页脚判定"才一致。
    """
    norm = []
    for i, pg in enumerate(pages or []):
        if not isinstance(pg, dict):
            continue
        try:
            pno = int(pg.get("page_num", i))
        except (TypeError, ValueError):
            pno = i
        size = pg.get("page_size") or pg.get("size") or {}
        if not isinstance(size, dict):
            size = {}
        try:
            w = float(size.get("w") or size.get("width") or 0)
            h = float(size.get("h") or size.get("height") or 0)
        except (TypeError, ValueError):
            w = h = 0.0
        blocks = [b for b in (pg.get("blocks") or []) if isinstance(b, dict)]
        blocks.sort(key=lambda b: (b.get("idx") is None, b.get("idx") or 0))
        # 1000×1000 归一化坐标 → 页面像素坐标（当且仅当页面明显大于 1000 且坐标全 ≤ 1000）
        max_coord = 0.0
        for b in blocks:
            bb = _bbox_of(b)
            max_coord = max(max_coord, bb[2], bb[3])
        if blocks and max_coord and max_coord <= 1000.5 and (w > 1050 or h > 1050):
            sx = w / 1000.0 if w else 1.0
            sy = h / 1000.0 if h else 1.0
            blocks = [dict(b, bbox=[bb[0] * sx, bb[1] * sy,
                                    bb[2] * sx, bb[3] * sy])
                      for b in blocks for bb in [_bbox_of(b)]]
        norm.append({"page_num": pno, "page_size": {"w": w, "h": h},
                     "blocks": blocks, "raw": pg})
    norm.sort(key=lambda p: p["page_num"])
    return norm


def _find_repeated_page_titles(pages):
    """跨页重复、且都在页顶的 Title → 视为页眉，返回需过滤的规范化文本集合。"""
    seen = {}
    for pg in pages:
        ph = pg["page_size"]["h"]
        for b in pg["blocks"]:
            if str(b.get("type") or "").strip().lower() not in ("title", "page-header"):
                continue
            text = _clean_text(_strip_inline_md(b.get("content") or ""))
            key = _normalize_title_key(text)
            if not key or len(key) > 40 or is_page_number_title(key):
                continue
            bbox = _bbox_of(b)
            if ph and bbox[1] > ph * 0.12:      # 只在页顶（前 12%）算页眉候选
                continue
            seen.setdefault(key, set()).add(pg["page_num"])
    return {key for key, pgs in seen.items() if len(pgs) >= 2}


def _find_block_by_idx(blocks, idx):
    for b in blocks:
        if b.get("idx") == idx:
            return b
    return None


def _looks_like_caption(text):
    s = (text or "").strip()
    if not s or len(s) > 200:
        return False
    return bool(_CAPTION_START_RE.match(s))


def _bind_page_captions(blocks):
    """一页内 Picture→图注绑定。

    返回 ``({picture_idx: caption_text}, consumed_idxs)``；优先级：
    ① 块自带 ``captions``（商业版字段）② 紧邻下一个 Caption 块 ③ 紧邻上一个
    Caption 块 ④ 紧邻的"图/表 n-n"短文本启发式。
    """
    captions = {}
    consumed = set()
    for i, b in enumerate(blocks):
        if str(b.get("type") or "").strip().lower() != "picture":
            continue
        key = b.get("idx", i)
        cap_parts = []
        for cidx in (b.get("captions") or []):
            cb = _find_block_by_idx(blocks, cidx)
            if cb is None:
                continue
            txt = _clean_text(_strip_inline_md(cb.get("content") or ""))
            if txt:
                cap_parts.append(txt)
                consumed.add(cb.get("idx", cidx))
        if not cap_parts:
            for j in (i + 1, i - 1):
                if not (0 <= j < len(blocks)):
                    continue
                nb = blocks[j]
                if str(nb.get("type") or "").strip().lower() != "caption":
                    continue
                txt = _clean_text(_strip_inline_md(nb.get("content") or ""))
                if txt:
                    cap_parts.append(txt)
                    consumed.add(nb.get("idx", j))
                    break
        if not cap_parts:
            for j in (i + 1, i - 1):
                if not (0 <= j < len(blocks)):
                    continue
                nb = blocks[j]
                if str(nb.get("type") or "").strip().lower() not in ("text", "title", "caption"):
                    continue
                txt = _clean_text(_strip_inline_md(nb.get("content") or ""))
                if _looks_like_caption(txt):
                    cap_parts.append(txt)
                    consumed.add(nb.get("idx", j))
                    break
        captions[key] = " ".join(cap_parts).strip()
    return captions, consumed


def _is_margin_page_number(text, bbox, page_h):
    """页眉/页脚区的纯数字短文本 → 页码（Title 已在别处过滤，这里兜底 Text）。"""
    s = (text or "").strip()
    if not s or len(s) > 12:
        return False
    core = re.sub(r'[\s\-—–·.．()（）\[\]【】]', "", s)
    if not core.isdigit() or len(core) > 4:
        return False
    if page_h <= 0:
        return False
    return bbox[1] < page_h * 0.10 or bbox[3] > page_h * 0.90


def _map_block(page_1based, page_w, page_h, block, captions, consumed,
               image_fetcher, options):
    """单个 OXR block → 块列表（0~1 个）。"""
    btype = str(block.get("type") or "").strip().lower()
    bidx = block.get("idx", 0)
    content = block.get("content") or ""
    bbox = _bbox_of(block)

    # 页眉页脚/装饰类：OXR 默认已过滤，防御性再丢一次
    if btype in ("page-header", "page_header", "page-footer", "page_footer",
                 "stamp", "abandon"):
        return []
    # 已被绑定为某张图的图注（Caption 块或"图n-n"启发式文本）→ 不重复输出
    if bidx in consumed and btype not in ("picture", "image"):
        return []
    # 目录/目录项（开源版一般不出，防御）
    if btype == "catalog":
        return []

    if btype == "title":
        text = _clean_text(_strip_inline_md(content))
        if not text or is_page_number_title(text):
            return []
        return [{"type": title_heading_level(text), "text": text,
                 "bbox": bbox, "page": page_1based}]

    if btype == "text":
        text = _clean_text(_strip_inline_md(content))
        if not text:
            return []
        if _is_margin_page_number(text, bbox, page_h):
            return []
        return [{"type": "p", "text": text, "bbox": bbox, "page": page_1based}]

    if btype in ("picture", "image"):
        if image_fetcher is None:
            return []
        urls = parse_markdown_image_urls(content)
        if not urls and block.get("img_url"):
            urls = [str(block.get("img_url")).strip()]
        if not urls:
            print(f"  [OXR][图片] 第{page_1based}页块{bidx}没有图片地址（跳过）")
            return []
        info = image_fetcher(page_1based, bidx, urls[0])
        if not info:
            return []
        return [{"type": "image", "src": "images/" + info["filename"],
                 "file": info["path"], "caption": captions.get(bidx, ""),
                 "bbox": bbox, "x0": bbox[0], "x1": bbox[2],
                 "page": page_1based, "page_w": page_w}]

    if btype == "table":
        fmt = str(block.get("format") or "").lower()
        if fmt == "markdown" and "![](" in content:
            # 表格被输出成图片（云服务 table=image）
            return _map_block(page_1based, page_w, page_h,
                              {"idx": bidx, "type": "picture", "content": content,
                               "bbox": bbox}, captions, consumed, image_fetcher, options)
        if fmt == "html" or content.lstrip().startswith("<"):
            text = html_table_to_markdown(content)
            if not text:
                text = _clean_text(_strip_inline_md(_HTML_TAG_RE.sub(" ", content)))
        else:
            text = _clean_text(_strip_inline_md(content))
        if not text:
            return []
        return [{"type": "table", "text": text, "bbox": bbox, "page": page_1based}]

    if btype in ("formula", "chemical equation", "chemical_equation"):
        tex = clean_latex(content)
        if not tex:
            return []
        # 本工具 EPUB 无 MathML/KaTeX 支持：公式按文本段呈现（居中）
        return [{"type": "p", "text": tex, "center": True,
                 "bbox": bbox, "page": page_1based}]

    if btype == "footnote":
        text = _clean_text(_strip_inline_md(content))
        if not text:
            return []
        return [{"type": "footnote", "text": text, "bbox": bbox,
                 "page": page_1based}]

    if btype == "caption":
        if bidx in consumed:
            return []
        text = _clean_text(_strip_inline_md(content))
        if not text:
            return []
        return [{"type": "figcaption", "text": text, "bbox": bbox,
                 "page": page_1based}]

    # 未知/低频类型（Code Block 等）：有文字就当段落兜底，否则丢弃
    text = _clean_text(_strip_inline_md(content))
    if not text:
        return []
    return [{"type": "p", "text": text, "bbox": bbox, "page": page_1based}]


def _x_overlap_ok(prev, cur):
    """跨页合并的"同栏"判定：两段 x 区间重叠 ≥ 较窄者宽度的 25%（无坐标不阻断）。"""
    pa, ca = prev.get("bbox"), cur.get("bbox")
    if not (isinstance(pa, (list, tuple)) and len(pa) >= 4
            and isinstance(ca, (list, tuple)) and len(ca) >= 4):
        return True
    p0, p1, c0, c1 = float(pa[0]), float(pa[2]), float(ca[0]), float(ca[2])
    if p1 <= p0 or c1 <= c0:
        return True
    inter = min(p1, c1) - max(p0, c0)
    if inter <= 0:
        return False
    return inter >= 0.25 * min(p1 - p0, c1 - c0)


def _can_merge_cross_page(prev, cur):
    """跨页段落合并判定（保守）：同类型 p、相邻页、同栏、上一段无终止标点。"""
    if prev.get("type") != "p" or cur.get("type") != "p":
        return False
    if prev.get("center") or cur.get("center"):
        return False
    pt = (prev.get("text") or "").strip()
    ct = (cur.get("text") or "").strip()
    if not pt or not ct or len(pt) < 8:
        return False
    pp, cp = prev.get("page"), cur.get("page")
    if not isinstance(pp, int) or not isinstance(cp, int) or cp <= pp:
        return False
    if len(pt) + len(ct) > _MAX_MERGED_PARA_CHARS:
        return False
    if not _x_overlap_ok(prev, cur):
        return False
    terminal = re.search(r'[。！？!?…．.；;：:]\s*$', pt) is not None
    starts_cont = bool(re.match(r'^[，。、；：）)」』】,.;:a-z]', ct))
    if terminal and not starts_cont:
        return False
    return True


def _join_cross_page(a, b):
    """跨页拼接：中文直拼、英文加空格、英文断词连字符去掉。"""
    a = (a or "").rstrip()
    b = (b or "").lstrip()
    if not a:
        return b
    if not b:
        return a
    if a.endswith("-") and re.search(r'[A-Za-z]-$', a) and b[:1].isalpha():
        return a[:-1] + b
    if _CJK_RE.search(a[-1:]) or _CJK_RE.search(b[:1]):
        return a + b
    return a + " " + b


def merge_cross_page_paragraphs(blocks):
    """跨页段落启发式合并（OXR 开源版无跨页合并能力，这里做保守文本拼接）。

    只合并：相邻页的相邻段落、同栏、上一段末尾没有终止标点（或下一段以续行标点/
    小写字母开头）。合并后的段落保留在前一页，便于"页归属"统计。
    """
    out = []
    merged = 0
    for b in blocks or []:
        if out and _can_merge_cross_page(out[-1], b):
            prev = out[-1]
            prev["text"] = _join_cross_page(prev.get("text", ""), b.get("text", ""))
            prev["_merged_pages"] = int(prev.get("_merged_pages") or 1) + 1
            merged += 1
            continue
        out.append(dict(b))
    if merged:
        print(f"  [OXR][跨页] 合并跨页段落 {merged} 处")
    return out


def pages_to_blocks(pages, image_fetcher=None, options=None):
    """OXR ``pages[]`` → 块列表（扁平、按阅读顺序，含图片/表格/公式/脚注映射）。

    :param pages: OXR ``outputs.json.pages``（每页 {page_num,page_size,blocks}）
    :param image_fetcher: ``fetch(page_1based, idx, url) -> {'filename','path'}|None``；
                          为 None 时丢弃图片块（测试/纯文本场景）
    :param options: 支持 ``page_start``/``page_end``（0-based，inclusive）、``max_pages``、
                    ``oxr_cross_page_merge``
    :return: 扁平块列表（图片块 src 为 EPUB 内相对路径 ``images/xxx``）
    """
    opts = dict(options or {})
    norm_pages = _normalize_pages(pages)
    if not norm_pages:
        return []

    # 页范围（0-based、inclusive）；max_pages 是 CLI 的"只处理前 N 页"
    start = int(_as_float(opts.get("page_start") or 0, 0, "page_start"))
    end_raw = opts.get("page_end")
    max_pages = int(_as_float(opts.get("max_pages") or 0, 0, "max_pages"))
    if end_raw in (None, "") and max_pages > 0:
        end_raw = max_pages - 1
    end = int(_as_float(end_raw, 0, "page_end")) if end_raw not in (None, "") else None

    repeated_headers = _find_repeated_page_titles(norm_pages)
    if repeated_headers:
        print(f"  [OXR][过滤] 跨页重复页眉 Title {len(repeated_headers)} 种："
              f"{_short('、'.join(sorted(repeated_headers)), 120)}")

    all_blocks = []
    for pg in norm_pages:
        pno = pg["page_num"]
        if pno < start or (end is not None and pno > end):
            continue
        pw, ph = pg["page_size"]["w"], pg["page_size"]["h"]
        blocks = pg["blocks"]
        captions, consumed = _bind_page_captions(blocks)
        for b in blocks:
            btype = str(b.get("type") or "").strip().lower()
            text = _clean_text(_strip_inline_md(b.get("content") or ""))
            if btype == "title":
                key = _normalize_title_key(text)
                if key and (key in repeated_headers
                            or is_page_number_title(text) or is_page_number_title(key)):
                    continue
            all_blocks.extend(_map_block(pno + 1, pw, ph, b, captions, consumed,
                                         image_fetcher, opts))

    if _as_flag(opts.get("oxr_cross_page_merge",
                         os.environ.get("OXR_CROSS_PAGE_MERGE", "1")),
                True, "oxr_cross_page_merge"):
        all_blocks = merge_cross_page_paragraphs(all_blocks)
    # 去掉内部标记（不进入 EPUB 块模型）
    return [{k: v for k, v in b.items() if not str(k).startswith("_")}
            for b in all_blocks]


# ============================================================
# 章节归组（复用 toc_engine / epub_engine；失败时退化为标题归章）
# ============================================================

def group_into_chapters(blocks, file_path, options=None):
    """块流 → 章节列表（list[list[dict]]）。

    照 ``mineru_to_blocks`` 的写法：优先 ``toc_engine.group_blocks``（目录归章），
    再 ``epub_engine.split_reference_blocks``（参考文献条目拆分）。
    ``toc_engine`` 不可用（如轻量环境未装 rapidocr）时退化为 ``mineru_engine``
    导出的"按标题归章"实现，保证 OXR 后端在无重依赖环境也能用。
    """
    from .epub_engine import split_reference_blocks
    try:
        from .toc_engine import group_blocks
        chapters = group_blocks(blocks, file_path, options)
        if chapters:
            print(f"  [OXR] 章节归组：{len(chapters)} 章（toc_engine）")
            return [split_reference_blocks(ch) for ch in chapters]
    except ImportError as e:
        print(f"  [OXR] toc_engine 不可用（{e}），退回按标题归章")
    except Exception as e:
        print(f"  [OXR] 目录归章失败（{e}），退回按标题归章")
    try:
        from .mineru_engine import _group_mineru_chapters
    except Exception as e:
        # 轻量/隔离环境（如仅装了书架模块）优先退回 doc_common 的同一实现
        try:
            from .doc_common import _group_mineru_chapters
        except Exception:
            raise OxrError(f"章节归组失败：无法导入标题归章实现（{e}）")
    chapters = _group_mineru_chapters(blocks)
    print(f"  [OXR] 章节归组：{len(chapters)} 章（按标题）")
    return [split_reference_blocks(ch) for ch in chapters]


# ============================================================
# 主入口
# ============================================================

def oxr_to_blocks(file_path, options=None, progress_callback=None):
    """OXR API 解析 PDF → 全书块列表（章节列表），与 ``mineru_to_blocks`` 同契约。

    失败一律抛 ``OxrError``（清晰中文信息）；是否回退 MinerU 由调用方
    （``pdf_processor.build_book_epub``，选项 ``oxr_fallback``）决定。
    """
    options = dict(options or {})
    cfg = resolve_config(options)
    if not os.path.isfile(file_path):
        raise OxrError(f"PDF 文件不存在：{file_path}")

    cache_root = cache_root_dir(options)
    cache_dir, result_path = cache_paths(cache_root, file_path)
    _emit(progress_callback, "ocr", 0, 1, "OXR：检查缓存/提交解析任务")

    cached = _load_cached_result(cache_dir, file_path, cfg, options) if cfg["cache"] else None
    if cached is not None:
        pages = cached.get("pages") or []
        task_id = str(cached.get("task_id") or "")
        warnings = cached.get("warnings") or []
        print(f"  [OXR] 命中缓存：{result_path}（{len(pages)} 页，task_id={task_id or '?'}）")
        _emit(progress_callback, "ocr", 1, 1, "OXR：命中缓存")
    else:
        if not cfg["cache"]:
            print("  [OXR] 缓存已关闭（oxr_cache/ OXR_CACHE），将重新解析")
        task_id = _submit_task(file_path, cfg)
        print(f"  [OXR] 任务已提交（task_id={task_id}，base={cfg['api_base']}），"
              f"等待解析…（公共服务 可能排队；超时 {cfg['timeout']:.0f}s）")
        _emit(progress_callback, "ocr", 1, 3, "OXR：等待 API 解析")
        got = _wait_task(task_id, cfg, progress_callback=progress_callback)
        pages, markdown = extract_result_pages(got["result"])
        warnings = got.get("warnings") or []
        page_count = _pdf_page_count(file_path) or len(pages)
        _save_cached_result(cache_dir, file_path, cfg, task_id, pages,
                            markdown, warnings, page_count)
        print(f"  [OXR] 解析完成：{len(pages)} 页，缓存写入 {cache_dir}")
        if warnings:
            print(f"  [OXR][警告] API 返回 {len(warnings)} 条警告："
                  f"{_short(' | '.join(str(w) for w in warnings[:3]), 240)}")

    local_pages = _pdf_page_count(file_path)
    if local_pages and len(pages) != local_pages:
        print(f"  [OXR][警告] API 返回 {len(pages)} 页，本地 PDF {local_pages} 页"
              f"（可能被 API 截断；缓存据此仍按 page_count 校验）")

    image_fetcher = None
    if cfg["download_images"]:
        image_fetcher = make_image_fetcher(cache_dir, cfg, progress_callback)
    else:
        print("  [OXR] 图片下载已关闭（oxr_image_download=0），图片块将跳过")

    _emit(progress_callback, "layout", 0, 1, "OXR：映射页面块")
    all_blocks = pages_to_blocks(pages, image_fetcher=image_fetcher, options=options)
    if image_fetcher is not None:
        image_fetcher.flush()
        ok_n, fail_n = image_fetcher.stats["ok"], image_fetcher.stats["fail"]
        if ok_n or fail_n:
            print(f"  [OXR][图片] 嵌入 {ok_n} 张"
                  + (f"，失败 {fail_n} 张（对应图块已跳过）" if fail_n else ""))
    if not all_blocks:
        raise OxrError(
            "OXR 解析结果映射后为空：请检查 API 响应 pages/blocks 结构、"
            "page_start/page_end 页范围设置是否正确")

    _emit(progress_callback, "reflow", 0, 1, "OXR：章节归组")
    blocks_list = group_into_chapters(all_blocks, file_path, options)
    print(f"  [OXR] 转换完成：{len(all_blocks)} 块，{len(blocks_list)} 章")
    return blocks_list


__all__ = [
    "OxrError",
    "cache_paths",
    "cache_root_dir",
    "clean_latex",
    "download_image",
    "extract_result_pages",
    "group_into_chapters",
    "html_table_to_markdown",
    "is_page_number_title",
    "make_image_fetcher",
    "merge_cross_page_paragraphs",
    "oxr_to_blocks",
    "pages_to_blocks",
    "parse_markdown_image_urls",
    "resolve_config",
    "title_heading_level",
]
