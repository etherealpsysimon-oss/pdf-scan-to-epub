"""
hunyuan_ocr.py — 视觉 LLM OCR 后端（HunyuanOCR / DeepSeek 视觉模型）接入。

把扫描 PDF 逐页渲染后交给视觉大模型，得到**结构化 Markdown**（标题/列表/表格/
脚注/公式，版面感知），再解析为 epub_engine 的块格式 [{type, text}]，供
epub_builder 组装高质量 EPUB —— 补齐 RapidOCR 确定性启发式在复杂版面/栏外注/
表格上的短板。

运行模式（环境变量或 options 指定）：
1. deepseek：DeepSeek 官方 API（V4-Flash-Vision-Exp，视觉按文字价计费，
   用已配置的 DEEPSEEK_API_KEY，**零安装零 GPU**，推荐）
     env: DEEPSEEK_API_KEY（.env 已有，支持 _2/_3/_4 轮转）
2. api：任意 OpenAI 兼容视觉端点（vLLM/SGLang 自建 HunyuanOCR 服务）
     env: HUNYUAN_API_BASE / HUNYUAN_API_KEY / HUNYUAN_API_MODEL
3. local：本地 transformers 加载 HunyuanOCR 权重（需 CUDA torch，≥8GB 显存）
     env: HUNYUAN_MODEL_ID=Tencent-Hunyuan/HunyuanOCR（根目录即 1.5）

输入约定：模型输出可能是 ```markdown 围栏、纯 Markdown 或带开场白
（"Here is the text..."），解析器全部兼容并防御式剥离。
"""

import os
import re
import json
import base64
import time

from .doc_common import _OCR_CACHE_DIR

# 官方推荐的 OCR 提示词（HunyuanOCR 发布版）
_DEFAULT_PROMPT = "OCR the image to markdown."

# DeepSeek 视觉模型专用提示词：要求纯 Markdown、去页眉页脚页码、禁解释
_DEEPSEEK_PROMPT = (
    "你是图书扫描件的 OCR 引擎。请把图片中的文字完整转录为 Markdown：\n"
    "1. 只输出 Markdown 本身，不要任何开场白、解释或结尾语；\n"
    "2. 用 # / ## / ### 标记标题层级，列表用 - / 1.，表格用 | 分隔；\n"
    "3. 删除页眉、页脚、页码、装饰线等版面陈设；\n"
    "4. 保留全部正文，不要删减、改写或翻译；\n"
    "5. 不要输出任何 HTML 标签（如 <u>、<i>）。"
)

# 模型 ID
_MODEL_DEEPSEEK_VISION = "deepseek-v4-flash-vision-exp"
_MODEL_HUNYUAN = "Tencent-Hunyuan/HunyuanOCR"

_MD_FENCE_RE = re.compile(r'```(?:markdown|md)?\s*\n(.*?)```', re.DOTALL)
# 行内 Markdown 装饰：**粗** *斜* `代码` [文字](链接) —— 保留文字去掉装饰
_INLINE_MD_RE = [
    (re.compile(r'\[([^\]]+)\]\([^)]*\)'), r'\1'),          # [text](url) → text
    (re.compile(r'!\[([^\]]*)\]\([^)]*\)'), r'\1'),          # ![alt](url) → alt
    (re.compile(r'\*\*([^*]+)\*\*'), r'\1'),                 # **bold**
    (re.compile(r'__([^_]+)__'), r'\1'),                     # __bold__
    (re.compile(r'`([^`]+)`'), r'\1'),                       # `code`
]
# 模型偶发的行内 HTML 标签（<u>、<i>、<b> 等）
_HTML_TAG_RE = re.compile(r'</?[a-zA-Z][^>]*>')


def _strip_inline_md(text: str) -> str:
    text = _HTML_TAG_RE.sub('', text)
    for pat, repl in _INLINE_MD_RE:
        text = pat.sub(repl, text)
    return text.strip()


def _strip_llm_chatter(md: str) -> str:
    """去掉模型输出的开场白/结尾语（如 “Here is the text...:”）。"""
    md = md.strip()
    m = re.match(r'^(?:Here|Sure|当然|好的|以下)[^\n]{0,60}[:：]\s*', md)
    if m:
        md = md[m.end():].strip()
    # 去掉尾部“---”装饰与多余空行
    md = re.sub(r'\n-{3,}\s*$', '', md)
    return md.strip()


