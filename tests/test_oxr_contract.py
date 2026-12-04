"""OXR 契约测试：用脱敏 fixture 验证 result 解析、块映射与缓存键。

不访问网络：``pages_to_blocks`` 是纯函数；缓存测试用本地临时文件。
"""

import json
import os
from pathlib import Path

import pytest

from pdfscan2epub import oxr_ocr
from pdfscan2epub.oxr_ocr import OxrError

FIXTURE = Path(__file__).parent / "fixtures" / "oxr_pages.json"


@pytest.fixture(scope="module")
def fixture():
    with open(FIXTURE, "r", encoding="utf-8") as f:
        return json.load(f)


def _stub_fetcher(page, idx, url):
    return {"filename": f"img_p{page}_{idx}.png", "path": f"/tmp/fake_{page}_{idx}.png"}


# ============================================================
# result → pages
# ============================================================

def test_extract_result_pages_standard(fixture):
    pages, markdown = oxr_ocr.extract_result_pages(fixture)
    assert isinstance(pages, list) and len(pages) == 2
    assert "契约" in markdown


def test_extract_result_pages_json_string(fixture):
    pages = fixture["outputs"]["json"]["pages"]
    result = {"outputs": {"json": json.dumps({"pages": pages})}}
    got, _ = oxr_ocr.extract_result_pages(result)
    assert len(got) == 2


def test_extract_result_pages_plain_pages(fixture):
    pages = fixture["outputs"]["json"]["pages"]
    got, _ = oxr_ocr.extract_result_pages({"pages": pages})
    assert len(got) == 2


def test_extract_result_pages_missing_raises():
    with pytest.raises(OxrError):
        oxr_ocr.extract_result_pages({"outputs": {}})


# ============================================================
# pages → blocks（纯映射）
# ============================================================

def test_pages_to_blocks_mapping(fixture):
    pages, _ = oxr_ocr.extract_result_pages(fixture)
    blocks = oxr_ocr.pages_to_blocks(pages, image_fetcher=_stub_fetcher, options={})
    types = [b["type"] for b in blocks]
    assert "h1" in types                       # 第1章
    assert "p" in types                        # 正文
    assert "image" in types                    # 图片块
    assert "table" in types                    # 表格块
    assert "footnote" in types                 # 脚注
    # 图注被绑定到图片 caption 上（不重复输出 figcaption 块）
    image = [b for b in blocks if b["type"] == "image"][0]
    assert image.get("caption") == "图1-1 示例图"
    # 跨页重复页眉 "学习目标" 被过滤
    assert all("学习目标" != b.get("text") for b in blocks)
    # 页码 "12" 被过滤
    assert all(b.get("text") != "12" for b in blocks)
    # 图片路径是 EPUB 内相对路径
    image = [b for b in blocks if b["type"] == "image"][0]
    assert image["src"].startswith("images/")


def test_pages_to_blocks_page_range(fixture):
    pages, _ = oxr_ocr.extract_result_pages(fixture)
    only_first = oxr_ocr.pages_to_blocks(pages, image_fetcher=_stub_fetcher,
                                         options={"max_pages": 1})
    texts = [b.get("text", "") for b in only_first]
    assert any("这是第一段正文" in t for t in texts)
    assert all("第二页正文" not in t for t in texts)


def test_pages_to_blocks_empty():
    assert oxr_ocr.pages_to_blocks([], options={}) == []


# ============================================================
# 标题级别 / 表格 / 图片地址启发式
# ============================================================

def test_title_heading_levels():
    assert oxr_ocr.title_heading_level("第1章 绪论") == "h1"
    assert oxr_ocr.title_heading_level("Chapter 2 Basics") == "h1"
    assert oxr_ocr.title_heading_level("1.2 研究现状") == "h2"
    assert oxr_ocr.title_heading_level("1.2.3 细节") == "h3"


def test_page_number_title():
    assert oxr_ocr.is_page_number_title("15")
    assert oxr_ocr.is_page_number_title("- 16 -")
    assert oxr_ocr.is_page_number_title("（17）")
    assert not oxr_ocr.is_page_number_title("第1章")


def test_html_table_to_markdown():
    md = oxr_ocr.html_table_to_markdown(
        "<table><tr><th>列A</th><th>列B</th></tr>"
        "<tr><td>1</td><td>2</td></tr></table>")
    assert "|" in md
    assert "列A" in md and "列B" in md


def test_parse_markdown_image_urls():
    assert oxr_ocr.parse_markdown_image_urls("![](http://x/y.png)") == ["http://x/y.png"]
    assert oxr_ocr.parse_markdown_image_urls("http://x/z.jpg") == ["http://x/z.jpg"]


# ============================================================
# 缓存键（缺页/大小/API base 变化 → 失效）
# ============================================================

pymupdf = pytest.importorskip("pymupdf", reason="需要生成测试 PDF")


def test_cache_load_and_invalidate(tmp_path):
    pdf = tmp_path / "cache.pdf"
    doc = pymupdf.open()
    doc.new_page()
    doc.save(str(pdf))
    doc.close()

    cache_dir = tmp_path / "oxr-cache"
    cache_dir.mkdir()
    cfg = {"api_base": "http://oxr.test/api/v1", "keep_header_footer": False}
    payload = {
        "cache_version": oxr_ocr._CACHE_VERSION,
        "source_size": os.path.getsize(pdf),
        "page_count": 1,
        "api_base": cfg["api_base"],
        "keep_header_footer": False,
        "pages": [{"page_num": 0, "page_size": {"w": 100, "h": 100}, "blocks": []}],
    }
    with open(cache_dir / "result.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)

    assert oxr_ocr._load_cached_result(str(cache_dir), str(pdf), cfg) is not None

    # API base 变化 → 失效
    assert oxr_ocr._load_cached_result(
        str(cache_dir), str(pdf),
        {"api_base": "http://other/api/v1", "keep_header_footer": False}) is None

    # 源文件大小变化 → 失效
    payload["source_size"] = 0
    with open(cache_dir / "result.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    assert oxr_ocr._load_cached_result(str(cache_dir), str(pdf), cfg) is None
