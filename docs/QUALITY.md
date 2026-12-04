# 质量检查与基准

本项目不只"能转"，还要能**量化质量**。每次转换都会生成结构质量报告（sidecar JSON），
CI 还会用官方 EPUBCheck 做规范校验。

## 1. 转换质量报告（默认开启）

```bash
pdf2epub book.pdf -o book.epub
# → book.epub.report.json
```

自定义路径 / 关闭：

```bash
pdf2epub book.pdf -o book.epub --report my-report.json
pdf2epub book.pdf -o book.epub --no-report
```

报告结构（节选）：

```json
{
  "schema": 1,
  "status": "ok | warnings | errors",
  "version": "1.4.0",
  "source": {"pdf": "..."},
  "output": {"epub": "...", "size_bytes": 123456},
  "conversion": {"engine": "oxr", "scan_ratio": 1.0, "chapters": 12,
                 "elapsed_s": 83.2, "engine_fallback": false},
  "epub": {
    "ok": true,
    "chapters": 12,
    "toc_entries": 47,
    "images": 18,
    "text_chars": 234567,
    "empty_chapters": [],
    "missing_images": [],
    "duplicate_ids": []
  },
  "warnings": [], "errors": []
}
```

检查项：

- mimetype / container.xml / content.opf / spine / nav / NCX 是否齐全；
- manifest 文件是否存在、spine 引用是否有效；
- XHTML 内 id 是否重复、目录锚点是否可解析、图片引用是否缺失；
- 空章节、文本量、目录条目数、图片数、EPUB 体积；
- 转换引擎、扫描页占比、耗时、是否发生回退。

### strict 门禁

```bash
pdf2epub book.pdf -o book.epub --strict   # 报告有 warnings/errors 即判定失败（EPUB 保留）
```

适合批量任务 / CI：失败时退出码非 0，同时保留报告用于排查。

### Web UI

转换完成后，结果区会显示「质量报告：N 章 / M 目录项（K 条提示）」，
点击打开 `/api/report/<task_id>` 查看完整 JSON。

## 2. EPUBCheck 规范校验（CI）

CI 的 `epubcheck` job 使用官方 EPUBCheck 5.1.0 + Temurin Java 17 校验生成的 EPUB：

```bash
EPUBCHECK_JAR=/path/epubcheck.jar pytest -m epubcheck
```

本地没有 Java 时该组测试自动跳过。

## 3. 结构质量基准（benchmark）

```bash
# 合成语料（文字版 3 页）
python scripts/benchmark.py --synthetic --json benchmark.json

# 加扫描版（需要已配置 OXR 或本地 MinerU）
python scripts/benchmark.py --synthetic --include-scans

# 真实书目录 + EPUBCheck
python scripts/benchmark.py --books D:/books --out D:/out/bench \
    --epubcheck C:/tools/epubcheck-5.1.0/epubcheck.jar
```

输出每个文件的指标表：是否成功、章节/目录/图片/文本量、空章节、缺图、
warnings/errors、体积、耗时；扫描版会先检查引擎是否可用，不可用则跳过。

> 这是**结构质量**基准，不是 OCR 字符准确率（CER）基准。
> CER 需要带人工标注的扫描样本；建议内部用 5–10 本自有书建立基线：
> 记录 `text_chars / 章节数 / 空章数 / warnings` 与人工抽查结果，再比较 OXR / MinerU。

## 4. 已知边界

- 结构检查是"轻量自检"，不等价于 EPUBCheck 全部规则；
- 报告不判断内容语义正确性（如 OCR 错字），可配合 `--llm` 精修与人工抽查；
- EPUBCheck 只验证规范符合性，不评价排版美观程度。