# ============================================================
# Markdown → 块解析
# ============================================================

def parse_markdown_blocks(md: str) -> list:
    """把 HunyuanOCR 输出的 Markdown 解析为块列表。

    映射：
      # / ## / ###          → h1 / h2 / h3
      - 1. 无序/有序列表     → list（多项合并，换行分隔）
      > 引用（栏外注等）    → blockquote（epub_builder 渲染为带边框段落）
      | 表格                → table（行以 | 分隔，首行为表头）
      [^n] 脚注 / 孤立行     → footnote / p
      其他段落              → p
    """
    if not md:
        return []
    md = _strip_md_fence(md)
    blocks = []
    for raw_line in md.split("\n"):
        line = raw_line.rstrip()
        if not line.strip():
            continue
        blocks.extend(_parse_md_line(line))
    return _merge_adjacent(blocks)

def _strip_md_fence(md: str) -> str:
    m = _MD_FENCE_RE.search(md)
    if m:
        return m.group(1).strip()
    return md.strip()


def _parse_md_line(line: str) -> list:
    s = line.strip()
    # 表格行
    if s.startswith("|") or re.match(r'^\|?[\s\-:|]+\|?$', s) and "|" in s:
        return [{"type": "table", "text": s}]
    # 围栏（代码/表格块起止，跳过）
    if s.startswith("```"):
        return []
    # 标题
    m = re.match(r'^(#{1,6})\s+(.+)$', s)
    if m:
        level = min(len(m.group(1)), 3)
        return [{"type": f"h{level}", "text": _strip_inline_md(m.group(2))}]
    # 引用（栏外注/侧注/引文）
    if s.startswith(">"):
        body = re.sub(r'^>\s?', '', s).strip()
        return [{"type": "blockquote", "text": _strip_inline_md(body)}]
    # 脚注定义：[^1]: xxx
    if re.match(r'^\[\^\S+\]:', s):
        return [{"type": "footnote", "text": _strip_inline_md(re.sub(r'^\[\^\S+\]:\s*', '', s))}]
    # 列表项
    if re.match(r'^\s*(?:[-*+•]|\d+[.、)）]|[（(]\d+[）)])[\s　]', s):
        item = re.sub(r'^\s*(?:[-*+•]|\d+[.、)）]|[（(]\d+[）)])\s*', '', s)
        return [{"type": "list", "text": _strip_inline_md(item)}]
    # 水平线
    if re.match(r'^\s*[-*_]{3,}\s*$', s):
        return []
    # 普通段落
    return [{"type": "p", "text": _strip_inline_md(s)}]


def _merge_adjacent(blocks: list) -> list:
    """合并相邻同类块（连续 list 项 → 一个 list；连续 table 行 → 一个 table）。"""
    out = []
    for b in blocks:
        if out and out[-1]["type"] == b["type"] and b["type"] in ("list", "table"):
            out[-1]["text"] = out[-1]["text"] + "\n" + b["text"]
        else:
            out.append(b)
    return out


# ============================================================
# API 模式（OpenAI 兼容视觉端点）
# ============================================================

def _env_or(opts: dict, key: str, env: str, default: str = "") -> str:
    v = opts.get(key)
    if v:
        return v
    return os.environ.get(env, default)


def ocr_page_api(api_base: str, api_key: str, model: str, image_b64: str,
                 prompt: str = _DEFAULT_PROMPT, timeout: int = 180,
                 max_tokens: int = 4096) -> str:
    """调用 OpenAI 兼容视觉接口 OCR 单页，返回 Markdown 文本。"""
    try:
        from openai import OpenAI
    except ImportError:
        raise RuntimeError("API 模式需要 openai 库（pip install openai）")
    client = OpenAI(api_key=api_key or "EMPTY", base_url=api_base)
    resp = client.chat.completions.create(
        model=model,
        messages=[{
            "role": "user",
            "content": [
                {"type": "image_url",
                 "image_url": {"url": f"data:image/png;base64,{image_b64}"}},
                {"type": "text", "text": prompt},
            ],
        }],
        max_tokens=max_tokens,
        temperature=0.0,
        timeout=timeout,
    )
    content = resp.choices[0].message.content or ""
    return _strip_md_fence(_strip_llm_chatter(content))


