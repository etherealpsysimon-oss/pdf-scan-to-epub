"""MinerU 版面-内容提取引擎：把 MinerU 的结构化输出转为本工具的 EPUB 块列表。

设计目标（可扩展性）：
- 后端可切换：本地 MinerU（subprocess CLI / 直连本地临时 FastAPI），或**远程云
  MinerU FastAPI 服务**（后续上云 GPU/云电脑时只需改 `mineru_backend` / `api_url`）。
- 输出统一为本工具 `build_epub` 消费的块列表（type: h1/h2/h3/h4/p/image/blockquote/table）。
- 图注随图：MinerU 把图注绑在 image 块的 `image_caption` 里，适配器直接放进图块，
  **图与图注不再分离**（根治"图7.2/7.3 图注不在图旁"）。
- 图已由 MinerU 裁好（image_source.path 指向剪裁后的 jpg），适配器把它填进块，
  无需再按 bbox 从原 PDF 裁剪（旧 paddlex 路径的 `_crop_book_images` 此时跳过）。
"""

import os
import re
import json
import subprocess
import sys
import hashlib
import threading
import time
from collections import deque
from queue import Empty, Queue
import numpy as np

# OCR 缓存目录（与 pdf_processor / epub_engine 等保持一致的值；各模块自带一份，
# 避免 PDF/OCR 子系统间相互 import 造成循环依赖）
# OCR 缓存目录：统一取自叶子模块 doc_common（唯一来源）
from .doc_common import _OCR_CACHE_DIR  # noqa: E402

# 章节分组/中文数字/部分标题正则等底层辅助，抽至叶子模块 doc_common（依赖倒置，
# 打破 mineru_engine<->toc_engine 循环）。此处再导入以便保持 vlm/toc 等既有
# from mineru_engine import _group_mineru_chapters 的调用方式不变。
from .doc_common import (_PART_HEAD_RE, _cn_num, _group_mineru_chapters)  # noqa: E402,F401

# 标题层级：MinerU title.level → 本工具 h 级别（chapter 边界用 h1/h2，与 split_blocks_into_chapters 一致）
# 但 MinerU 会把"彩色框的顶部横幅标题"（如"大脑如何工作"）也判成 level=1，这并非真正的
# 书部分/章标题。真正的部分/章标题通常较长，或含"第X部分/编/篇/章"。短横幅标题降级为 h2，
# 不构成章节边界，避免被误切成独立小章。
# L2 及其以后 → 本工具 h 级别
_TITLE_TO_H = {2: "h2", 3: "h3", 4: "h4", 5: "h3"}
# 需剔除的版面装饰块类型
_DROP_TYPES = {"page_header", "page_number", "abandon", "footer"}


def _title_to_h(level, text):
    """MinerU title.level + 文本 → 本工具 h 级别。

    - 含"第X章/部分/编/篇/卷"的标题（无论 MinerU 给的 layer 是 1 还是 2）一律视为
      书的部分/章标题 → h1（章节边界）。MinerU 对"第X章"有时标 layer=1、有时标 layer=2，
      都应按章处理，否则目录会缺章、章下节被误当章。
    - 其余 L1（彩色框横幅"大脑如何工作"等）→ h2（节标题，不构成章节边界）。
    - L2 → h2，L3/L4 → h3/h4。
    """
    if _PART_HEAD_RE.search(text):
        return "h1"
    if level <= 1:
        return "h2"
    return _TITLE_TO_H.get(level, "h3")


def _venv_dir() -> str:
    """定位 MinerU 环境根目录（含 Scripts/mineru 的 venv）。

    候选顺序（改环境/换机器时可用环境变量直接指定）：
      1) ``$MINERU_VENV``；
      2) 本文件目录及其祖先目录下的 ``_mineru_venv``（开发目录布局）；
      3) 空字符串——此时 ``_mineru_cli`` 会退回 PATH 查找，``_venv_python``
         退回当前解释器（即 MinerU 与本工具装在同一环境）。
    """
    env_v = os.environ.get("MINERU_VENV", "").strip()
    if env_v:
        if os.path.isdir(env_v):
            return env_v
        print(f"  [MinerU] MINERU_VENV={env_v!r} 不是有效目录，忽略并继续自动查找")
    here = os.path.dirname(os.path.abspath(__file__))
    # 从当前目录逐级向上找 4 层内的 _mineru_venv
    cur = here
    for _ in range(4):
        cand = os.path.join(cur, "_mineru_venv")
        if os.path.exists(os.path.join(cand, "Scripts", "python.exe")) or \
                os.path.exists(os.path.join(cand, "bin", "python")):
            return cand
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return ""


def _venv_python() -> str:
    """定位 MinerU 环境的 python（``MINERU_PYTHON`` > venv > 当前解释器）。"""
    env_py = os.environ.get("MINERU_PYTHON", "").strip()
    if env_py and os.path.exists(env_py):
        return env_py
    d = _venv_dir()
    if d:
        for sub in (("Scripts", "python.exe"), ("bin", "python")):
            cand = os.path.join(d, *sub)
            if os.path.exists(cand):
                return cand
    return sys.executable


def _mineru_cli() -> str:
    """定位 mineru 控制台脚本。

    顺序：``MINERU_EXE`` 环境变量 → ``PATH`` 上的 ``mineru`` → ``MINERU_VENV``
    里的控制台脚本。都找不到时返回 None（调用方改用 venv python -c 调
    ``mineru.cli.client``）。
    """
    env_exe = os.environ.get("MINERU_EXE", "").strip()
    if env_exe and os.path.exists(env_exe):
        return env_exe
    import shutil
    for name in ("mineru", "mineru.exe", "mineru.cmd"):
        found = shutil.which(name)
        if found:
            return found
    d = _venv_dir()
    if d:
        for sub in ("Scripts", "bin"):
            venv_scripts = os.path.join(d, sub)
            for name in ("mineru.exe", "mineru", "mineru.cmd"):
                p = os.path.join(venv_scripts, name)
                if os.path.exists(p):
                    return p
    return None


def mineru_available() -> bool:
    """快速判断本机是否有可用的 MinerU（不启动子进程、不下载模型）。

    用于转换前的预检：扫描版没有版面引擎时尽早给出可操作提示，
    而不是跑一段再以"无结果"失败。
    """
    try:
        if _mineru_cli() or _venv_dir():
            return True
    except Exception:  # noqa: BLE001 - 预检永远不能因探测失败而抛错
        pass
    try:
        import importlib.util
        return importlib.util.find_spec("mineru") is not None
    except Exception:  # noqa: BLE001
        return False


#: 临时输出路径的安全上限。Windows 未开启长路径（LongPathsEnabled=0）时硬上限是 260，
#: 留一点余量给 MinerU 自己可能追加的后缀。
_MAX_TEMP_PATH_SAFE = 250

