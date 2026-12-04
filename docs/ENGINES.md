# 引擎安装与配置

本工具本身只做"编排 + 重建 + 组装"；版面解析和 OCR 由可替换的后端完成。

## 0. 先跑环境自检（推荐第一步）

```bash
pdf2epub doctor            # 人读
pdf2epub doctor --json     # 机器可读
```

它会检查：依赖、内存/磁盘/GPU、MinerU 是否可用及版本、OXR/DeepSeek 是否配置，
并直接给出"文字版 / 扫描版本地 / 扫描版远程 / LLM 增强 / Web UI"的能力判定与安装建议。
扫描版在缺少 MinerU 时，转换前也会自动提示，而不是跑一段再失败。
Web UI 首页也会显示同样的能力提示（未配置扫描引擎时推荐 OXR 并展开配置栏）。

未显式指定 `layout_engine` 时的**自适应默认**：

- 配置了 `OXR_API_BASE`（或 `--oxr-api-base`）→ **OXR 优先**（准确但慢，失败自动回退 MinerU）；
- 未配置 OXR → **本地 MinerU**（快、离线、可缓存）；
- 也可用 `PDF2EPUB_LAYOUT_ENGINE=mineru|oxr|hybrid|vlm` 固定默认值，或 CLI `--layout-engine` 显式指定。

本文说明每个后端的安装、配置与常见问题。

## 1. MinerU（本地引擎 / OXR 失败回退）

**推荐场景**：有本地算力（CPU 即可，GPU 更快）、希望完全离线/免费/可缓存。
没有本地算力时优先用上面的 OXR 远程路线（见本节末尾的自适应默认）。

MinerU 是开源版面解析工具，负责把 PDF 页还原成带类型的块（标题/段落/图片/图注/表格）。

### 安装（推荐独立 venv）

```bash
python -m venv D:/tools/mineru-venv
D:/tools/mineru-venv/Scripts/pip install -U "mineru[core]"
D:/tools/mineru-venv/Scripts/mineru --help   # 自检
```

Linux/macOS 把 `Scripts` 换成 `bin`。

### 让本工具找到 MinerU（任选其一）

| 方式 | 设置 |
|---|---|
| 环境变量（推荐） | `MINERU_VENV=D:/tools/mineru-venv` |
| 可执行文件 | `MINERU_EXE=D:/tools/mineru-venv/Scripts/mineru.exe` |
| PATH | 把 venv 的 `Scripts`（`bin`）加入 `PATH` |
| 同环境安装 | `pip install -U "mineru[core]"` 装进本工具同一个 venv |

查找顺序：`MINERU_EXE` → PATH → `MINERU_VENV` → 当前目录及祖先目录下的 `_mineru_venv` →
当前解释器（即 MinerU 与本工具同环境）。

### 常用参数

- `--mineru-backend pipeline`（默认，约 4GB 内存）| `hybrid-engine` | `vlm-engine`
- `--mineru-device cpu|cuda`（默认 auto）
- `--mineru-method ocr|txt|auto`（扫描书用 ocr，文字版可用 txt 更快）
- `--mineru-lang ch|en`
- `--mineru-api-url`：远程 MinerU FastAPI 服务（云 GPU）
- `MINERU_TMP_DIR`：MinerU 临时目录（Windows 长路径问题兜底）

### 常见问题

- **首次运行很慢**：要下载版面/OCR 模型（约 1–2 GB），只发生一次。
- **`Path ... does not exist` / MAX_PATH**：设 `MINERU_TMP_DIR` 到短路径（如 `D:\mt`）。
- **显存/内存不足**：用 `pipeline` 后端、`--mineru-device cpu`，或只处理部分页（`--max-pages`）。
- **长时间无输出/卡死**：MinerU 子进程默认 1 小时硬超时（超时终止并报错），
  可用 `--mineru-timeout 秒` 或环境变量 `MINERU_TIMEOUT` 调整。
