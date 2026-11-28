"""
paddlex_layout.py — PP-DocLayoutV3 版面分析引擎（可选、已弃用）。

用 PaddleX 版面模型一次输出页面区域（image/table/display_formula/figure_title/
header/footer/number/paragraph_title/doc_title/text...），是早期版本使用的
版面分析路径；当前默认引擎为 MinerU，本模块仅作兼容保留。

环境说明：
- 需要安装 ``paddlepaddle`` + ``paddlex``（或把库解压目录经 ``PADDLE_LIBS`` 加入 sys.path）；
- 模型与推理缓存默认落在本工具缓存目录下（``PADDLE_HOME`` 可覆盖）；
- 首次推理时 PaddleX 会按需下载 PP-DocLayoutV3 模型。
"""

import os
import sys
import time

from .doc_common import _OCR_CACHE_DIR
from .paths import CACHE_ROOT

# 可选的第三方库解压目录 / 可写工作目录（默认放在缓存根下）
_LIBS = os.environ.get("PADDLE_LIBS", "")
_PADDLE_HOME = os.environ.get("PADDLE_HOME", "").strip()
_WORK_TMP = _PADDLE_HOME or os.path.join(str(CACHE_ROOT), "paddle")

# 布局区域 → 块类型映射
_LAYOUT_TO_IMAGE = {"image", "table", "display_formula", "inline_formula",
                    "chart", "seal", "header_image", "footer_image"}
_LAYOUT_HEADER = {"header", "footer", "number"}
_LAYOUT_CAPTION = {"figure_title", "table_title", "formula_number", "doc_title"}
_LAYOUT_TITLE = {"paragraph_title", "doc_title"}


def _env_setup():
    """设置 paddle/paddlex 运行环境。

    * ``PADDLE_LIBS`` 指定时把该目录加入 ``sys.path``（离线解压库场景）；
    * ``PADDLE_HOME`` 指定时把 HOME/USERPROFILE 重定向到该目录（受限/只读
      HOME 环境下 PaddleX 写模型锁会失败），未指定时保持系统默认。
    """
    if _LIBS and os.path.isdir(_LIBS) and _LIBS not in sys.path:
        sys.path.insert(0, _LIBS)
    os.makedirs(_WORK_TMP, exist_ok=True)
    if _PADDLE_HOME:
        os.environ.setdefault("HOME", _WORK_TMP)
        os.environ.setdefault("USERPROFILE", _WORK_TMP)
        if os.name == "nt":
            os.environ.setdefault("HOMEDRIVE", os.path.splitdrive(_WORK_TMP)[0])
            os.environ.setdefault("HOMEPATH", os.path.splitdrive(_WORK_TMP)[1])
    os.environ.setdefault("PADDLE_PDX_MODEL_SOURCE", "huggingface")


_model = None
_model_t0 = 0.0


def load_layout_model():
    """懒加载 PP-DocLayoutV3 模型（本地模型文件，无网络需求）。"""
    global _model, _model_t0
    if _model is not None:
        return _model
    _env_setup()
    from paddlex import create_model
    print("  [版面] 加载 PP-DocLayoutV3（首次 30-60s）...", flush=True)
    t0 = time.time()
    _model = create_model("PP-DocLayoutV3")
    _model_t0 = time.time() - t0
    print(f"  [版面] 模型就绪（{_model_t0:.0f}s）", flush=True)
    return _model


def detect_layout_page(arr, scale: float = 2.0, engine: str = "") -> list:
    """单页版面分析。engine 含 '360' 优先用 360LayoutAnalysis（失败回落 PP-DocLayoutV3）。"""
    if engine and "360" in str(engine):
        try:
            return detect_layout_page_360(arr, scale=scale)
        except Exception as e:
            print(f"  [版面] 360 失败，回落 PP-DocLayoutV3（{e}）")
    model = load_layout_model()
    import numpy as np
    from PIL import Image
    import tempfile
    tmp = os.path.join(_WORK_TMP, "layout_page.png")
    Image.fromarray(arr.astype("uint8")).save(tmp)
    res = list(model.predict(tmp))
    boxes = []
    for r in res:
        data = getattr(r, "json", None)
        if data is None:
            continue
        for b in (data.get("res", {}) or {}).get("boxes", []) or []:
            coord = b.get("coordinate") or [0, 0, 0, 0]
            boxes.append({
                "label": b.get("label", ""),
                "x0": float(coord[0]),
                "y0": float(coord[1]),
                "x1": float(coord[2]),
                "y1": float(coord[3]),
                "score": float(b.get("score", 0)),
                "order": b.get("order"),
            })
    return boxes


# 360LayoutAnalysis 类别 → 管线标签
_360_TO_LABEL = {
    0: "header", 1: "text", 2: "number", 3: "headline", 4: "text",
    5: "image", 6: "figure_title", 7: "figure_title", 8: "code", 9: "text",
    10: "display_formula", 11: "text", 12: "footer", 13: "text",
    14: "paragraph_title", 15: "paragraph_title", 16: "paragraph_title",
    17: "subhead", 18: "index", 19: "catalogue", 20: "doc_title",
    21: "table", 22: "table_title",
}
_360_TITLE_CLS = {3, 14, 15, 16, 17, 20, 19}

_360_model = None