#: MinerU 临时目录里除书名字段外的固定长度：
#: `<TMP>\mineru-api-client-XXXXXXXX\output\<36位uuid>\<stem>\ocr\<stem>__content_list_v2.json`
_TEMP_PATH_FIXED = len("\\mineru-api-client-XXXXXXXX\\output\\") + 36 + len("\\ocr\\") + len("__content_list_v2.json")


def _tmp_root_for_mineru() -> str:
    """MinerU 子进程的 TMP/TEMP 根目录（可写目录，避开系统临时目录权限问题）。"""
    env_tmp = os.environ.get("MINERU_TMP_DIR", "").strip()
    if env_tmp:
        return env_tmp
    _vd = _venv_dir()
    if _vd:
        return os.path.join(os.path.dirname(_vd), "_mineru_tmp")
    from .paths import MINERU_TMP_DIR
    return MINERU_TMP_DIR


def _projected_temp_path_len(tmp_root: str, stem: str) -> int:
    """MinerU 临时输出里最深那条路径的长度（**书名在路径里出现两次**）。"""
    return len(tmp_root) + _TEMP_PATH_FIXED + 2 * len(stem)


def _short_work_stem(file_path: str) -> str:
    """由 PDF 绝对路径派生的短工作名（稳定，因此缓存可复用）。"""
    h = hashlib.sha1(os.path.abspath(file_path).encode("utf-8", "ignore")).hexdigest()
    return f"doc-{h[:12]}"


def _link_or_copy(src: str, dst: str) -> None:
    """把 PDF 以短名放进临时目录：优先硬链接（不占额外空间），失败则复制。"""
    try:
        if os.path.exists(dst):
            os.remove(dst)
        os.link(src, dst)
        return
    except OSError:
        pass
    import shutil
    shutil.copyfile(src, dst)


