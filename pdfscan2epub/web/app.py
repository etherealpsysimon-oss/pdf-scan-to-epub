"""Flask Web UI：上传 PDF → 后台线程转换 → 轮询进度 → 下载 EPUB。

设计要点
--------
* 转换在后台线程执行，进度通过 ``build_book_epub`` 的 ``progress_callback``
  写入进程内任务表；前端按阶段权重折算成全局百分比。
* 所有落盘文件都在 ``paths.WORK_DIR`` 下（可由 ``PDF2EPUB_CACHE_DIR`` 改变根目录），
  不依赖当前工作目录。
* 默认单任务串行（MinerU 很吃内存/显存）；可用 ``PDF2EPUB_WEB_CONCURRENCY`` 调整。
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid

from flask import Flask, jsonify, request, send_file, send_from_directory

from .. import __version__
from .. import paths

# 阶段顺序与耗时权重（用于把各引擎的上报折算成全局百分比）
STAGE_ORDER = ["meta", "cover", "ocr", "layout", "reflow", "image", "build"]
STAGE_WEIGHTS = {"meta": 0.02, "cover": 0.01, "ocr": 0.40, "layout": 0.50,
                 "reflow": 0.04, "image": 0.02, "build": 0.01}

_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")


class _TaskCancelled(Exception):
    """任务被用户取消：进度回调里检查 cancel 标记并中断转换。"""


def _global_percent(stage: str, current: float, total: float) -> float:
    """把某阶段的进度按权重折算成全局百分比（0-100，单调）。"""
    if stage not in STAGE_ORDER:
        return 0.0
    total_w = sum(STAGE_WEIGHTS.values())
    base = sum(STAGE_WEIGHTS[s] for s in STAGE_ORDER[:STAGE_ORDER.index(stage)])
    w = STAGE_WEIGHTS[stage]
    frac = (current / total) if total > 0 else 0.0
    return round((base + w * min(max(frac, 0.0), 1.0)) / total_w * 100, 1)


def _task_dirs() -> dict:
    root = paths.ensure_dir(paths.WORK_DIR)
    return {
        "root": root,
        "uploads": paths.ensure_dir(os.path.join(root, "uploads")),
        "outputs": paths.ensure_dir(os.path.join(root, "outputs")),
        "reports": paths.ensure_dir(os.path.join(root, "reports")),
    }


def create_app() -> Flask:
    """创建 Flask 应用（便于测试与 WSGI 部署）。"""
    paths.ensure_cache_dir()
    dirs = _task_dirs()

    app = Flask(__name__, static_folder=_STATIC_DIR, static_url_path="/static")
    max_upload_mb = int(os.environ.get("PDF2EPUB_MAX_UPLOAD_MB", "2048"))
    app.config["MAX_CONTENT_LENGTH"] = max_upload_mb * 1024 * 1024

    tasks: dict = {}
    lock = threading.Lock()
    concurrency = max(1, int(os.environ.get("PDF2EPUB_WEB_CONCURRENCY", "1")))
    semaphore = threading.Semaphore(concurrency)

    def _options_from_form(form) -> dict:
        options: dict = {}
        layout = (form.get("layout_engine") or "auto").strip().lower()
        # auto = 自适应：已配置 OXR 地址则 OXR 优先（失败回退 MinerU），否则 MinerU
        if layout and layout != "auto":
            options["layout_engine"] = layout
        ocr_engine = (form.get("ocr_engine") or "").strip()
        if ocr_engine and ocr_engine != "auto":
            options["ocr_engine"] = ocr_engine
        if form.get("llm") in ("1", "true", "on"):
            options["llm"] = True
        max_pages = (form.get("max_pages") or "0").strip()
        if max_pages.isdigit() and int(max_pages) > 0:
            options["max_pages"] = int(max_pages)
            options["page_start"] = 0
            options["page_end"] = int(max_pages) - 1
        oxr_base = (form.get("oxr_api_base") or "").strip()
        oxr_key = (form.get("oxr_api_key") or "").strip()
        if oxr_base:
            options["oxr_api_base"] = oxr_base
        if oxr_key:
            options["oxr_api_key"] = oxr_key
        return options

    def _run_task(task_id: str, pdf_path: str, out_path: str,
                  book_name: str, author: str, options: dict) -> None:
        from ..converter import convert_pdf_to_epub

        def cb(stage, current, total, message):
            with lock:
                t = tasks.get(task_id)
                if not t:
                    return
                if t.get("cancel") and stage not in ("done", "error"):
                    raise _TaskCancelled()
                t["stage"] = stage
                t["current"] = current
                t["total"] = total
                t["message"] = message or ""
                t.setdefault("start_time", time.time())
                t["percent"] = _global_percent(stage, current, total)
                if stage not in ("done", "error"):
                    t["status"] = "running"

        with semaphore:
            with lock:
                if task_id in tasks:
                    tasks[task_id]["status"] = "running"
                    tasks[task_id]["message"] = "开始转换"
            try:
                ok = convert_pdf_to_epub(
                    pdf_path, out_path, book_name=book_name,
                    author=author or None, options=options,
                    progress_callback=cb,
                )
            except _TaskCancelled:
                with lock:
                    t = tasks.get(task_id)
                    if t:
                        t["status"] = "cancelled"
                        t["message"] = "已取消"
                        t["error"] = "用户取消"
                return
            except Exception as exc:  # noqa: BLE001 - 任务失败要回传给前端
                with lock:
                    t = tasks.get(task_id)
                    if t:
                        t["status"] = "error"
                        t["error"] = str(exc)
                        t["message"] = "转换出错"
                return
            with lock:
                t = tasks.get(task_id)
                if not t:
                    return
                if t.get("cancel"):
                    t["status"] = "cancelled"
                    t["message"] = "已取消"
                    t["error"] = "用户取消"
                    return
                if ok and os.path.exists(out_path):
                    t["status"] = "done"
                    t["result"] = out_path
                    t["percent"] = 100.0
                    t["stage"] = "build"
                    t["message"] = "转换完成"
                    # 附带质量报告摘要（报告由转换流程写 sidecar JSON）
                    rp = out_path + ".report.json"
                    if os.path.exists(rp):
                        try:
                            with open(rp, "r", encoding="utf-8") as f:
                                rep = json.load(f)
                            ep = rep.get("epub") or {}
                            t["report_available"] = True
                            t["report_summary"] = {
                                "status": rep.get("status"),
                                "chapters": ep.get("chapters", 0),
                                "toc_entries": ep.get("toc_entries", 0),
                                "warnings": len(rep.get("warnings") or []),
                                "errors": len(rep.get("errors") or []),
                            }
                        except Exception:  # noqa: BLE001 - 报告读取失败不影响任务
                            pass
                else:
                    t["status"] = "error"
                    t["error"] = "转换失败（无有效内容）"

    @app.get("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/api/health")
    def health():
        return jsonify({
            "status": "ok",
            "version": __version__,
            "cache_root": str(paths.CACHE_ROOT),
            "concurrency": concurrency,
        })

    _cap_cache = {"ts": 0.0, "data": None}

    def _capabilities_data():
        """能力检测（doctor 的子集），30 秒缓存；供首页提示 OXR/MinerU 状态。"""
        now = time.time()
        if _cap_cache["data"] is not None and now - _cap_cache["ts"] < 30:
            return _cap_cache["data"]
        try:
            from ..doctor import collect_report
            report = collect_report()
            caps = report["capabilities"]
            oxr = report["engines"]["oxr"]
            mineru = report["engines"]["mineru"]
            data = {
                "text_pdf": caps["text_pdf"],
                "scan_local": caps["scan_pdf_local_mineru"],
                "scan_local_version": mineru.get("version"),
                "scan_remote": caps["scan_pdf_remote_oxr"],
                "oxr_api_base": oxr.get("api_base"),
                "oxr_docs": oxr.get("docs_url"),
                "oxr_setup": oxr.get("setup"),
                "llm": caps.get("llm_polish_or_vision", False),
                "warnings": report.get("warnings", []),
                "mineru_hint": report.get("mineru_model_hint", ""),
            }
        except Exception as exc:  # noqa: BLE001 - 能力检测失败不能影响 Web 服务
            data = {"text_pdf": False, "scan_local": False, "scan_remote": False,
                    "error": str(exc)}
        _cap_cache.update({"ts": now, "data": data})
        return data

    @app.get("/api/capabilities")
    def capabilities():
        return jsonify(_capabilities_data())

    @app.get("/api/tasks")
    def list_tasks():
        with lock:
            return jsonify(list(tasks.values()))

    @app.post("/api/upload")
    def upload():
        f = request.files.get("file")
        if not f or not f.filename:
            return jsonify({"error": "未收到文件"}), 400
        if not f.filename.lower().endswith(".pdf"):
            return jsonify({"error": "请上传 PDF 文件"}), 400

        task_id = uuid.uuid4().hex[:12]
        pdf_path = os.path.join(dirs["uploads"], task_id + ".pdf")
        f.save(pdf_path)
        out_path = os.path.join(dirs["outputs"], task_id + ".epub")
        book_name = (request.form.get("book_name") or "").strip() or os.path.splitext(f.filename)[0]
        author = (request.form.get("author") or "").strip()
        options = _options_from_form(request.form)

        with lock:
            tasks[task_id] = {
                "task_id": task_id,
                "book_name": book_name,
                "status": "queued",
                "stage": "",
                "current": 0,
                "total": 0,
                "percent": 0.0,
                "message": "排队中",
                "result": "",
                "error": "",
                "start_time": time.time(),
                "cancel": False,
            }

        threading.Thread(
            target=_run_task,
            args=(task_id, pdf_path, out_path, book_name, author, options),
            daemon=True,
        ).start()
        return jsonify({"task_id": task_id})

    @app.get("/api/progress/<task_id>")
    def progress(task_id: str):
        with lock:
            t = tasks.get(task_id)
            if not t:
                return jsonify({"error": "任务不存在"}), 404
            return jsonify(dict(t))

    @app.get("/api/download/<task_id>")
    def download(task_id: str):
        with lock:
            t = tasks.get(task_id)
        if not t or t.get("status") != "done" or not t.get("result"):
            return jsonify({"error": "结果未就绪"}), 404
        download_name = (t.get("book_name") or "output") + ".epub"
        return send_file(t["result"], as_attachment=True, download_name=download_name)

    @app.get("/api/report/<task_id>")
    def task_report(task_id: str):
        """返回该任务的质量报告 JSON（转换流程写出的 sidecar 文件）。"""
        with lock:
            t = tasks.get(task_id)
        out_path = (t or {}).get("result")
        if not out_path:
            return jsonify({"error": "任务不存在或未完成"}), 404
        rp = out_path + ".report.json"
        if not os.path.exists(rp):
            return jsonify({"error": "质量报告不存在"}), 404
        try:
            with open(rp, "r", encoding="utf-8") as f:
                return jsonify(json.load(f))
        except Exception as exc:  # noqa: BLE001
            return jsonify({"error": f"报告读取失败：{exc}"}), 500

    @app.post("/api/cancel/<task_id>")
    def cancel_task(task_id: str):
        """请求取消任务；转换会在下一次进度回调时中断。"""
        with lock:
            t = tasks.get(task_id)
            if not t:
                return jsonify({"error": "任务不存在"}), 404
            if t.get("status") in ("done", "error", "cancelled"):
                return jsonify({"ok": False, "message": "任务已结束"}), 400
            t["cancel"] = True
            if t.get("status") == "queued":
                t["status"] = "cancelled"
                t["message"] = "已取消"
                t["error"] = "用户取消"
        return jsonify({"ok": True, "message": "已请求取消"})

    @app.errorhandler(413)
    def too_large(_err):
        return jsonify({"error": f"文件超过上限 {max_upload_mb} MB"
                                 f"（可用 PDF2EPUB_MAX_UPLOAD_MB 调整）"}), 413

    return app


def main(argv=None) -> int:  # pragma: no cover - 入口函数
    import argparse
    import sys

    parser = argparse.ArgumentParser(prog="pdf2epub-web",
                                     description="pdfscan2epub 本地 Web UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8080")))
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)

    app = create_app()
    print(f"  [服务] 启动于 http://{args.host}:{args.port}")
    app.run(host=args.host, port=args.port, debug=args.debug, threaded=True)
    return 0


if __name__ == "__main__":  # pragma: no cover
    import sys

    sys.exit(main())
