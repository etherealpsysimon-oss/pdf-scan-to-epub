# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 格式。

## [1.3.0] - 2026-12-04

### Added

- **Web UI 首页能力提示**：新增 `/api/capabilities`（doctor 子集，30s 缓存）；
  首页显示"文字版可用 / 扫描版将用 OXR 或 MinerU"；未配置扫描引擎时给出
  **推荐 OXR** 的提示、自动展开 OXR 配置栏并附获取文档链接。
- **轻量安装分层**：新增 `[textpdf]` extra（PyMuPDF）；**base 安装不再强制 PyMuPDF**，
  扫描版 OXR + 文字版基础（pdfplumber 回退）即可用——客户端更轻。
- **pypdfium2 扫描判定回退**：没有 PyMuPDF 时用 pypdfium2 做逐页文本层判定，
  扫描版不会被误判成文字版，OXR 主流程照常工作。
- CI 新增 `base-install` job：验证"无 PyMuPDF"的轻量安装下 CLI/doctor 正常、
  `_has_fitz is False`。
- 测试：Web API（health/capabilities/首页）、pypdfium2 扫描判定与回退。

### Changed

- 依赖分层：base = OXR 扫描 + 文字版基础；`[textpdf]` = PyMuPDF（书签/最佳文本层）；
  `dev` 包含 PyMuPDF，保证完整测试覆盖。
- 中英文 README 安装矩阵、Web UI 说明同步更新。

## [1.2.0] - 2026-12-04

### Added

- **OXR 快速配置引导**：`pdf2epub doctor` 在 OXR 未配置时直接打印复制即用的配置模板
  （PowerShell / bash / `.env` 三种写法 + 获取文档链接 + 隐私提示），并在 JSON 报告里
  提供 `engines.oxr.setup`，方便 Web/脚本复用。
- **英文 README**（`README.en.md`）与英文 PyPI 元数据：`pyproject.toml` 的 long description
  改用英文版（链接为绝对 URL），中文 README 保持为 GitHub 主页。
- **PyPI 发布流水线**：`.github/workflows/publish-pypi.yml`（手动触发，PyPI/TestPyPI
  Trusted Publishing / OIDC，无需把 Token 存进仓库）+ `docs/PUBLISHING.md` 一次性配置清单。
- 中文 README 增加产品定位说明（OXR 核心 / 轻量客户端）与英文版入口。

### Changed

- 产品叙述统一为 **OXR-first**：扫描版推荐 OXR（无本地算力、保留文本层），本地 MinerU 为可选离线回退。

## [1.1.1] - 2026-12-04

### Changed

- **产品定位明确：扫描版必须有文本层**（能选词/做笔记才有转换价值）。
  纯图片 EPUB 不做——没有文本层无法选词、搜索、标注；只想纯阅读直接看 PDF 即可。
- **无本地算力时优先推荐 OXR 远程路线**：README / FAQ / ENGINES / `.env.example` 的
  扫描版说明统一改为"OXR 推荐（保留文本层、无需本地模型/GPU）"，并补充
  [SoMark OXR 文档](https://docs.somark.cn/en/open-source-tools/oxr#oxr-free-api) 获取方式。
- `pdf2epub doctor`：OXR 未配置时给出推荐语与文档链接；`--probe` 现在会额外探测
  OXR 服务是否可达；能力面板把 OXR 标注为推荐路线。
- **扫描版预检提示**改为优先级顺序：1) OXR（推荐）2) 本地 MinerU 3) 远程 MinerU，
  并明确"扫描版输出必须有文本层"。

## [1.1.0] - 2026-12-04

### Added

- **`pdf2epub doctor` 环境自检**：一条命令判断本机能否跑这套工具——
  依赖是否齐全、内存/磁盘/GPU、MinerU 是否可用及版本、OXR / DeepSeek 是否已配置，
  并给出「文字版 / 扫描版本地 / 扫描版远程 / LLM 增强 / Web UI」的能力判定与安装建议。
  支持 `--json`（机器可读）与 `--probe`（额外探测 GROBID 网络）。
- **扫描版转换前置检查**：扫描版但未找到 MinerU 时，不再先跑一段再以"无结果"失败，
  而是立即给出可操作提示（安装 MinerU / `--mineru-api-url` / 改用 OXR / 运行 doctor）。