def run_mineru(file_path: str, out_root: str, options: dict,
               progress_callback=None) -> dict:
    """运行 MinerU，返回 {'content_list': [...], 'pdf_info': [...], 'ocr_dir': str, 'images_dir': str}。

    options:
        mineru_backend: "pipeline"（默认，4GB 可跑）| "hybrid-engine" | "vlm-engine"
        mineru_api_url: 远程 MinerU FastAPI 地址（云 GPU/云电脑），缺省本地
        mineru_device:  "auto"|"cuda"|"cpu"
        page_start / page_end: 0-based 起止（缺省全本）
        mineru_formula / mineru_table: 是否解析公式/表格（缺省 False，扫描教材多为图）
        mineru_cache_dir: 复用已有输出（若存在则跳过重跑）
    progress_callback: 可选 (stage,current,total,message)；MinerU 是独立进程，
        本函数逐行读它的 tqdm 输出（如 "OCR-rec Predict: 34%|" / "Processing pages: 10%"），
        折算成整体进度回传，使前端进度条/阶段文字与后端同步。
    """
    backend = options.get("mineru_backend", "pipeline")
    api_url = options.get("mineru_api_url", "")
    method = options.get("mineru_method", "ocr")
    lang = options.get("mineru_lang", "ch")
    formula = options.get("mineru_formula", False)
    table = options.get("mineru_table", False)
    page_start = options.get("page_start")
    page_end = options.get("page_end")
    cache_dir = options.get("mineru_cache_dir", out_root)
    tmp_root = _tmp_root_for_mineru()

    base = os.path.splitext(os.path.basename(file_path))[0]
    work_path = file_path
    # ── Windows 路径长度护栏（MAX_PATH）────────────────────────────────
    # MinerU 的临时输出路径里书名**出现两次**：
    #   <TMP>\mineru-api-client-XXXXXXXX\output\<uuid>\<stem>\ocr\<stem>__content_list_v2.json
    # 未开长路径（LongPathsEnabled=0）时硬上限 260。实测（2026-09-21，依恋三部曲）：
    #   stem 66 字 → 248 通过；72 字 → 260 失败；91 字 → 298 失败。
    # 失败点极晚：全部页面 OCR 跑完之后**写最后一个 JSON 时**才 FileNotFoundError，
    # 十几分钟算力全废；而错误当时还被吞成一句"MinerU 运行失败"。
    # 对策：把输入 PDF 以短名硬链到临时目录再交给 MinerU（输出目录名随之变短）；
    # 短名由路径哈希派生、稳定，因此缓存照旧可复用。
    if _projected_temp_path_len(tmp_root, base) > _MAX_TEMP_PATH_SAFE:
        _orig_len = len(base)
        base = _short_work_stem(file_path)
        work_path = os.path.join(tmp_root, base + os.path.splitext(file_path)[1])
        alias_needed = True
        print(f"  [MinerU] 书名过长（{_orig_len} 字）会让临时路径超过 {_MAX_TEMP_PATH_SAFE} 字，"
              f"改用短工作名 {os.path.basename(work_path)}")
    else:
        alias_needed = False

    ocr_dir = os.path.join(cache_dir, base, "ocr")
    cl_v2 = os.path.join(ocr_dir, f"{base}_content_list_v2.json")
    middle = os.path.join(ocr_dir, f"{base}_middle.json")

    # 复用缓存：out_root 已含完整输出时直接读取，避免重复跑 MinerU。
    if not (os.path.exists(cl_v2) and os.path.exists(middle)):
        os.makedirs(out_root, exist_ok=True)
        if alias_needed:
            # 短名工作副本必须在 MinerU 启动前就位（MinerU 从输入名派生输出目录名）
            _link_or_copy(file_path, work_path)
        cli = _mineru_cli()
        if cli is None:
            # 无 mineru 控制台脚本时，用 venv python -c 调 console 入口
            cmd = [_venv_python(), "-c",
                   "import sys; from mineru.cli.client import main; sys.exit(main())",
                   "-p", work_path, "-o", out_root,
                   "-b", backend, "-m", method, "-l", lang,
                   "-f", _bool_flag(formula), "-t", _bool_flag(table)]
        else:
            cmd = [cli, "-p", work_path, "-o", out_root,
                   "-b", backend, "-m", method, "-l", lang,
                   "-f", _bool_flag(formula), "-t", _bool_flag(table)]
        if api_url:
            cmd += ["--api-url", api_url]
        if page_start is not None:
            cmd += ["-s", str(int(page_start))]
        if page_end is not None:
            cmd += ["-e", str(int(page_end))]
        print("  [MinerU] " + " ".join(cmd))
        env = dict(os.environ)
        # MinerU 默认把"临时本地 FastAPI + 输出"写到系统 %TEMP%，在受限沙箱里会被
        # 拒绝。改指到工作区下的专用临时目录，保证可写（与 venv 同根，web/独立都可用）。
        _tmp = tmp_root
        os.makedirs(_tmp, exist_ok=True)
        for _k in ("TMP", "TEMP", "TMPDIR"):
            env[_k] = _tmp
        dev = options.get("mineru_device")
        if dev in ("cuda", "cpu"):
            env.setdefault("MINERU_DEVICE", dev)
        # MinerU 子进程逐行输出：解析 tqdm 进度（X%| 或 NNN/M）回传，
        # 使 web 前端进度与后端同步（不再全程卡在"提取封面"）。
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace",
                env=env, bufsize=1)
        except Exception as e:
            print(f"  [MinerU] 启动失败（{e}）")
            raise RuntimeError(f"MinerU 启动失败: {e}")
        _rc = None
        # 超时保护：MinerU 卡死（模型下载、CUDA 初始化异常等）时不允许无限等待。
        # 默认 3600s，可用 options["mineru_timeout"] 或 MINERU_TIMEOUT 覆盖（<=0 视为默认）。
        try:
            _timeout_s = float(options.get("mineru_timeout")
                               or os.environ.get("MINERU_TIMEOUT", "3600") or 3600)
        except (TypeError, ValueError):
            _timeout_s = 3600.0
        if _timeout_s <= 0:
            _timeout_s = 3600.0
        _timed_out = {"v": False}

        def _kill_process_tree() -> None:
            """尽力杀掉 MinerU 及其子进程（Windows 用 taskkill /T 连子进程一起杀）。"""
            try:
                if os.name == "nt":
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=30)
                else:
                    proc.kill()
            except Exception:  # noqa: BLE001
                pass

        def _kill_on_timeout():
            _timed_out["v"] = True
            _kill_process_tree()

        _timer = threading.Timer(_timeout_s, _kill_on_timeout)
        _timer.daemon = True
        _timer.start()
        # MinerU 依次输出多条进度条：Layout/OCR-rec/Seal（快速批处理）→
        # Processing pages N/M（M=总页数，真正的逐页进度）。优先用 Processing pages
        # 上报（单调），未出现前先用其余上行进度占位。
        _last_pct = -1.0
        # MinerU 的**非进度**输出（异常栈、依赖报错、PermissionError/FileNotFoundError
        # 之类）此前被整条丢弃，失败时只抛一句"MinerU 运行失败"——现场完全无法定位
        # （2026-09-21 的 MAX_PATH 事故就是这么被埋掉的）。滚动保留最后若干行，失败时打印。
        _tail = deque(maxlen=25)

        def _handle_line(_line: str) -> None:
            nonlocal _last_pct
            if "Processing pages" in _line:
                _tail.append(_line)
                _m = re.search(r'(\d+)\s*/\s*(\d+)', _line)
                if _m:
                    _cur, _tot = int(_m.group(1)), int(_m.group(2))
                    _pct = (_cur / _tot * 100.0) if _tot > 0 else 0.0
                    if progress_callback and _pct >= _last_pct - 0.5:
                        _last_pct = _pct
                        progress_callback("layout", int(round(_pct)), 100,
                                          f"MinerU 版面解析 {_pct:.0f}%")
            else:
                _pct = _parse_mineru_progress(_line)
                if _pct is None:
                    # 进度条以外的一律留档（报错、警告、异常栈都在这里）
                    _tail.append(_line)
                elif progress_callback and _pct >= _last_pct - 0.5:
                    _last_pct = _pct
                    progress_callback("layout", int(round(_pct)), 100,
                                      f"MinerU 版面解析 {_pct:.0f}%")

        # 用独立线程读 stdout：tqdm 在管道下用 \r 原地刷新，且子进程卡死时
        # 主线程直接 read(1) 会永久阻塞、无法响应超时。读线程把"行"放进队列，
        # 主线程带超时地消费；超时/取消即可退出。
        _line_queue: "Queue[str]" = Queue()

        def _reader() -> None:
            try:
                _buf2 = ""
                while True:
                    _ch = proc.stdout.read(1)
                    if not _ch:
                        break
                    _buf2 += _ch
                    while "\r" in _buf2 or "\n" in _buf2:
                        _nl = (min(_buf2.find("\r"), _buf2.find("\n"))
                               if ("\r" in _buf2 and "\n" in _buf2)
                               else (_buf2.find("\r") if "\r" in _buf2 else _buf2.find("\n")))
                        _ln = _buf2[:_nl].strip()
                        _buf2 = _buf2[_nl + 1:]
                        if _ln:
                            _line_queue.put(_ln)
                if _buf2.strip():
                    _line_queue.put(_buf2.strip())
            except Exception:  # noqa: BLE001 - 管道被关闭/进程被杀
                pass
            finally:
                _line_queue.put(None)

        threading.Thread(target=_reader, daemon=True).start()
        try:
            while True:
                try:
                    _line = _line_queue.get(timeout=0.2)
                except Empty:
                    if _timed_out["v"]:
                        break
                    if proc.poll() is not None:
                        # 进程已退出：再等读线程把缓冲刷完
                        try:
                            _line = _line_queue.get(timeout=1.0)
                        except Empty:
                            break
                    else:
                        continue
                if _line is None:
                    break
                _handle_line(_line)
            if _timed_out["v"]:
                try:
                    proc.stdout.close()   # 解锁仍在阻塞的读线程
                except Exception:  # noqa: BLE001
                    pass
            proc.wait()
            _rc = proc.returncode
        except KeyboardInterrupt:
            _kill_process_tree()
            raise
        finally:
            _timer.cancel()
            if alias_needed:      # 短名工作副本用完即删（硬链接不占空间，但别留垃圾）
                try:
                    if os.path.exists(work_path):
                        os.remove(work_path)
                except OSError:
                    pass

        def _dump_tail(reason: str) -> None:
            print(f"  [MinerU] {reason}；子进程最后的输出：")
            for _l in _tail:
                print(f"    | {_l}")

        if _timed_out["v"]:
            _dump_tail(f"MinerU 超时（>{_timeout_s:.0f}s），已终止子进程")
            raise RuntimeError(
                f"MinerU 运行超时（>{_timeout_s:.0f}s）；可用 --mineru-timeout "
                f"或 MINERU_TIMEOUT 调整")

        if _rc and _rc != 0:
            if not (os.path.exists(cl_v2) and os.path.exists(middle)):
                print(f"  [MinerU] 运行失败（code={_rc}）")
                _dump_tail(f"MinerU 退出码 {_rc}")
                raise RuntimeError("MinerU 运行失败")
        if not (os.path.exists(cl_v2) and os.path.exists(middle)):
            _dump_tail("MinerU 未产出 content_list_v2/middle")
            raise RuntimeError("MinerU 输出缺失")

    cl = json.load(open(cl_v2, encoding="utf-8"))
    mid = json.load(open(middle, encoding="utf-8"))
    return {
        "content_list": cl,
        "pdf_info": mid.get("pdf_info", []),
        "ocr_dir": ocr_dir,
        "images_dir": os.path.join(ocr_dir, "images"),
    }


