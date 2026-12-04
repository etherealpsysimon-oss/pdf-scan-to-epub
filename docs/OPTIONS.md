# 选项全表（`options` / CLI / 环境变量）

`options` 字典是 `convert_pdf_to_epub` / `build_book_epub` 的唯一配置面。
用户显式传值优先于自动推断；标注 **编排（pop）** 的键在编排层消费，不再向下传递。

## 1. 编排层（`pdf_processor.build_book_epub`）

| key | 类型 | 默认 | 含义 |
|---|---|---|---|
| `layout_engine` | str | `auto` | 版面-内容解析引擎：`mineru` / `hybrid` / `vlm` / `oxr`（`rules`/`paddlex` 按 mineru 处理）。未指定/`auto` 时自适应：配置了 OXR 地址 → `oxr` 优先（失败回退 `mineru`），否则 `mineru` |
| `ocr_engine` | str | `""` | 扫描版视觉 OCR 通道：`""` / `rapidocr` / `hunyuan` / `deepseek`（编排 pop） |
| `force_ocr` | bool | `False` | 强制走扫描版路径（编排 pop） |
| `include_refs` | bool | `True` | 是否追加「参考文献」章（部分页转换时自动跳过；编排 pop） |
| `max_pages` | int | `0` | 只处理前 N 页（编排层用于跳过参考文献；实际限页见 `page_start/page_end`）。CLI 的 `--pages` 与 `--max-pages` 不能同时给（参数错误） |
| `page_start` / `page_end` | int | `None` | 0-based 起止页（含端点），传给 MinerU / VLM / OXR |
| `oxr_fallback` | bool | `True` | OXR 无结果时是否回退 MinerU |
| `llm` | bool | `False` | 启用 DeepSeek 精修（编排 pop） |
| `toc_grouping` | bool | `True` | 是否用目录页 OCR 做"逻辑页码归章"（关闭则只按标题/模块号归组） |

## 2. EPUB 元数据 / 排版（`epub_builder.build_epub`）

| key | 类型 | 默认 | 含义 |
|---|---|---|---|
| `author` | str | `""` | 作者；写入 DC creator 与书名页 |
| `language` | str | `"zh"` | DC language / XHTML lang |
| `split_chars` | int | `22000` | 单章拆分阈值（字符） |
| `identifier` | str | md5(书名+章节数) | 自定义 book id |
| `subtitle` | str | 自动抽取 | 副标题（拼成「主书名：副标题」） |
| `description` | str | 无 | DC description |
| `publisher` | str | 自动抽取 | DC publisher |
| `isbn` | str | 自动抽取 | DC identifier + OPF `scheme="ISBN"` |
| `date` | str | 自动抽取 | DC date（如 `2014-11`） |
| `cover` | str | 自动提取第 1 页 | 封面 JPEG 本地路径 |

## 3. MinerU（`mineru_engine`）

| key | 类型 | 默认 | 含义 |
|---|---|---|---|
| `mineru_backend` | str | `"pipeline"` | `pipeline`（约 4GB 内存可跑）/ `hybrid-engine` / `vlm-engine` |
| `mineru_api_url` | str | `""` | 远程 MinerU FastAPI 地址（云 GPU）；空 = 本地 |
| `mineru_method` | str | `"ocr"` | MinerU `-m`（`auto`/`txt`/`ocr`） |
| `mineru_lang` | str | `"ch"` | MinerU `-l`（中文 `ch`、英文 `en`） |
| `mineru_formula` | bool | `False` | 解析公式（`-f`） |
| `mineru_table` | bool | `False` | 解析表格（`-t`） |
| `mineru_device` | str | `None` | 仅 `cuda`/`cpu` 时设置 `MINERU_DEVICE` |
| `mineru_timeout` | float | `3600` | MinerU 子进程超时秒数（超时终止并报错；`MINERU_TIMEOUT` 可覆盖） |
| `mineru_out_root` | str | `<cache>/ocr/_mineru_out` | MinerU 输出根目录 |
| `mineru_cache_dir` | str | 同 `mineru_out_root` | 输出/缓存根 |
| `mineru_v2_bbox_normalized` | bool | `True` | `content_list_v2` 的 1000×1000 归一化 bbox 换算 |
| `mineru_callout_as_image` | bool | `False` | 彩色贴士框整框裁图（框内文字不进正文） |
| `mineru_recover_captions` | bool | `True` | 整页 OCR 回填被吞掉/错配的图注 |
| `mineru_cross_spread` | bool | `False` | 跨页展开页对检测 + 合成（仅确属跨缝横幅的书开启） |

环境变量：`MINERU_VENV`、`MINERU_EXE`、`MINERU_PYTHON`、`MINERU_TMP_DIR`、`MINERU_DEVICE`、`MINERU_TIMEOUT`。

