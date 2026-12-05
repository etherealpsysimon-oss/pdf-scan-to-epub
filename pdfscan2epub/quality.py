"""EPUB 质量检查与转换报告（纯标准库）。

每次转换完成后生成 sidecar 报告（默认 ``<out>.epub.report.json``），包含：

* 转换元信息：引擎、扫描页占比、耗时、是否回退；
* EPUB 结构检查：mimetype/OPF/spine/nav/NCX 是否齐全、manifest 引用是否存在、
  TOC 锚点是否可解析、图片引用是否缺失、XHTML 内 id 是否重复、空章节；
* warnings / errors 分级，供 CLI ``--strict`` 与 Web UI 展示。

本模块不依赖 Java/EPUBCheck；真正的规范校验（EPUBCheck）仍建议在 CI 中跑。
"""

from __future__ import annotations

import json
import os
import posixpath
import time
import urllib.parse
import zipfile
from xml.etree import ElementTree as ET

NS = {
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
    "xhtml": "http://www.w3.org/1999/xhtml",
    "container": "urn:oasis:names:tc:opendocument:xmlns:container",
    "ncx": "http://www.daisy.org/z3986/2005/ncx/",
}
REPORT_SUFFIX = ".report.json"


def _app_version() -> str:
    try:
        from . import __version__
        return __version__
    except Exception:  # noqa: BLE001
        return "unknown"


def _read_xml(zf: zipfile.ZipFile, name: str):
    return ET.fromstring(zf.read(name))


def _resolve(base_file: str, href: str) -> str:
    """把 OPF/NAV 里的相对 href 解析为 zip 内路径（去掉 #锚点/URL 解码）。"""
    href = urllib.parse.unquote(href.split("#", 1)[0])
    base_dir = posixpath.dirname(base_file)
    return posixpath.normpath(posixpath.join(base_dir, href)).lstrip("/")


def _text_of(el) -> str:
    return "".join(el.itertext()).strip()