def _detect_single_tip_box(arr):
    """用"显著棕色边框"定位贴士框（棕边聚类），返回 2x 坐标 (x0,y0,x1,y1) 或 None。

    贴士框（如"大脑如何工作"）视觉特征：外沿棕色/红棕边框线、内部浅绿底、顶部红棕横幅。
    用暖色边框线聚类出 上/下/左/右 四边，围成闭合矩形。比"浅绿填充"判据可靠
    （扫描件上浅绿易受光照/色差影响，棕边显著稳定）。
    """
    h, w, _ = arr.shape
    r = arr[:, :, 0].astype(int); g = arr[:, :, 1].astype(int); b = arr[:, :, 2].astype(int)
    sat = np.maximum(np.maximum(r, g), b) - np.minimum(np.minimum(r, g), b)
    warm = ((r > g + 12) & (r > b + 18) & (sat > 35) & (r > 80) & (r < 240))
    wr = warm.sum(axis=1) / w   # 每行暖色占比（横线候选）
    wc = warm.sum(axis=0) / h   # 每列暖色占比（竖线候选）
    rows = np.where(wr > 0.35)[0]
    cols = np.where(wc > 0.35)[0]
    if len(rows) < 2 or len(cols) < 2:
        return None
    rm, cm = rows.mean(), cols.mean()
    up = [y for y in rows if y < rm]; dn = [y for y in rows if y > rm]
    lf = [x for x in cols if x < cm]; rt = [x for x in cols if x > cm]
    if not (up and dn and lf and rt):
        return None
    y0 = int(np.median(up)); y1 = int(np.median(dn))
    x0 = int(np.median(lf)); x1 = int(np.median(rt))
    if (y1 - y0) < 200 or (x1 - x0) < w * 0.4:
        return None
    # 尺寸上限：真正的贴士框是一块**小卡片**，不会占到半页。若检出框占页面过大
    # （宽>90% 或 高>55%），多半是整页/跨栏色带误检，放弃（避免裁掉正文）。
    box_h = y1 - y0
    box_w = x1 - x0
    if box_h > h * 0.55 or box_w > w * 0.9:
        return None
    return (x0, y0, x1, y1)


def _block_inside_tip_box(b, box_2x):
    """MinerU 块的 bbox 中心是否落在贴士框（2x 坐标）内。框顶放宽 45px 容纳横幅标题。"""
    bb = b.get("bbox")
    if not bb or len(bb) < 4:
        return False
    cx = (bb[0] + bb[2]) / 2 * 2.0
    cy = (bb[1] + bb[3]) / 2 * 2.0
    x0, y0, x1, y1 = box_2x
    return (x0 - 10 <= cx <= x1 + 10) and (y0 - 45 <= cy <= y1 + 10)


def _detect_tip_boxes(file_path, content_list, start, options, out_root, progress_callback=None):
    """逐页渲染检测贴士框（棕色边框），命中则裁剪成图，返回 {物理页码: {...}}。

    返回每页：{'img': {'fn','file'}, 'bbox': 2x (x0,y0,x1,y1)}。
    """
    try:
        import pypdfium2 as pdfium
        import numpy as np
    except ImportError:
        return {}
    pdf = pdfium.PdfDocument(file_path)
    box_pages = {}
    n = max(len(content_list), 1)
    for i in range(len(content_list)):
        page = start + i + 1
        try:
            pil = pdf[page - 1].render(scale=2.0).to_pil().convert("RGB")
            bb = _detect_single_tip_box(np.array(pil).astype(int))
            if bb is not None:
                x0, y0, x1, y1 = bb
                x0 = max(0, x0 - 6); y0 = max(0, y0 - 10)
                x1 = min(pil.width, x1 + 6); y1 = min(pil.height, y1 + 6)
                crop = pil.crop((x0, y0, x1, y1))
                fn = "box_p%03d.jpg" % page
                out_dir = os.path.join(out_root, "_tip_imgs")
                os.makedirs(out_dir, exist_ok=True)
                crop.save(os.path.join(out_dir, fn), "JPEG", quality=88)
                box_pages[page] = {"img": {"fn": fn, "file": os.path.join(out_dir, fn)},
                                   "bbox": (x0, y0, x1, y1)}
        except Exception as e:
            print(f"  [MinerU][贴士框] 第{page}页: {e}")
        if progress_callback and (i % 5 == 0 or i == len(content_list) - 1):
            progress_callback("reflow", i + 1, n, f"识别贴士框 {i+1}/{n} 页")
    pdf.close()
    return box_pages


# MinerU content_list_v2 的 bbox 是 **1000×1000 归一化画布** 坐标：
#   mineru/backend/pipeline/pipeline_middle_json_mkcontent.py::_build_bbox
#   [int(x0*1000/page_w), int(y0*1000/page_h), ...]
# 而 middle.json 的 preproc_blocks / para_blocks bbox 是 **页面坐标**。
# 两者混用会造成空间回填错配：页首空段落会匹配到下一段的 preproc 文本，
# 最终 EPUB 里同一段落出现两次（《认知科学与广义进化论》377 页书 72 处）。
_V2_BBOX_CANVAS = 1000.0


def _normalize_content_list_v2_bbox(page_blocks, page_size, options=None):
    """把 content_list_v2 的 1000 归一化 bbox 统一换到页面坐标（返回新列表，不改原数据）。

    - page_size 缺失/非法 → 原样返回（无法换算）；
    - 坐标超过归一化画布（旧版/远程 MinerU 直接给页面像素坐标）→ 原样返回；
    - options["mineru_v2_bbox_normalized"] = False 可关闭换算（兼容其它 MinerU 版本）。
    """
    if not page_blocks or not page_size or len(page_size) < 2:
        return page_blocks
    if options is not None and options.get("mineru_v2_bbox_normalized") is False:
        return page_blocks
    try:
        w = float(page_size[0])
        h = float(page_size[1])
    except (TypeError, ValueError):
        return page_blocks
    if w <= 0 or h <= 0:
        return page_blocks
    # 防御：归一化画布内的坐标不会超过 1000；超过说明已是页面/像素坐标，不再缩放。
    mx = 0.0
    for b in page_blocks:
        bb = b.get("bbox") if isinstance(b, dict) else None
        if isinstance(bb, (list, tuple)) and len(bb) >= 4:
            try:
                mx = max(mx, float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3]))
            except (TypeError, ValueError):
                continue
    if mx > _V2_BBOX_CANVAS + 5.0:
        return page_blocks
    out = []
    for b in page_blocks:
        if not isinstance(b, dict):
            out.append(b)
            continue
        bb = b.get("bbox")
        if isinstance(bb, (list, tuple)) and len(bb) >= 4:
            nb = dict(b)
            nb["bbox"] = [
                float(bb[0]) * w / _V2_BBOX_CANVAS,
                float(bb[1]) * h / _V2_BBOX_CANVAS,
                float(bb[2]) * w / _V2_BBOX_CANVAS,
                float(bb[3]) * h / _V2_BBOX_CANVAS,
            ]
            out.append(nb)
        else:
            out.append(b)
    return out