def _deepseek_api_keys() -> list:
    """从环境变量读取 DeepSeek API Key 池（DEEPSEEK_API_KEY, _2, _3...）。"""
    keys = []
    for i in range(1, 20):
        name = f"DEEPSEEK_API_KEY_{i}" if i > 1 else "DEEPSEEK_API_KEY"
        k = os.environ.get(name, "")
        if k:
            keys.append(k)
        elif i == 1:
            break
    return keys


# ============================================================
# local 模式（transformers + CUDA）
# ============================================================

class HunyuanLocalEngine:
    """本地 HunyuanOCR（Qwen2.5-VL 架构权重）。

    懒加载模型；未装 CUDA torch / 加载失败时 raise，由调用方回退 RapidOCR。
    """

    def __init__(self, model_id: str = "", device: str = "auto", prompt: str = _DEFAULT_PROMPT):
        self.model_id = model_id or os.environ.get(
            "HUNYUAN_MODEL_ID", "Tencent-Hunyuan/HunyuanOCR")
        self.device = device
        self.prompt = prompt
        self._model = None
        self._processor = None

    def _ensure_loaded(self):
        if self._model is not None:
            return
        try:
            import torch
            if not torch.cuda.is_available():
                raise RuntimeError(
                    "本机 torch 为 CPU 版：local 模式需要 CUDA torch（HunyuanOCR 是"
                    "多模态大模型，CPU 推理过慢不可用）。可用 api 模式对接 vLLM 服务。")
        except ImportError:
            raise RuntimeError("local 模式需要 torch（pip install torch --index-url .../cu12x）")
        from transformers import AutoModelForImageTextToText, AutoProcessor
        print(f"  [HunyuanOCR] 加载本地模型 {self.model_id}（首次需下载权重，约 2-9GB）...")
        t0 = time.time()
        load_kwargs = dict(torch_dtype=torch.bfloat16, trust_remote_code=True)
        try:
            self._model = AutoModelForImageTextToText.from_pretrained(
                self.model_id, device_map=self.device, **load_kwargs)
        except Exception:
            # device_map="auto" 需要 accelerate；回退显式 cuda
            if torch.cuda.is_available():
                self._model = AutoModelForImageTextToText.from_pretrained(
                    self.model_id, device_map={"": 0}, **load_kwargs)
            else:
                raise
        self._processor = AutoProcessor.from_pretrained(self.model_id, trust_remote_code=True)
        print(f"  [HunyuanOCR] 模型加载完成（{time.time() - t0:.0f}s）")

    def ocr_image(self, pil_image) -> str:
        self._ensure_loaded()
        messages = [{
            "role": "user",
            "content": [
                {"type": "image", "image": pil_image},
                {"type": "text", "text": self.prompt},
            ],
        }]
        text = self._processor.apply_chat_template(messages, tokenize=False, add_generation_prompt=True)
        inputs = self._processor(text=[text], images=[pil_image], return_tensors="pt")
        inputs = {k: v.to(self._model.device) for k, v in inputs.items()}
        # 官方推荐采样参数（README_zh）：temperature=0.0, top_p=1.0, top_k=-1, repetition_penalty=1.08
        generate_ids = self._model.generate(
            **inputs,
            max_new_tokens=4096,
            temperature=0.0,
            top_p=1.0,
            top_k=-1,
            repetition_penalty=1.08,
        )
        generate_ids = generate_ids[:, inputs["input_ids"].shape[1]:]
        out = self._processor.batch_decode(
            generate_ids, skip_special_tokens=True, clean_up_tokenization_spaces=False)[0]
        return _strip_md_fence(out)


# ============================================================
# 整本 PDF → 每页 Markdown（缓存，可并发）
# ============================================================