## 4. VLM / Hybrid（`vlm_engine`，内部仍先跑 MinerU）

| key | 类型 | 默认 | 含义 |
|---|---|---|---|
| `vlm_cache_dir` | str | `<cache>/ocr/_vlm` | 逐页 VLM Markdown 缓存目录 |
| `vlm_verbatim` | bool | `True` | 逐字校准：VLM 给结构，OCR 给逐字字符（相似度 ≥0.82 时用 OCR 修） |
| `prompt` | str | 内置提示词 | 覆盖 VLM 提示词（也可用 `HUNYUAN_PROMPT`） |

## 5. OXR（`oxr_ocr`；options 优先，其次环境变量）

| key | 环境变量 | 默认 | 含义 |
|---|---|---|---|
| `oxr_api_base` | `OXR_API_BASE` | **必填（配置后默认走 OXR 主路线）** | OXR API 地址（如自建 `http://127.0.0.1:8000/api/v1`） |
| `oxr_api_key` | `OXR_API_KEY` | `dummy` | API Key（无鉴权服务可填 dummy） |
| `oxr_timeout` | `OXR_TIMEOUT` | `1800` | 任务总等待秒数 |
| `oxr_poll_interval` | `OXR_POLL_INTERVAL` | `3` | 轮询间隔（秒） |
| `oxr_request_timeout` | `OXR_REQUEST_TIMEOUT` | `120` | 单次 HTTP 超时（秒） |
| `oxr_retries` | `OXR_RETRIES` | `2` | 网络/5xx 重试次数 |
| `oxr_cache` | `OXR_CACHE` | `1` | 复用本地缓存 |
| `oxr_image_download` | `OXR_IMAGE_DOWNLOAD` | `1` | 下载图片并生成图块 |
| `oxr_cross_page_merge` | `OXR_CROSS_PAGE_MERGE` | `1` | 跨页段落启发式合并 |
| `oxr_keep_header_footer` | — | `False` | 保留页眉页脚 |
| `oxr_cache_dir` | — | `<cache>/ocr` | 缓存根目录 |

> 注意：OXR 后端会把**整本 PDF** 上传到配置的服务。请确认服务可信、数据合规，并遵守其条款。

## 6. 视觉 OCR（`hunyuan_ocr`）

| key | 默认 | 含义 |
|---|---|---|
| `mode` | options → `EPUB_OCR_ENGINE` → `"api"` | `deepseek` / `api` / `local` / `mock` |
| `api_base` | deepseek 模式 `https://api.deepseek.com`；api 模式取自 `HUNYUAN_API_BASE` | OpenAI 兼容端点 |
| `api_key` | `HUNYUAN_API_KEY` / `DEEPSEEK_API_KEY` | API Key |
| `model` | `deepseek-v4-flash-vision-exp` / `Tencent-Hunyuan/HunyuanOCR` | 模型 ID |
| `prompt` | 内置提示词（`HUNYUAN_PROMPT`） | 提示词覆盖 |
| `device` | `HUNYUAN_DEVICE` → `auto` | 仅 local 模式 |

## 7. LLM 精修相关环境变量

| 环境变量 | 默认 | 含义 |
|---|---|---|
| `DEEPSEEK_API_KEY`（+`_2/_3…`） | 空 | DeepSeek Key 池（并发轮转） |
| `DEEPSEEK_API_BASE` | `https://api.deepseek.com` | API base |
| `PDF2EPUB_LLM_TIMEOUT` | `120` | 单次调用超时（秒） |
| `PDF2EPUB_LLM_SDK_RETRIES` | `1` | SDK 内重试次数 |
| `PDF2EPUB_LLM_MAX_TOKENS` | `8192` | 单次输出 token 预算 |
| `PDF2EPUB_LLM_MAX_TOKENS_CAP` | `8192` | 截断后自动加倍的上限 |

## 8. 其它环境变量

| 环境变量 | 默认 | 含义 |
|---|---|---|
| `PDF2EPUB_CACHE_DIR` | 平台默认 | 缓存根目录 |
| `PDF2EPUB_LAYOUT_ENGINE` | 空（自适应） | 默认版面引擎：`mineru` / `oxr` / `hybrid` / `vlm` |
| `GROBID_URL` | `http://localhost:8070/api/processFulltextDocument` | 可选参考文献增强 |
| `PDF2EPUB_MAX_UPLOAD_MB` | `2048` | Web UI 上传上限 |
| `PDF2EPUB_WEB_CONCURRENCY` | `1` | Web UI 并发转换数 |
| `PORT` | `8080` | Web UI 端口 |
| `WORDNINJA_SRC` | 空 | wordninja 源码目录（英文断词可选依赖） |
| `PADDLE_LIBS` / `PADDLE_HOME` | 空 | 已弃用的 PaddleX 路径所需 |