- 文档新增「先自检 / 是否需要 API / 最小安装」说明，明确：**基础转换不需要任何 AI API Key**；
  文字版 PDF 用基础安装即可，扫描版才需要 MinerU 或 OXR。

### Changed

- CLI 帮助与 README/FAQ/ENGINES 增加 `doctor` 用法与最小安装矩阵。

## [1.0.3] - 2026-12-04

### Fixed

- **文字版 PDF 不再默认启动版面引擎**：旧行为对 `use_ocr=False` 的文字版 PDF 也会先跑
  MinerU/OXR（MinerU 已安装时白等 10–30 分钟，且可能用 OCR 结果覆盖干净文本层）。
  现在文字版直接走书签/标题拆章 + 文本重排；需要引擎时显式 `--layout-engine` 即可。
- **同名标题重复锚点**：全书标题统一预分配唯一 `_anchor` id，修复同一章出现两个同名标题时
  XHTML 重复 `id`、目录跳转到错误位置的问题（EPUB/EPUBCheck 规范问题）。
- **EPUB 原子写入**：先写临时文件再 `os.replace`，转换中断不会留下损坏的 `.epub`，
  也不会破坏上一次的成品。
- **`--from-chapters-json` / `--from-full-text`**：兼容带 BOM 的 UTF-8（Windows 记事本保存的
  JSON）；失败时不再打印"输出:"，并给出明确错误信息与退出码。
- **`--pages` 与 `--max-pages` 同时使用**：现在直接报参数错误（此前语义混乱）。
- **MinerU 子进程超时保护**：默认 3600s 硬超时（`--mineru-timeout` / `MINERU_TIMEOUT` 可调），
  超时终止子进程并报错，避免转换无限挂起。
- `CONTRIBUTING.md` 的克隆地址占位符修正。

### Added

- CLI `--mineru-timeout`；CI 增加 Windows job、sdist/wheel 构建与安装 smoke、pytest 覆盖率报告。
- `dev` extras 增加 `pytest-cov` / `build` / `twine`。
- 测试：BOM JSON、CLI 失败不打印输出路径、页参数冲突、重复标题锚点唯一性、
  文字版 PDF 不调用版面引擎、版本号与 `pyproject.toml` 同步。

## [1.0.2] - 2026-11-29

### Fixed

- **目录父子重复项**：章没有节标题时，不再输出「父 `Section` + 同名子 `Link`」——
  每章在 `nav.xhtml` / `toc.ncx` 中只出现一次。
- **目录漏掉 `h3` 节**：章内更深层的 `h2`/`h3`/`h4` 都收为节（最多两级），
  之前只收 `h2`，大量真实小节进不了目录。
- **目录标题噪声**：统一规范化标题（行尾页码/点线/“（续）”/章号与章名粘连/OCR 残片），
  过滤图/表题注（`图4.1 …`）、教材盒状标题（`学习目标`/`本章小结`/`关键术语`/
  `思考题`/`推荐阅读`…）、超长句、书名页/目录页标题；同父重复标题与父子同名去重。
- **目录条目爆炸**：清洗后 >250 条自动 strict 收窄（保留全部章、节只留编号型），
  收窄后仍 >400 条再降级为章级目录（chapters-only），避免长书目录上千条。

### Changed

- 新增 `pdfscan2epub/epub_toc.py`：目录清洗/重建共用模块（纯标准库；`normalize_title` /
  `is_noise_title` / `tree_from_headings` / `clean_tree` / `render_nav_xhtml` /
  `render_ncx` / `to_ebooklib_toc` / `validate_tree` / `stats`）。`epub_builder.build_epub`
  的目录构建改用它，`build_epub` 公共 API 与 CLI 参数不变。
- 新增测试：`tests/test_epub_toc.py`（清洗/渲染/ebooklib 转换单元测试）与
  `tests/test_epub_builder_toc.py`（真实组装 EPUB 后校验 nav/ncx：章只出现一次、
  `h3` 节、图注/盒状标题过滤、锚点全部可解析、>250 条目 strict 收窄）。
- 文档同步：README 目录策略与项目结构、FAQ「目录跳不到小节？」、ARCHITECTURE 模块职责。
- 版本号升至 `1.0.2`（`pyproject.toml` 与 `pdfscan2epub.__version__` 同步）。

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