def inspect_epub(epub_path: str) -> dict:
    """检查 EPUB 结构与内容质量，返回可 JSON 序列化的结果。"""
    result = {
        "path": os.path.abspath(epub_path),
        "size_bytes": os.path.getsize(epub_path) if os.path.exists(epub_path) else 0,
        "ok": False,
        "errors": [],
        "warnings": [],
        "opf_path": "",
        "xhtml_files": 0,
        "chapters": 0,
        "empty_chapters": [],
        "text_chars": 0,
        "toc_entries": 0,
        "images": 0,
        "missing_images": [],
        "duplicate_ids": [],
        "spine_items": 0,
        "toc_titles": [],
    }
    if not os.path.exists(epub_path):
        result["errors"].append("EPUB 文件不存在")
        return result

    try:
        zf = zipfile.ZipFile(epub_path)
    except Exception as exc:  # noqa: BLE001
        result["errors"].append(f"无法打开 EPUB(zip)：{exc}")
        return result

    with zf:
        names = zf.namelist()
        nameset = set(names)
        # 1) mimetype 规范
        if not names or names[0] != "mimetype":
            result["errors"].append("mimetype 不是 zip 的第一个条目")
        if "mimetype" in nameset:
            info = zf.getinfo("mimetype")
            if info.compress_type != zipfile.ZIP_STORED:
                result["warnings"].append("mimetype 被压缩（规范要求不压缩）")
            try:
                if zf.read("mimetype") != b"application/epub+zip":
                    result["errors"].append("mimetype 内容不是 application/epub+zip")
            except Exception:  # noqa: BLE001
                pass
        # 2) container.xml → OPF
        opf_path = ""
        try:
            container = _read_xml(zf, "META-INF/container.xml")
            rootfile = container.find(".//container:rootfile", NS)
            if rootfile is not None:
                opf_path = rootfile.get("full-path", "")
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"container.xml 缺失或无法解析：{exc}")
        if not opf_path:
            candidates = [n for n in names if n.endswith(".opf")]
            opf_path = candidates[0] if candidates else ""
        if not opf_path or opf_path not in nameset:
            result["errors"].append("找不到 content.opf")
            return result
        result["opf_path"] = opf_path

        manifest = {}      # id -> {href, media_type, properties}
        spine_ids = []
        try:
            opf = _read_xml(zf, opf_path)
            for item in opf.findall(".//opf:manifest/opf:item", NS):
                iid = item.get("id", "")
                if not iid:
                    continue
                if iid in manifest:
                    result["errors"].append(f"manifest 存在重复 id：{iid}")
                manifest[iid] = {
                    "href": item.get("href", ""),
                    "media_type": item.get("media-type", ""),
                    "properties": item.get("properties", ""),
                }
            for ref in opf.findall(".//opf:spine/opf:itemref", NS):
                idref = ref.get("idref", "")
                spine_ids.append(idref)
                if idref not in manifest:
                    result["errors"].append(f"spine 引用了不存在的 manifest id：{idref}")
            meta_title = opf.find(".//opf:metadata/dc:title", NS)
            if meta_title is None or not _text_of(meta_title):
                result["warnings"].append("缺少 DC title")
            meta_lang = opf.find(".//opf:metadata/dc:language", NS)
            if meta_lang is None or not _text_of(meta_lang):
                result["warnings"].append("缺少 DC language")
        except Exception as exc:  # noqa: BLE001
            result["errors"].append(f"content.opf 解析失败：{exc}")
            return result
        result["spine_items"] = len(spine_ids)

        # 3) manifest 文件是否存在 + 图片统计
        opf_dir = posixpath.dirname(opf_path)
        for iid, item in manifest.items():
            href = item["href"]
            if not href:
                result["errors"].append(f"manifest 条目 {iid} 缺少 href")
                continue
            target = posixpath.normpath(posixpath.join(opf_dir, urllib.parse.unquote(href)))
            if target not in nameset:
                result["errors"].append(f"manifest 文件不存在：{href}")
            if item["media_type"].startswith("image/"):
                result["images"] += 1

        # 4) XHTML 检查（id 唯一 / 空章节 / 图片引用 / 文本字数）
        xhtml_items = [(iid, item) for iid, item in manifest.items()
                       if item["media_type"] in ("application/xhtml+xml", "text/html")]
        result["xhtml_files"] = len(xhtml_items)
        all_ids_global = set()
        for iid, item in xhtml_items:
            path = posixpath.normpath(posixpath.join(opf_dir, urllib.parse.unquote(item["href"])))
            if path not in nameset:
                continue
            try:
                root = _read_xml(zf, path)
            except Exception as exc:  # noqa: BLE001
                result["errors"].append(f"XHTML 解析失败 {item['href']}：{exc}")
                continue
            text = _text_of(root)
            result["text_chars"] += len(text)
            basename = posixpath.basename(path)
            is_chapter = ("chap_" in basename) or (basename.startswith("chapter"))
            if is_chapter:
                result["chapters"] += 1
                if len(text) < 20:
                    result["empty_chapters"].append(item["href"])
            ids = [el.get("id") for el in root.iter() if el.get("id")]
            dup = len(ids) - len(set(ids))
            if dup:
                result["duplicate_ids"].append(item["href"])
                result["errors"].append(f"{item['href']} 内存在重复 id（{dup} 个）")
            # 图片引用
            for img in root.iter():
                tag = img.tag.split("}")[-1]
                if tag != "img":
                    continue
                src = img.get("src", "")
                if not src or src.startswith(("http://", "https://", "data:")):
                    continue
                img_target = posixpath.normpath(
                    posixpath.join(posixpath.dirname(path), urllib.parse.unquote(src)))
                if img_target not in nameset:
                    result["missing_images"].append(item["href"])
                    result["warnings"].append(f"{item['href']} 引用的图片不存在：{src}")

        # 5) nav 目录：条目数 + 目标文件/锚点可解析
        nav_href = ""
        for item in manifest.values():
            if "nav" in (item.get("properties") or "").split():
                nav_href = item["href"]
                break
        if not nav_href:
            result["warnings"].append("manifest 中未找到 nav 文档")
        else:
            nav_path = posixpath.normpath(posixpath.join(opf_dir, urllib.parse.unquote(nav_href)))
            if nav_path not in nameset:
                result["errors"].append(f"nav 文档不存在：{nav_href}")
            else:
                try:
                    nav_root = _read_xml(zf, nav_path)
                    anchors = list(nav_root.iter("{http://www.w3.org/1999/xhtml}a"))
                    result["toc_entries"] = len(anchors)
                    result["toc_titles"] = [
                        _text_of(a) for a in anchors if _text_of(a)
                    ][:500]
                    for a in anchors:
                        href = a.get("href", "")
                        if not href:
                            result["warnings"].append("目录中存在空 href")
                            continue
                        target_path = _resolve(nav_path, href)
                        if target_path not in nameset:
                            result["errors"].append(f"目录链接目标不存在：{href}")
                            continue
                        if "#" in href:
                            anchor = href.split("#", 1)[1]
                            try:
                                target_root = _read_xml(zf, target_path)
                                target_ids = {el.get("id") for el in target_root.iter() if el.get("id")}
                                if anchor and anchor not in target_ids:
                                    result["warnings"].append(
                                        f"目录锚点无法解析：{href}")
                            except Exception:  # noqa: BLE001
                                pass
                except Exception as exc:  # noqa: BLE001
                    result["errors"].append(f"nav.xhtml 解析失败：{exc}")

        # 6) NCX（EPUB2 兼容层）存在性
        if not any(n.endswith(".ncx") for n in nameset):
            result["warnings"].append("缺少 toc.ncx（EPUB2 兼容）")

    result["ok"] = not result["errors"]
    return result


