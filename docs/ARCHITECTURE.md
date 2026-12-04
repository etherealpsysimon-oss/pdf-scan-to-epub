# 架构与实现细节

本文面向想改代码的人：数据流、关键模块、缓存约定与容易踩的坑。

## 1. 数据流

```
build_book_epub(file_path, out_path, book_name, options, progress_callback)
│
├─ ① meta     元数据：渲染前 ≤12 页 + OCR → ISBN/出版社/日期/副标题（四项齐全可跳过）
├─ ② cover    封面：第 1 页渲染 JPEG
├─ ③ 判定     _detect_scan_ratio：逐页文本层字符数 → use_ocr
├─ ④ 解析     仅扫描版（use_ocr）或显式指定 layout_engine 时运行引擎；文字版 PDF
│              默认跳过引擎，直接走 ⑤ 的原生文本路径（避免 OCR 覆盖干净文本层）
│              （显式 layout_engine > PDF2EPUB_LAYOUT_ENGINE > 自适应：
│                配了 OXR_API_BASE → oxr；否则 mineru）
│             ├─ oxr     → oxr_to_blocks()（主路线；失败默认回退 mineru）
│             ├─ mineru  → mineru_to_blocks()（本地默认 / 回退）
│             ├─ hybrid  → vlm_engine.hybrid_to_blocks()
│             └─ vlm     → vlm_engine.vlm_to_blocks()
│             视觉 OCR 兜底（仅当扫描版且上述无结果）：hunyuan_ocr → Markdown → 块
│             文字版路径（use_ocr=False）：parse_pdf_chapters → chapters_to_blocks
├─ ⑤ 精修     llm=True → llm_polish.polish_chapters_blocks（失败保留原结果）
├─ ⑥ 参考文献 定位/解析参考文献章 → 追加独立「参考文献」章
└─ ⑦ 组装     epub_builder.build_epub(chapters_blocks, out_path, options)
               目录：epub_toc.clean_tree（规范化/去噪/去重/限额）→ to_ebooklib_toc
```

进度回调签名：`(stage, current, total, message)`；阶段名
`meta / cover / ocr / layout / reflow / image / build`，Web UI 按权重折算全局百分比
（见 `pdfscan2epub/web/app.py` 的 `STAGE_WEIGHTS`）。

## 2. 块模型

章节/块是全流程的统一中间表示：

```python
chapters_blocks = [
    [   # 一章
        {"type": "h1", "text": "第一章 引言"},
        {"type": "p", "text": "正文……"},
        {"type": "image", "src": "images/abc.jpg", "file": "<本地路径>",
         "caption": "图 1.1 ……", "bbox": [x0, y0, x1, y1],
         "x0": 0, "x1": 0, "page": 12, "page_w": 1655},
        {"type": "table", "text": "| 列1 | 列2 |\n|---|---|\n| a | b |"},
        {"type": "blockquote", "text": "……"},
        {"type": "footnote", "text": "……"},
        {"type": "list", "text": "…\n…"},
        {"type": "divider", "text": "* * *"},
    ],
    ...
]
```

`epub_builder.blocks_to_html` 负责把块渲染成 XHTML；`epub_engine` 负责从 OCR/版面的
原始行重建块（跨页合并、标题层级、图注吸附、参考条目切分）。`epub_toc` 负责把各章标题
序列清洗成「章 → 节」两级目录，并渲染 `nav.xhtml` / `toc.ncx`（也可独立用于重建既有 EPUB 的目录）。

## 3. 关键模块职责