def _dedupe_adjacent_blocks(blocks: list) -> list:
    """相邻重复长段落兜底去重（数据层保险，不替代坐标修复）。

    只去掉**相邻**、类型相同、规范化（去空白）后完全相同、长度 ≥ 30 的 p/table 块。
    正常回填不会产出这种块；一旦 MinerU 输出异常（空段落回填错配等），
    它能避免重复段落进入 EPUB，同时不误删正常的短句重复。
    """
    out = []
    for b in blocks or []:
        if not isinstance(b, dict):
            out.append(b)
            continue
        if out and b.get("type") in ("p", "table") and out[-1].get("type") == b.get("type"):
            t1 = re.sub(r"\s+", "", out[-1].get("text") or "")
            t2 = re.sub(r"\s+", "", b.get("text") or "")
            if len(t1) >= 30 and t1 == t2:
                continue
        out.append(b)
    return out


def _drop_cross_page_repeat_tails(blocks: list) -> list:
    """跨页尾部重复兜底：上一页末段已包含当前页首段全文时丢弃后者。

    MinerU 页切分偶尔把上一页末行重复放进下一页（preproc block 跨页残留），
    表现为下一页开头重复上一页结尾句。只处理**真正跨页**的相邻 p 块（同一页内
    的短行重复可能是有意义的列表/索引项，不能删）、当前块较短（12–200 字）
    且是上一块规范化文本的**后缀**，避免误删正常的长段落。
    """
    out = []
    for b in blocks or []:
        if not isinstance(b, dict):
            out.append(b)
            continue
        if (out and b.get("type") == "p" and out[-1].get("type") == "p"):
            prev_b = out[-1]
            # 只处理真正跨页的相邻块：同页短行（索引/名单/列表项）不能按"跨页尾"删除
            p_cur, p_prev = b.get("page"), prev_b.get("page")
            if p_cur is not None and p_prev is not None and p_cur != p_prev:
                cur = re.sub(r"\s+", "", b.get("text") or "")
                prev = re.sub(r"\s+", "", prev_b.get("text") or "")
                if (12 <= len(cur) <= 200 and len(prev) >= len(cur) + 10
                        and prev.endswith(cur)):
                    continue
        out.append(b)
    return out


def _nearby_page_texts(content_list: list, i: int, radius: int = 1) -> list:
    """取第 i 页及前后各 radius 页中**非空 paragraph** 的规范化文本（去空白）。

    用于回填去重：MinerU content_list_v2 的空段落常是 para_split 过度拆分，
    文字已被合并进相邻非空块；若回填文本已出现在这些块里，就不该再回填。
    """
    out = []
    if not content_list:
        return out
    lo = max(0, i - radius)
    hi = min(len(content_list), i + radius + 1)
    for j in range(lo, hi):
        for b in content_list[j] or []:
            if not isinstance(b, dict) or b.get("type") != "paragraph":
                continue
            pc = (b.get("content") or {}).get("paragraph_content") or []
            t = _smart_join(_text_of_spans(pc)).strip()
            tn = re.sub(r"\s+", "", t)
            if len(tn) >= 8:
                out.append(tn)
    return out


def _mineru_per_page(res: dict, file_path: str, options: dict,
                     progress_callback=None) -> tuple:
    """把 MinerU 输出构建成"逐页块"（含空段落回填、贴士框裁剪、目录页剔除）。

    供 mineru_to_blocks 与"hybrid 完整性质量门"复用：返回 (per_page, dropped_toc)，
    per_page 为 [{'page','size','blocks'}]。
    """
    cl = res["content_list"]
    pdf_info = res["pdf_info"]
    images_dir = res["images_dir"]
    ocr_dir = res["ocr_dir"]
    start = int(options.get("page_start") or 0)

    callout_as_image = bool(options.get("mineru_callout_as_image", False))
    box_out = {}
    if callout_as_image:
        out_root = options.get("mineru_out_root", "") or os.path.join(res.get("ocr_dir", ""))
        box_out = _detect_tip_boxes(file_path, cl, start, options, out_root,
                                    progress_callback=progress_callback)

    per_page = []
    _dropped_toc = 0
    _i_lo = start
    _i_hi = int(options.get("page_end") if options.get("page_end") is not None else (len(cl) - 1))
    _i_hi = min(_i_hi, len(cl) - 1)
    for i in range(_i_lo, _i_hi + 1):
        page_blocks = cl[i]
        page = i + 1  # 物理页码（content_list 按全本索引；run_mineru 缓存命中时即全本）
        size = None
        _pin = None
        if i < len(pdf_info):
            size = pdf_info[i].get("page_size")
            _pin = pdf_info[i]
        preproc_blocks = _preproc_text_blocks(_pin)
        # content_list_v2 的 bbox 是 1000 归一化坐标；统一到页面坐标后，
        # 才能与 middle.json 的 preproc_blocks 做空间匹配（否则回填错配 → 段落重复）。
        page_blocks = _normalize_content_list_v2_bbox(page_blocks, size, options)
        # 前后页非空段落文本（规范化），用于判断回填文本是否已存在于 v2 块中。
        # MinerU 的 para_split 空段落常是"过度拆分"：其文字已被合并进相邻非空块
        # （lines_deleted），盲目回填会把同一段文字再写一遍（跨页段落重复的根因之一）。
        _nearby_v2_texts = _nearby_page_texts(cl, i, radius=2)

        def _conv(b):
            if b.get("type") in ("page_header", "page_number"):
                return []
            fb = ""
            if b.get("type") == "paragraph":
                pctxt = _text_of_spans(b.get("content", {}).get("paragraph_content", []))
                if not _smart_join(pctxt).strip():
                    fb = _recover_text_for_bbox(b.get("bbox"), preproc_blocks)
                    if fb:
                        _fbn = re.sub(r"\s+", "", _smart_join(fb))
                        _dup = False
                        if _fbn:
                            # 1) 回填文本已存在于本页/前后页的 v2 非空段落中 → 重复，丢弃
                            for _pn in _nearby_v2_texts:
                                if _fbn in _pn:
                                    _dup = True
                                    break
                            # 2) 已被上一页末尾/本页上一块覆盖 → 跨页重复，丢弃
                            if not _dup:
                                _prevs = []
                                if page_blocks_conv:
                                    _prevs.append(page_blocks_conv[-1].get("text") or "")
                                if per_page and per_page[-1].get("blocks"):
                                    _prevs.append(per_page[-1]["blocks"][-1].get("text") or "")
                                for _pt in _prevs:
                                    _pn = re.sub(r"\s+", "", _smart_join(_pt))
                                    if _fbn and _pn and len(_fbn) >= 8 and _fbn in _pn:
                                        _dup = True
                                        break
                        if _dup:
                            fb = ""
            return mineru_block_to_epub(b, page, size, images_dir, ocr_dir, fb)

        page_blocks_conv = []
        box_box = box_out.get(page)
        if box_box is not None:
            img = box_box.get("img")
            page_blocks_conv.append({"type": "image", "src": "images/" + img["fn"],
                                     "file": img["file"], "caption": "",
                                     "x0": box_box["bbox"][0] / 2.0,
                                     "x1": box_box["bbox"][2] / 2.0,
                                     "page": page, "page_w": float(size[0]) if size else 0})
            for b in page_blocks:
                if _block_inside_tip_box(b, box_box["bbox"]):
                    continue
                page_blocks_conv.extend(_conv(b))
        else:
            for b in page_blocks:
                page_blocks_conv.extend(_conv(b))
        try:
            if _is_mineru_toc_page(page_blocks):
                _dropped_toc += 1
                continue
        except Exception:
            pass
        per_page.append({"page": page, "size": size, "blocks": page_blocks_conv})
    return per_page, _dropped_toc


