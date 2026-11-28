# 第三方依赖与许可证

本项目以 **AGPL-3.0-or-later** 发布。以下列出运行所依赖的第三方组件及其许可证
（以各项目官方发布为准；清单不构成法律意见）。

## 核心 Python 依赖

| 依赖 | 用途 | 许可证 |
|---|---|---|
| [PyMuPDF](https://github.com/pymupdf/PyMuPDF) | 文字层提取、书签/大纲、扫描判定 | **AGPL-3.0**（商业使用需其商业许可） |
| [EbookLib](https://github.com/aerkalov/ebooklib) | EPUB 组装 | **AGPL-3.0** |
| [pypdfium2](https://github.com/pypdfium2-team/pypdfium2) | PDF 渲染（封面/逐页/目录页） | Apache-2.0 / BSD-3-Clause（PDFium） |
| [pdfplumber](https://github.com/jsvine/pdfplumber) | 文本回退提取 | MIT |
| [lxml](https://lxml.de/) | XML 处理（EbookLib 依赖） | BSD-3-Clause |
| [numpy](https://numpy.org/) | 图像数组与版面计算 | BSD-3-Clause |
| [Pillow](https://python-pillow.org/) | 图像处理 | HPND（MIT 类） |
| [requests](https://requests.readthedocs.io/) | HTTP（OXR / GROBID） | Apache-2.0 |
| [python-dotenv](https://github.com/theskumar/python-dotenv) | 读取 `.env` | BSD-3-Clause |

## 可选依赖（按需安装）

| 依赖 | 用途 | 许可证 |
|---|---|---|
| [rapidocr-onnxruntime](https://github.com/RapidAI/RapidOCR) | 本地轻量 OCR | Apache-2.0 |
| [onnxruntime](https://github.com/microsoft/onnxruntime) | RapidOCR 推理后端 | MIT |
| [wordninja](https://github.com/keredson/wordninja) | 英文断词（词频表） | MIT（上游声明；词频数据来源见其仓库） |
| [Flask](https://flask.palletsprojects.com/) | Web UI | BSD-3-Clause |
| [openai](https://github.com/openai/openai-python) | DeepSeek / OpenAI 兼容 API 客户端 | Apache-2.0 |
| [paddlepaddle / paddlex / ultralytics](https://github.com/PaddlePaddle/PaddleX) | 已弃用的 PP-DocLayoutV3 版面路径 | Apache-2.0（PaddleX）/ **AGPL-3.0**（Ultralytics） |
| [torch](https://pytorch.org/) / [transformers](https://github.com/huggingface/transformers) | 本地 HunyuanOCR 权重推理 | BSD-3-Clause / Apache-2.0 |

## 外部程序 / 服务（不随本项目分发）

| 组件 | 形态 | 说明 |
|---|---|---|
| [MinerU](https://github.com/opendatalab/MinerU) | 命令行程序（用户自行安装） | 扫描版默认版面解析；许可证以你安装的版本为准（历史版本为 AGPL-3.0，较新版本采用 Apache-2.0 + 附加条款） |
| DeepSeek API | 远程服务 | LLM 精修 / 视觉 OCR / VLM 引擎，按服务条款计费 |
| OXR API | 远程服务（需显式配置） | 可选版面解析后端，数据会离开本机 |
| GROBID | 本地/远程服务 | 可选参考文献结构化增强 |
| HunyuanOCR | 模型权重 / 自建服务 | 可选视觉 OCR 通道 |

## 关于 AGPL 的重要说明

- 若你**分发**本项目或其修改版（包括作为网络服务提供），需按 AGPL-3.0 提供对应源代码。
- 若你需要闭源/商业分发，需要替换 PyMuPDF 与 EbookLib 等 AGPL 依赖并自行评估。
- 本仓库不包含任何第三方书籍、扫描件、模型权重或数据集。