| 模块 | 职责 |
|---|---|
| `pdf_processor.py` | 编排层：扫描判定、元数据、封面、引擎调度、LLM/参考文献、失败策略 |
| `mineru_engine.py` | 调 MinerU 子进程（CLI 或 `python -c`），解析 tqdm 进度；把 `content_list_v2` 适配成块；图注回填、跨页页对、贴士框裁图 |
| `toc_engine.py` | 书前目录页 OCR → (模块/章, 逻辑页码)；用"首个模块标题的物理页 − 目录逻辑页"求偏移，再按逻辑页归章 |
| `epub_engine.py` | 版面重建：分栏阅读顺序、页眉页脚/页码剔除、标题判定、跨页段落合并、英文断词、图注吸附、参考条目切分、全文清洗 |
| `epub_builder.py` | EPUB3 组装：CSS、书名页、封面、章节 XHTML、两级 TOC（交给 `epub_toc` 清洗）、图片注册、表格/引用/脚注渲染、元数据 |
| `epub_toc.py` | 目录清洗/重建：标题规范化、图注/盒状标题等噪声过滤、同父与父子去重、strict（>250 只留编号节）与硬上限（>400 章级）收窄；渲染 `nav.xhtml`/`toc.ncx`、转 ebooklib toc（纯标准库） |
| `vlm_engine.py` | Hybrid/VLM：MinerU 全本 + 完整性质量门 + 定向 VLM 重做；逐页缓存 |
| `hunyuan_ocr.py` | 视觉 LLM OCR：逐页渲染 → Markdown → 块；支持 DeepSeek 视觉 / vLLM / 本地权重 |
| `llm_polish.py` / `llm_client.py` | 分块精修（≤4500 字/块，并发 4）、幻觉过滤、章节级缓存；客户端含超时/重试/截断自动加预算 |
| `oxr_ocr.py` | OXR HTTP API 后端：异步提交 + 轮询 + 图片下载 + 缓存；输出映射为块 |
| `book_pages.py` / `cross_spread.py` | 奇偶页左右页判定；跨页展开页对（跨缝横幅）检测 |
| `doc_common.py` / `reference_parser.py` | 共享叶子工具：章节切分、中文数字、灰带检测；参考文献解析 |
| `paths.py` | 缓存目录等路径锚点（唯一来源） |
| `doctor.py` | 环境自检：依赖/MinerU/硬件/可选 API 与能力判定（`pdf2epub doctor`） |
| `web/app.py` | Flask：上传 → 后台线程 → 进度轮询 → 下载；任务表在内存 |

## 4. 缓存约定

所有缓存都在 `<PDF2EPUB_CACHE_DIR>/ocr/`（`paths.OCR_CACHE_DIR`）：

| 路径 | 内容 | 失效条件 |
|---|---|---|
| `<书名>.cover.jpeg` | 封面 | 文件大小/重算 |
| `<书名>.chapters.json` | 文字版拆章结果 | 文件大小 |
| `<书名>.pages.json` | 逐页 OCR/重排结果 | 文件大小 + 页数 |
| `<书名>.full.txt` | 整本 OCR 全文 | 文件大小 + 页数 |
| `<书名>.layout.json` | 版面分析缓存 | 文件大小 + 页数 |
| `_mineru_out/<书名>/ocr/*.json` | MinerU 原始输出 | MinerU 自身口径 |
| `<书名>.hunyuan.json` | 视觉 OCR Markdown | 大小 + 页数 + mode |
| `<书名>.oxr/` | OXR 结果 + 图片 + images.json | 大小 + 页数 + API base |
| `<书名>.llm/<章号>-<指纹>.json` | LLM 精修结果 | 内容指纹 |
| `<书名>.images/` | 裁剪/回填的插图 | 随书 |

删除缓存目录即"从零重跑"。缓存是**可选的加速**，不影响正确性。

## 5. 失败策略（有意为之）

- 扫描版：MinerU（或显式视觉通道）无结果 → **快速失败**，不产出半成品 EPUB
  （历史上有过"手写坐标重排"兜底，因质量不可控已整体移除）。
- 文字版：PyMuPDF 缺失时自动降级到 pdfplumber；两者都不可用则返回 False。
- LLM 精修：任何章节失败 → 保留该章未精修结果，不阻断导出。
- 参考文献：GROBID 不可用/结果为空 → 本地解析；本地也失败 → 跳过该章。
- OXR：失败默认回退 MinerU（`oxr_fallback=False` 可改为快速失败）。

## 6. 容易踩的坑

1. **Windows MAX_PATH**：MinerU 临时输出路径里书名会出现两次，长书名会在"全部页跑完、
   写最后一个 JSON"时才失败。对策：`mineru_engine` 会把输入硬链接成短名；仍失败时把
   `MINERU_TMP_DIR` 指到更短的目录（如 `D:\mt`）。
2. **MinerU 是外部程序**：本项目只负责调用，不负责安装；版本不匹配时先看
   `mineru --help` 是否包含 `-p/-o/-b/-m/-l/-f/-t` 参数。
3. **HOME 被重定向**：已弃用的 PaddleX 路径曾需要重定 HOME；新代码只在显式
   `PADDLE_HOME` 时重定向，避免影响其它库。
4. **缓存目录不可写**：受限容器里 `%LOCALAPPDATA%` 可能只读，设 `PDF2EPUB_CACHE_DIR`。
5. **LLM 精修 token 截断**：输出撞到 `max_tokens` 会报"输出被截断"而不是 JSON 解析错误，
   可调 `PDF2EPUB_LLM_MAX_TOKENS_CAP`。
