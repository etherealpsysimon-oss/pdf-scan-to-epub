# 常见问题（FAQ）

## 安装 / 环境

**Q：`pdf2epub` 命令找不到？**
用 `pip install -e ".[ocr,web,llm]"` 安装后命令在 venv 的 `Scripts`（Windows）或 `bin`
（Linux/macOS）里。也可以直接用 `python -m pdfscan2epub`。

**Q：我的电脑能跑 MinerU 吗？需要 GPU 吗？**
先运行 `pdf2epub doctor`：它会检查内存/磁盘/GPU、MinerU 是否已装及版本，并给出结论。
MinerU `pipeline` 后端约 4GB 内存可跑，**CPU 也能用**（较慢，整本 10–30 分钟）；GPU 是可选的加速项。
没有本地算力时**推荐扫描版走 OXR**：保留文本层、质量高、无需本地模型/GPU
（配置 `OXR_API_BASE`，获取方式见 [SoMark OXR 文档](https://docs.somark.cn/en/open-source-tools/oxr#oxr-free-api)；
注意整本 PDF 会离开本机）。

**Q：必须提供 AI 大模型 API Key 吗？**
**不需要**。默认转换不调用任何大模型：文字版走原生文本，扫描版走本地 MinerU 或 OXR 解析服务。
只有可选增强需要：`--llm` / `--ocr-engine deepseek` / `--layout-engine vlm|hybrid` 需要
`DEEPSEEK_API_KEY`；`--layout-engine oxr` 需要 `OXR_API_BASE`（不是 LLM Key）；
`--ocr-engine hunyuan` 需要自建服务/本地权重。

**Q：有没有轻量版？**
有：**基础安装就是轻量版**（`pip install -e .`，不含 PyMuPDF/模型/GPU/API）——
支持 OXR 扫描 + 文字版基础（pdfplumber 回退）。
文字版想要书签/更好的文本层，再加 `[textpdf]`（PyMuPDF）。
扫描版没有"纯图片轻量版"：**EPUB 必须有文本层**（能选词/做笔记才有转换价值），
所以只支持 **OXR 远程**（无本地算力时推荐）或 **本地 MinerU** 两种文本层引擎；
只想纯阅读的话直接看 PDF 即可，无需转换。

**Q：必须装 MinerU 吗？**
不一定。**没有本地算力/不想装 MinerU 时，推荐配置 OXR_API_BASE 走远程解析**（保留文本层）。
本地 MinerU 适合有算力、希望离线/免费/可缓存的场景；它也是 OXR 未配置或失败时的回退。
文字版 PDF 两者都不需要。

**Q：默认到底用哪个引擎？**
未传 `--layout-engine` 时自适应：**配置了 `OXR_API_BASE` → OXR 优先（准确但慢，失败回退 MinerU）；
没配置 → 本地 MinerU（快、离线）**。可用 `PDF2EPUB_LAYOUT_ENGINE` 固定默认值，或
`--layout-engine mineru` / `--layout-engine oxr` 显式指定。详见 [ENGINES.md](ENGINES.md)。

**Q：MinerU 装在哪里？**
推荐独立 venv，然后 `MINERU_VENV=...` 指过去；或把 `mineru` 加进 PATH。
详见 [ENGINES.md](ENGINES.md)。

**Q：Python 3.13/3.14 可以吗？**
目前验证到 3.10–3.12。更高版本多数依赖有轮子，但未系统验证；遇到问题建议用 3.12。

## 转换失败 / 质量

**Q：扫描版转换直接失败，日志只有一句 "MinerU 提取失败"？**
往上翻日志看 `[MinerU]` 的最后几行输出（子进程最后的输出会被打印）。常见原因：

1. MinerU 没装好或版本不匹配（`mineru --help` 是否认 `-p/-o/-b/-m/-l/-f/-t`）；
2. 模型没下载完（首次运行需要联网）；
3. 内存/显存不足（换 `pipeline` 后端或 `--mineru-device cpu`）；
4. Windows 临时路径过长（设 `MINERU_TMP_DIR=D:\mt`）。

**Q：能先试几页吗？**
`--max-pages 20`（或 `--pages 0-19`）只处理前 20 页，适合先验证效果再跑整本。

**Q：为什么目录跳不到小节？**
正常输出应有两级目录（章 → 节），节用 `文件#锚点` 定位。目录会做清洗：图/表题注、
`学习目标`/`本章小结` 等教材盒状标题、超长句、书名页/目录页标题等噪声不会进目录；
清洗后条目 >250 时自动 strict 收窄为「章 + 编号节」（>400 条再降级为章级），
所以长书目录可能只显示章和编号小节。若某本书没有可靠标题，目录会退化为章级。
可以检查中间结果 `<缓存>/ocr/<书名>.chapters.json` 的标题层级是否合理。

**Q：图注跑到别处 / 图片丢失？**
MinerU 路径默认开启"图注回填"（`mineru_recover_captions=True`）；对少数书可尝试
`mineru_cross_spread=True`（跨页横幅书）。如果某页仍然错，属于版面解析误差，
可只对问题页重跑并人工修正中间 JSON。

**Q：中文数字/标点被吃掉？**
先确认 EPUB 阅读器字体包含 CJK；再检查中间 JSON 是否正常。必要时开 `--llm` 精修。

## 性能 / 缓存

**Q：第一次跑一本书多久？**
普通 8 核/16GB 无 GPU：MinerU 10–30 分钟；`--llm` 再加 20–40 分钟。第二本书开始
MinerU 模型已缓存，会快一些。

**Q：缓存占空间大吗？**
MinerU 原始输出可能几百 MB/本。缓存目录见 `PDF2EPUB_CACHE_DIR`；直接删目录即可清理，
不影响已导出的 EPUB。

**Q：重复导出会重跑吗？**
不会。OCR/版面/精修结果都按书缓存；改元数据、改排版、`--from-chapters-json` 都是秒级。

**Q：Web UI 进度条不动？**
进度来自 MinerU 的逐页输出，首次运行/长书名/模型加载阶段可能长时间停在同一个阶段。
任务在后台仍然继续；也可刷新页面或直接看终端日志。

## LLM

**Q：`--llm` 报 "未配置 DEEPSEEK_API_KEY"？**
把 Key 写入环境变量或 `.env`（见 [.env.example](../.env.example)）。支持
`DEEPSEEK_API_KEY_2/_3...` 多 Key 并发轮转。

**Q：`--llm` 会不会改写正文？**
不会。提示词明确要求"只修 OCR 错字、断行、标题层级，不改写、不删减、不翻译"，
并过滤疑似幻觉段落；解析失败/异常的章节保留未精修结果。

**Q：报"输出被截断"？**
该块输出撞到 `max_tokens` 上限。调高 `PDF2EPUB_LLM_MAX_TOKENS_CAP`（需模型支持），
或减小 `llm_polish` 的分块大小。

## 其它

**Q：Windows 控制台中文乱码？**
文件都是 UTF-8；`chcp 65001` 后重试。PowerShell 里也可 `$OutputEncoding` 设为 UTF-8。

**Q：能商用/闭源使用吗？**
本项目是 AGPL-3.0。若要闭源分发，需要替换 AGPL 依赖（PyMuPDF、EbookLib）并遵循各自许可证，
详见 README 的许可证章节。

**Q：能批量转换多本吗？**
可以，参考 `examples/batch_convert.py`，循环调用 `convert_pdf_to_epub` 即可；
注意 MinerU 本身较吃资源，建议串行或限制并发。