def _ocr_one_page(pdf, idx: int, scale: float, mode: str, engine,
                  api_base: str, api_key: str, api_model: str, api_prompt: str,
                  deepseek_keys: list) -> str:
    """单页：渲染 → 视觉 LLM → 兜底。供并发 worker 调用（pdf 为共享只读文档）。"""
    import io
    import base64
    try:
        page = pdf[idx]
        bmp = page.render(scale=scale)
        pil = bmp.to_pil().convert("RGB")
        if mode == "local":
            md = engine.ocr_image(pil)
        elif mode == "mock":
            md = _mock_markdown(idx + 1)
        else:
            bio = io.BytesIO()
            pil.save(bio, format="PNG")
            key = (deepseek_keys[idx % len(deepseek_keys)] if deepseek_keys
                   else api_key)
            md = ocr_page_api(
                api_base=api_base,
                api_key=key,
                model=api_model,
                image_b64=base64.b64encode(bio.getvalue()).decode("ascii"),
                prompt=api_prompt,
            )
        # 降级策略：返回空/过短（低清/手写/超长页弱项）→ RapidOCR 兜底
        if md is not None and len(md.strip()) < 40 and mode in ("api", "local", "deepseek"):
            fb = _rapidocr_fallback(pil)
            if fb:
                print(f"  [OCR] 第{idx + 1}页输出过短，RapidOCR 兜底（{len(fb)} 字符）", flush=True)
                md = fb
        return md
    except Exception as e:
        print(f"  [OCR] 第{idx + 1}页失败: {e}", flush=True)
        return ""


def ocr_pdf_to_markdown_pages(file_path: str, cache_key: str = "",
                              mode: str = "", opts: dict = None,
                              scale: float = 2.0, max_pages: int = 0,
                              concurrency: int = 0) -> list:
    """渲染 PDF 每页 → 视觉 LLM → [{page, markdown}]（带缓存，支持并发）。

    mode: "deepseek"（官方 API，推荐，零安装）/ "api" / "local" / "mock"
    opts: api_base / api_key / model / prompt / device
    concurrency: 并行页数；0 = 自动（deepseek 模式 = min(4, key数)，其余 = 2）
    缓存：<缓存目录>/ocr/{safe}.hunyuan.json
    """
    opts = opts or {}
    mode = mode or opts.get("mode") or os.environ.get("EPUB_OCR_ENGINE", "api")
    try:
        import pypdfium2 as pdfium
    except ImportError:
        print("  [HunyuanOCR] 缺少 pypdfium2")
        return []
    import numpy as np

    n = _pdf_page_count(file_path)
    if n == 0:
        return []

    safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', cache_key or os.path.basename(file_path))
    cache_path = os.path.join(_OCR_CACHE_DIR, f"{safe}.hunyuan.json")
    size = os.path.getsize(file_path)
    try:
        if os.path.exists(cache_path):
            with open(cache_path, "r", encoding="utf-8") as f:
                head = f.readline().strip()
            if head == f"# HUNYUAN {size} {n} {mode}":
                with open(cache_path, "r", encoding="utf-8") as f:
                    f.readline()
                    return json.load(f)
    except Exception:
        pass

    # ---- 模式配置 ----
    deepseek_keys = []
    api_base = api_key = api_model = api_prompt = ""
    if mode == "local":
        engine = HunyuanLocalEngine(
            model_id=_env_or(opts, "model", "HUNYUAN_MODEL_ID"),
            device=_env_or(opts, "device", "HUNYUAN_DEVICE", "auto"),
            prompt=_env_or(opts, "prompt", "HUNYUAN_PROMPT", _DEFAULT_PROMPT),
        )
    elif mode == "mock":
        engine = None
    elif mode == "deepseek":
        # DeepSeek V4-Flash-Vision-Exp：视觉按文字价计费，用现有 .env Key，零安装
        engine = None
        deepseek_keys = _deepseek_api_keys()
        if not deepseek_keys:
            print("  [DeepSeek-OCR] 未找到 DEEPSEEK_API_KEY（请在 .env 配置）")
            return []
        api_base = _env_or(opts, "api_base", "DEEPSEEK_API_BASE", "https://api.deepseek.com")
        api_model = _env_or(opts, "model", "HUNYUAN_API_MODEL", _MODEL_DEEPSEEK_VISION)
        api_prompt = _env_or(opts, "prompt", "HUNYUAN_PROMPT", _DEEPSEEK_PROMPT)
    elif mode == "api":
        engine = None
        api_base = _env_or(opts, "api_base", "HUNYUAN_API_BASE")
        if not api_base:
            print("  [HunyuanOCR] api 模式需要 HUNYUAN_API_BASE（或 --hunyuan-endpoint）")
            return []
        api_key = _env_or(opts, "api_key", "HUNYUAN_API_KEY")
        api_model = _env_or(opts, "model", "HUNYUAN_API_MODEL", _MODEL_HUNYUAN)
        api_prompt = _env_or(opts, "prompt", "HUNYUAN_PROMPT", _DEFAULT_PROMPT)
    else:
        print(f"  [HunyuanOCR] 未知模式: {mode}（支持 local/api/deepseek/mock）")
        return []

    pages = []
    try:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        pdf = pdfium.PdfDocument(file_path)
        limit = min(max_pages, n) if max_pages > 0 else n
        if concurrency <= 0:
            concurrency = (min(len(deepseek_keys), 4) if deepseek_keys
                           else (2 if mode in ("api", "deepseek") else 1))
        concurrency = max(1, min(concurrency, limit))

        done = [None] * limit
        if concurrency == 1:
            for i in range(limit):
                done[i] = _ocr_one_page(pdf, i, scale, mode, engine,
                                        api_base, api_key, api_model, api_prompt,
                                        deepseek_keys)
                if (i + 1) % 5 == 0:
                    print(f"  [OCR] 进度: {i + 1}/{limit} 页", flush=True)
        else:
            with ThreadPoolExecutor(max_workers=concurrency) as ex:
                futs = {ex.submit(_ocr_one_page, pdf, i, scale, mode, engine,
                                  api_base, api_key, api_model, api_prompt,
                                  deepseek_keys): i for i in range(limit)}
                for k, fut in enumerate(as_completed(futs), 1):
                    i = futs[fut]
                    try:
                        done[i] = fut.result()
                    except Exception as e:
                        print(f"  [OCR] 第{i + 1}页异常: {e}", flush=True)
                        done[i] = ""
                    if k % 5 == 0 or k == limit:
                        print(f"  [OCR] 并发进度: {k}/{limit} 页", flush=True)
        pdf.close()
        pages = [{"page": i + 1, "markdown": done[i - 1] or ""} for i in range(1, limit + 1)]
    except Exception as e:
        print(f"  [OCR] 整本识别失败: {e}")
        return []

    try:
        os.makedirs(_OCR_CACHE_DIR, exist_ok=True)
        with open(cache_path, "w", encoding="utf-8") as f:
            f.write(f"# HUNYUAN {size} {n} {mode}\n")
            json.dump(pages, f, ensure_ascii=False)
    except Exception as e:
        print(f"  [HunyuanOCR] 缓存写入失败: {e}")
    return pages


