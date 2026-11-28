# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 格式。

## [1.0.1] - 2026-11-28

### Changed

- **默认引擎改为自适应**：未显式指定 `layout_engine` 时，若配置了 OXR 地址
  （`options["oxr_api_base"]` 或 `OXR_API_BASE`）则 **OXR 优先**（准确但慢，失败自动回退
  MinerU），否则本地 MinerU（快、离线）。新增 `PDF2EPUB_LAYOUT_ENGINE` 环境变量可固定默认引擎。
  对应地，CLI 新增 `--layout-engine auto`，Web UI 下拉新增「自动」并调整为默认。
- 文档同步更新引擎矩阵、安装步骤、FAQ 与架构说明：明确 OXR 主路线 / MinerU 本地与回退的关系。
- 许可证说明补充：EbookLib 是 AGPL 硬约束，去掉 PyMuPDF 不能单独放宽协议；
  并说明 PyMuPDF 在扫描版主链路中不参与（仅用于文字版 PDF 与扫描判定）。

### Added

- 测试：版面引擎自适应选择策略（`tests/test_pdf_processor.py`）。

## [1.0.0] - 2026-11-28

首个开源版本，从私有项目中的 PDF→EPUB 工具链抽取、清理并打包：

### Added

- `pdfscan2epub` Python 包：公共 API `convert_pdf_to_epub` / `convert_from_chapters_json` /
  `convert_from_full_text`。
- `pdf2epub` 命令行：多引擎、页码范围、缓存目录、离线重建等参数。
- `pdf2epub-web` 本地 Web UI（Flask）：上传 → 后台转换 → 进度轮询 → 下载，
  支持引擎/OCR/LLM/页数限制/OXR 配置。
- 版面解析引擎：MinerU（默认，外部程序）、OXR HTTP API（可选）、VLM / Hybrid（可选）。
- 扫描版 OCR 兜底通道：RapidOCR（本地）、DeepSeek 视觉、HunyuanOCR。
- 块级重建：章节归组（目录页逻辑页码 / 模块号）、跨页段落合并、图注随图与回填、
  页眉页脚与页码剔除、中文排版、英文 OCR 粘连断词、大章自动拆分。
- EPUB3 组装：NCX + nav 两级目录、封面、书名页、图片/表格/引用/脚注/参考文献、
  DC 元数据与 CSS。
- 可选 LLM 精修（DeepSeek）：只修 OCR 错字/断行/标题层级，带幻觉过滤与章节级缓存。
- 全流程按书缓存（`PDF2EPUB_CACHE_DIR`），缓存失效自动重算。
- 文档：README、架构、选项全表、引擎安装、FAQ；测试 26 项；GitHub Actions CI。

### Changed

- 去除私有项目耦合：`doc_common` / `reference_parser` 不再依赖私有 `app.*` 包；
  所有路径改由 `paths.py` 与 `PDF2EPUB_CACHE_DIR` 提供；模块改为包内相对导入。
- 品牌与元数据去项目化：EPUB 默认作者留空，内部 `<title>` 改为通用值。
- 修复提取过程中发现的若干隐患：`--ocr-engine hunyuan` 的 mode 覆盖 bug、
  `llm_polish` 未定义 `glob`、`mineru_engine` 中的死代码块、导入期强制要求 DeepSeek Key。
- OXR 后端不再内置默认第三方端点：必须显式配置 `OXR_API_BASE`（避免误上传整本 PDF）。
- GROBID 地址支持 `GROBID_URL` 环境变量覆盖。
- MinerU 查找新增 `MINERU_EXE` / `MINERU_PYTHON` / PATH 支持；临时目录可用 `MINERU_TMP_DIR` 覆盖。

### Removed

- 私有项目的业务代码、测试数据、缓存、书籍文件与密钥（均不入库）。
- 手写坐标 OCR 重排等已弃用链路（仍保留 `paddlex_layout.py` 兼容旧参数）。
