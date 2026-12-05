# pdf-scan-to-epub

[![CI](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/actions/workflows/ci.yml/badge.svg)](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/actions/workflows/ci.yml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/blob/main/LICENSE)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.11%20%7C%203.12-blue.svg)](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/blob/main/pyproject.toml)

Turn **scanned or text-layer PDFs** into well-structured **EPUB3** — with a real text layer
(selectable, searchable, annotatable), proper chapter structure, two-level table of contents,
figure/caption binding, tables, footnotes and references.

**Positioning: OXR-first, lightweight client.** Scanned books are parsed by an OXR HTTP service
(no local GPU or multi-GB models required; text layer preserved). Local [MinerU](https://github.com/opendatalab/MinerU)
is supported as an optional offline fallback. Text-layer PDFs are converted natively without any engine.

> **Not an image-only PDF reflow tool.** If you just want to *read* a PDF, read the PDF.
> EPUB conversion is for a real text layer — selecting words, searching, highlighting and notes.

> **Copyright**: only convert documents you have the right to process. This repository ships no books.

## Why it is different

- **Text-layer output, not screenshots**: OXR/MinerU give typed layout blocks (title/paragraph/image/
  caption/table/footnote); the local pipeline rebuilds reading order and Chinese typography before EPUB assembly.
- **OXR-first and light**: configure `OXR_API_BASE`, no local GPU/models needed; MinerU optional offline fallback.
- **Two-level TOC**: NCX + EPUB3 nav; chapters → sections with real anchors.
- **Figure captions stay with figures**, cross-page paragraphs merged, headers/footers/page numbers removed.
- **Cache-first**: OCR/layout/LLM results are cached per book; re-exporting is seconds.
- **Optional LLM polish**: DeepSeek fixes OCR typos/line breaks only — no rewriting, with per-chapter cache.
- **Three ways to use**: `pdf2epub` CLI, `pdf2epub-web` local Web UI, Python API.

## Quick start

```bash
git clone https://github.com/etherealpsysimon-oss/pdf-scan-to-epub.git
cd pdf-scan-to-epub
python -m venv .venv
# Windows: .venv\Scripts\activate    Linux/macOS: source .venv/bin/activate
pip install -e ".[textpdf,ocr,web,llm]"

# 1) Check what this machine can do (recommended first step)
pdf2epub doctor

# 2) Text-layer PDFs: no engine, no API needed
pdf2epub book.pdf -o book.epub

# 3) Scanned PDFs, no local GPU (recommended): use OXR
#    Get a free API or self-host it: https://docs.somark.cn/en/open-source-tools/oxr#oxr-free-api
export OXR_API_BASE="https://<your-oxr-service>/api/v1"   # Windows: $env:OXR_API_BASE="..."
export OXR_API_KEY="dummy"
pdf2epub scan.pdf -o scan.epub        # OXR is preferred automatically, falls back to MinerU

# 4) Inspect the auto-saved chapter archive and rebuild in seconds (no re-OCR)
pdf2epub inspect "<cache>/ocr/scan.pdf.chapters.json"
pdf2epub --from-chapters-json "<cache>/ocr/scan.pdf.chapters.json" -o scan-rebuilt.epub
```

Local MinerU (optional offline fallback):

```bash
python -m venv D:/tools/mineru-venv
D:/tools/mineru-venv/Scripts/pip install -U "mineru[core]"
set MINERU_VENV=D:/tools/mineru-venv     # Linux/macOS: export MINERU_VENV=...
```

## Do I need an AI API key?

**No.** Default conversion uses no LLM and needs no AI API key:
text PDFs use their native text layer; scanned PDFs use OXR (a parsing service, not an LLM) or local MinerU.

Optional enhancements only:

| Feature | Needs |
|---|---|
| `--llm` proofreading (typos/line breaks) | `DEEPSEEK_API_KEY` |
| `--ocr-engine deepseek`, `--layout-engine vlm/hybrid` | `DEEPSEEK_API_KEY` |
| `--layout-engine oxr` (recommended for scans without local compute) | `OXR_API_BASE` (whole PDF is uploaded; check the service's privacy terms) |

## Minimal / lightweight install

The **base install is intentionally light**: it excludes PyMuPDF and all OCR/model runtimes.
Scanned PDFs via OXR work with the base install; text-layer PDFs work through a pdfplumber fallback.
Add `[textpdf]` (PyMuPDF) for the best text-layer quality (bookmarks/outline).

| Goal | Install |
|---|---|
| Scanned PDFs via OXR + basic text PDFs | `pip install -e .` — no models, no GPU, no API |
| Best text-layer PDF support (bookmarks) | `pip install -e ".[textpdf]"` — PyMuPDF |
| Scanned PDFs locally (offline) | install MinerU separately + `MINERU_VENV` |
| Web UI (with capability banner / OXR setup hint) | `pip install -e ".[web]"` |
| Local OCR helpers (metadata/TOC/captions) | `pip install -e ".[ocr]"` |

## Quality report & strict gate

Every conversion writes a structural quality report to `<output>.epub.report.json`
(OPF/spine/nav, TOC anchors, image references, duplicate ids, empty chapters, plus engine /
scan ratio / elapsed time). The CLI prints a summary and the Web UI links the full report.

```bash
pdf2epub book.pdf -o book.epub                    # writes book.epub.report.json
pdf2epub book.pdf -o book.epub --strict           # fail when warnings/errors exist (EPUB kept)
pdf2epub book.pdf -o book.epub --no-report        # disable the report
python scripts/benchmark.py --synthetic           # structural benchmark (see docs/QUALITY.md)
```

CI also runs the official EPUBCheck on generated EPUBs (`pytest -m epubcheck` in a Java job).

## Documentation

- [Options reference](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/blob/main/docs/OPTIONS.md)
- [Quality report / EPUBCheck / benchmark](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/blob/main/docs/QUALITY.md)
- [Engines (OXR / MinerU / VLM)](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/blob/main/docs/ENGINES.md)
- [Architecture](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/blob/main/docs/ARCHITECTURE.md)
- [FAQ](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/blob/main/docs/FAQ.md)
- 中文说明：[README.md](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/blob/main/README.md)

## License

AGPL-3.0-or-later. PyMuPDF and EbookLib are AGPL-3.0; see
[THIRD_PARTY_LICENSES.md](https://github.com/etherealpsysimon-oss/pdf-scan-to-epub/blob/main/THIRD_PARTY_LICENSES.md).
MinerU is an external tool installed by the user and follows its own license.
