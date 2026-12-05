# pdf-scan-to-epub

[![CI](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/actions/workflows/ci.yml/badge.svg)](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/actions/workflows/ci.yml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue.svg)](pyproject.toml)

> [English README](README.en.md) · PyPI 发布准备中（流程见 [docs/PUBLISHING.md](docs/PUBLISHING.md)）

把**扫描版 / 文字版 PDF** 重建成有章节、有图注、有表格、有目录的**规范 EPUB3**（**保留真实文本层**，可选词、搜索、做笔记）。

**产品定位：以 OXR 为核心、轻量客户端优先。** 扫描版默认推荐 OXR 远程解析（无需本地 GPU / 多 GB 模型，
文本层保留）；本地 [MinerU](https://github.com/opendatalab/MinerU) 作为可选离线回退；文字版 PDF 走原生文本，
不需要任何引擎。

把**扫描版 / 文字版 PDF** 重建成有章节、有图注、有表格、有目录的**规范 EPUB**。

不是"OCR 出文字再用 `<br/>` 拼一个 HTML"，而是：

> **版面解析 → 块级重建 → EPUB 组装** 三段式。

扫描页先由 [MinerU](https://github.com/opendatalab/MinerU)（本地、快）或
OXR HTTP API（配置后优先：慢但版面更准）还原成"带类型的版面块"
（标题 / 段落 / 图片 / 图注 / 表格 / 脚注 / 引用），再由本地管线做章节归组、跨页段落合并、
图注绑定、首行缩进判段和中文排版，最后用 EbookLib 组装成符合规范的 EPUB3。
未显式指定引擎时按"**已配置 OXR 则 OXR 优先、失败回退 MinerU；否则本地 MinerU**"自适应。
OCR/版面结果按书缓存，重复导出秒回。

> 适合：中文/英文教材、学术书、扫描书 → 想在 Kindle / Apple Books / KOReader 上读。
>
> **版权提示**：请只转换你有权处理的文档；本工具不提供、不附带任何书籍内容。

---

## 目录

- [核心特性](#核心特性)
- [工作原理](#工作原理)
- [环境要求](#环境要求)
- [先自检：这台电脑能跑吗？](#先自检这台电脑能跑吗)
- [需要 AI 大模型 API 吗？](#需要-ai-大模型-api-吗)
- [最小安装（轻量版）](#最小安装轻量版)
- [安装](#安装)
- [快速开始](#快速开始)
- [引擎矩阵](#引擎矩阵)
- [常用选项](#常用选项)
- [质量报告与 strict 门禁](#质量报告与-strict-门禁)
- [输出的 EPUB 长什么样](#输出的-epub-长什么样)
- [缓存与性能](#缓存与性能)
- [已知限制](#已知限制)
- [常见问题](#常见问题)
- [项目结构](#项目结构)
- [开发与测试](#开发与测试)
- [许可证](#许可证)

## 核心特性

- **先重建版面，再组装 EPUB**：还原段落、标题层级、阅读顺序与图注归属，而不是逐行硬拼。
  目录清洗后输出 **NCX + EPUB3 nav 两级**（章 → 节）：标题统一规范化（行尾页码/点线/
  “（续）”/章号与章名粘连），过滤图注与“学习目标”“本章小结”等教材盒状标题噪声、
  去掉父子同名重复，`h3`/`h4` 节也带锚点可跳转；条目 >250 自动 strict 收窄
  （保留全部章、节只留编号型），长书不再刷屏。
- **一个流程，多种解析后端**：未显式指定时自适应 —— 配置了 OXR 地址就 **OXR 优先**
  （慢但版面更准，失败自动回退 MinerU）；没配置就是本地 **MinerU**（快、离线、可缓存、约 4GB 内存可跑）。
  也可显式切 `hybrid`（MinerU + 定向 VLM）、`vlm`（全本视觉模型）。
  失败有明确回退策略，不会把一本书变成一堆半成品。
- **图注随图**：图片来源块自带 caption；MinerU 路径另有"图注丢失回填"（整页 OCR 找回
  被吞掉/错配的说明性图注），根治"图 7.2 / 7.3 的图注跑到别的页"。
- **中文排版调过的手感**：衬线字体栈、行高 1.85、两端对齐、首行缩进 2em、章首分页、
  同一行内 CJK 与西文之间的空格规整、英文 OCR 粘连断词（HelloWorld → Hello World）。
- **大章不会卡死阅读器**：单章超过 ~22000 字符自动拆成多个 XHTML 文件。
- **缓存优先、可重复导出**：OCR/版面/LLM 精修全部按书缓存，改元数据或重排不重跑。
- **可选 LLM 精修**：`--llm` 走 DeepSeek，只修 OCR 错字 / 断行 / 标题层级，
  **不改写、不删减、不翻译**正文，并带幻觉过滤与章节级缓存。
- **两种用法**：命令行 + 本地 Web UI（上传 → 进度条 → 下载）+ Python API。

## 工作原理

```
PDF ──► ① 版面-内容解析 ──► ② 块级重建 ──► ③ EPUB 组装
          OXR（配了优先）       章节归组           EbookLib
          MinerU（本地/回退）   跨页合并           规范 XHTML
          VLM / Hybrid          图注绑定           NCX + nav 两级目录（清洗/限额）
          扫描版判定            中文排版          封面 / 图片 / 表格 / 引用
```

| 阶段 | 做什么 |
|---|---|
| 元数据 / 封面 | 渲染 PDF 前几页 + OCR 抽取 ISBN / 出版社 / 日期 / 副标题；第 1 页转封面 JPEG |
| 扫描版判定 | 逐页统计文本层字符数，判断走"扫描版解析"还是"文字版提取" |
| 版面解析 | OXR（配置后优先，准确但慢）或 MinerU（本地快/离线）输出带 bbox 的标题/段落/图片/表格/图注；也可显式 `hybrid` / `vlm` |
| 块级重建 | 章节归组（优先按 OCR 目录页的逻辑页码归章）、页眉页脚/页码剔除、跨页段落合并、图注随图 |
| LLM 精修（可选） | 分块送 DeepSeek 修正 OCR 错字与断行，失败自动回退未精修结果 |
| EPUB 组装 | 书名页、封面、CSS、按章 XHTML、清洗后的两级目录（去噪/去重/限额）、图片、表格、引用、参考文献 |

## 环境要求

- **Python 3.10 – 3.12**（3.13+ 未验证）
- **MinerU**（扫描版本地引擎 / OXR 失败时的回退引擎）：单独安装即可，不需要装进本项目的 venv；
  如果只打算用 OXR 后端，可以不装
- Windows / Linux / macOS 均可；Windows 上有针对 MAX_PATH 的临时路径护栏

## 先自检：这台电脑能跑吗？

```bash
pdf2epub doctor          # 人读报告
pdf2epub doctor --json   # 机器可读（脚本 / CI）
```

`doctor` 会检查：依赖是否齐全、Python 版本、内存/磁盘/GPU、MinerU 是否可用及版本、
OXR / DeepSeek 是否配置，并直接给出**当前可用的模式**与安装建议：

| 能力 | 需要什么 |
|---|---|
| 文字版 PDF → EPUB | 基础依赖（`pip install -e .`）：pdfplumber 回退即可转；装 `[textpdf]`（PyMuPDF）可获得书签/更好文本层 |
| 扫描版 PDF（OXR 远程，**推荐**） | 基础安装 + `OXR_API_BASE`（保留文本层、质量高、无需本地算力；整本 PDF 会上传，注意隐私） |
| 扫描版 PDF（本地 MinerU） | 有本地算力/GPU 时推荐：MinerU（独立 venv + 1–2GB 模型；4GB+ 内存；GPU 可选） |
| LLM 精修 / 视觉 OCR | `DEEPSEEK_API_KEY`（可选，不配置也能正常转换） |
| Web UI | `pip install -e ".[web]"`（首页会显示本机能力与 OXR 配置提示） |

## 需要 AI 大模型 API 吗？

**不需要**：默认转换（文字版走原生文本；扫描版走本地 MinerU 或 OXR 解析服务）不调用大模型，
不需要任何 LLM API Key。只有以下**可选增强**需要联网/Key：

- `--llm`（DeepSeek 精修）：`DEEPSEEK_API_KEY`
- `--ocr-engine deepseek`、`--layout-engine vlm` / `hybrid`：同上
- `--layout-engine oxr`：`OXR_API_BASE`（OXR 解析服务；**不是大模型**；整本 PDF 会上传）
- `--ocr-engine hunyuan`：自建 vLLM/SGLang 或本地权重（≥8GB 显存）

## 最小安装（轻量版）

| 目标 | 安装 | 额外成本 |
|---|---|---|
| 扫描版 OXR + 文字版基础 | `pip install -e .` | 轻量基础依赖（**不含 PyMuPDF**），无模型 / 无 GPU / 无 API |
| 文字版最佳支持（书签/文本层质量） | `pip install -e ".[textpdf]"` | PyMuPDF（约几十 MB） |
| 加 Web UI | `pip install -e ".[web]"` | Flask |
| 加本地 OCR 辅助（元数据/目录/图注回填） | `pip install -e ".[ocr]"` | onnxruntime + RapidOCR |
| **扫描版（无本地算力，推荐）** | 基础安装 + 配 `OXR_API_BASE` | 需要外部服务（数据上传）；**文本层保留**，可选词/笔记 |
| 扫描版（有本地算力） | 另装 MinerU 并设 `MINERU_VENV` | 1–2GB 模型、4GB+ 内存、整本 10–30 分钟 |

> **扫描版必须产出文本层**（能选词/做笔记才有转换价值）：因此只支持有 OCR/版面引擎的路线
> （**OXR 远程** 或 **本地 MinerU**）。纯图片 EPUB 不做——没有文本层无法选词、搜索与标注；
> 只想"读"的话直接看 PDF 即可，不需要转换。

## 安装

### 1) 安装本工具

```bash
git clone https://github.com/etherealpsysimon-oss/pdf-scan-to-epub.git
cd pdf-scan-to-epub

python -m venv .venv
# Windows: .venv\Scripts\activate    Linux/macOS: source .venv/bin/activate

# 基础 + 文字版最佳支持 + 本地 OCR + Web UI + LLM 通道
pip install -e ".[textpdf,ocr,web,llm]"
```

最小安装（OXR 扫描 + 文字版基础）: `pip install -e .`；文字版想要书签/更好文本层再加 `[textpdf]`。

### 2) 安装 MinerU（本地引擎 / OXR 失败回退）

推荐装到**独立 venv**（体积大、依赖多，和本项目隔离最稳）：

```bash
python -m venv D:/tools/mineru-venv
D:/tools/mineru-venv/Scripts/pip install -U "mineru[core]"

# 告诉本工具 MinerU 在哪（二选一）：
set MINERU_VENV=D:/tools/mineru-venv          # Windows
export MINERU_VENV=/opt/mineru-venv            # Linux/macOS
# 或者把 mineru 可执行文件直接加进 PATH
```

首次运行 MinerU 会自动下载版面/OCR 模型（需要联网，约 1–2 GB）。装完可用
`mineru --help` 自检。MinerU 由第三方维护，请遵循其自身许可证与模型条款。
只用 OXR 后端时可以不装 MinerU（但 OXR 失败将没有本地回退）。

### 3) 可选：配置 OXR（**无本地算力时的推荐路线**）

```bash
# .env 或环境变量；必须显式配置，工具不会内置任何第三方端点
OXR_API_BASE=http://your-oxr-host:8000/api/v1
OXR_API_KEY=dummy
```

如果本机没有 GPU / 不想装 MinerU，**推荐扫描版走 OXR**：它保留文本层（可选词、做笔记），
不需要本地模型与算力。获取免费 API 或自建服务见
[SoMark OXR 文档](https://docs.somark.cn/en/open-source-tools/oxr#oxr-free-api)。

配置后**无需再传 `--layout-engine oxr`**：未显式指定引擎时会自动 OXR 优先，
失败默认回退 MinerU（`--no-oxr-fallback` 可关闭）。注意：整本 PDF 会上传到该服务，
请确认服务可信、数据合规。

### 4) 配置（可选）

```bash
cp .env.example .env
```

- `--llm` 精修 / 视觉 OCR / VLM 引擎需要 `DEEPSEEK_API_KEY`
- 配置 `OXR_API_BASE` 后默认走 OXR 主路线（准确但慢，失败回退 MinerU；见上一步）
- 缓存默认目录：Windows `%LOCALAPPDATA%\pdfscan2epub\cache`，其它平台
  `~/.cache/pdfscan2epub`；可用 `PDF2EPUB_CACHE_DIR` 覆盖

## 快速开始

```bash
# 先自检本机环境（能否跑 MinerU / 需要哪些 API / 最小可用模式）
pdf2epub doctor

# 扫描书 → EPUB：未指定引擎时自适应
#   已配置 OXR_API_BASE → OXR 优先（准确但慢），失败回退 MinerU
#   未配置              → 本地 MinerU（快/离线）
pdf2epub 扫描书.pdf -o 扫描书.epub

# 强制本地 MinerU（快，适合先粗转/试跑）
pdf2epub 扫描书.pdf -o 扫描书.epub --layout-engine mineru

# 文字版 PDF（自动识别，走书签/标题拆章 + 文本重排）
pdf2epub 文字书.pdf -o 文字书.epub

# 先试转前 20 页看效果
pdf2epub 扫描书.pdf -o 试转.epub --max-pages 20

# 开启 LLM 精修（DeepSeek，整本约 20–40 分钟，有缓存）
pdf2epub 扫描书.pdf -o 扫描书.epub --llm

# 由已拆章的缓存 JSON / 整本 OCR 文本重新导出（秒级，不重跑 OCR）
# 正常转换会自动保存章节归档到 <缓存>/ocr/<原文件名>.chapters.json
pdf2epub inspect <缓存目录>/ocr/书名.pdf.chapters.json    # 查看章节/空章/文本量（--json 可机读）
pdf2epub --from-chapters-json <缓存目录>/ocr/书名.pdf.chapters.json -o 书名.epub
pdf2epub --from-full-text <缓存目录>/ocr/书名.full.txt -o 书名.epub
```

Web UI：

```bash
pdf2epub-web                 # 打开 http://127.0.0.1:8080
```

首页会先跑一次能力检测：显示文字版/扫描版可用性；**未配置任何扫描引擎时提示推荐 OXR 并展开配置栏**；
转换过程中也可以直接填 OXR API 地址/Key（仅本次任务使用）。
运行中可点「取消转换」；页面下方「最近任务」列出本次服务内的任务，完成后可直接下载 EPUB / 查看质量报告。

Python API：

```python
from pdfscan2epub import convert_pdf_to_epub

ok = convert_pdf_to_epub(
    "scan.pdf", "scan.epub",
    book_name="书名", author="作者",
    options={"layout_engine": "mineru", "llm": False},
    progress_callback=lambda stage, cur, total, msg: print(stage, cur, total, msg),
)
```

完整 CLI 参数见 `pdf2epub --help`；options 全表见 [docs/OPTIONS.md](docs/OPTIONS.md)。

## 质量报告与 strict 门禁

每次转换默认生成 `<输出>.epub.report.json`：结构自检（OPF/spine/nav/目录锚点/图片引用/
重复 id/空章节等）+ 转换元信息（引擎、扫描页占比、耗时、是否回退）。CLI 结束会打印摘要。

```bash
pdf2epub book.pdf -o book.epub                    # → book.epub.report.json
pdf2epub book.pdf -o book.epub --report my.json   # 自定义报告路径
pdf2epub book.pdf -o book.epub --no-report        # 关闭报告
pdf2epub book.pdf -o book.epub --strict           # 报告有 warnings/errors 即判定失败（EPUB 保留）
```

Web UI 转换完成后会显示「质量报告：N 章 / M 目录项 / K 条提示」，可点开查看完整 JSON。
CI 还会用官方 EPUBCheck 校验生成的 EPUB；结构质量基准脚本见
[docs/QUALITY.md](docs/QUALITY.md)（`python scripts/benchmark.py --synthetic`）。

## 引擎矩阵

### 版面-内容解析（`--layout-engine`）

未显式指定（`auto`/不传）时：**已配置 OXR 地址 → `oxr` 优先（准确但慢，失败回退 `mineru`）；
否则本地 `mineru`（快、离线、可缓存）**。也可用 `PDF2EPUB_LAYOUT_ENGINE` 设置默认值。

| 取值 | 依赖 | 适用场景 | 失败行为 |
|---|---|---|---|
| `oxr`（配置后优先，**无本地算力时推荐**） | OXR HTTP API（需显式 `OXR_API_BASE` / `--oxr-api-base`） | 版面准确度优先、复杂教材；本地无 GPU/不想装 MinerU；保留文本层 | 默认回退 MinerU（`oxr_fallback=false` 可关闭） |
| `mineru`（本地默认） | 独立 MinerU（`MINERU_VENV` / PATH） | 常规中文/英文书、多栏教材；快、免费、可缓存 | 扫描版无结果则明确失败（不产出半成品） |
| `hybrid` | MinerU + DeepSeek 视觉（按页） | 质量/成本折中：常规页走 MinerU，低完整页送 VLM | 无 Key 时整本按 MinerU 走 |
| `vlm` | MinerU 裁图 + 逐页 DeepSeek 视觉 | 复杂版面（首字下沉、多段图注、漫画格） | 页面过短回退该页 MinerU 文本 |
| `rules` / `paddlex` | 已弃用 | 兼容旧参数 | 按 `mineru` 处理 |

### 扫描版 OCR 通道（`--ocr-engine`）

| 取值 | 依赖 | 说明 |
|---|---|---|
| 默认 / `rapidocr` | `rapidocr-onnxruntime`（本地 ONNX） | 辅助通道：元数据、目录页、图注回填、逐字校准 |
| `deepseek` | `DEEPSEEK_API_KEY` | 视觉 LLM 逐页结构化重建（零安装、零 GPU，慢） |
| `hunyuan` | 自建 vLLM/SGLang 或本地权重 | 视觉 LLM 通道（`--hunyuan-mode api/local`） |

> 扫描版正文识别由版面引擎（OXR / MinerU）完成，OCR 通道用于辅助与兜底。

## 常用选项

| 参数 | 默认 | 说明 |
|---|---|---|
| `-o, --output` | 与输入同名 `.epub` | 输出路径 |
| `--book` / `--author` | 自动识别 | 书名 / 作者 |
| `--layout-engine` | `auto`（自适应） | 版面解析后端：`auto` / `oxr` / `mineru` / `hybrid` / `vlm`（见上表） |
| `--ocr-engine` | `rapidocr` | 扫描版兜底 OCR 通道 |
| `--llm` | 关闭 | DeepSeek 精修 OCR 错字/断行/标题层级 |
| `--force-ocr` | 关闭 | 文字版 PDF 也强制走扫描版路径 |
| `--max-pages N` / `--pages A-B` | 全书 | 只处理前 N 页 / 页区间（0-based，调试用） |
| `--split-chars` | `22000` | 单章拆分阈值（字符） |
| `--cache-dir` | 见上文 | 缓存根目录 |
| `--mineru-venv` | 环境变量 | MinerU 所在 venv |
| `--mineru-backend` | `pipeline` | `pipeline` / `hybrid-engine` / `vlm-engine` |
| `--mineru-timeout` | `3600` | MinerU 子进程超时秒数（超时终止并报错，防挂死） |
| `--mineru-api-url` | 空 | 远程 MinerU FastAPI 地址（云 GPU） |
| `--oxr-api-base` / `--oxr-api-key` | 环境变量 | OXR 后端配置 |
| `--hunyuan-mode` / `--hunyuan-endpoint` | `deepseek` / 空 | 视觉 LLM 通道配置 |

完整表格（含 `mineru_*`、`oxr_*`、`vlm_*`、元数据类选项）见
[docs/OPTIONS.md](docs/OPTIONS.md)。

## 输出的 EPUB 长什么样

- **目录**：NCX + EPUB3 nav 两级（章 → 节）；章标题取该章组内首个标题块并规范化，章内更深层
  的 `h2`/`h3`/`h4` 作为节，节条目用 `文件#锚点` 定位。标题清洗（行尾页码/点线/“（续）”/
  章号空格/OCR 残片）、噪声过滤（图/表题注、`学习目标`/`本章小结` 等教材盒状标题、超长句、
  书名页/目录页标题）、父子同名与同父重复去重；条目 >250 时 strict 收窄为「章 + 编号节」，
  收窄后仍 >400 再降级为章级目录，避免长书出现上千条目录（旧版「父目录项 + 同名子链接」
  重复、只收 `h2` 漏 `h3` 的缺陷已修复）。
- **章节**：每章一个 XHTML；超长章自动拆文件，尾块过小则并入前一文件。
- **图片**：宽度按图片相对页宽换算（Clamp 0.35–0.92），连续多图横排（`.img-row`），
  图注居中随图、不缩进。
- **表格**：Markdown 管道表 → `<table>`；"历史年表"两列 → 无边框时间轴表格。
- **引用/脚注/列表**：`blockquote` 左灰边样式、`footnote` 悬挂缩进灰字、`list` → `<li>`。
- **参考文献**：定位参考文献章节 → 解析条目 → 追加独立「参考文献」章（可选 GROBID 增强）。
- **元数据**：title（含副标题）/ creator / language / identifier（ISBN）/ publisher / date / description。
- **CSS**：中文衬线字体栈、`line-height:1.85`、`text-align:justify`、`text-indent:2em`、
  章首强制分页、书名页/插图/时间轴/引用样式。

## 缓存与性能

- 缓存位于 `PDF2EPUB_CACHE_DIR`（默认见上）：
  - `ocr/<书名>.cover.jpeg` 封面
  - `ocr/<书名>.pages.json` / `.chapters.json` / `.full.txt` 版面/章节/全文
  - `ocr/_mineru_out/` MinerU 原始输出
  - `ocr/<书名>.hunyuan.json` / `.oxr/` / `.llm/` 各通道缓存
- 缓存校验含文件大小 + 页数（部分含内容指纹），失效自动重算；删除即重跑。
- 参考耗时（一台普通 8 核 / 16GB 无 GPU 机器）：扫描书整本 MinerU 解析约 10–30 分钟；
  `--llm` 再加 20–40 分钟。文字版 PDF 通常几十秒。
- 元数据提取会 OCR 前 ≤12 页（除非显式提供 `isbn/publisher/date/subtitle`），
  这是第一本书首次转换时的一次性成本。

## 已知限制

- **扫描版依赖版面引擎**：若配置了 OXR 则 OXR 优先、失败回退 MinerU；未配置 OXR 则只用本地
  MinerU（没装 MinerU 时扫描版会明确失败，可显式改用 `oxr` / `vlm` 后端）。
- `--max-pages` 对 MinerU 路径通过换算成 `page_start/page_end` 生效；OXR 是整本提交后过滤。
- 视觉 OCR 通道（`deepseek`/`hunyuan`）只在 MinerU **无结果**时启用，不是优先通道。
- OXR 后端限制：无可靠标题层级（启发式推断）、无跨页合并、表格 HTML→管道表、
  公式按文本段落呈现、整本解析。
- Web 任务表在进程内存中，重启即丢；默认单任务串行（`PDF2EPUB_WEB_CONCURRENCY` 可调）。
- 输出为"重建"而非"像素级还原"：复杂异形版面、手写批注、竖排/漫画页仍建议人工抽查。
- `inspect` 是只读预览；需要调整章节结构时，可直接编辑 `*.chapters.json`（UTF-8）后用
  `--from-chapters-json` 重建，不必重跑 OCR。
- 未在 Python 3.13+ 上验证。

## 常见问题

见 [docs/FAQ.md](docs/FAQ.md)。高频问题：

- **MinerU 找不到？** 设置 `MINERU_VENV`，或把 `mineru` 可执行文件加入 PATH；
  详见 [docs/ENGINES.md](docs/ENGINES.md)。
- **扫描版转换失败？** 先看日志里 MinerU 的最后输出；常见原因是模型未下载、显存/内存不足、
  或 Windows 下临时路径过长（可设 `MINERU_TMP_DIR` 到短路径）。
- **进度条不动？** Web UI 阶段进度来自 MinerU 的逐页输出，长书名/首次运行会较慢。
- **中文乱码？** 文件均为 UTF-8；Windows 控制台如乱码可 `chcp 65001`。

## 项目结构

```
pdfscan2epub/
├── __init__.py          # 公共 API（延迟导入）
├── converter.py         # convert_pdf_to_epub / 离线重建
├── cli.py               # pdf2epub 命令行
├── paths.py             # 缓存目录等路径锚点
├── doctor.py            # 环境自检（依赖/MinerU/硬件/可选 API）
├── quality.py           # EPUB 结构检查 / 质量报告（sidecar JSON）
├── inspect_cmd.py       # `pdf2epub inspect`：章节归档 / EPUB 结构预览
├── pdf_processor.py     # 编排层：判定 / 元数据 / 封面 / 引擎调度 / 参考文献
├── mineru_engine.py     # MinerU 子进程调用 + 块适配
├── oxr_ocr.py           # 可选 OXR HTTP API 后端
├── vlm_engine.py        # VLM / Hybrid 引擎
├── hunyuan_ocr.py       # 视觉 LLM OCR（HunyuanOCR / DeepSeek 视觉）
├── llm_polish.py        # LLM 精修
├── llm_client.py        # DeepSeek 客户端（重试/超时/token 统计）
├── epub_engine.py      # 版面重建：跨页合并、标题判定、断词、参考切分
├── epub_builder.py      # EPUB3 组装（CSS/目录/图片/表格/元数据）
├── epub_toc.py          # 目录清洗/去噪/去重/限额 + nav/NCX 渲染（纯标准库）
├── toc_engine.py        # 目录页 OCR → 逻辑页码归章
├── doc_common.py        # 共享底层（章节切分、灰带检测等）
├── reference_parser.py  # 参考文献条目解析
├── book_pages.py        # 奇偶页/左右页判定
├── cross_spread.py      # 跨页展开页检测
├── paddlex_layout.py    # 已弃用的 PP-DocLayoutV3 路径
├── monitoring.py        # 轻量 token 指标
└── web/                 # Flask Web UI + 前端页面

scripts/benchmark.py     # 结构质量基准（合成/真实语料）
docs/QUALITY.md          # 质量报告 / EPUBCheck / 基准说明
```

## 开发与测试

```bash
pip install -e ".[dev,ocr,web,llm]"
ruff check .
pytest
```

测试不依赖 MinerU / OCR 模型 / 网络：`tests/test_integration_text_pdf.py` 用小型文字版 PDF
走通"PDF → EPUB"全链路。贡献指南见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## 许可证

本项目以 **AGPL-3.0-or-later** 发布，详见 [LICENSE](LICENSE)。

为什么是 AGPL：核心依赖 **EbookLib**（EPUB 组装）与 **PyMuPDF**（文字版 PDF 路径/扫描判定）
均为 AGPL-3.0，分发本项目（及其修改版）需遵循 AGPL。需要注意：**即使去掉 PyMuPDF，
只要还在用 EbookLib，许可证仍必须是 AGPL**；若目标是 MIT/Apache 等宽松协议，需要同时替换
这两个依赖（例如用 pypdfium2 替代 PyMuPDF、用自研打包器替代 EbookLib）。
第三方依赖清单与许可证见 [THIRD_PARTY_LICENSES.md](THIRD_PARTY_LICENSES.md)。

> 补充：扫描版主链路（OXR / MinerU / 封面 / 逐页渲染）使用 pypdfium2；PyMuPDF 目前只用于
> 文字版 PDF 的文本层/书签拆章与"扫描版判定"，缺它时会自动降级到 pdfplumber（文字版质量下降，
> 扫描版主链路不受影响）。

MinerU 以独立进程调用、由用户自行安装，不属于本项目分发内容，请遵循其自身许可证。