def mineru_to_blocks(file_path: str, options: dict, progress_callback=None) -> list:
    """主入口：MinerU 输出 → 全书块列表（含章节拆分）。

    **版面块优先**：MinerU 已按排版分块（text/chart/image/title），直接透传（图注随图）。

    **贴士框裁剪**（可选，`mineru_callout_as_image=True`）：识别页内"棕色边框+浅绿底"
    的独立贴士框（如"大脑如何工作"框），把它裁剪成完整图片，替代框内文字（框内容
    不再干扰正文阅读）。用"显著棕色边框"定位（扫描件上比纯浅绿判断可靠）。
    """
    out_root = options.get("mineru_out_root", "")
    if not out_root:
        # 默认写到报告的 cache 目录旁
        out_root = os.path.join(_OCR_CACHE_DIR, "_mineru_out")
    res = run_mineru(file_path, out_root, options,
                     progress_callback=progress_callback)
    # 复用"逐页块构建"（含空段落回填、贴士框裁剪、目录页剔除）
    per_page, _dropped_toc = _mineru_per_page(res, file_path, options, progress_callback)
    start = int(options.get("page_start") or 0)

    # 找回被 MinerU 吞掉/错配的说明性图注（图注不以"图n.n"形式出现的书，如《生物心理学》）。
    # 用整页 OCR 对同栏紧邻图块的短文本回填图注。可用 mineru_recover_captions=False 关闭。
    if options.get("mineru_recover_captions", True) and not options.get("mineru_cross_spread", False):
        try:
            per_page = _recover_missing_captions(per_page, file_path, start)
        except Exception as _ce:
            print(f"  [MinerU][图注恢复] 失败（{_ce}），跳过")

    # 跨页展开页对检测 + 合成（默认关闭；仅确属"跨缝横幅"的书按需开启）
    if options.get("mineru_cross_spread", False):
        per_page = _merge_cross_spread_pages(file_path, per_page)

    all_blocks = []
    for pg in per_page:
        all_blocks.extend(pg["blocks"])
    all_blocks = _dedupe_adjacent_blocks(all_blocks)
    all_blocks = _drop_cross_page_repeat_tails(all_blocks)

    # 章节拆分：优先用排版目录归章（TOC），否则按模块号归章
    from .epub_engine import split_reference_blocks
    from .toc_engine import group_blocks
    blocks_list = group_blocks(all_blocks, file_path, options)
    blocks_list = [split_reference_blocks(ch) for ch in blocks_list]
    if _dropped_toc:
        print(f"  [MinerU] 剔除目录/提纲页 {_dropped_toc} 页")
    print(f"  [MinerU] 转换完成：{len(all_blocks)} 块，{len(blocks_list)} 章")
    return blocks_list


def _parse_mineru_progress(line: str):
    """从 MinerU 一行 tqdm 输出里解析进度百分比。

    MinerU 的进度条形如：
      OCR-rec Predict:  68%|██████  | 324/478 ...
      Processing pages:  11%|██     | 1/9 [00:00<00:03 ...
      Seal Predict: 0it [00:00, ?it/s]
    返回 0-100 的 float，解析不到返回 None。
    """
    m = re.search(r'(\d{1,3})\s*%\|', line)
    if m:
        return max(0.0, min(100.0, float(m.group(1))))
    # 兜底："NNN/M" 式计数（M>0）
    m = re.search(r'(\d+)\s*/\s*(\d+)', line)
    if m:
        n, tot = int(m.group(1)), int(m.group(2))
        if tot > 0:
            return max(0.0, min(100.0, n * 100.0 / tot))
    return None


def _bool_flag(v) -> str:
    return "true" if v else "false"


def _text_of_spans(spans) -> str:
    """把 MinerU 的 text span 列表拼成纯文本。"""
    parts = []
    for sp in spans or []:
        c = sp.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, dict) and "content" in c:
            parts.append(str(c["content"]))
    return "".join(parts)


def _text_of_lines(lines) -> str:
    """从 MinerU 的 line 列表（每个 line 含 spans）拼成纯文本。"""
    return "".join(_text_of_spans(ln.get("spans")) for ln in (lines or []))


def _preproc_text_blocks(page_pdf_info) -> list:
    """提取某页 middle.json preproc_blocks 的原始 OCR 文本块（合并前，文字最全）。

    返回 ``[{'bbox': [...], 'text': str}, ...]``，仅含 type=='text' 的块，按读取顺序。
    用于空间匹配回填 content_list_v2 中被 para_split 合并清空的段落（旧法按读序索引
    对齐，仅 614/629 页可靠；这里保留 bbox 供空间匹配）。
    """
    if not isinstance(page_pdf_info, dict):
        return []
    blocks = page_pdf_info.get("preproc_blocks", []) or []
    out = []
    for b in blocks:
        if not (isinstance(b, dict) and b.get("type") == "text"):
            continue
        txt = _smart_join(_text_of_lines(b.get("lines"))).strip()
        bb = b.get("bbox") or [0, 0, 0, 0]
        if txt and len(bb) >= 4:
            out.append({"bbox": bb, "text": txt})
    return out