def markdown_pages_to_blocks(pages: list) -> list:
    """[{page, markdown}] → 全书块列表（页间块流，h1 作为章节标记保留）。"""
    out = []
    for pg in pages:
        blocks = parse_markdown_blocks(pg.get("markdown") or "")
        out.extend(blocks)
    return out


def _rapidocr_fallback(pil_image) -> str:
    """RapidOCR 兜底：返回按行拼接的纯文本（HunyuanOCR 弱项页：低清/手写/超长）。"""
    try:
        import numpy as np
        from rapidocr_onnxruntime import RapidOCR
        arr = np.array(pil_image.convert("RGB"))
        result, _elapse = RapidOCR()(arr)
        lines = []
        for li in result or []:
            text = (li[1] or "").strip()
            if text:
                lines.append(text)
        return "\n".join(lines)
    except Exception:
        return ""


def _pdf_page_count(file_path: str) -> int:
    try:
        import pypdfium2 as pdfium
        with pdfium.PdfDocument(file_path) as pdf:
            return len(pdf)
    except Exception:
        return 0


def _mock_markdown(page_no: int) -> str:
    """mock 模式：为联调生成贴近真实扫描书页的 Markdown（含版式杂讯）。"""
    if page_no % 7 == 0:
        return ("## 第3章 孕育新生命\n\n"
                "### 受精是怎样发生的？\n\n"
                "受精（fertilization），或者说受孕，是指精子和卵细胞结合在一起形成"
                "一个独立的细胞的过程。\n\n"
                "- 精原论者声称精子的头部含有完全成型的“小人”\n"
                "- 卵原论者认为女性的卵巢里有极小并已成型的“小人”\n\n"
                "> 学习指路标：受精通常是怎样发生的？\n\n"
                "| 阶段 | 时间 | 特征 |\n|---|---|---|\n| 受精 | 第1周 | 形成受精卵 |")
    return (f"### 受精是怎样发生的？\n\n"
            f"精子和卵细胞结合形成一个独立的细胞。这个过程称为受精"
            f"（fertilization）。[^1]\n\n"
            f"[^1]: 受精卵随后通过细胞分裂不断复制。")
