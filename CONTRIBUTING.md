# 贡献指南

感谢你愿意改进 pdf-scan-to-epub！请先读完本页，能省很多来回。

## 开发环境

```bash
git clone https://github.com/etherealpsysimon-oss/pdf-scan-to-epub.git
cd pdf-scan-to-epub
python -m venv .venv
# Windows: .venv\Scripts\activate    Linux/macOS: source .venv/bin/activate
pip install -e ".[dev,ocr,web,llm]"
python -m pytest
```

- Python 3.10–3.12。
- 测试**不依赖** MinerU / OCR 模型 / 网络：文字版 E2E 测试用小 PDF 全链路跑通。
  涉及 MinerU 的代码改动请自行在本地用一本扫描书验证（`--max-pages 10` 快速试转）。
- 提交前请跑：`ruff check .` 与 `pytest`。

## 代码约定

- 本仓库是从长期真实使用中沉淀下来的 OCR/版面启发式代码库，**不做全局限风格改造**；
  ruff 只启用"一定是 bug"的规则（语法错误、未定义名等）。
- 新增启发式请附带：
  1. 注释说明**针对什么问题**（最好给出反例：什么书会错）；
  2. 最小可复现的测试或说明如何构造样例；
  3. 失败时**保守回退**（不产出半成品、不静默丢内容）。
- 不要在代码里写死个人路径、密钥、书名；一律走 `options` / 环境变量 / `paths.py`。
- 日志用 `print(f"  [阶段] ...")` 风格，中文可以。

## 提交 Issue

请尽量附上：

- 运行环境（OS、Python 版本、MinerU 版本 / 是否使用 OXR/VLM）；
- 完整运行命令和**最后 30 行日志**（MinerU 失败时尤其重要）；
- PDF 的结构特征（扫描/文字版、是否多栏、大概页数）。**不要上传有版权的书**；
  能用自制的样例 PDF 复现最好。

## 提交 Pull Request

1. Fork 并新建分支（`fix/...`、`feat/...`）；
2. 小而聚焦：一个 PR 只做一件事；
3. 说明改动解决了什么、如何验证、有无副作用；
4. 修改行为时同步更新 README / docs / CHANGELOG；
5. 新增依赖请说明许可证（本项目是 AGPL-3.0，需兼容）。

## 发布

PyPI / Release 流程见 [docs/PUBLISHING.md](docs/PUBLISHING.md)。

## 免责声明

本项目的目的是转换**你有权处理**的文档。请勿提交受版权保护的书籍内容、
扫描件或转换产物作为测试数据。