_OCR_ENGINE = None


def _get_rapid_ocr():
    """懒加载 RapidOCR（用于找回被 MinerU 吸收/错配的说明性图注）。"""
    global _OCR_ENGINE
    if _OCR_ENGINE is None:
        from rapidocr_onnxruntime import RapidOCR
        _OCR_ENGINE = RapidOCR()
    return _OCR_ENGINE


def _recover_missing_captions(per_page, file_path, start):
    """对"无图注"的图块，用整页 OCR 找回被 MinerU 吞掉/错配的说明性图注。

    该书不少图的图注不以"图n.n"形式出现，而是附着在图上/下方的一段说明文字；MinerU
    的 layout 会把这类文字并入图片区域（变成图内文字）或错配到别处，导致图注丢失。
    这里对**无图注的大图块**，重新渲染整页并 OCR，取**同栏、紧邻图块下方/上方**的短文本
    作为图注。仅当图注为空且文本短(≤200字)且同栏邻近时才采纳，避免误吞正文。
    """
    try:
        import pypdfium2 as pdfium
        import numpy as np
    except Exception:
        return per_page
    pdf = pdfium.PdfDocument(file_path)
    ocr = _get_rapid_ocr()
    try:
        for pg in per_page:
            pno = pg["page"] - start - 1
            if pno < 0 or pno >= len(pdf):
                continue
            empty = [b for b in pg["blocks"]
                     if b.get("type") == "image" and not (b.get("caption") or "").strip()
                     and (b.get("x1", 0) - b.get("x0", 0)) > 140]
            if not empty:
                continue
            try:
                arr = np.array(pdf[pno].render(scale=1.0).to_pil().convert("RGB"))
            except Exception:
                continue
            res, _ = ocr(arr)
            lines = []
            for line in (res or []):
                box, txt = line[0], (line[1] or "").strip()
                if not txt:
                    continue
                xs = [p[0] for p in box]; ys = [p[1] for p in box]
                lines.append({"x0": min(xs), "x1": max(xs),
                              "y0": min(ys), "y1": max(ys), "text": txt})
            for b in empty:
                bb = b.get("bbox") or [0, 0, 0, 0]
                bx0, by0, bx1, by1 = b.get("x0", bb[0]), bb[1], b.get("x1", bb[2]), bb[3]
                cand = []
                # 图下方的同栏紧邻短文本
                for l in lines:
                    if (l["x1"] >= bx0 - 8 and l["x0"] <= bx1 + 8     # 同栏
                            and l["y0"] >= by1 - 5 and (l["y0"] - by1) < 300  # 紧邻下方
                            and len(l["text"]) <= 200):
                        cand.append(l)
                cand.sort(key=lambda l: l["y0"])
                cap = ""
                prev_y1 = None
                for l in cand[:5]:
                    if prev_y1 is not None and (l["y0"] - prev_y1) > 35:
                        break            # 与图注断档（说明接正文/下一内容），停止
                    cap += l["text"]
                    prev_y1 = l["y1"]
                    if len(cap) > 200:
                        break
                if cap:
                    b["caption"] = cap
    finally:
        pdf.close()
    return per_page


def _page_text_lines(page_blocks) -> list:
    """从 MinerU 某页的 content 块里抽出"行"文本（标题/段落），供目录页判定复用。"""
    lines = []
    for b in page_blocks or []:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        c = b.get("content", {}) or {}
        if t == "title":
            lines.append(_text_of_spans(c.get("title_content", [])))
        elif t == "paragraph":
            lines.append(_text_of_spans(c.get("paragraph_content", [])))
    return [l.strip() for l in lines if l.strip()]


def _is_mineru_toc_page(page_blocks) -> bool:
    """MinerU 专属的目录/提纲页判定（比 epub_engine._is_toc_page 更贴合页块结构）。

    目录/提纲页特征：含"目录/简要目录/本章大纲/xviii 目录"等标记，且条目带行尾页码；
    或整页多数为"编号+页码"短条目。注意**不能**误伤前言"这一版的变化"里的逐章改动列表
    （那是"第N章"+改动短文，无页码、无目录标记），故只认"标记+页码"或"≥2 个页码条目"。
    """
    txts = _page_text_lines(page_blocks)
    if len(txts) < 2:
        return False
    has_marker = any(re.search(r'(简要目录|xviii\s*目录|^\s*目\s*录|本章大纲|本章概览|'
                               r'contents|table of contents)', t, re.I) for t in txts[:6])
    n_page = sum(1 for t in txts if re.search(r'\d{2,3}\s*$', t))
    if has_marker and n_page >= 1:
        return True
    if n_page >= 2 and len(txts) >= 3:
        return True
    return False


def _recover_text_for_bbox(empty_bbox, preproc_list) -> str:
    """空间贪婪匹配：取与空段落 bbox 重叠(IoU)最大的未使用 preproc 文本块，返回其文字并消耗。

    比旧"读序索引对齐"稳健：不要求 content 段落流与 preproc 块严格并行，对 MinerU
    丢块/重排不敏感；以位置决定归属，同一 preproc 块只被消耗一次（防止两空段落重复取用）。
    """
    if not preproc_list or not empty_bbox or len(empty_bbox) < 4:
        return ""
    ex0, ey0, ex1, ey1 = empty_bbox
    earea = max(ex1 - ex0, 0) * max(ey1 - ey0, 0) or 1.0
    best_i = -1
    best_iou = 0.0
    for i, pp in enumerate(preproc_list):
        b = pp.get("bbox")
        t = pp.get("text", "")
        if not t or not b or len(b) < 4:
            continue
        bx0, by0, bx1, by1 = b
        ix = max(0.0, min(ex1, bx1) - max(ex0, bx0))
        iy = max(0.0, min(ey1, by1) - max(ey0, by0))
        inter = ix * iy
        barea = max(bx1 - bx0, 0) * max(by1 - by0, 0) or 1.0
        union = earea + barea - inter
        iou = (inter / union) if union > 0 else 0.0
        if iou > best_iou:
            best_iou, best_i = iou, i
    if best_i < 0 or best_iou <= 0.0:
        return ""
    return preproc_list.pop(best_i)["text"]