def load_layout_model_360(model_path: str = None):
    """懒加载 360LayoutAnalysis 模型（ultralytics YOLO，本地权重，无网络）。
    - 沙箱无 torchvision/网：用极简 torchvision stub 与 metadata.version 占位，
      且 ultralytics 仅在 torchvision 在 sys.modules 时走其 NMS，否则纯 torch 回退。"""
    global _360_model
    if _360_model is not None:
        return _360_model
    _env_setup()
    import os as _os
    import importlib.metadata as _im
    _orig = _im.version
    def _ver(name):
        try:
            return _orig(name)
        except Exception:
            return "0.0.0"
    _im.version = _ver
    _os.environ.setdefault("YOLO_CONFIG_DIR", os.path.join(_WORK_TMP, ".yolo"))
    _os.makedirs(_os.environ["YOLO_CONFIG_DIR"], exist_ok=True)
    _os.environ.setdefault("TMP", _WORK_TMP)
    _os.environ.setdefault("TEMP", _WORK_TMP)
    _pip_ultra = os.path.join(_LIBS, "ultralytics")
    if _pip_ultra not in sys.path:
        sys.path.insert(0, _pip_ultra)
    from ultralytics import YOLO
    path = model_path or os.path.join(_WORK_TMP, "jiaocai-8n.pt")
    print("  [版面] 加载 360LayoutAnalysis ...", flush=True)
    t0 = time.time()
    _360_model = YOLO(path)
    print(f"  [版面] 360 模型就绪（{time.time()-t0:.0f}s）", flush=True)
    return _360_model


def detect_layout_page_360(arr, scale: float = 2.0, model_path: str = None) -> list:
    """360LayoutAnalysis 版面检测，返回与 PP-DocLayoutV3 一致的区域列表。

    类别映射为 管线标签，并按**阅读顺序**赋 order（自上而下、同区自左而右）。
    """
    model = load_layout_model_360(model_path)
    import numpy as np
    res = list(model.predict(arr, imgsz=1280, verbose=False))
    if not res:
        return []
    b = res[0].boxes
    if b is None or len(b.cls) == 0:
        return []
    import numpy as _np
    cls = b.cls.cpu().numpy().astype(int)
    xyxy = b.xyxy.cpu().numpy()
    score = b.conf.cpu().numpy() if b.conf is not None else [1.0] * len(cls)
    boxes = []
    for i in range(len(cls)):
        x0, y0, x1, y1 = xyxy[i]
        boxes.append({
            "label": _360_TO_LABEL.get(int(cls[i]), "text"),
            "x0": float(x0), "y0": float(y0),
            "x1": float(x1), "y1": float(y1),
            "score": float(score[i]),
            "_cls": int(cls[i]),
        })
    # 阅读顺序：按 (y 带, x0) 排序赋 order（自上而下、同区自左而右）。
    boxes.sort(key=lambda r: (round(r["y0"] / (60.0 * scale)), r["x0"]))
    for i, r in enumerate(boxes):
        r["order"] = i
    return boxes


def regions_to_images(regions: list) -> list:
    """把布局区域转为插图块列表（供 reflow 使用）。

    - image/table/formula/chart 等 → 图片块
    - figure_title/table_title（图注）→ 合并进其上方紧邻的图片块（图片+图注整体截取，
      避免 EPUB 里图与图注分离成两块）
    - header/footer/number → 丢弃（页眉页码）
    """
    imgs = []
    caps = []
    for r in regions:
        label = r["label"]
        if label in _LAYOUT_HEADER:
            continue
        if label in _LAYOUT_TO_IMAGE:
            imgs.append(dict(r))
        elif label in _LAYOUT_CAPTION:
            caps.append(dict(r))
    imgs.sort(key=lambda r: r["y0"])
    used_caps = set()
    images = []
    for img in imgs:
        # 图注并入图片：支持 **下方/上方/侧面**（360 常把图注放图左侧或下方）。
        # 按最小空隙选最优相邻图注，并扩展图片 bbox 包含图注（整体截取，避免图注散落）。
        best = None
        for ci, cap in enumerate(caps):
            if ci in used_caps:
                continue
            ox = min(img["x1"], cap["x1"]) - max(img["x0"], cap["x0"])
            oy = min(img["y1"], cap["y1"]) - max(img["y0"], cap["y0"])
            ih, chh = img["y1"] - img["y0"], cap["y1"] - cap["y0"]
            cand = None
            # 下方/上方：横向有重叠、纵向空隙小
            if ox > 0 and abs(cap["y0"] - img["y1"]) < 120 and cap["y0"] >= img["y1"] - 5:
                cand = ("below", cap["y0"] - img["y1"])
            if ox > 0 and abs(img["y0"] - cap["y1"]) < 120 and img["y0"] >= cap["y1"] - 5:
                if cand is None or (img["y0"] - cap["y1"]) < cand[1]:
                    cand = ("above", img["y0"] - cap["y1"])
            # 侧面：纵向重叠足、横向袖距小
            dx = max(img["x0"] - cap["x1"], cap["x0"] - img["x1"], 0)
            if ih > 0 and chh > 0 and oy / min(ih, chh) >= 0.3 and dx <= 80:
                if cand is None or dx < cand[1]:
                    cand = ("side", dx)
            if cand is not None and (best is None or cand[1] < best[2]["gap"]):
                best = (ci, cap, {"gap": cand[1]})
        if best:
            ci, cap = best[0], best[1]
            img["y1"] = max(img["y1"], cap["y1"])
            img["y0"] = min(img["y0"], cap["y0"])
            img["x0"] = min(img["x0"], cap["x0"])
            img["x1"] = max(img["x1"], cap["x1"])
            used_caps.add(ci)
        kind = "table" if img["label"] == "table" else (
            "formula" if "formula" in img["label"] else "img")
        images.append({"x0": img["x0"], "y0": img["y0"],
                       "x1": img["x1"], "y1": img["y1"],
                       "kind": kind, "score": img["score"],
                       "order": img.get("order")})
    return images


def regions_to_running_headers(regions: list) -> list:
    """header 区域（含坐标），供 reflow 剔除顶部页眉长行。"""
    return [r for r in regions if r["label"] == "header"]