- **模型下载失败**：MinerU 支持 HuggingFace/ModelScope 源；按其文档配置镜像后重试。

## 2. OXR HTTP API（无本地算力时的推荐路线）

**推荐场景**：没有 GPU / 不想装 MinerU / 希望扫描版**保留文本层**（可选词、做笔记）。
OXR 会把整本 PDF 上传到指定服务，异步解析后取回带 bbox 的块结果——**输出仍是文本 EPUB**，
不是图片版。获取免费 API 或自建方式见
[SoMark OXR 文档](https://docs.somark.cn/en/open-source-tools/oxr#oxr-free-api)。

```bash
export OXR_API_BASE=http://127.0.0.1:8000/api/v1
export OXR_API_KEY=dummy
pdf2epub book.pdf -o book.epub        # 配置后未指定引擎时自动 OXR 优先
# 或显式：
pdf2epub book.pdf -o book.epub --layout-engine oxr
```

- **数据合规**：整本 PDF 会离开本机，请确认目标服务可信、可接收该内容。
- 配置 `OXR_API_BASE` 后，默认（未显式指定引擎时）会走 OXR 主路线；也可用
  `--layout-engine oxr` 强制指定，或 `PDF2EPUB_LAYOUT_ENGINE=oxr` 设默认值。
- 失败默认回退 MinerU；`--no-oxr-fallback` 可改为快速失败。
- 页范围是"整本提交后过滤"，大书等待时间较长（`OXR_TIMEOUT` 默认 1800s）。
- 缓存：`<缓存>/ocr/<书名>.oxr/`（result.json + imgs/）。
- 纯图片 EPUB 本项目不提供：没有文本层就无法选词/做笔记，与转换目的冲突。

## 3. VLM / Hybrid（可选，需要 LLM Key）

```bash
export DEEPSEEK_API_KEY=sk-...
pdf2epub book.pdf -o book.epub --layout-engine vlm      # 全本视觉模型（最慢最贵）
pdf2epub book.pdf -o book.epub --layout-engine hybrid   # MinerU + 低完整页定向 VLM
```

- 结构/阅读顺序/图注由视觉模型给，图片仍用 MinerU 裁图。
- 逐页结果缓存在 `<缓存>/ocr/_vlm/`，重跑很快。
- 无 Key 时 `hybrid` 会整本按 MinerU 走；`vlm` 会失败并走 MinerU 失败路径。

## 4. 视觉 LLM OCR（`--ocr-engine deepseek / hunyuan`）

只在"扫描版且 MinerU 无结果"时启用，作为兜底/替代通道：

```bash
# DeepSeek 官方视觉模型（零安装、零 GPU）
pdf2epub book.pdf -o book.epub --ocr-engine deepseek

# 自建 vLLM/SGLang 的 HunyuanOCR（OpenAI 兼容端点）
pdf2epub book.pdf -o book.epub --ocr-engine hunyuan \
  --hunyuan-mode api \
  --hunyuan-endpoint http://127.0.0.1:8000/v1 \
  --hunyuan-model Tencent-Hunyuan/HunyuanOCR \
  --hunyuan-key EMPTY
```

- `--llm` 精修同样需要 `DEEPSEEK_API_KEY`（只修错字/断行，不改写）。
- 视觉通道失败会自动回退 RapidOCR（若已安装）。

## 5. RapidOCR（本地轻量 OCR，辅助）

```bash
pip install -e ".[ocr]"
```

用于：元数据页 OCR、目录页 OCR、图注回填、VLM 逐字校准。
未安装时这些增强会静默跳过，不影响主流程。

## 6. GROBID（可选，参考文献结构化）

本地启动 GROBID 后（默认 `http://localhost:8070`），参考文献解析优先走 GROBID，
失败自动回退本地解析。自定义地址：`GROBID_URL=...`。

## 7. 环境变量速查

见 [.env.example](../.env.example) 与 [OPTIONS.md](OPTIONS.md)。