def build_conversion_report(pdf_path: str, epub_path: str, conversion: dict = None) -> dict:
    """合并转换元信息与 EPUB 检查结果，生成报告 dict。"""
    inspection = inspect_epub(epub_path)
    conv = dict(conversion or {})
    errors = list(inspection["errors"])
    warnings = list(inspection["warnings"])
    if not inspection["ok"] and not errors:
        warnings.append("EPUB 结构检查未通过")
    return {
        "schema": 1,
        "generator": "pdf-scan-to-epub",
        "version": _app_version(),
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "source": {"pdf": os.path.abspath(pdf_path)},
        "output": {"epub": os.path.abspath(epub_path),
                   "size_bytes": inspection["size_bytes"]},
        "conversion": conv,
        "epub": inspection,
        "status": ("errors" if errors else ("warnings" if warnings else "ok")),
        "errors": errors,
        "warnings": warnings,
    }


def report_path_for(epub_path: str) -> str:
    return epub_path + REPORT_SUFFIX


def write_report(path: str, report: dict) -> str:
    """原子写报告 JSON，返回路径。"""
    os.makedirs(os.path.dirname(os.path.abspath(path)) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return path


def format_summary(report: dict, path: str = "") -> str:
    """CLI 一行/多行摘要。"""
    ep = report.get("epub") or {}
    conv = report.get("conversion") or {}
    lines = [
        f"  [质量报告] 状态={report.get('status')}  章节={ep.get('chapters', 0)}"
        f"  目录={ep.get('toc_entries', 0)}  图片={ep.get('images', 0)}"
        f"  文本={ep.get('text_chars', 0)} 字" +
        (f"  耗时={conv.get('elapsed_s')}s" if conv.get("elapsed_s") is not None else ""),
    ]
    if report.get("errors"):
        lines.append("    错误：" + "；".join(report["errors"][:3]))
    if report.get("warnings"):
        lines.append("    提示：" + "；".join(report["warnings"][:3]))
    if path:
        lines.append(f"    报告文件：{path}")
    return "\n".join(lines)
