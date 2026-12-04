"""环境自检：``pdf2epub doctor``。

回答三个问题：

1. **这台电脑能不能跑当前这套工具？**（Python/依赖/内存/磁盘/GPU/MinerU 是否存在）
2. **需要用户提供 AI 大模型 API 吗？**（基础转换不需要；哪些增强功能需要、当前是否已配置）
3. **最小可用的安装是什么？**（文字版：基础依赖即可；扫描版：**推荐 OXR 远程（保留文本层）**
   或本地 MinerU；纯图片 EPUB 不做——没有文本层就无法选词/做笔记，与转换目的冲突）

本模块只依赖标准库；所有对第三方包/子进程的检查都是**惰性、带超时、失败不抛异常**，
因此可在任何环境安全运行（也用于 Web ``/api/health`` 的扩展）。
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
from importlib.util import find_spec

APP_MIN_RAM_GB = 4.0      # MinerU pipeline 后端约 4GB 内存可跑
APP_MIN_DISK_GB = 5.0     # 模型 + 缓存 + 产物建议预留
MINERU_MODEL_HINT = "首次运行 MinerU 会自动下载模型（约 1–2 GB，需要联网）"
#: OXR 文档（获取免费 API / 自建服务）
OXR_DOCS_URL = "https://docs.somark.cn/en/open-source-tools/oxr#oxr-free-api"


# ============================================================
# 基础探测（全部失败安全）
# ============================================================

def _module_available(name: str) -> bool:
    try:
        return find_spec(name) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


def _pkg_version(dist_name: str):
    try:
        from importlib.metadata import version
        return version(dist_name)
    except Exception:  # noqa: BLE001 - 包名/环境差异
        return None


def _ram_gb():
    """物理内存总量（GB），失败返回 None。"""
    try:
        if os.name == "nt":
            import ctypes

            class _MEMORYSTATUSEX(ctypes.Structure):
                _fields_ = [
                    ("dwLength", ctypes.c_ulong),
                    ("dwMemoryLoad", ctypes.c_ulong),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            stat = _MEMORYSTATUSEX()
            stat.dwLength = ctypes.sizeof(_MEMORYSTATUSEX)
            ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat))
            return round(stat.ullTotalPhys / (1024 ** 3), 1)
        if sys.platform == "darwin":
            out = subprocess.run(["sysctl", "-n", "hw.memsize"],
                                 capture_output=True, text=True, timeout=5)
            return round(int(out.stdout.strip()) / (1024 ** 3), 1)
        with open("/proc/meminfo", "r", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return round(int(line.split()[1]) / (1024 ** 2), 1)
    except Exception:  # noqa: BLE001
        pass
    return None


def _gpu_summary() -> list:
    """NVIDIA GPU 列表（无 nvidia-smi 时返回空列表；CPU 也能跑 MinerU）。"""
    exe = shutil.which("nvidia-smi")
    if not exe:
        return []
    try:
        out = subprocess.run(
            [exe, "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=8)
        return [ln.strip() for ln in out.stdout.splitlines() if ln.strip()]
    except Exception:  # noqa: BLE001
        return []


def _disk_free_gb(path: str):
    try:
        os.makedirs(path, exist_ok=True)
        return round(shutil.disk_usage(path).free / (1024 ** 3), 1)
    except Exception:  # noqa: BLE001
        return None


def _cache_writable(path: str) -> bool:
    try:
        os.makedirs(path, exist_ok=True)
        probe = os.path.join(path, f".write-probe-{os.getpid()}")
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        return True
    except Exception:  # noqa: BLE001
        return False


def _mineru_info() -> dict:
    """探测 MinerU 是否可用 + 版本（不启动 MinerU 本体，不下载模型）。"""
    info = {"found": False, "cli": None, "venv": None, "version": None,
            "in_current_env": _module_available("mineru")}
    try:
        from . import mineru_engine as me
        venv = me._venv_dir() or ""
        cli = me._mineru_cli()
        info["venv"] = venv or None
        info["cli"] = cli or None
        info["found"] = bool(cli or venv or info["in_current_env"])
        py = None
        if venv:
            cand = (os.path.join(venv, "Scripts", "python.exe") if os.name == "nt"
                    else os.path.join(venv, "bin", "python"))
            if os.path.exists(cand):
                py = cand
        elif info["in_current_env"]:
            py = sys.executable
        if py:
            out = subprocess.run(
                [py, "-c", "import importlib.metadata as m; print(m.version('mineru'))"],
                capture_output=True, text=True, timeout=20)
            ver = (out.stdout or "").strip()
            if ver and out.returncode == 0:
                info["version"] = ver
    except Exception as exc:  # noqa: BLE001
        info["error"] = str(exc)
    return info


def _deepseek_status() -> dict:
    keys = []
    for i in range(1, 20):
        env_name = "DEEPSEEK_API_KEY" if i == 1 else f"DEEPSEEK_API_KEY_{i}"
        value = os.environ.get(env_name, "").strip()
        if value:
            keys.append(env_name)
        elif i == 1:
            continue
        else:
            break
    return {
        "keys_present": bool(keys),
        "key_env_names": keys,
        "base_url": os.environ.get("DEEPSEEK_API_BASE", "").strip() or "https://api.deepseek.com",
        "sdk_installed": _module_available("openai"),
    }


def _oxr_status(probe: bool = False) -> dict:
    """OXR 远程解析后端配置状态；probe=True 时额外探测服务是否可达。"""
    base = os.environ.get("OXR_API_BASE", "").strip()
    status = {
        "configured": bool(base and base.startswith(("http://", "https://"))),
        "api_base": base or None,
        "api_key_present": bool(os.environ.get("OXR_API_KEY", "").strip()),
        "requests_installed": _module_available("requests"),
        "docs_url": OXR_DOCS_URL,
        "reachable": None,
        # 给用户"复制即用"的配置模板（doctor 未配置时直接打印）
        "setup": {
            "docs_url": OXR_DOCS_URL,
            "env_example": {
                "OXR_API_BASE": "https://<your-oxr-service>/api/v1",
                "OXR_API_KEY": "dummy",
            },
            "powershell": (
                '$env:OXR_API_BASE="https://<your-oxr-service>/api/v1"; '
                '$env:OXR_API_KEY="dummy"'
            ),
            "bash": (
                'export OXR_API_BASE="https://<your-oxr-service>/api/v1"; '
                'export OXR_API_KEY="dummy"'
            ),
            "dotenv": (
                "OXR_API_BASE=https://<your-oxr-service>/api/v1\n"
                "OXR_API_KEY=dummy"
            ),
            "note": "OXR 会接收整本 PDF；配置后默认 OXR 优先（失败回退 MinerU）",
        },
    }
    if probe and status["configured"]:
        try:
            import requests
            # 只要服务有 HTTP 响应（含 401/404）就算"可达"，不关心具体业务端点
            resp = requests.get(status["api_base"], timeout=6, allow_redirects=True)
            status["reachable"] = resp.status_code < 500
        except Exception:  # noqa: BLE001
            status["reachable"] = False
    return status


def _grobid_status(probe: bool = False) -> dict:
    url = os.environ.get(
        "GROBID_URL", "http://localhost:8070/api/processFulltextDocument").strip()
    status = {"url": url, "reachable": None}
    if probe:
        try:
            import requests
            status["reachable"] = bool(requests.get(
                url.replace("/processFulltextDocument", "/isalive"), timeout=3).ok)
        except Exception:  # noqa: BLE001
            status["reachable"] = False
    return status


# ============================================================
# 报告
# ============================================================

def collect_report(probe: bool = False) -> dict:
    """收集环境报告（纯数据，可 JSON 序列化）。"""
    from . import paths

    deps = {
        "pymupdf": {"installed": _module_available("pymupdf"),
                    "version": _pkg_version("PyMuPDF"), "optional": True,
                    "purpose": "文字版 PDF 文本层/书签（可选；base 安装回退 pdfplumber）"},
        "pypdfium2": {"installed": _module_available("pypdfium2"),
                      "version": _pkg_version("pypdfium2"), "optional": False,
                      "purpose": "PDF 渲染：封面/逐页/目录页"},
        "ebooklib": {"installed": _module_available("ebooklib"),
                     "version": _pkg_version("EbookLib"), "optional": False,
                     "purpose": "EPUB 组装（必需）"},
        "pdfplumber": {"installed": _module_available("pdfplumber"),
                       "version": _pkg_version("pdfplumber"), "optional": True,
                       "purpose": "文本提取回退（可选）"},
        "rapidocr": {"installed": _module_available("rapidocr_onnxruntime"),
                     "version": _pkg_version("rapidocr-onnxruntime"), "optional": True,
                     "purpose": "本地轻量 OCR：元数据/目录/图注回填（可选）"},
        "flask": {"installed": _module_available("flask"),
                  "version": _pkg_version("Flask"), "optional": True,
                  "purpose": "Web UI（可选）"},
        "openai": {"installed": _module_available("openai"),
                   "version": _pkg_version("openai"), "optional": True,
                   "purpose": "LLM 精修 / 视觉 OCR（可选）"},
        "torch": {"installed": _module_available("torch"),
                  "version": _pkg_version("torch"), "optional": True,
                  "purpose": "本地 HunyuanOCR 权重推理（可选，需 GPU）"},
    }

    mineru = _mineru_info()
    deepseek = _deepseek_status()
    oxr = _oxr_status(probe=probe)

    disk_free = _disk_free_gb(str(paths.CACHE_ROOT))
    ram = _ram_gb()
    gpu = _gpu_summary()

    # 能力判定
    text_pdf_ok = bool(deps["ebooklib"]["installed"]
                       and (deps["pymupdf"]["installed"] or deps["pdfplumber"]["installed"]))
    scan_local_ok = bool(mineru["found"])
    scan_remote_ok = bool(oxr["configured"])
    llm_ok = bool(deepseek["keys_present"] and deps["openai"]["installed"])
    vision_ok = llm_ok
    web_ok = bool(deps["flask"]["installed"])

    warnings = []
    recommendations = []
    if not deps["ebooklib"]["installed"]:
        recommendations.append(
            "缺少 EbookLib：`pip install -e \".[ocr,web,llm]\"` 或 `pip install EbookLib`")
    if not text_pdf_ok:
        recommendations.append(
            "文字版 PDF 至少需要 EbookLib + (PyMuPDF 或 pdfplumber)：`pip install -e .`")
    if not deps["pymupdf"]["installed"]:
        recommendations.append(
            "文字版 PDF 建议安装 textpdf extra（PyMuPDF，保留书签/更好的文本层质量）："
            "`pip install -e \".[textpdf]\"`；不装时回退 pdfplumber（基础可用）")
    if not scan_local_ok and not scan_remote_ok:
        recommendations.append(
            "扫描版推荐用 OXR（保留文本层、质量高、无需本地算力/GPU）："
            f"设置 OXR_API_BASE 后重跑（获取方式见 {OXR_DOCS_URL}）；"
            "或安装 MinerU 本地引擎")
    elif not scan_local_ok and scan_remote_ok:
        recommendations.append(
            "扫描版将走 OXR 远程后端（保留文本层）；整本 PDF 会上传，请确认服务可信、数据合规")
    if not scan_local_ok and not scan_remote_ok:
        recommendations.append(
            "注意：扫描版必须有文本层引擎（OXR/MinerU）；纯图片 EPUB 无法选词/做笔记，本项目不提供")
    if scan_local_ok:
        if ram is not None and ram < APP_MIN_RAM_GB:
            warnings.append(
                f"内存 {ram} GB 低于建议值 {APP_MIN_RAM_GB:g} GB：MinerU pipeline 后端可能 OOM")
        if disk_free is not None and disk_free < APP_MIN_DISK_GB:
            warnings.append(
                f"缓存盘剩余 {disk_free} GB 低于建议值 {APP_MIN_DISK_GB:g} GB：模型/缓存可能写满")
        if not gpu:
            warnings.append("未检测到 NVIDIA GPU：MinerU 仍可用 CPU 运行，但会明显更慢")
    if not deepseek["keys_present"]:
        recommendations.append(
            "LLM 精修 / 视觉 OCR / VLM 为可选增强：需要 DEEPSEEK_API_KEY（不配置也能正常转换）")
    if not web_ok:
        recommendations.append("Web UI 可选：`pip install -e \".[web]\"`")

    return {
        "app": {
            "version": _app_version(),
            "platform": platform.platform(),
            "python": sys.version.split()[0],
            "executable": sys.executable,
            "cwd": os.getcwd(),
        },
        "hardware": {
            "cpu_count": os.cpu_count(),
            "ram_gb": ram,
            "gpu": gpu,
            "cache_root": str(paths.CACHE_ROOT),
            "cache_writable": _cache_writable(str(paths.CACHE_ROOT)),
            "disk_free_gb": disk_free,
        },
        "dependencies": deps,
        "engines": {
            "mineru": mineru,
            "oxr": oxr,
            "grobid": _grobid_status(probe=probe),
        },
        "optional_services": {
            "deepseek": deepseek,
        },
        "capabilities": {
            "text_pdf": text_pdf_ok,
            "scan_pdf_local_mineru": scan_local_ok,
            "scan_pdf_remote_oxr": scan_remote_ok,
            "llm_polish_or_vision": llm_ok,
            "vision_ocr": vision_ok,
            "web_ui": web_ok,
        },
        "warnings": warnings,
        "recommendations": recommendations,
        "mineru_model_hint": MINERU_MODEL_HINT if scan_local_ok else "",
    }


def _app_version() -> str:
    try:
        from . import __version__
        return __version__
    except Exception:  # noqa: BLE001
        return "unknown"


def _mark(ok: bool, optional: bool = False) -> str:
    if ok:
        return "[OK]"
    return "[--]" if optional else "[!!]"


def format_report(report: dict) -> str:
    """把报告渲染为人类可读文本（中文）。"""
    app = report["app"]
    hw = report["hardware"]
    deps = report["dependencies"]
    caps = report["capabilities"]
    eng = report["engines"]
    lines = [
        "pdf-scan-to-epub 环境自检",
        "=" * 46,
        f"版本: {app['version']}   Python: {app['python']}   {app['platform']}",
        f"缓存目录: {hw['cache_root']}  (可写: {'是' if hw['cache_writable'] else '否'})",
        "",
        "硬件:",
        f"  CPU: {hw['cpu_count']} 核   内存: {hw['ram_gb'] if hw['ram_gb'] is not None else '未知'} GB"
        f"   缓存盘剩余: {hw['disk_free_gb'] if hw['disk_free_gb'] is not None else '未知'} GB",
    ]
    if hw["gpu"]:
        lines.append("  GPU: " + "; ".join(hw["gpu"]))
    else:
        lines.append("  GPU: 未检测到 NVIDIA GPU（MinerU 可用 CPU，较慢；OXR 远程无需本地 GPU）")
    lines += ["", "依赖:"]
    for key, item in deps.items():
        ver = f" ({item['version']})" if item.get("version") else ""
        lines.append(f"  {_mark(item['installed'], optional=item.get('optional', False))} "
                     f"{key}{ver}：{item['purpose']}")
    lines += ["", "引擎:"]
    mineral = eng["mineru"]
    if mineral["found"]:
        lines.append(f"  [OK] MinerU：{mineral['cli'] or mineral['venv'] or '当前环境'} "
                     f"版本 {mineral['version'] or '未知'}")
    else:
        lines.append("  [!!] MinerU：未找到（扫描版本地引擎）")
        lines.append("       安装：python -m venv D:/tools/mineru-venv && "
                     "D:/tools/mineru-venv/Scripts/pip install -U \"mineru[core]\"")
        lines.append("       然后设置 MINERU_VENV=D:/tools/mineru-venv（或把 mineru 加入 PATH）")
    oxr = eng["oxr"]
    if oxr["configured"]:
        reach = ""
        if oxr.get("reachable") is True:
            reach = "，探测可达"
        elif oxr.get("reachable") is False:
            reach = "，探测不可达（请检查网络/服务）"
        lines.append(f"  [OK] OXR：{oxr['api_base']}"
                     f"（扫描版推荐后端，文本层保留；整本 PDF 会上传{reach}）")
    else:
        lines.append("  [--] OXR：未配置（扫描版推荐：无需本地算力/GPU；"
                     "设置 OXR_API_BASE 后自动优先使用）")
        lines.append(f"       获取/自建方式见 {oxr.get('docs_url', '')}")
        setup = oxr.get("setup") or {}
        env_example = setup.get("env_example") or {}
        if env_example:
            lines += [
                "",
                "OXR 快速配置（扫描版推荐，复制即可）：",
                f"  1) 获取免费 API 或自建：{oxr.get('docs_url', '')}",
                "  2) 设置环境变量（任选一种）：",
                f"     PowerShell: {setup.get('powershell', '')}",
                f"     Linux/macOS: {setup.get('bash', '')}",
                "     或写入 .env：",
            ]
            lines += [f"       {line}" for line in setup.get("dotenv", "").splitlines()]
            lines += [
                "  3) 运行：pdf2epub scan.pdf -o scan.epub（自动 OXR 优先）",
                f"  注意：{setup.get('note', '')}",
            ]
    ds = report["optional_services"]["deepseek"]
    if ds["keys_present"]:
        lines.append(f"  [OK] DeepSeek：已配置 {', '.join(ds['key_env_names'])}"
                     f"（LLM 精修/视觉 OCR 可用）")
    else:
        lines.append("  [--] DeepSeek：未配置（可选；基础转换不需要任何 API Key）")

    lines += ["", "能力判定:"]
    lines.append(f"  {_mark(caps['text_pdf'])} 文字版 PDF → EPUB（基础安装即可，无需 MinerU/API）")
    lines.append(f"  {_mark(caps['scan_pdf_local_mineru'], optional=True)} 扫描版 PDF（本地 MinerU）")
    lines.append(f"  {_mark(caps['scan_pdf_remote_oxr'], optional=True)} 扫描版 PDF（OXR 远程，推荐：无本地算力也能用）")
    lines.append("        扫描版必须有以上两种文本层引擎之一（纯图片 EPUB 无法选词/做笔记，不做）。")
    lines.append(f"  {_mark(caps['llm_polish_or_vision'], optional=True)} LLM 精修 / 视觉 OCR（可选）")
    lines.append(f"  {_mark(caps['web_ui'], optional=True)} Web UI（可选）")

    if report["warnings"]:
        lines += ["", "警告:"]
        lines += [f"  ! {w}" for w in report["warnings"]]
    if report["recommendations"]:
        lines += ["", "建议:"]
        lines += [f"  - {r}" for r in report["recommendations"]]
    lines += ["", "提示：`pdf2epub doctor --json` 输出机器可读报告；"
                  "`--probe` 会额外探测 OXR/GROBID 网络（默认不联网）。"]
    return "\n".join(lines)


def main(argv=None) -> int:
    """``pdf2epub doctor`` 入口。返回 0 表示基础文字版路径可用。"""
    import argparse

    p = argparse.ArgumentParser(
        prog="pdf2epub doctor",
        description="检查本机是否具备转换条件（依赖 / 内存 / 磁盘 / GPU / MinerU / 可选 API）")
    p.add_argument("--json", action="store_true", help="输出 JSON 报告")
    p.add_argument("--probe", action="store_true",
                   help="额外探测 OXR / GROBID 网络服务（默认不做网络请求）")
    args = p.parse_args(argv)

    # 控制台编码兜底：Windows GBK 终端遇到个别字符时用 ? 替代而不是抛 UnicodeEncodeError
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:  # noqa: BLE001
            pass

    report = collect_report(probe=args.probe)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report(report))
    return 0 if report["capabilities"]["text_pdf"] else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