def mineru_block_to_epub(block: dict, page: int, page_size, images_dir: str,
                         ocr_dir: str, para_text_fallback: str = "") -> list:
    """把 MinerU 单个 block 转成本工具块（可能 0~N 个）。"""
    btype = block.get("type")
    if btype in _DROP_TYPES:
        return []
    bbox = block.get("bbox") or [0, 0, 0, 0]
    pw = float(page_size[0]) if page_size else 0

    if btype == "title":
        level = block.get("content", {}).get("level", 3)
        txt = _text_of_spans(block.get("content", {}).get("title_content", []))
        txt = (txt or "").strip()
        if not txt:
            return []
        return [{"type": _title_to_h(level, txt), "text": txt,
                 "bbox": bbox, "page": page}]

    if btype == "paragraph":
        txt = _text_of_spans(block.get("content", {}).get("paragraph_content", []))
        txt = _smart_join(txt or "").strip()
        # OCR 漏检回填：content_list_v2 因 para_split 合并把某些段落清空（lines_deleted），
        # 这里用 middle.json preproc_blocks 的原始 OCR 文本抢救（图注/正文缺失根因）。
        if not txt and para_text_fallback:
            fbt = _smart_join(para_text_fallback).strip()
            if fbt:
                txt = fbt
        if not txt:
            return []
        return [{"type": "p", "text": txt, "bbox": bbox, "page": page}]

    if btype in ("image", "table", "chart", "equation"):
        c = block.get("content", {})
        img_src = c.get("image_source", {})
        path = img_src.get("path", "") if isinstance(img_src, dict) else ""
        cap_txt = ""
        for key in ("image_caption", "table_caption", "chart_caption", "equation_caption"):
            cap_txt = _text_of_spans(c.get(key, [])) if isinstance(c.get(key), list) else ""
            if cap_txt:
                break
        fn = os.path.basename(path) if path else ""
        if not fn:
            return []
        # 图片文件：MinerU 已裁剪好，src 为 EPUB 内路径，file 为本地路径
        local = os.path.join(images_dir, fn)
        if not os.path.exists(local):
            return []
        return [{"type": "image", "src": f"images/{fn}", "file": local,
                 "caption": _smart_join(cap_txt).strip(), "bbox": bbox,
                 "x0": bbox[0], "x1": bbox[2], "page": page, "page_w": pw}]

    # 未知类型按纯文本兜底（含 json-repair 可能产生的 text 块）
    return []


def _smart_join(t: str) -> str:
    """简易句内空格规整（与 epub_engine 的智能拼接对齐，避免引入依赖）。"""
    if not t:
        return t
    # 中文/数字/字母间的冗余空格保留，仅做少量规整
    return re.sub(r'[ \t]+', ' ', t).strip()


# ============================================================
# 跨页展开页对检测 + 合成（MinerU 版）
# ============================================================
def _merge_cross_spread_pages(file_path, per_page: list) -> list:
    """在 MinerU 的"每页块"上做跨页展开页对检测与合成。

    检测复用 paddlex 的"渲染页灰底带"方法（_page_gray_bands + detect_cross_spread），
    对相邻两页判跨页（左页贴右缘/中缝 + 右页贴左缘 + y 带重叠）。命中后把左右两页的
    "跨页横幅区"（y≥y0）文字块按左→右顺序拼成连续 text，图块保留（图随其页）。
    """
    if len(per_page) < 2:
        return per_page
    try:
        from .doc_common import _page_gray_bands
        from .cross_spread import detect_cross_spread
    except ImportError as e:
        print(f"  [MinerU][跨页] 依赖缺失（{e}），跳过")
        return per_page
    try:
        import pypdfium2 as pdfium
        import numpy as np
    except ImportError:
        return per_page

    # 渲染全部涉及页计算灰底带（scale=0.5 → 页宽约 827，与 MinerU 块坐标量级一致）
    pdf = pdfium.PdfDocument(file_path)
    bands_by_page = {}
    for pg in per_page:
        pno = pg["page"] - 1
        try:
            arr = np.array(pdf[pno].render(scale=0.5).to_pil().convert("RGB"))
            bands_by_page[pno] = (_page_gray_bands(arr), float(arr.shape[1]))
        except Exception as e:
            print(f"  [MinerU][跨页] 第{pg['page']}页渲染失败（{e}）")
            bands_by_page[pno] = ([], 827.0)
    pdf.close()

    crosses = []
    for i in range(len(per_page) - 1):
        lpno = per_page[i]["page"] - 1
        rpno = per_page[i + 1]["page"] - 1
        lb, lw = bands_by_page.get(lpno, ([], 827.0))
        rb, _rw = bands_by_page.get(rpno, ([], 827.0))
        crossed, y0, _y1 = detect_cross_spread(lb, rb, lw)
        if crossed:
            crosses.append((i, i + 1, y0))
    if not crosses:
        return per_page

    for li, ri, y0 in crosses:
        lp, rp = per_page[li], per_page[ri]

        def _in_band(b):
            return _block_cy(b) >= y0 and b.get("type") in ("p", "blockquote", "image")

        l_bands = [b for b in lp["blocks"] if _in_band(b) and b.get("type") != "image"]
        r_bands = [b for b in rp["blocks"] if _in_band(b) and b.get("type") != "image"]
        l_imgs = [b for b in lp["blocks"] if _in_band(b) and b.get("type") == "image"]
        r_imgs = [b for b in rp["blocks"] if _in_band(b) and b.get("type") == "image"]
        merged_text = _merge_text_run([b.get("text", "") for b in l_bands + r_bands])
        merged_blocks = []
        if merged_text:
            merged_blocks.append({"type": "blockquote", "text": merged_text,
                                  "bbox": [0, y0, 0, y0], "page": lp["page"]})
        for im in (l_imgs + r_imgs):
            merged_blocks.append(im)
        new_l = [b for b in lp["blocks"] if not _in_band(b)] + merged_blocks
        new_r = [b for b in rp["blocks"] if not _in_band(b)]
        lp["blocks"] = new_l
        rp["blocks"] = new_r
        print(f"  [MinerU][跨页] 页{lp['page']}-{rp['page']} 合成跨页横幅（y0={y0:.0f}）")
    return per_page


def _block_cy(b):
    bb = b.get("bbox") or [0, 0, 0, 0]
    if len(bb) >= 4:
        return (bb[1] + bb[3]) / 2.0
    return 0.0


def _merge_text_run(texts: list) -> str:
    """把一串文本块断句合并成连贯段落（缺句末标点则接续，直到句号）。"""
    parts = [t for t in texts if (t or "").strip()]
    if not parts:
        return ""
    joined = "".join(p.strip() for p in parts)
    # 简易规整空格
    joined = re.sub(r'\s+', ' ', joined).strip()
    return joined


# 供外部引用：MinerU 路径跳过错字/目录项需轻量清洗
def clean_mineru_blocks(blocks_list: list) -> list:
    """对 MinerU 块做统一清洗：合并相邻纯文本断句到句号、去空白段。

    （保留为后续叠加层，类似旧 merge_until_sentence_end，但先不默认启用。）
    """
    return blocks_list
