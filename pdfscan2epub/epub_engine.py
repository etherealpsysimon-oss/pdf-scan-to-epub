"""
epub_engine.py — 扫描版/文字版书籍文本的“版面重建”引擎（版面重建核心）。

目标：把 OCR / PDF 提取出来的“行式”文本重建为可读的书籍结构：
  分页哨兵清理 → 页眉页脚/页码去除 → 段落重排（行合并）→ 标题层级检测
  → 列表/脚注/图注识别 → 输出结构块（block）供 EPUB 组装器使用。

设计借鉴（详见 EPUB_UPGRADE.md）：
- pdf-craft（oomol-lab/pdf-craft，MIT）：首行缩进判断中文段落边界、TOC 页检测剔除、
  跨页段落合并、规则 + 可选 LLM 的标题分析。
- porfanid/pdf2epub：AI 版面检测（本模块提供可选的 LLM 精修入口，见 llm_polish.py）。
- pdf2epub-paddle：坐标级版面分析（本模块支持“富文本模式”：每行带 x0/y0/x1/y1 坐标）。

两种输入模式：
1. 文本模式（text mode）：输入为纯文本（OCR 缓存 *.full.txt 或章节 dict 的 text），
   无坐标，靠行长度/标点/重复度等启发式重建。
2. 富文本模式（rich mode）：输入为每页的行记录 [{t,x0,y0,x1,y1}, ...]，
   靠坐标做分栏、首行缩进、页眉页脚区域剔除、字号高度（盒高）判标题。

输出：结构化块列表，每块为 dict：
  {"type": "h1"|"h2"|"h3"|"p"|"list"|"footnote"|"figcaption", "text": str}
  （list 块 text 为多行，每行一个列表项，组装器负责 <li>）
"""

import os
import re
import json
import sys
import time
import difflib
from collections import Counter

# 纯函数：章节块切分 / 章节标题清理（从 doc_common 复用，重导出以保持既有调用方不变）
from .doc_common import split_blocks_into_chapters, clean_chapter_title as _clean_chapter_title

# ============================================================
# 常量与模式
# ============================================================

# 页面哨兵（pdf_processor._ocr_full_book 的输出分隔）
_PAGE_SENTINEL_RE = re.compile(r'^=+PAGE:(\d+)=+\s*$', re.MULTILINE)

# 中文句子结束标点（段落结束的强信号）
_CN_SENT_END = '。！？…'
# 中文行尾标点（绝不在句中行尾出现 → 行尾出现即段落结束）
_CN_HARD_END = '。！？；'
# 软结束（可出现在句中）
_CN_SOFT_END = '，、：；""''（）《》〈〉【】“”‘’'

# 部分标题（最高层）：第X部分 / 第X编 / 第X部 / 第X卷 / 第X篇 / Part X / Unit X
_PART_RE = re.compile(
    r'^\s*(?:第\s*[零一二三四五六七八九十百千两\d]+\s*(?:部分|[编部卷篇])'
    r'|Part\s+[IVXLCDM\d]+'
    r'|Unit\s+\d+'
    r')(?=\s|$|[:：])', re.IGNORECASE)
# 章标题：第X章 / Chapter X
_CHAP_RE = re.compile(
    r'^\s*(?:第\s*[零一二三四五六七八九十百千两\d]+\s*章'
    r'|Chapter\s+(?:\d+|[IVXLCDM]+|One|Two|Three|Four|Five|Six|Seven|Eight|Nine|Ten|'
    r'Twenty|Thirty|Forty|Fifty|Sixty|Seventy|Eighty|Ninety|Hundred)'
    r')(?=\s|$|[:：])', re.IGNORECASE)
# 前后辅文章节标题（无编号版块，与“部分”同级）：后记/致谢/历史年表/参考数据/尾注等
_BACKMATTER_RE = re.compile(
    r'^\s*(后记|致谢|历史年表|参考数据|参考文献|尾注|附录|索引|跋|序|译者序|作者序|著者序|前言|引言|目录|扉页)\s*$')

# 历史年表时间行（“135亿年”“600万年”“5000年”），不含“前”字（正文“7万年前”不匹配）
_TIMELINE_TIME_RE = re.compile(r'^\s*\d+(?:\.\d+)?\s*[亿万千]?年\s*$')
# 参考文献条目行：编号 +（可选空格）+ 英文（“1 Ann…”“2Robin…”），
# 也兼容“16 1.J.N.Thorpe”（作者名首字母 I 被 OCR 误识别成 1 的“数字.字母”形态），
# 区别于列表“1. 标题”。
_REF_ENTRY_RE = re.compile(r'^\s*\d{1,3}\s*(?:[A-Za-z]|\d+\.\s*[A-Za-z])')

# 节标题：第X节 / Section X / 数字编号（1.2 1.2.3 1、一、）
# 中文序号（一、）作标题要求：短且不含句中标点（避免把“四、六年级学生…”正文当标题）；
# 数字编号要求：编号后是分隔符且标题不以量词/时间词开头（“1.6亿年前”不是标题）；
# “数字.”标题要求短且无标点（避免把“1.基本上，生物学…”正文编号列表当标题）
_H2_RE = re.compile(
    r'^\s*(?:第\s*[零一二三四五六七八九十百\d]+\s*节\s*[:：]?'
    r'|Section\s+\d+'
    r'|[一二三四五六七八九十]{1,3}\s*[、．.]\s*[^\s，、；：。！？]{1,14}$'
    r'|\d+(?:\.\d+){1,3}\s*(?![\d亿万千年月日%％])\S{1,20}$'
    r'|\d+\s*[、．.]\s*(?!\d)[^\s，、；：。！？]{1,15}$)')
# 小节标题（弱）：数字.数字 或 数字. 开头（排除“1.6亿年前”类）
_H3_RE = re.compile(r'^\s*\d+(?:\.\d+)+\s*(?![\d亿万千年月日%％])\S{1,40}$')

# 列表项：1. 1、 （1） ① • · ▪ ✓ √ -
_LIST_RE = re.compile(
    r'^\s*(?:[（(【]\s*\d+\s*[）)】]|[①②③④⑤⑥⑦⑧⑨⑩⑪⑫]'
    r'|\d+\s*[、．.)）]|[-•·▪√✓*＊])\s*\S')
# 数字编号行（学习目标/目录条目等“连续编号”的成员）
_NUM_LINE_RE = re.compile(r'^\s*(?:\d+\s*[、．.)）]|[（(【]\s*\d+\s*[）)】])')
_CN_NUM_LINE_RE = re.compile(r'^\s*[一二三四五六七八九十]{1,3}\s*[、．.]')
# 脚注：行首 * 或 ＊（无后续空格数字）或“注：”
_FOOTNOTE_RE = re.compile(r'^\s*(?:[＊*]\s*(?:[A-Za-z0-9《〈“]|[\u4e00-\u9fff])|注\s*[:：]|Notes?\s*[:：])')
# 图/表/地图注：图3-1 / 表2-1 / 地图2 / Figure 3.1 / “图25 商业化养鸡场…”
_FIGCAP_RE = re.compile(r'^\s*(?:图|地图|表|Figure|Table|Fig\.?)\s*\d+[^\n]{0,120}$')

# 疑似目录/版权页等前置垃圾行（目录行特征：短行 + 行尾页码或“……”）
_TOC_LINE_RE = re.compile(r'(?:\.{2,}|\s+\d{1,3}\s*$|\.{1,3}\d{1,3}$)')

# 中文字符
_CJK_RE = re.compile(r'[\u4e00-\u9fff\u3400-\u4dbf\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]')
# 数字页码（可带装饰符）： 123 / ·123· / -123- / 第 123 页
_PAGENO_RE = re.compile(r'^\s*[·•\-—|]?\s*\d{1,4}\s*[·•\-—|]?\s*$')

# 疑似“学习指路标/学习检查站/复习题/本章小结”等反复出现的版块小标题（盒状组件标记）
_BOX_HEADINGS = ('学习指路标', '学习检查站', '本章小结', '学习目标', '本章目标', '复习与思考',
                 '要点回顾', '关键术语', '复习题', '本章复习', '实践应用', '案例研究',
                 '本章提纲', '本章概览', '本章内容', 'Contents', '目录')

# 页眉中常出现的“编/篇”结构前缀（页码粘连在页眉上，如 “70第二编生命的开始”）
_RUNNING_HEAD_HINT = re.compile(r'(第\s*[零一二三四五六七八九十\d]+\s*[编篇]|第\s*[零一二三四五六七八九十百\d]+\s*章)')


# ============================================================
# 基础工具
# ============================================================

def _norm_header(text: str) -> str:
    """页眉归一化：去所有空白并转小写（OCR 对同一页眉每页识别有细微差异）。"""
    return re.sub(r'\s+', '', text or "").lower()


def _norm(s: str) -> str:
    """规范化单行：合并空白（含全角空格），去除行首行尾装饰空白。"""
    if not s:
        return ""
    s = s.replace("\r", " ")
    s = re.sub(r'[ \t\u3000\ufeff]+', '', s) if _CJK_RE.search(s) else re.sub(r'[ \t\u3000\ufeff]+', ' ', s)
    return s.strip()


def _cjk_ratio(s: str) -> float:
    if not s:
        return 0.0
    cjk = len(_CJK_RE.findall(s))
    return cjk / max(len(s), 1)


_LATIN_RE = re.compile(r'[A-Za-z0-9]')

# 英文粘连修复：OCR 常把英文单词间的空格丢掉（BigBang、Homosapiens）。
# 1) 大小写边界拆分大写开头词连写：BigBang → Big Bang，OxfordUniversityPress → Oxford University Press
# 2) 已知“Homo + 种名”组合（人属）：Homosapiens → Homo sapiens（避免误拆 Homogeneous 等）
_ENGLISH_COMPOUND_RE = re.compile(r'([A-Z][a-z]+)(?=[A-Z][a-z])')
_HOMO_COMPOUNDS = {
    "homosapiens": "Homo sapiens",
    "homoerectus": "Homo erectus",
    "homoneanderthalensis": "Homo neanderthalensis",
    "homosoloensis": "Homo soloensis",
    "homofloresiensis": "Homo floresiensis",
    "homodenisova": "Homo denisova",
    "homorudolfensis": "Homo rudolfensis",
    "homoergaster": "Homo ergaster",
}
# 全小写粘连（OCR 丢失空格且无大小写边界，需词表）：ethnicfood → ethnic food
_LOWERCASE_COMPOUNDS = {
    "ethnicfood": "ethnic food",
}
# 历史年表时间轴刻度词（“现在/未来/过去”），是时间轴末尾的时间刻度（不是节标题）
_TIME_AXIS_WORDS = {"现在", "未来", "过去"}


def _is_timeline_time(t: str) -> bool:
    """判断是否为历史年表的时间行：数字时间（“135亿年”“600万年”）或中文时间词（“现在/未来”）。"""
    s = (t or "").strip()
    return bool(_TIMELINE_TIME_RE.match(s)) or s in _TIME_AXIS_WORDS


_wordninja = None
_wordninja_tried = False


def _get_wordninja():
    """懒加载 wordninja（可选依赖：pip 安装或经 ``WORDNINJA_SRC`` 指定源码目录）。

    词频数据随 wordninja 发布；若 pip 安装的版本无法加载词频，可把仓库源码目录
    （含 ``wordninja/`` 子目录与 ``wordninja_words.txt.gz``）通过环境变量
    ``WORDNINJA_SRC`` 指给本函数。
    """
    global _wordninja, _wordninja_tried
    if not _wordninja_tried:
        _wordninja_tried = True
        _env_src = os.environ.get("WORDNINJA_SRC", "").strip()
        _wn_candidates = [_env_src] if _env_src else []
        try:
            import wordninja
            wordninja.split("test")  # 触发词频数据加载
            _wordninja = wordninja
        except ImportError:
            for _wn_dir in _wn_candidates:
                try:
                    if os.path.isdir(_wn_dir) and _wn_dir not in sys.path:
                        sys.path.insert(0, _wn_dir)
                    import wordninja
                    wordninja.split("test")
                    _wordninja = wordninja
                    break
                except Exception:
                    continue
            else:
                _wordninja = False
        except Exception:
            _wordninja = False
    return _wordninja


def _fix_english_spacing(text: str) -> str:
    """恢复 OCR 粘连的英文单词边界（仅作用于英文串，不影响中文）。"""
    if not text:
        return text
    # 已知 Homo 种名组合（精确、大小写不敏感）
    for k, v in _HOMO_COMPOUNDS.items():
        text = re.sub(re.escape(k), v, text, flags=re.IGNORECASE)
    # 已知全小写粘连词组
    for k, v in _LOWERCASE_COMPOUNDS.items():
        text = re.sub(re.escape(k), v, text, flags=re.IGNORECASE)
    # 大写开头词连写拆分（BigBang → Big Bang）
    text = _ENGLISH_COMPOUND_RE.sub(r'\1 ', text)
    # 小写+大写边界（ofHumankind → of Humankind、HumanBrain → Human Brain）
    text = re.sub(r'([a-z])([A-Z])', r'\1 \2', text)
    # 数字+字母边界（2Robin → 2 Robin）
    text = re.sub(r'(\d)([A-Za-z])', r'\1 \2', text)
    # wordninja 词频分词（可选）：处理规则拆不掉的小写+小写/字母+数字粘连
    # （如 Relationsin → Relations in、Anthropology32 → Anthropology 32）
    wn = _get_wordninja()
    if wn:
        def _wn_split(m):
            w = m.group(0)
            if len(w) >= 8:
                parts = wn.split(w)
                return " ".join(parts)
            return w
        # 对连续英文串（≥8 字符，含字母，可夹数字）分词（Relationsin → Relations in、Anthropology32 → Anthropology 32）
        text = re.sub(r'[A-Za-z][A-Za-z0-9]{7,}', _wn_split, text)
    return text


def _smart_join(text: str) -> str:
    """中英混排文本的空格处理：只在拉丁字母/数字之间保留单空格，
    CJK 之间、CJK-拉丁之间删除空白。

    参考版排版如“经过所谓的“大爆炸”（Big Bang）之后”：英文单词间有空隙，
    但英文与中文之间无空隙。OCR 行内已保留英文空格，此处只做规范化、不误删；
    同时修复 OCR 粘连的英文单词边界（BigBang → Big Bang）。
    """
    text = _fix_english_spacing(text)
    s = re.sub(r'\s+', ' ', text or '').strip()
    out = []
    n = len(s)
    for i, ch in enumerate(s):
        if ch == ' ':
            if i > 0 and i + 1 < n and _LATIN_RE.match(s[i - 1]) and _LATIN_RE.match(s[i + 1]):
                out.append(' ')
        else:
            out.append(ch)
    return ''.join(out)


def _strip_page_number(text: str) -> str:
    """去掉行首粘连的页码（如 “70第二编生命的开始” → “第二编生命的开始”）。"""
    t = text.strip()
    m = re.match(r'^(\d{1,4})\s*([\u4e00-\u9fffA-Za-z].*)$', t)
    if m:
        return m.group(2)
    return t


def _norm_for_dedup(s: str) -> str:
    """用于页眉重复检测的归一化：去页码、去空白、去末尾页码。"""
    s = _norm(s)
    s = re.sub(r'\d+', '', s)
    s = re.sub(r'[·•\-—|]', '', s)
    return s


# ============================================================
# 1. 分页与行结构
# ============================================================

def split_pages(text: str) -> list:
    """把带 ===PAGE:n=== 哨兵的整本 OCR 文本切成 [(page_no, [line, ...]), ...]。

    无哨兵时视为单页（page_no=0）。
    """
    if not text:
        return []
    parts = _PAGE_SENTINEL_RE.split(text)
    # parts: [pre, n, body, n, body, ...]
    pages = []
    if parts and parts[0].strip():
        pages.append((0, parts[0]))
    for i in range(1, len(parts) - 1, 2):
        try:
            n = int(parts[i])
        except ValueError:
            n = 0
        pages.append((n, parts[i + 1]))
    return pages


def page_to_lines(page_text: str) -> list:
    """页面文本 → 非空规范化行列表。"""
    out = []
    for ln in page_text.split("\n"):
        ln = _norm(ln)
        if ln:
            out.append(ln)
    return out


# ============================================================
# 2. 页眉页脚 / 页码 检测与剔除
# ============================================================

def find_running_headers(pages, min_ratio: float = 0.22, max_candidates: int = 6):
    """检测跨页重复出现的页眉行（含“第X章标题”“第X编标题”）。

    依据：同一页的**首行**（页码剥离后）在多页重复出现 → 页眉。
    返回去重后的页眉规范化文本集合。
    """
    first_lines = []
    for _pn, body in pages:
        lines = page_to_lines(body)
        if not lines:
            continue
        first_lines.append(_norm_for_dedup(lines[0]))
    if not first_lines:
        return set()
    cnt = Counter(first_lines)
    total = len(first_lines)
    out = set()
    for line, c in cnt.most_common(max_candidates):
        if not line or len(line) < 2:
            continue
        if c / total >= min_ratio:
            out.add(line)
    return out


_SYMBOL_JUNK_RE = re.compile(r'[☆★□■◇◆○●◎△▲※〓【】]')
_SYMBOL_RUN_RE = re.compile(r'[\s☆★□■◇◆○●◎△▲※]{1,10}\d{0,4}')


def _clean_symbol_junk(line: str) -> str:
    """清理 OCR 常见的装饰符号垃圾（如 “☆☆□4000”“用☆☆□”）。"""
    if not _SYMBOL_JUNK_RE.search(line):
        return line
    # 先删符号串 + 邻接数字（如 “☆☆□4000”）
    line = _SYMBOL_RUN_RE.sub('', line)
    return line.strip()


def strip_page_furniture(pages, running_headers, drop_box_heads: bool = True):
    """剔除页眉页脚、页码、反复出现的版块小标题行。

    每页：去掉顶部与 running_headers 匹配的行（可连续多行）；
    去掉纯页码行（任何位置）；去掉重复出现的盒状版块小标题行。
    返回 [(page_no, [lines])]。
    """
    out = []
    for pn, body in pages:
        lines = page_to_lines(body)
        # 顶部连续页眉
        while lines:
            if _norm_for_dedup(lines[0]) in running_headers or _PAGENO_RE.match(lines[0]):
                lines.pop(0)
            else:
                break
        # 底部页脚（纯页码 / 装饰页码）
        while lines and _PAGENO_RE.match(lines[-1]):
            lines.pop()
        # 中段清理
        cleaned = []
        for ln in lines:
            if _PAGENO_RE.match(ln):
                continue
            if drop_box_heads and ln in _BOX_HEADINGS:
                continue
            if len(ln) <= 2 and re.fullmatch(r'[第章节部篇卷一二三四五六七八九十0-9]', ln):
                continue  # OCR 碎片行（如“章”“第”）
            ln = _clean_symbol_junk(ln)
            if not ln:
                continue
            cleaned.append(ln)
        out.append((pn, cleaned))
    return out


# ============================================================
# 2.5 章节开头目录（TOC）垃圾剔除
# ============================================================

def strip_leading_toc_lines(pages, min_run: int = 8, short_max: int = 22) -> list:
    """丢弃章节开头粘连的目录页/前置页行。

    OCR 拆章时，目录页（“第X章”标题 + 各节标题 + 短描述）常被粘进章节开头。
    特征：章节开头连续大量短行（≤ short_max 字），且整体无正文长行。
    仅处理第一个页面块；命中时丢弃到第一处正文长行。
    """
    if not pages:
        return pages
    pn, lines = pages[0]
    if len(lines) < min_run:
        return pages
    # 找第一处“正文长行”（≥ 28 字）
    first_long = None
    for i, ln in enumerate(lines):
        if len(ln) >= 28:
            first_long = i
            break
    window = lines[:first_long] if first_long is not None else lines
    if len(window) < min_run:
        return pages
    # 窗口内不得含句子结束标点结尾的行（正文特征），且短行占比高
    hard_end = sum(1 for ln in window if ln[-1] in _CN_HARD_END)
    short = sum(1 for ln in window if len(ln) <= short_max)
    if short / len(window) >= 0.6 and hard_end <= 2:
        pages[0] = (pn, lines[first_long:] if first_long is not None else [])
        print(f"  [EPUB] 剔除章节开头目录粘连 {len(window)} 行")
    return pages


# ============================================================
# 2.6 整页目录/前置页剔除
# ============================================================

def _is_toc_page(lines: list, short_max: int = 24) -> bool:
    """判断整页是否像目录页/本章提纲页。

    特征：短行占比高、行尾页码多、含“目录/本章提纲/Contents”标记、
    句末标点少、长行少。
    """
    if len(lines) < 8:
        return False
    n = len(lines)
    short = sum(1 for ln in lines if len(ln) <= short_max)
    if short / n < 0.6:
        return False
    long_lines = sum(1 for ln in lines if len(ln) >= 28)
    if long_lines / n > 0.25:
        return False
    digit_end = sum(1 for ln in lines if re.search(r'\d{1,3}$', ln))
    sent_end = sum(1 for ln in lines if ln[-1] in _CN_HARD_END)
    has_marker = any(('目录' in ln or '本章提纲' in ln or '本章概览' in ln
                      or ln.lower() in ('contents', 'table of contents'))
                     for ln in lines[:8])
    chap_marker = sum(1 for ln in lines
                      if re.match(r'^\s*第\s*[零一二三四五六七八九十百\d]+\s*[章节篇编]', ln))
    return (digit_end / n >= 0.3 or has_marker or chap_marker >= 3) and sent_end / n <= 0.15


def drop_toc_pages(pages: list) -> list:
    """整页剔除目录页/本章提纲页（OCR 拆章时常把目录页粘进章节）。"""
    out = []
    dropped = 0
    for pn, lines in pages:
        if not lines:
            continue
        if _is_toc_page(lines):
            dropped += 1
            continue
        out.append((pn, lines))
    if dropped:
        print(f"  [EPUB] 剔除目录/提纲页 {dropped} 页")
    return out


# ============================================================
# 3. 段落重排（文本模式）
# ============================================================

def _is_heading_line(line: str) -> str:
    """判断行是否为标题。返回 'h1'(部分) / 'h2'(章) / 'h3'(节) 或 ''。"""
    if not line or len(line) > 60:
        return ""
    # 大编号（>30）的“数字.”行是正文条目（如法典条文“197.使某人…”），不是标题
    m = re.match(r'^(\d{2,})\s*[、．.]', line)
    if m and int(m.group(1)) > 30:
        return ""
    # 部分（最高层）→ h1；前后辅文版块 → h1；章 → h2；节 → h3
    if _PART_RE.match(line):
        return 'h1'
    if _BACKMATTER_RE.match(line):
        return 'h1'
    if _CHAP_RE.match(line):
        return 'h2'
    if _H2_RE.match(line):
        return 'h3'
    if _H3_RE.match(line):
        return 'h3'
    return ""


def _is_list_line(line: str) -> bool:
    # 排除纯分隔符行（“* * *”“***”“- - -”等场景分隔符，不应作列表项）
    if re.fullmatch(r'\s*[*＊\-—·•]{2,}\s*(?:[·•]\s*)?\s*', line):
        return False
    # 排除“1.2）后来成了…”“1.9）。这项发现…”这类小数编号开头的正文/图注续行
    # （数字 + 小数点 + 数字 + 右括号是全角引文续行特征，不是列表项）
    if re.match(r'^\s*\d+(?:\.\d+)+[）)]', line):
        return False
    return bool(_LIST_RE.match(line)) and len(line) <= 80


def _is_divider_line(line: str) -> bool:
    """场景分隔符（“* * *”“***”“· · ·”）：参考版渲染为居中的“* * *”。"""
    s = re.sub(r'\s+', '', line)
    return bool(re.fullmatch(r'[*＊\-—·•]{2,}', s))


def _is_section_candidate(t: str) -> bool:
    """判断短行是否可能是节标题。

    允许行尾问号/省略号（“和平还是战争？”“用一种间谍卫星的高度……”）、
    引号/书名号（““思考”的代价”）；排除句中标点（逗号/顿号/句号/分号/冒号，
    这些是正文句子特征）。
    """
    if not (2 <= len(t) <= 15):
        return False
    if _cjk_ratio(t) <= 0.5:
        return False
    body = t.rstrip('？?…')
    if not body:
        return False
    return not re.search(r'[，、。；：]', body)


def _is_footnote_line(line: str) -> bool:
    return bool(_FOOTNOTE_RE.match(line)) and len(line) <= 120


def _is_figcap_line(line: str) -> bool:
    return bool(_FIGCAP_RE.match(line)) and len(line) <= 60


def reflow_page_lines(lines: list, typical_len: int = 40, heading_hint: set = None) -> list:
    """把单页的行列表重排为块列表（文本模式）。

    规则（针对中文书）：
    - 列表项行连续出现 → 合并为一个 list 块
    - 脚注/图注 → 独立块
    - 标题行 → 独立块（h1/h2/h3）
    - 其余为正文行：按“行尾标点 + 行长度 + 下行特征”决定是否续行成段
    """
    heading_hint = heading_hint or set()
    blocks = []
    para = []

    def flush_para():
        nonlocal para
        if para:
            text = "".join(para)
            text = _smart_join(text)
            if text:
                blocks.append({"type": "p", "text": text})
            para = []

    i = 0
    n = len(lines)
    while i < n:
        ln = lines[i]
        if not ln:
            i += 1
            continue

        # 列表
        if _is_list_line(ln):
            flush_para()
            items = [ln]
            j = i + 1
            while j < n and (_is_list_line(lines[j]) or (lines[j] and len(lines[j]) < typical_len * 0.55)):
                # 允许列表项换行续行（短续行并入上一项）
                if _is_list_line(lines[j]):
                    items.append(lines[j])
                else:
                    items[-1] = items[-1] + lines[j]
                j += 1
            blocks.append({"type": "list", "text": "\n".join(items)})
            i = j
            continue

        # 脚注 / 图注
        if _is_footnote_line(ln):
            flush_para()
            blocks.append({"type": "footnote", "text": ln})
            i += 1
            continue
        if _is_figcap_line(ln):
            flush_para()
            blocks.append({"type": "figcaption", "text": ln})
            i += 1
            continue

        # 标题
        hlevel = _is_heading_line(ln)
        if hlevel:
            flush_para()
            blocks.append({"type": hlevel, "text": ln})
            i += 1
            continue

        # 正文行 → 段落合并
        if para:
            prev = para[-1]
            prev_end = prev[-1] if prev else ""
            # 段落结束条件：前行以句子结束标点（。！？；）结尾
            # 但“双短行”（前行短 + 本行短）视为同段续行（如标题续行、列表续行）
            this_short = len(ln) <= typical_len * 0.55
            prev_short = len(prev) <= typical_len * 0.55
            if prev_end in _CN_HARD_END and not (this_short and prev_short):
                flush_para()
            elif prev_end in _CN_SENT_END and this_short and len(ln) >= 6:
                # 前行以句子结束标点结尾 + 本行短（可能是下一段首行被 OCR 截短）
                flush_para()
        para.append(ln)
        i += 1

    flush_para()
    return blocks


def merge_across_pages(page_blocks: list, typical_len: int = 40) -> list:
    """跨页合并：前一页最后一块是正文 p、后一页开头是正文 p（可被图片/图注隔开）且
    前页末行不以句子结束标点结尾 → 两段拼为一段，图片块移到合并段之后。

    修复“跨页句子被页首插图从中间劈开”的问题（如：上页尾“……继续制”，
    下页首是整幅图 + 图注，正文续行“新的汽车，继续写出新的年度报表。”）。
    """
    out = []
    for blocks in page_blocks:
        if not blocks:
            continue
        if out and out[-1]["type"] == "p":
            prev_tail = out[-1]["text"][-1]
            if prev_tail not in _CN_HARD_END:
                # 找 blocks 开头第一个正文段（跳过开头的 image/figcaption）
                idx = 0
                while idx < len(blocks) and blocks[idx].get("type") in ("image", "figcaption"):
                    idx += 1
                if idx < len(blocks) and blocks[idx].get("type") == "p":
                    joined = _smart_join(out[-1]["text"] + " " + blocks[idx]["text"])
                    out[-1]["text"] = joined
                    # 被跳过的图片/图注移到合并段之后，再继续剩余块
                    out.extend(blocks[:idx])
                    blocks = blocks[idx + 1:]
        out.extend(blocks)
    return out


def _typical_line_len(lines) -> int:
    """取正文行典型长度（中位数，忽略过短/过长行）。"""
    lens = [len(l) for l in lines if len(l) >= 14]
    if not lens:
        return 40
    lens.sort()
    return lens[len(lens) // 2]


# ============================================================
# 4. 富文本模式（带坐标）
# ============================================================

def _col_gap_bounds(items, page_w: float, page_h: float):
    """用**纵向空白带**检测栏位（模仿 ABBYY 的版面判断，替代脆弱的 x 中心聚类）。

    - 只统计**下半区**（y≥0.45·page_h）的正文长行：顶部整宽导语/居中标题会横跨中缝
      把空白带填满，排除它们才能看到真正的栏间空隙。
    - 对每列的 x 覆盖做墨密度直方图，找出**低墨密度的竖直带**（栏间空隙）作为栏界。
    - 返回栏界列表（页内 x 坐标）或 []（没检出清晰分栏，交由调用方回退）。
    """
    if page_w <= 0:
        return []
    body = [it for it in items
            if (it["x1"] - it["x0"]) > 0 and it["y0"] >= page_h * 0.45]
    if len(body) < 6:
        body = [it for it in items if (it["x1"] - it["x0"]) > 0]
    nb = 100
    prof = [0.0] * nb
    for it in body:
        a = int(it["x0"] / page_w * nb)
        b = int(max(it["x1"], it["x0"] + 1) / page_w * nb)
        for k in range(max(0, a), min(nb, b + 1)):
            prof[k] += 1.0
    mx = max(prof) or 1.0
    low = [k for k, v in enumerate(prof) if v < mx * 0.12]
    if not low:
        return []
    gaps = []
    s = prev = low[0]
    for k in low[1:]:
        if k - prev > 2:
            gaps.append((s, prev))
            s = k
        prev = k
    gaps.append((s, prev))
    bounds = []
    for a, b in gaps:
        ca, cb = a / nb, (b + 1) / nb
        if ca > 0.06 and cb < 0.94 and (cb - ca) >= 0.035:
            bounds.append(((a + b + 1) / 2.0) / nb * page_w)
    return bounds


def _col_bounds_from_paras(paras, page_w, page_h):
    """用 360 paragraph 区域推导栏界（替代脆弱的 OCR 行 x 中心聚类）。

    360 的 paragraph 是整块正文段落（比单行 OCR 框更整、更稳），其 x 分布能
    干净地反映分栏结构。做法：
    - 排除整宽段落（w≥62% 页宽，通栏导语/引文会横跨中缝）；
    - 对其余段落按 x 中心聚类（栏间空隙 > 12% 页宽）；
    - 至少聚出 2 栏才返回，否则返回 (None, 0, []) 交由调用方回退现有聚类。

    返回 (cols, ncols, bounds)：cols 为各栏段落 x 中心列表（供图归栏的 col_centers）。
    """
    if page_w <= 0 or not paras:
        return None, 0, []
    body = [p for p in paras
            if (p["x1"] - p["x0"]) > 0
            and (p["x1"] - p["x0"]) < page_w * 0.62]
    if len(body) < 2:
        return None, 0, []
    # 用**原始段落中心**（不去重）：去重会把同栏多个段落坍缩成一个中心，
    # 导致“每栏段落数”误判（右栏 3 段同中心 → 只剩 1 个值）而漏检栏界。
    centers = sorted((p["x0"] + (p["x1"] - p["x0"]) / 2) for p in body)
    cols = []
    cur = [centers[0]]
    for c in centers[1:]:
        if c - cur[-1] > page_w * 0.12:
            cols.append(cur)
            cur = [c]
        else:
            cur.append(c)
    cols.append(cur)
    cols.sort(key=lambda col: col[0])
    if len(cols) < 2:
        return None, 0, []
    # 每栏都须有实质段落数，避免单个离群段落造出假栏
    if min(len(c) for c in cols) < 2:
        return None, 0, []
    bounds = [(a[-1] + b[0]) / 2 for a, b in zip(cols, cols[1:])]
    return cols, len(cols), bounds


def _reflow_page_with_callouts(lines, images, running_headers, titles, paras,
                               boxes, page_h, page_w, _reflow):
    """把页内彩色"答疑/探究"框内容与框外正文分开重排。

    框通常位于页首/页尾（整版彩色区域），若与正文一起按栏流读取会互相交织。
    这里把行/图按是否落在框内分到两组：框内容重排后作为连贯的提示框块（保留
    其标题层级与段落），框外正文独立重排；输出顺序=框内容 + 框外正文（框在前，
    内容随原书框位）。
    """
    # 框取最大覆盖的那一个（同一页一般只有一个整版提示框）
    if not boxes:
        return None
    b = max(boxes, key=lambda bx: (bx.get("y1", 0) - bx.get("y0", 0))
            * (bx.get("x1", 0) - bx.get("x0", 0)))
    bx0, by0 = float(b.get("x0", 0)), float(b.get("y0", 0))
    bx1, by1 = float(b.get("x1", 0)), float(b.get("y1", 0))

    def _inside(it):
        cx = (it["x0"] + it["x1"]) / 2
        cy = (it["y0"] + it["y1"]) / 2
        return bx0 - 30 <= cx <= bx1 + 30 and by0 - 30 <= cy <= by1 + 30

    box_lines = [ln for ln in lines if _inside(ln)]
    body_lines = [ln for ln in lines if not _inside(ln)]
    if not box_lines:
        return None
    box_imgs = [im for im in (images or []) if _inside(im)]
    body_imgs = [im for im in (images or []) if not _inside(im)]
    # 框内标题区/段落区亦只取落在框内的
    box_titles = [r for r in (titles or []) if _inside(r)]
    box_paras = [r for r in (paras or []) if _inside(r)]
    body_titles = [r for r in (titles or []) if not _inside(r)]
    body_paras = [r for r in (paras or []) if not _inside(r)]

    box_blocks = _reflow(box_lines, box_imgs, box_titles, box_paras)
    body_blocks = _reflow(body_lines, body_imgs, body_titles, body_paras)
    if not box_blocks:
        return None
    # 框内容标记为提示框，正文块照常
    for _bl in box_blocks:
        _bl["_callout"] = True
    return box_blocks + body_blocks


def reflow_rich_page(lines, page_h: float = 0.0, page_w: float = 0.0,
                     images: list = None, running_headers: set = None,
                     titles: list = None, paras: list = None,
                     boxes: list = None) -> list:
    """富文本模式重排一页。

    lines: [{t, x0, y0, x1, y1}, ...]（坐标为渲染像素）
    images: 可选，插图区域 [{"x0","y0","x1","y1"}]，按 y 位置插入文字流
    running_headers: 可选，跨页重复页眉文本集（顶部区域匹配即剔除，含长行页眉）
    titles: 可选，360LayoutAnalysis 的标题区域 [{"label","x0","y0","x1","y1"}]，
            落在其内的行按 label 对应的标题层级输出（doc_title→h2，
            headline/paragraph_title→h3，subhead→h4）。据此覆盖"居中+高度"启发式，更强。
    paras: 可选，360LayoutAnalysis 的正文段落区域 [{"x0","y0","x1","y1","order"}]，
            用于推导栏界（cols/ncols/bounds），比 OCR 行中心聚类更稳；缺省回退聚类。
    boxes: 可选，页面整版彩色"答疑/探究"框 [{"x0","y0","x1","y1"}]。
            框内内容（文字+嵌图）与框外正文分开重排：框内容作为一段连贯的
            "提示框"块输出，避免与下方正文交织（如"大脑如何工作"框）。
    依据：
    - y 在顶部 6% / 底部 6% 的短行 → 页眉页脚，剔除
    - 按 x 中心分栏（栏间空隙 > 12% 页宽）→ 左→右栏读取顺序
    - 首行缩进（x0 - 栏左边界 > 2 字宽）→ 新段落
    - 行盒高（y1-y0）> 1.3×中位盒高 → 标题候选（结合文本模式模式匹配）
    """
    running_headers = running_headers or set()
    if not lines:        return []

    # 页面含整版彩色"答疑/探究"框：把框内行/图与框外分开，各自重排，框内容前置。
    # 防止框内文字与下方正文被当成同一栏流交织（如"大脑如何工作"框）。
    if boxes:
        try:
            return _reflow_page_with_callouts(
                lines, images=images or [], running_headers=running_headers,
                titles=titles or [], paras=paras or [], boxes=boxes,
                page_h=page_h, page_w=page_w,
                _reflow=lambda ln, imgs, ttl, prs: reflow_rich_page(
                    ln, page_h=page_h, page_w=page_w, images=imgs,
                    running_headers=running_headers, titles=ttl, paras=prs))
        except Exception:
            pass  # 隔离失败回退正常重排
    items = []
    # 插图/表格/公式区域内的文字行不再输出为正文（图内文字：地图标注/泥板/公式）。
    # 注意：跳过判断放在主循环里做（标题行不跳过——图注辅助区域可能覆盖部分页标题）。
    img_boxes = [(float(img["x0"]), float(img["y0"]), float(img["x1"]), float(img["y1"]))
                 for img in (images or [])]
    # 360 标题区（写在标题判别前，供覆盖居中/高度启发式）。
    # 注意：label 是 _360_TO_LABEL 映射后的**管线标签**（doc_title/headline/
    # paragraph_title/subhead），不是 360 原生类别名（chapter title/section title…）。
    _TITLE_LVL = {"doc_title": "h2", "headline": "h3", "paragraph_title": "h3",
                  "subhead": "h4"}
    _title_regions = [(float(r["x0"]), float(r["y0"]), float(r["x1"]), float(r["y1"]),
                       _TITLE_LVL.get(r.get("label", ""), ""))
                      for r in (titles or []) if r.get("label") in _TITLE_LVL]


    def _title_level_for(it):
        if not _title_regions:
            return ""
        cx = (it["x0"] + it["x1"]) / 2
        cy = (it["y0"] + it["y1"]) / 2
        for tx0, ty0, tx1, ty1, lvl in _title_regions:
            if tx0 <= cx <= tx1 and ty0 <= cy <= ty1:
                return lvl
        return ""

    for rec in lines:
        t = (rec.get("t") or "").strip()
        if not t:
            continue
        try:
            x0, y0, x1, y1 = float(rec["x0"]), float(rec["y0"]), float(rec["x1"]), float(rec["y1"])
        except (KeyError, TypeError, ValueError):
            x0 = y0 = 0.0
            x1 = y1 = 0.0
        items.append({"t": t, "x0": x0, "y0": y0, "x1": x1, "y1": y1})
    # 插图作为“伪行”参与排序，遇之 flush 段落并输出 image 块
    for img in (images or []):
        try:
            ix0 = float(img.get("x0", 0)); iy0 = float(img.get("y0", 0))
            ix1 = float(img.get("x1", 0)); iy1 = float(img.get("y1", 0))
        except (TypeError, ValueError):
            continue
        # 排序 y 用区域中心（图注辅助区域顶到页首时会越过上方标题）
        # 整份区域字典（order/_fig/_cap/kind 等）透传到 image 块供后处理使用
        _im_meta = dict(img)
        _im_meta.setdefault("x0", ix0)
        _im_meta.setdefault("y0", iy0)
        _im_meta.setdefault("x1", ix1)
        _im_meta.setdefault("y1", iy1)
        items.append({"t": "", "x0": ix0, "y0": (iy0 + iy1) / 2,
                      "x1": ix1, "y1": iy1, "image": _im_meta})

    if not items:
        return []

    # 页尺寸：优先调用方传入；否则由内容推断（无坐标时走文本启发式）
    if page_h <= 0 or page_w <= 0:
        max_x = max(it["x1"] for it in items)
        max_y = max(it["y1"] for it in items)
        if max_x > 0 and max_y > 0:
            page_w, page_h = max_x, max_y
        else:
            # 无坐标（文字层页）→ 文本模式重排
            all_lines = [it["t"] for it in items]
            return reflow_page_lines(all_lines, typical_len=_typical_line_len(all_lines))

    # 页眉页脚剔除：页眉/页码行位于页顶 5%-8% 区域；双栏/单栏正文的**栏首行**
    # 常从 ~9%-10.5% 页高开始（行数 22-26，无句号结尾、无缩进），因此不能把
    # “顶部短行”的通用剔除线设到 12%（会把每页两栏首行删掉，导致句子断开）。
    # 规则：y<8% 的短行（≤30 字）通用剔除；8%-15% 只删 running_headers 匹配行
    # （归一化 + 模糊匹配容忍 OCR 拼写差异，如 "History"→"Histcry"、"Brief"→"Briaf"）。
    def _header_hit(it):
        if page_h <= 0:
            return False
        ytop = it["y0"] / page_h
        if ytop >= 0.15:
            return False
        n = _norm_header(it["t"])
        if n in running_headers:
            return True
        if len(n) >= 10:
            for h in running_headers:
                if len(h) >= 10:
                    if difflib.SequenceMatcher(None, n, h).ratio() >= 0.88:
                        return True
        if ytop < 0.08:
            return len(it["t"]) <= 30
        return False

    body = [it for it in items
            if not (_header_hit(it) or it["y0"] > page_h * 0.94)]
    if not body:
        body = items

    # 首字下沉 / 放大数字（如第一章 “1650年…” 的大号 “16”、第三章 “几百年来…”
    # 的大号 “几”）是段落的真正开头。OCR 把它们读成独立大框（高度显著大于正文
    # 行、与该段首行同基线、位于首行字首），不合并就会被当页码/孤字丢掉或错排。
    # 处理：并入同基线正文首行文本（前置），并从流程移除。
    if page_h > 0 and len(body) >= 2:
        _cap_rows = [it for it in body if not it.get("image")
                     and (it["t"] or "").strip()]
        _hh2 = sorted(it["y1"] - it["y0"] for it in _cap_rows
                      if it["y1"] - it["y0"] > 0)
        if _hh2:
            _med_h2 = _hh2[len(_hh2) // 2]
            _cand_caps = [it for it in _cap_rows
                          if 0 < len(it["t"].strip()) <= 4
                          and (it["y1"] - it["y0"]) >= max(_med_h2 * 1.45, 42.0)]
            _cap_ids = set()
            for _c in _cand_caps:
                _ch = _c["y1"] - _c["y0"]
                _best, _bestk = None, 0.0
                for _p in _cap_rows:
                    if _p is _c or id(_p) in _cap_ids:
                        continue
                    if (_p["y1"] - _p["y0"]) >= _med_h2 * 1.3:
                        continue  # 只并入普通正文行（同为放大字的不并入）
                    if _p["x1"] <= _c["x0"]:
                        continue  # 大写行须在首行文本左侧
                    _ov = min(_c["y1"], _p["y1"]) - max(_c["y0"], _p["y0"])
                    if _ov <= _ch * 0.35:
                        continue
                    _span = _c["x1"] - _c["x0"]
                    if _p["x0"] - _c["x1"] > max(_span * 2.0, 300.0):
                        continue  # 相距过远：可能是并列的另一栏大字
                    _k = _ov
                    if _k > _bestk:
                        _bestk, _best = _k, _p
                if _best is not None:
                    # 若首行已含首字（OCR 有时把大号字也混进整行），避免重复
                    if not _best["t"].startswith(_c["t"].strip()):
                        _best["t"] = _c["t"] + _best["t"]
                    _cap_ids.add(id(_c))
            if _cap_ids:
                body = [it for it in body if id(it) not in _cap_ids]
                if not body:
                    body = items

    # 纯页码剔除
    body = [it for it in body if not _PAGENO_RE.match(it["t"])]

    # 历史年表检测：时间行（左列）+ 事件行（右列）的两列结构。
    # 分栏聚类会拆散时间列/事件列，故在分栏前合并为 table 块并从 body 移除。
    _tl_blocks = []
    _body_sorted = sorted([it for it in body if not it.get("image")], key=lambda it: it["y0"])
    _time_idx = [i for i, it in enumerate(_body_sorted) if _is_timeline_time(it["t"])]
    if len(_time_idx) >= 2:
        _used = set()
        _rows = []
        for _ti in _time_idx:
            if _ti in _used:
                continue
            _tl = _body_sorted[_ti]
            _used.add(_ti)
            _ev = []
            _j = _ti + 1
            while _j < len(_body_sorted):
                _nxt = _body_sorted[_j]
                if _j in _time_idx:
                    break  # 下一个时间行
                if _is_heading_line(_nxt["t"]) or _is_divider_line(_nxt["t"]):
                    break
                _ev.append(_nxt["t"])
                _used.add(_j)
                _j += 1
            _rows.append({"time": _tl["t"].strip(), "event": _smart_join("".join(_ev))})
        if len(_rows) >= 2:
            _tl_blocks.append({"type": "table", "rows": _rows})
            _used_ids = {id(_body_sorted[i]) for i in _used}
            body = [it for it in body if id(it) not in _used_ids]

    # ==== 页内分段 ====
    # 页内文字若被大的竖向空白（通栏图/栏底整宽专栏/图注大块等）切成多段，按段
    # 各自独立重排再自上而下拼接——否则栏流会把“栏下方整宽专栏/另一内容块”的
    # 行接进正文栏流（如第一章页底“大脑的故事”专栏被并进正文段落、只剩标题与
    # 半行文字）。段内仍正常识别单栏/双栏/页顶标题等。
    _txt_rows = [it for it in body if not it.get("image")]
    # 有图或图注的页不做"页内竖向空白分段"：分段是为处理无图纯文本被大空白切开
    # 的专栏（如第一章页底"大脑的故事"）；而"图+图注+正文"混排页分段反而会把
    # 图注/图块切丢（如 图7.2/7.3 页下半图注丢失），这类页走正常分栏更稳。
    _has_figcap = any(_is_figcap_line(x["t"]) for x in _txt_rows)
    if len(_txt_rows) >= 8 and not img_boxes and not _has_figcap:
        _y0s = sorted(it["y0"] for it in _txt_rows)
        _gaps = [_y0s[i + 1] - _y0s[i] for i in range(len(_y0s) - 1)]
        _gg = sorted(_gaps)
        _med_gap = _gg[len(_gg) // 2]
        _hhs = sorted(it["y1"] - it["y0"] for it in _txt_rows)
        _med_hb = _hhs[len(_hhs) // 2]
        _thr = max(_med_gap * 2.6, _med_hb * 2.4, 120.0)
        _bounds_b = []
        for _i, _g in enumerate(_gaps):
            if _g > _thr:
                _bounds_b.append((_y0s[_i] + _y0s[_i + 1]) / 2)
        if _bounds_b:
            _segs_rows = [[] for _ in range(len(_bounds_b) + 1)]
            for _it in _txt_rows:
                _bi = 0
                for _b in _bounds_b:
                    if _it["y0"] >= _b:
                        _bi += 1
                    else:
                        break
                _segs_rows[_bi].append(_it)
            # 各段须有一定正文行（首页标题区等少量零散行不算段，避免把整页切碎）
            if (all(len(s) >= 3 for s in _segs_rows[:-1])
                    and len(_segs_rows[-1]) >= 1):
                _parts = []
                for _si, _rows_b in enumerate(_segs_rows):
                    _imgs_b = []
                    for _im in body:
                        if not _im.get("image"):
                            continue
                        _yc = _im["y0"]  # 伪行的 y0 即区域中心
                        _bi2 = 0
                        for _b in _bounds_b:
                            if _yc >= _b:
                                _bi2 += 1
                            else:
                                break
                        if _bi2 == _si:
                            _imgs_b.append(_im["image"])
                    if not _rows_b and not _imgs_b:
                        continue
                    _part = reflow_rich_page(
                        [dict(it) for it in _rows_b], page_h=page_h,
                        page_w=page_w, images=_imgs_b,
                        running_headers=running_headers)
                    if _part:
                        _parts.extend(_part)
                if _tl_blocks:
                    _h = [b for b in _parts if b.get("type") in ("h1", "h2", "h3")]
                    _r = [b for b in _parts if b.get("type") not in ("h1", "h2", "h3")]
                    _parts = _h + _tl_blocks + _r
                return _parts

    # 分栏：聚类只用“长行”（短行如句尾残行 center 偏离，会误造假栏导致乱序）；
    # 所有行（含短行）按 x 中心相对“栏间边界”归属，边界模糊带内的行按 y 就近归栏。
    text_items = [it for it in body if not it.get("image")]
    # 章级标题“列举”抑制：前言/序里常逐条列出“第1章…第2章…”的改动说明，
    # 一页出现 ≥2 个“第N章/Chapter N”式短行 → 视为列举，全部不作章标题
    # （真正的章首页每页只有一个章标题）。
    _chhead_re = re.compile(
        r'^\s*(?:第\s*[0-9零一二三四五六七八九十百千]+\s*[章部篇]'
        r'|第[0-9零一二三四五六七八九十百千]+[章部篇]'
        r'|Chapter\s*\d+|[A-Z]+\s*CHAPTER\s*\d+'
        r'|CHAPTER\s*\d+)(?:\s*[:：.]?\s*[^。，；！？\n]{0,16})?\s*$',
        re.IGNORECASE)
    _short_ch_rows = [it for it in text_items
                      if _chhead_re.match((it.get("t") or "").strip())]
    _suppress_chapter = set()
    if len(_short_ch_rows) >= 2:
        _suppress_chapter = {id(x) for x in _short_ch_rows}
    # 图内文字（地图标注/泥板/公式）不参与分栏聚类：行宽小会拉低中位宽，
    # 中心点偏会与正文短行聚成假栏（如 p25 地图页“席卷整个欧亚大陆。”被排到段首）。
    # 标题行及其下一行（副标题，如“第四部分”+“科学革命”）保留——图片区域
    # 可能覆盖部分页标题，避免副标题被误判为图内文字而丢失。
    if img_boxes:
        def _in_img_box(it):
            cx = (it["x0"] + it["x1"]) / 2
            cy = (it["y0"] + it["y1"]) / 2
            return any(ib[0] <= cx <= ib[2] and ib[1] <= cy <= ib[3] for ib in img_boxes)

        kept_idx = set()
        for _i, _it in enumerate(text_items):
            if _is_heading_line(_it["t"]):
                kept_idx.add(_i)
                # 标题下一行（潜在副标题）也保留
                if (_i + 1 < len(text_items)
                        and len(text_items[_i + 1]["t"]) <= 30
                        and not _is_heading_line(text_items[_i + 1]["t"])):
                    kept_idx.add(_i + 1)
        text_items = [it for i, it in enumerate(text_items)
                      if i in kept_idx or not _in_img_box(it)]
    image_items = [it for it in body if it.get("image")]

    # 疑似“跨栏合并行”：OCR 把同 y 的左右两栏行并成一个宽框（如“…部分是
    # 因…列为‘大类平台课’之一…”），会制造假中栏并打乱两栏顺序。正常路径在
    # OCR 阶段已拆分（_split_bridge_lines），此处只做防御：多栏页若仍有此类
    # 宽行则从正文流剔除。单栏页整行正文（x0/x1 不越双栏边缘）不算合并行。
    wide_rows = [it for it in text_items
                 if (it["x1"] - it["x0"] >= page_w * 0.62
                     and it["x0"] < page_w * 0.35 and it["x1"] > page_w * 0.65
                     and len(it["t"]) >= 30)]
    wide_ids = {id(it) for it in wide_rows}
    cluster_src = [it for it in text_items if id(it) not in wide_ids]
    if len(cluster_src) < 5:
        cluster_src = text_items  # 单栏/稀疏页：全部参与聚类，宽行按普通行处理
        wide_ids = set()

    if cluster_src:
        widths = sorted(it["x1"] - it["x0"] for it in cluster_src)
        med_w = widths[len(widths) // 2]
    else:
        med_w = 0
    # “满行”（≥70% 中位宽）参与分栏聚类
    long_items = [it for it in cluster_src if it["x1"] - it["x0"] >= med_w * 0.7]
    if not long_items:
        long_items = cluster_src
    centers = sorted(set(round(it["x0"] + (it["x1"] - it["x0"]) / 2)
                         for it in long_items if it["x1"] - it["x0"] > 0))
    if not centers:
        centers = [page_w / 2]
    cols = []
    cur = [centers[0]]
    for c in centers[1:]:
        if c - cur[-1] > page_w * 0.12:
            cols.append(cur)
            cur = [c]
        else:
            cur.append(c)
    cols.append(cur)
    cols.sort(key=lambda col: col[0])
    ncols = len(cols)
    # 章首页“通栏导语 + 下方双栏正文”（如第一章首段整栏通栏）：通栏导语行及其
    # OCR 碎片中心会夹在左右栏之间，全页聚类被连成 1 栏 → 左右栏行按 y 交错。
    # 若初判 1 栏但存在整宽行，则只用“整宽区之下”的行重新聚类（整宽区本身随后
    # 走顶部整宽流）。
    body_y0 = 0.0
    _recluster_longs = None
    # 章首页“通栏导语 + 下方双栏正文”（第一章“1650年…”、第三章“几百年…”）：
    # 通栏导语行（或其 OCR 左右碎片）的中心会夹在左右栏中心之间，把全页聚类连成
    # 1 栏 → 左右栏行按 y 交错。若初判 1 栏，则只取页面**下半区**的正文行重新
    # 聚类（章首页通栏导语通常占页面上部约 45% 之内）；能聚出两栏就采用，
    # 导语区随后走“顶部整宽流”（同行碎片按 x 合并成整行）。
    if ncols == 1 and len(long_items) >= 12:
        _low = [it for it in long_items if it["y0"] >= page_h * 0.45]
        if len(_low) >= 10:
            _lcenters = sorted(set(round(it["x0"] + (it["x1"] - it["x0"]) / 2)
                                   for it in _low))
            if len(_lcenters) >= 2:
                _lcols = []
                _lcur = [_lcenters[0]]
                for _c in _lcenters[1:]:
                    if _c - _lcur[-1] > page_w * 0.12:
                        _lcols.append(_lcur)
                        _lcur = [_c]
                    else:
                        _lcur.append(_c)
                _lcols.append(_lcur)
                if len([g for g in _lcols if g]) >= 2:
                    cols = [g for g in _lcols if g]
                    cols.sort(key=lambda g: g[0])
                    ncols = len(cols)
                    _recluster_longs = _low
    # 栏间边界：相邻栏中心簇的中点（用于把所有行按 x 中心归栏）
    bounds = []
    for a, b in zip(cols, cols[1:]):
        bounds.append((a[-1] + b[0]) / 2)
    # 用**纵向空白带**校正假中间栏：聚类把整宽导语/居中标题当成中间栏 → ncols≥3，
    # 但空白带只检测到 1 条清晰栏界（即实为 2 栏）时，改用空白带栏界，
    # 并把该假中间栏的行按新的 2 栏界重新归类。
    _gb = _col_gap_bounds(long_items, page_w, page_h)
    if len(_gb) == 1 and ncols >= 3 and len(long_items) >= 8:
        bounds = _gb
        ncols = 2
        _recluster_longs = None
        _colc = [[], []]
        for _it in long_items:
            _cx = (_it["x0"] + _it["x1"]) / 2
            (_colc[0] if _cx < bounds[0] else _colc[1]).append(_cx)
        cols = [c for c in _colc if c]
        ncols = len(cols)
    # 360 paragraph 区域栏界优先：段落区域比 OCR 行更整、更稳，能推出清晰栏界
    # 就用它覆盖上面的 OCR 行中心聚类 / 空白带校正结果；否则回退（PP-Doc/聚类兜底）。
    if paras:
        _pcols, _pncols, _pbounds = _col_bounds_from_paras(paras, page_w, page_h)
        if _pbounds:
            cols = _pcols
            ncols = _pncols
            bounds = _pbounds
    # 宽行（≥62% 页宽、横跨页面中部）：OCR 阶段已把真正的“跨栏合并行”拆成两行，
    # 剩下来的宽行多为章首页整宽导语/跨栏引用等**真实整行文本**，不能剔除。
    # 多栏页上它们按 y 并入第一栏（见下方 page_heads 处理），避免丢内容。

    def _col_index(cx):
        """按 x 中心归栏；返回 (栏号, 是否在边界模糊带)。"""
        if not bounds:
            return 0, False
        for j, bd in enumerate(bounds):
            if cx < bd:
                return j, (bd - cx) < page_w * 0.03
        return len(bounds), False

    def _is_page_head(it):
        """居中、短小、位于正文起点之上 → 页级标题行（“译者序”“第三章”）。"""
        w = it["x1"] - it["x0"]
        cx = (it["x0"] + it["x1"]) / 2
        if w <= 0 or w > page_w * 0.5 or not (page_w * 0.3 <= cx <= page_w * 0.7):
            return False
        t = it["t"]
        return bool(t) and len(t) <= 24 and not t.endswith(('。', '！', '？', '；', '，', '、'))

    # 各栏纵向起点（供页顶标题判定）；长行按中心先粗分栏。
    # 重聚类（章首页通栏导语）时用重聚类所用正文行定栏顶，确保导语最后一行
    # （可能被 OCR 拆成非整宽碎片、y 略低于整宽行）也归入顶部整宽流。
    # 章首页（页面顶部有“第X章/Chapter X”标题行）：居中章题会被整页聚类当成
    # 中间栏、且作为“长行”把 body_min_y 拉得很低，导致章题/通栏导语被误分栏。
    # 这里改用**下半区**的行定正文起点，让章题+通栏导语落入“顶部整宽流”。
    _chap_opener = any(
        _CHAP_RE.match((it.get("t") or "").strip())
        and it["y0"] < page_h * 0.5
        for it in text_items if not it.get("image"))
    _bset = ([it for it in long_items if it["y0"] >= page_h * 0.45]
             if (_chap_opener and ncols >= 2) else long_items)
    if len(_bset) < 2:
        _bset = long_items
    long_cols = {}
    for it in _bset:
        c, _ = _col_index((it["x0"] + it["x1"]) / 2)
        long_cols.setdefault(c, []).append(it)
    if _recluster_longs is not None:
        col_tops = {}
        for it in _recluster_longs:
            c, _ = _col_index((it["x0"] + it["x1"]) / 2)
            col_tops.setdefault(c, []).append(it)
        col_tops = {c: min(it["y0"] for it in arr)
                    for c, arr in col_tops.items() if arr}
    else:
        col_tops = {c: min(it["y0"] for it in arr)
                    for c, arr in long_cols.items() if arr}
    body_min_y = min(col_tops.values()) if col_tops else 0.0

    # 多栏页正文起点（body_min_y）之上的文字 → “顶部整宽流”。章首页常见
    # “1 栏导语/标题区 + 下方两栏正文”（如第一章首段为通栏文字），这些行不能
    # 与左右栏行混排，须先按单栏重排输出；OCR 常把通栏的同一行拆成左/右多个
    # 框（y 带重叠），按 x0 合并成整行。整宽流各行左缘归一，避免 OCR 抖动
    # 触发“首行缩进”误断段。
    page_heads = []
    if ncols >= 2:
        above = [it for it in text_items
                 if not it.get("image") and it["y0"] < body_min_y - 12
                 and not re.fullmatch(r'\d{1,6}', it["t"])]
        if len(above) >= 2:
            ab = sorted(above, key=lambda it: (it["y0"], it["x0"]))
            merged_rows = []
            group = []

            def _flush_group():
                if not group:
                    return
                group.sort(key=lambda it: it["x0"])
                if len(group) == 1:
                    merged_rows.append(group[0])
                else:
                    merged_rows.append({
                        "t": "".join(it["t"] for it in group),
                        "x0": min(it["x0"] for it in group),
                        "y0": min(it["y0"] for it in group),
                        "x1": max(it["x1"] for it in group),
                        "y1": max(it["y1"] for it in group),
                    })

            for it in ab:
                if not group:
                    group = [it]
                    continue
                gy1 = max(x["y1"] for x in group)
                # 同一印刷行的碎片 y 带重叠（上缘不高于同行已检行的下缘太多）；
                # 真正的下一行起点会落在前一行下缘之下（正常行距 > 行高重叠区）
                if it["y0"] <= gy1 - 3:
                    group.append(it)
                else:
                    _flush_group()
                    group = [it]
            _flush_group()
            if merged_rows:
                # 记录原始几何（居中判定用）；左缘归一到首栏正文左缘
                for x in merged_rows:
                    x["_cx"] = (x["x0"] + x["x1"]) / 2
                    x["_cw"] = x["x1"] - x["x0"]
                _c0_xs = sorted(it["x0"] for it in long_items
                                if _col_index((it["x0"] + it["x1"]) / 2)[0] == 0)
                lx = _c0_xs[len(_c0_xs) // 2] if _c0_xs else min(
                    x["x0"] for x in merged_rows)
                for x in merged_rows:
                    x["x0"] = lx
            page_heads = merged_rows
            rem_ids = {id(x) for x in above}
            text_items = [it for it in text_items if id(it) not in rem_ids]
        else:
            # 零星上方行（页级标题等）→ 仅收页顶标题
            rest = []
            for it in text_items:
                cx = (it["x0"] + it["x1"]) / 2
                if ((id(it) in wide_ids and it["y0"] < body_min_y)
                        or (_is_page_head(it) and it["y0"] < body_min_y)):
                    page_heads.append(it)
                else:
                    rest.append(it)
            text_items = rest

    out = []
    col_centers = [float(sum(col)) / len(col) for col in cols]
    # 每张插图归入 x 中心最近的栏（跨栏插图位置近似）
    image_by_col = {k: [] for k in range(ncols)}
    for it in image_items:
        cx = (it["x0"] + it["x1"]) / 2
        best = min(range(ncols), key=lambda k: abs(cx - col_centers[k]))
        image_by_col[best].append(it)

    for ci in range(ncols):
        # 行归栏：所有文本行按 x 中心相对栏间边界归属；
        # 边界模糊带的行按 y 就近归入“y 最接近的长行”所在栏。
        col_items = []
        amb_items = []
        for it in text_items:
            cx = (it["x0"] + it["x1"]) / 2
            c, amb = _col_index(cx)
            if amb:
                amb_items.append(it)
            elif c == ci:
                col_items.append(it)
        for sit in amb_items:
            best, best_d = 0, float("inf")
            for k in range(ncols):
                arr = long_cols.get(k) or []
                if not arr:
                    continue
                d = min(abs(sit["y0"] - it["y0"]) for it in arr)
                if d < best_d:
                    best_d, best = d, k
            if best_d < float("inf") and best == ci:
                col_items.append(sit)
        if ci == 0:
            col_items = page_heads + col_items
        col_items.extend(image_by_col[ci])
        col_items.sort(key=lambda it: (it["y0"], it["x0"]))
        if not col_items:
            continue
        heights = [it["y1"] - it["y0"] for it in col_items]
        heights.sort()
        med_h = heights[len(heights) // 2]
        # 栏左边缘取“长行 x0 的中位数”：min 会被 OCR 越界框/个别离群行拉偏，
        # 使整栏行都被判成“首行缩进”而每行断段（如右栏 814/820 的越界行）。
        _xs = sorted(it["x0"] for it in col_items
                     if it["x1"] - it["x0"] >= med_w * 0.7 and not it.get("image"))
        if _xs:
            left_edge = _xs[len(_xs) // 2]
        else:
            left_edge = min(it["x0"] for it in col_items)
        typical_w = page_w * 0.002  # 粗略字符宽（缩进阈值兜底）

        lines_sorted = col_items
        # 连续编号行（学习目标/编号条目）→ 列表；单行编号且短 → 仍按标题候选
        n = len(lines_sorted)
        in_num_run = [False] * n
        for i, it in enumerate(lines_sorted):
            is_num = bool(_NUM_LINE_RE.match(it["t"]) or _CN_NUM_LINE_RE.match(it["t"]))
            if is_num:
                prev_num = i > 0 and (_NUM_LINE_RE.match(lines_sorted[i - 1]["t"])
                                      or _CN_NUM_LINE_RE.match(lines_sorted[i - 1]["t"]))
                nxt_num = i < n - 1 and (_NUM_LINE_RE.match(lines_sorted[i + 1]["t"])
                                         or _CN_NUM_LINE_RE.match(lines_sorted[i + 1]["t"]))
                if prev_num or nxt_num:
                    in_num_run[i] = True

        # 首行缩进 → 段落边界
        para_lines = []
        blocks = []

        def flush_para_lines():
            if not para_lines:
                return
            merged = []
            for pl in para_lines:
                merged.append(pl["t"])
            text = _smart_join(" ".join(merged))
            if text:
                blocks.append({"type": "p", "text": text})
            para_lines.clear()

        i = 0
        # 纯子图标签行（“（a）”“(b)(a)”等，图内标注）→ 剔除，避免漏成正文段落
        # （带内容的如“（a）多巴胺”不在此列，保留给图注逻辑）
        _SUB_LABEL_RE = re.compile(r'^(?:[（(][A-Za-z0-9]{1,2}[）)]){1,3}$')
        while i < n:
            it = lines_sorted[i]
            t = it["t"]
            h = it["y1"] - it["y0"]
            indent = it["x0"] - left_edge
            if (_SUB_LABEL_RE.fullmatch(t) and len(t) <= 14
                    and not _is_heading_line(t)):
                i += 1
                continue

            # 插图/表格/公式区域内的文字行跳过（图内文字：地图标注/泥板/公式）。
            # 标题行（h1/h2/h3，经 _is_heading_line 认定的真标题）不跳过——图注辅助区域
            # 可能覆盖部分页标题；但图内短标注（"肌肉纤维/股四头肌/树突"等）一律跳过。
            if img_boxes and not it.get("image"):
                is_head = bool(_is_heading_line(t))
                if not is_head:
                    cx, cy = (it["x0"] + it["x1"]) / 2, (it["y0"] + it["y1"]) / 2
                    if any(ib[0] <= cx <= ib[2] and ib[1] <= cy <= ib[3] for ib in img_boxes):
                        i += 1
                        continue  # 图内标注/图内文字，已由图片块承载

            # 插图伪行 → 输出 image 块（裁剪参数保留在块内）
            if it.get("image"):
                flush_para_lines()
                blocks.append({"type": "image", **it["image"]})
                i += 1
                continue

            # 连续编号 → 列表（含换行续行）
            if in_num_run[i]:
                flush_para_lines()
                items = [t]
                j = i + 1
                while j < n and in_num_run[j]:
                    items.append(lines_sorted[j]["t"])
                    j += 1
                blocks.append({"type": "list", "text": "\n".join(items)})
                i = j
                continue

            # 历史年表：时间行（“135亿年”“现在”）+ 后续事件行 → 两列表格
            if _is_timeline_time(t):
                flush_para_lines()
                rows = []
                j = i
                while j < n and _is_timeline_time(lines_sorted[j]["t"]):
                    time_val = lines_sorted[j]["t"].strip()
                    k = j + 1
                    ev = []
                    while (k < n and not lines_sorted[k].get("image")
                           and not _is_timeline_time(lines_sorted[k]["t"])
                           and not _is_heading_line(lines_sorted[k]["t"])
                           and not _is_divider_line(lines_sorted[k]["t"])):
                        ev.append(lines_sorted[k]["t"])
                        k += 1
                    rows.append({"time": time_val,
                                 "event": _smart_join("".join(ev))})
                    j = k
                if len(rows) >= 2:
                    blocks.append({"type": "table", "rows": rows})
                    i = j
                    continue

            # 参考文献条目：编号 + 空格 + 英文（“1 Ann Gibbons…”），合并续行到下一编号
            if _REF_ENTRY_RE.match(t):
                flush_para_lines()
                text = t
                j = i + 1
                while (j < n and not lines_sorted[j].get("image")
                       and not _REF_ENTRY_RE.match(lines_sorted[j]["t"])
                       and not _is_heading_line(lines_sorted[j]["t"])
                       and not _is_divider_line(lines_sorted[j]["t"])):
                    text = text + lines_sorted[j]["t"]
                    j += 1
                blocks.append({"type": "p", "text": _smart_join(text)})
                i = j
                continue

            hlevel = _is_heading_line(t)
            # 盒高显著大于中位 → 大字号 → 标题（仅限中文短行且无句中标点/句号结尾、
            # 非“数字+单位”开头如“1.6亿年前”）。要求上一行满行句号结尾（前段结束），
            # 避免把正文段尾残行（盒高 OCR 框偏差）误判为标题。
            big_font = (med_h > 0 and h > med_h * 1.35 and len(t) <= 20
                        and _cjk_ratio(t) > 0.5
                        and not re.match(r'^\d+(?:\.\d+)?\s*[亿万千年月日%％]', t)
                        and not t.endswith(('。', '！', '，', '；'))
                        and not re.search(r'[，、；：，]', t)
                        and i > 0
                        and lines_sorted[i - 1]["t"]
                        and lines_sorted[i - 1]["t"][-1] in _CN_HARD_END)
            _ph_cx = it.get("_cx", (it["x0"] + it["x1"]) / 2)
            _ph_cw = it.get("_cw", it["x1"] - it["x0"])
            _tj = re.sub(r'\s+', '', t)  # “总  结”→“总结”
            # 居中标题（“总结”“关键词”“知识要点”等章末标题、章题第二行“细胞机制与
            # 认知”）：居中（0.33-0.67 页宽）、短小（≤16 字）、字号大于正文（≥1.15×）、
            # 无句中标点。原书这类标题居中加粗，作 h3（居中样式；不作 h2 以免被当新章）。
            # 高度门槛放宽（h > 正文*0.8）：像“认知神经科学中的里程碑”“插曲”这类居中
            # 短行高≈正文，但确是居中加粗标题；居中+短+无句中标点已是强标题信号。
            centered_head = (
                med_h > 0 and h > med_h * 0.8 and 1 <= len(_tj) <= 16
                and _cjk_ratio(_tj) > 0.5
                and not re.match(r'^\d+(?:\.\d+)?\s*[亿万千年月日%％]', t)
                and not _tj.endswith(('。', '！', '，', '；'))
                and not re.search(r'[，、；：，]', _tj)
                and page_w * 0.33 <= _ph_cx <= page_w * 0.67
                and 100 <= _ph_cw <= page_w * 0.5)
            # 小标题（知识要点下的“概要”等）：极短（≤5 字）、左对齐、无句中标点、
            # 且紧跟一个标题（该标题下第一行小标题）→ 子标题（更小加粗）。
            mini_head = (
                not hlevel and not big_font and not centered_head
                and 1 <= len(_tj) <= 5 and _cjk_ratio(_tj) > 0.5
                and not _tj.endswith(('。', '！', '，', '；'))
                and not re.search(r'[，、；：，]', _tj)
                and not _is_list_line(t) and indent < page_w * 0.03
                and _ph_cx < page_w * 0.4
                and blocks and blocks[-1].get("type") in ("h1", "h2", "h3"))
            # 节标题（“家族秘史”“全球视野”“和平还是战争？”等）：字号与正文接近
            # （盒高 1.03-1.18×），靠位置+标点特征识别——短行、顶格（无段首缩进）、
            # 允许行尾问号/省略号与引号但无句中标点、上一行是满行且以句号结尾。
            is_section = False
            if (not hlevel and not big_font
                    and _is_section_candidate(t)
                    and t not in _TIME_AXIS_WORDS
                    and not re.match(r'^\d+(?:\.\d+)?\s*[亿万千年月日%％]', t)
                    and indent < page_w * 0.025):
                if i == 0:
                    # 页面正文首行（页眉剔除后 i=0）：短行顶格且下一行是缩进段首 → 节标题
                    if (i + 1 < n and not lines_sorted[i + 1].get("image")
                            and (lines_sorted[i + 1]["x0"] - left_edge)
                            > max(typical_w * 14, page_w * 0.02)):
                        is_section = True
                else:
                    prev = lines_sorted[i - 1]
                    if not prev.get("image"):
                        prev_t = (prev.get("t") or "").strip()
                        # 上一行句号结尾（去掉行尾页码粘连，如“...挥之不去。47”）
                        prev_clean = re.sub(r'\d{1,3}$', '', prev_t).rstrip()
                        prev_end_ok = bool(prev_clean) and prev_clean[-1] in _CN_HARD_END
                        prev_wide = (prev["x1"] - prev["x0"]) >= med_w * 0.4
                        # 上一行是标题（章标题后的第一个节标题，如“第三章”后紧跟“和平还是战争？”）
                        prev_is_head = bool(_is_heading_line(prev_t))
                        if (prev_end_ok and prev_wide) or prev_is_head:
                            is_section = True
            # 图注/正文续行残片（“1.2）后来成了…”“1.9）。这项发现…”“（图1.6）…”，
            # 常是被图注吸收/OCR 拆行后的行首）绝不能当标题；章级“列举”行
            # （一页多个“第N章”短行）同样不作标题
            if (id(it) in _suppress_chapter
                    or re.match(r'^\d+(?:\.\d+)?[）)]', t)
                    or re.match(r'^[（(]?图\s*[0-9]', t)
                    or re.match(r'^[）)]', t)):
                hlevel = ""
                big_font = False
                is_section = False
                centered_head = False
                mini_head = False
            _tlev = _title_level_for(it)  # 360 标题区 → 直接定级（覆盖启发式）
            if _tlev:
                hlevel = _tlev
            if hlevel or big_font or is_section or centered_head or mini_head:
                flush_para_lines()
                text = t
                if hlevel in ("h1", "h2"):
                    # 部分/章标题副标题合并（OCR 常把“第二章”“知善恶树”拆成两行）。
                    # 副标题行必须无句子标点（正文行常含逗号/句号，不能并入标题）；
                    # 冒号/书名号在标题中常见（“人类：一种也没什么特别的动物”），保留。
                    while (i + 1 < n and not lines_sorted[i + 1].get("image")):
                        nxt_t = lines_sorted[i + 1]["t"]
                        if (nxt_t and len(nxt_t) <= 30
                                and nxt_t[-1] not in _CN_HARD_END
                                and not re.search(r'[，、。！？；…]', nxt_t)
                                and not _is_heading_line(nxt_t)
                                and not _is_list_line(nxt_t)
                                and not _is_figcap_line(nxt_t)):
                            text = text + ("　" if not text.endswith(("　", " "))
                                           else "") + nxt_t
                            i += 1
                        else:
                            break
                # 标题行尾页码剥离（OCR 常把页码粘在标题行尾）
                text = re.sub(r'[。．.、，]?\s*\d{1,3}$', '', text).strip()
                _blk = {"type": hlevel or ("h3" if centered_head
                                           else ("h4" if mini_head else "h3")),
                        "text": text}
                # 原书居中标题 → 标记，EPUB 输出时用居中样式
                _cxv = it.get("_cx", (it["x0"] + it["x1"]) / 2)
                _cwv = it.get("_cw", it["x1"] - it["x0"])
                if (len(text) <= 32 and 0 < _cwv <= page_w * 0.6
                        and page_w * 0.28 <= _cxv <= page_w * 0.72):
                    _blk["center"] = True
                blocks.append(_blk)
                i += 1
                continue
            if _is_divider_line(t):
                flush_para_lines()
                blocks.append({"type": "divider", "text": t})
                i += 1
                continue
            if _is_list_line(t):
                flush_para_lines()
                blocks.append({"type": "list", "text": t})
                i += 1
                continue
            if _is_footnote_line(t):
                flush_para_lines()
                blocks.append({"type": "footnote", "text": t})
                i += 1
                continue
            if _is_figcap_line(t):
                flush_para_lines()
                text = t
                # 图注多行：OCR/窄栏常把长图注拆成多行（首行可能已带句号）。
                # 合并后续行直到遇到标题/列表/新图注/图片，或 text 超长，或下一行
                # 是明显缩进的新段落首行（正文开始）。允许图注含多个句子。
                while i + 1 < n and not lines_sorted[i + 1].get("image"):
                    nxt_t = lines_sorted[i + 1]["t"]
                    if (nxt_t and not _is_heading_line(nxt_t)
                            and not _is_list_line(nxt_t)
                            and not _is_figcap_line(nxt_t)
                            and not _is_footnote_line(nxt_t)
                            and len(text) < 220 and len(nxt_t) <= 60):
                        nxt_indent = lines_sorted[i + 1]["x0"] - left_edge
                        if nxt_indent > max(typical_w * 14, page_w * 0.02):
                            break  # 下一行是缩进的新段落首行 → 正文
                        text = text + nxt_t
                        i += 1
                    else:
                        break
                blocks.append({"type": "figcaption", "text": text})
                i += 1
                continue
            # 新段落：本行首行缩进（> 2 字宽）或上一行以句末标点结束
            new_para = indent > max(typical_w * 14, page_w * 0.02)
            # 参考条目起始行（“作者, 缩写名. (年份).”，年份同处一行）→ 必然新条目
            if not new_para and re.match(
                    r'^[A-Z][A-Za-z\'\-]+(?:-[A-Za-z]+)*,\s*(?:and\s+)?'
                    r'(?:[A-Z][A-Za-z\'\-]+,?\s+)?[A-Z]\.', t) \
                    and re.search(r'\((?:19|20)\d{2}\)', t):
                new_para = True
            if para_lines:
                prev_t = para_lines[-1]["t"]
                if prev_t[-1] in _CN_HARD_END:
                    new_para = True
            if new_para and para_lines:
                flush_para_lines()
            para_lines.append(it)
            i += 1

        flush_para_lines()
        out.extend(blocks)
    # 历史年表表格块插到输出最前（分栏前已从 body 移除，此处补回）
    if _tl_blocks:
        # 标题块在前，表格块紧随其后（历史年表表格在章节标题之后）
        _head = [b for b in out if b.get("type") in ("h1", "h2", "h3")]
        _rest = [b for b in out if b.get("type") not in ("h1", "h2", "h3")]
        out = _head + _tl_blocks + _rest
    # 图片/图注夹断的段尾残句回并：图前段落未以句末标点收尾、图后紧跟的短句
    # 是它的延续 → 拼回图前段落（图仍保留在正文流原位置附近）。
    _frag = []
    for _b in out:
        if _b.get("type") != "p":
            _frag.append(_b)
            continue
        _j = len(_frag) - 1
        while _j >= 0 and _frag[_j].get("type") in ("image", "figcaption", "divider"):
            _j -= 1
        if (_j >= 0 and _frag[_j].get("type") == "p"
                and _frag[_j]["text"]
                and _frag[_j]["text"][-1] not in _CN_HARD_END
                and len(_b["text"]) <= 44):
            _frag[_j]["text"] = _smart_join(_frag[_j]["text"] + " " + _b["text"])
            continue
        _frag.append(_b)
    # 孤立短标题（未被识别为标题、原书居中显示）→ 标居中
    for _bi, _b in enumerate(_frag):
        if _b.get("type") != "p":
            continue
        _t = _b["text"]
        if not (len(_t) <= 18 and not re.search(r'[，。；：、！？]', _t)
                and not re.match(r'^(图\s*\d|表\s*\d|\d)', _t)):
            continue
        _prev = _frag[_bi - 1] if _bi > 0 else None
        _next = _frag[_bi + 1] if _bi + 1 < len(_frag) else None
        _prev_ok = (_prev is None
                    or _prev.get("type") in ("h1", "h2", "h3", "image", "figcaption", "divider", "table")
                    or (_prev.get("type") == "p" and _prev.get("text", "")[-1] in _CN_HARD_END))
        _next_ok = (_next is None
                    or _next.get("type") in ("h1", "h2", "h3", "image", "figcaption", "divider", "table")
                    or (_next.get("type") == "p" and len(_next.get("text") or "") > 30))
        if _prev_ok and _next_ok:
            _b["center"] = True
    # 栏切换处段落续接：双栏正文的段落常在左栏末行写完一半、右栏顶行续完
    # （左栏末段不以句末标点结尾 → 与右栏开头段拼成一段）。
    _REFSTART_PAT = re.compile(
        r'^[A-Z][A-Za-z\'\-]+(?:-[A-Za-z]+)*,\s*(?:and\s+)?'
        r'(?:[A-Z][A-Za-z\'\-]+,?\s+)?[A-Z]\.')
    _joined = []
    for _b in _frag:
        _cur_t = _b.get("text") if _b.get("type") == "p" else ""
        _ref_start = bool(_cur_t and _REFSTART_PAT.match(_cur_t)
                          and re.search(r'\((?:19|20)\d{2}\)', _cur_t))
        if (_joined and _joined[-1].get("type") == "p" and _b.get("type") == "p"
                and _joined[-1]["text"] and len(_joined[-1]["text"]) > 12
                and _joined[-1]["text"][-1] not in _CN_HARD_END
                and not _ref_start):
            _joined[-1]["text"] = _smart_join(_joined[-1]["text"] + " " + _b["text"])
        else:
            _joined.append(_b)
    return _promote_kw_heading(_joined)


def reflow_cross_spread_pair(left, right, y0, page_h, page_w,
                             running_headers=None,
                             titles_left=None, titles_right=None,
                             paras_left=None, paras_right=None,
                             left_page=None, right_page=None) -> list:
    """跨页展开页对的整体重排（供跨页检测命中时调用）。

    left/right：相邻展开页（左页=偶数/verso，右页=奇数/recto），每页为
    {lines:[{t,x0,y0,x1,y1}], images:[...], ...}。y0 为跨页带宽（图中缝横幅的
    上界，y>=y0 视为横幅内容，y<y0 为普通正文）。left_page/right_page 供图块
    裁剪定位（跨页块里图需标对源页）。

    思路：横幅内容横跨展开页中缝（此前被单页扫描切成两半）。本函数把两页
    各自分拆成「上半正文」与「下半横幅」，左右页下半横幅按“左页→右页”顺序
    连成跨页文本块（并做跨页断句合并），图/图注随其所在页；上半正文各自正常
    reflow。输出顺序：左页上半 → 跨页横幅块 → 右页上半。
    """
    running_headers = running_headers or set()

    def _split(pg):
        lines = [l for l in (pg.get("lines") or []) if (l.get("t") or "").strip()]
        top = [l for l in lines if l["y1"] <= y0]
        bot = [l for l in lines if l["y0"] >= y0]
        top_imgs = [i for i in (pg.get("images") or []) if i["y0"] <= y0]
        bot_imgs = [i for i in (pg.get("images") or []) if i["y0"] >= y0]
        return top, bot, top_imgs, bot_imgs

    def _tag(blocks, pno):
        for b in blocks:
            if b.get("type") == "image" and pno is not None:
                b["page"] = pno
        return blocks

    lt, lb, lti, lbi = _split(left)
    rt, rb, rti, rbi = _split(right)

    # 上半正文各自 reflow（保留原文书标题/段落与运行页眉剔除）
    lt_blocks = (reflow_rich_page(lt, page_h=page_h, page_w=page_w, images=lti,
                                  running_headers=running_headers, titles=titles_left,
                                  paras=paras_left) if lt else [])
    rt_blocks = (reflow_rich_page(rt, page_h=page_h, page_w=page_w, images=rti,
                                  running_headers=running_headers, titles=titles_right,
                                  paras=paras_right) if rt else [])
    # 下半横幅各自 reflow（右页可能含图），再按“左页→右页”顺序连成跨页块并断句合并
    lb_blocks = (reflow_rich_page(lb, page_h=page_h, page_w=page_w, images=lbi,
                                  running_headers=running_headers) if lb else [])
    rb_blocks = (reflow_rich_page(rb, page_h=page_h, page_w=page_w, images=rbi,
                                  running_headers=running_headers) if rb else [])
    _core = _tag(lb_blocks, left_page) + _tag(rb_blocks, right_page)
    if _core:
        _core = _captionize_after_image(_core)   # 图注段 → figcaption（随图下方）
        cross = merge_until_sentence_end(_core)
    else:
        cross = []
    return _tag(lt_blocks, left_page) + cross + _tag(rt_blocks, right_page)


_KW_HEADINGS = {'关键词'}
_CAPTION_START = re.compile(r'^\s*[（(]?\s*(?:a|b|c|d|图|表)')


def _promote_kw_heading(blocks: list) -> list:
    """把"关键词"栏目标题（原书页顶部居中）提到该页块最前。

    这类条形栏目标题（关键词/知识要点等）在原书页位于栏目内容上方居中；因
    reflow 按双栏先读左栏，标题常被排在左右栏之间。把标题块前置，使其出现在
    最上方（按内容顺序，标题后仍接其条目）。
    """
    _kw_ids = {id(b) for b in blocks
               if b.get("type") in ("h3", "h4")
               and (b.get("text") or "").strip() in _KW_HEADINGS}
    if not _kw_ids:
        return blocks
    return ([b for b in blocks if id(b) in _kw_ids]
            + [b for b in blocks if id(b) not in _kw_ids])


def _captionize_after_image(blocks: list) -> list:
    """把紧邻 image 之后、以 (a)(b)/图/表 开头的"图注段"转成 figcaption 类型。

    跨页块/某些页里图注段没有以"图N"开头（如 "（a）Ida Hyde…（b）发明…"），
    会当普通正文被并入前文段、且排在图上方。转成 figcaption 后 attach_captions
    会把它吸附到其图下方。
    """
    out = []
    for idx, b in enumerate(blocks):
        if (b.get("type") == "p" and idx > 0
                and blocks[idx - 1].get("type") == "image"):
            t = (b.get("text") or "").strip()
            if len(t) > 15 and _CAPTION_START.match(t):
                out.append({"type": "figcaption", "text": t})
                continue
        out.append(b)
    return out


def _wrap_callout_blocks(blocks: list) -> list:
    """把页内彩色"答疑/探究"框的连续块（reflow 标记 _callout）并为单个 blockquote。

    reflow_rich_page 把框内容（标题+段落+嵌图连续块）先于正文输出，这里把这段
    连续 _callout 块合成一个 blockquote，作为一个连贯的"提示框"呈现，避免它被
    merge_until_sentence_end 与框外正文/相邻段落并到一起。
    """
    out = []
    buf = []
    for b in blocks:
        if b.get("_callout"):
            buf.append(b)
        else:
            if buf:
                out.extend(_callout_to_blockquote(buf))
                buf = []
            out.append(b)
    if buf:
        out.extend(_callout_to_blockquote(buf))
    return out


def _callout_to_blockquote(run: list) -> list:
    """把一组 _callout 块合并为一个 blockquote（可能含嵌图）。

    嵌图保留原图块（输出为图），文字块合并为连贯段落；无图时返回单个
    blockquote。返回一个列表（0/1/2 个元素），由调用方 extend 即可。
    """
    imgs = [b for b in run if b.get("type") == "image"]
    texts = []
    for b in run:
        if b.get("type") == "image":
            continue
        t = (b.get("text") or "").strip()
        if t:
            texts.append(t)
    joined = _smart_join("".join(texts)) if texts else ""
    parts = []
    for im in imgs:
        _im = dict(im)
        _im.pop("_callout", None)
        parts.append(_im)
    if joined:
        parts.append({"type": "blockquote", "text": joined})
    return parts


# ============================================================
# 5. TOC / 前置垃圾 检测
# ============================================================

def looks_like_toc_lines(lines: list, window: int = 12) -> bool:
    """判断一段连续短行是否像目录（行尾带页码或点线）。"""
    if len(lines) < 5:
        return False
    hits = 0
    for ln in lines[:window]:
        if not ln:
            continue
        if len(ln) <= 30 and (_TOC_LINE_RE.search(ln) or re.search(r'\d{1,3}$', ln)):
            hits += 1
    return hits / max(len([l for l in lines[:window] if l]), 1) >= 0.55


def drop_leading_toc(chapter_blocks: list) -> list:
    """丢弃章节开头的目录/前置垃圾块（OCR 常把目录页粘连进章节开头）。"""
    if len(chapter_blocks) < 2:
        return chapter_blocks
    # 找到第一个真正的正文起点（h1 之后）
    start = 0
    for idx, b in enumerate(chapter_blocks):
        if b["type"] == "h1":
            start = idx + 1
            break
    head = chapter_blocks[start:start + 14]
    if not head:
        return chapter_blocks
    # 判定头部是否 TOC 状：p 块文本短且密集 + 无标题块
    texts = [b["text"] for b in head if b["type"] == "p"]
    if not texts:
        return chapter_blocks
    has_heading = any(b["type"] in ("h1", "h2", "h3") for b in head)
    short_ratio = sum(1 for t in texts if len(t) <= 24) / len(texts)
    if short_ratio >= 0.6 and not has_heading and len(texts) >= 5:
        # 丢弃到第一个 h2/长段为止
        cut = start
        for idx, b in enumerate(chapter_blocks[start:], start=start):
            if b["type"] in ("h2", "h3"):
                break
            if b["type"] == "p" and len(b["text"]) >= 60:
                break
            cut = idx + 1
        return chapter_blocks[:start] + chapter_blocks[cut:]
    return chapter_blocks


# ============================================================
# 6. 章节级入口
# ============================================================

def clean_chapter_text(text: str, chapter_title: str = "", rich_pages: list = None) -> list:
    """把一章的原始文本（或富文本页）重建为结构化块列表。

    Args:
        text: 章节文本（可能含 ===PAGE:n=== 哨兵）
        chapter_title: 章节标题（用于 h1 与页眉识别）
        rich_pages: 可选，富文本页列表 [{page, lines:[{t,x0,y0,x1,y1}]}]
    """
    if rich_pages is not None:
        return _clean_chapter_rich(rich_pages, chapter_title)

    pages = split_pages(text)
    if not pages:
        return []

    # 页眉检测（章节内部跨页重复）
    running = find_running_headers(pages)
    # 如果章节标题已知，其“第X章标题”形态的页眉也加入
    if chapter_title:
        hint = _norm_for_dedup(chapter_title)
        if len(hint) >= 2:
            running.add(hint)

    pages = strip_page_furniture(pages, running)
    pages = strip_leading_toc_lines(pages)
    pages = drop_toc_pages(pages)

    all_lines = []
    for _pn, lines in pages:
        all_lines.extend(lines)
    typical = _typical_line_len(all_lines)

    page_blocks = []
    for _pn, lines in pages:
        blocks = reflow_page_lines(lines, typical_len=typical)
        if blocks:
            page_blocks.append(blocks)

    merged = merge_across_pages(page_blocks, typical_len=typical)

    # 章标题置顶为 h1
    if chapter_title:
        ct = _clean_chapter_title(chapter_title)
        merged = [{"type": "h1", "text": ct}] + merged

    merged = drop_leading_toc(merged)
    return merged


def _REF_HEAD_RE():
    return re.compile(r'^\s*(?:推荐阅读|进一步阅读|参考文献|参考书目|阅读书目|References|Further\s*Reading|Suggested\s*Readings)\s*[：:．.、]?\s*',
                      re.IGNORECASE)


_REF_AUTHOR_START = re.compile(
    r'[A-Z][A-Za-z\'\-]+(?:-[A-Za-z]+)*,\s*(?:and\s+)?(?:[A-Z][A-Za-z\'\-]+,?\s+)?[A-Z]\.')


def split_reference_blocks(chapter_blocks: list) -> list:
    """把“推荐阅读/参考文献”段拆成一条一条的条目（每条独立成 <p>）。

    章末参考条目（“KASS-SIMON,G.,and FARNES,P.(1990).Women of science...”）排版
    时常被整段连成一坨；按“大写作者, 缩写名.”的条目起始位置切分。只对含有
    ≥2 个条目形态的段落执行，避免误拆正文。
    """
    out = []
    for b in chapter_blocks or []:
        if b.get("type") != "p":
            out.append(b)
            continue
        t = (b.get("text") or "").strip()
        if not t or not re.search(r'\d{4}', t):
            out.append(b)
            continue
        mh = _REF_HEAD_RE().match(t)
        rest = t[mh.end():] if mh else t
        rest = rest.strip()
        if not rest:
            out.append(b)
            continue
        starts = []
        for m in _REF_AUTHOR_START.finditer(rest):
            s = m.start()
            if s == 0 or rest[s - 1] in ('.', '。', ')', '”'):
                starts.append(s)
        if len(starts) < 2:
            out.append(b)
            continue
        # 第一条之前如有作者年份不完整，也并入第一段
        pieces = [rest[starts[i]:starts[i + 1]].strip()
                  for i in range(len(starts) - 1)]
        pieces.append(rest[starts[-1]:].strip())
        if mh:
            head = t[:mh.end()].strip()
            if len(head) <= 26:
                out.append({"type": "h3", "text": head.strip('：:．.、')})
            else:
                pieces[0] = head + pieces[0]
        for p in pieces:
            if p:
                out.append({"type": "p", "text": _smart_join(p)})
    return out




def _clean_chapter_rich(rich_pages: list, chapter_title: str = "") -> list:
    """富文本模式章节重建。rich_pages: [{"page", "w", "h", "lines"}, ...]"""
    out = []
    for pg in rich_pages:
        if isinstance(pg, dict):
            lines = pg.get("lines", [])
            pw, ph = float(pg.get("w") or 0), float(pg.get("h") or 0)
        else:
            lines, pw, ph = pg, 0.0, 0.0
        blocks = reflow_rich_page(lines, page_h=ph, page_w=pw)
        if blocks:
            out.extend(blocks)
    merged = merge_across_pages([out])
    if chapter_title:
        ct = _clean_chapter_title(chapter_title)
        merged = [{"type": "h1", "text": ct}] + merged
    merged = drop_leading_toc(merged)
    return merged


def chapters_to_blocks(chapters: list) -> list:
    """[{title, text}] → [[blocks...], ...]（每章一个块列表）。"""
    result = []
    for ch in chapters:
        text = (ch.get("text") or "") if isinstance(ch, dict) else (ch[1] or "")
        title = (ch.get("title") or "") if isinstance(ch, dict) else (ch[0] or "")
        blocks = clean_chapter_text(text, chapter_title=title)
        result.append(blocks)
    return result


# ============================================================
# 7. 整本清理（CLI 用：直接从整本 OCR 文本重建全书）
# ============================================================

def clean_full_book_text(text: str) -> list:
    """整本 OCR 文本（含哨兵）→ 全书块列表（h1 章节标题 + 正文）。"""
    pages = split_pages(text)
    running = find_running_headers(pages)
    pages = strip_page_furniture(pages, running)
    pages = strip_leading_toc_lines(pages)
    pages = drop_toc_pages(pages)
    all_lines = []
    for _pn, lines in pages:
        all_lines.extend(lines)
    typical = _typical_line_len(all_lines)
    page_blocks = []
    for _pn, lines in pages:
        blocks = reflow_page_lines(lines, typical_len=typical)
        if blocks:
            page_blocks.append(blocks)
    return merge_across_pages(page_blocks, typical_len=typical)


def attach_captions(blocks: list) -> list:
    """插图自动关联其下方的图注（参考版排版：“图X 说明文字”紧跟插图）。

    image 块后 3 个块内出现 figcaption → 并入 image.caption，移除独立 figcaption
    （图注与图可能隔了跨页/空段，放宽到 3 块）。
    """
    out = []
    i = 0
    n = len(blocks)
    while i < n:
        b = blocks[i]
        if b.get("type") == "image":
            cap = ""
            j = i + 1
            while j < n and j <= i + 3:
                nb = blocks[j]
                if nb.get("type") == "figcaption":
                    cap = (nb.get("text") or "").strip()
                    break
                if nb.get("type") == "image":
                    break  # 下一个图，不再跨
                j += 1
            b = dict(b)
            if cap:
                b["caption"] = cap
            out.append(b)
            if cap:
                i = j + 1  # 跳过被吸收的 figcaption
            else:
                i += 1
            continue
        out.append(b)
        i += 1
    return out


def _sentence_ended(text: str) -> bool:
    """段落文本是否以句子结束标点结尾（中文句末标点或英文句点）。

    空文本视为“已结束”（不触发合并，避免空段被吞并）。
    """
    if not text:
        return True
    c = (text or "").rstrip()[-1]
    return c in '。！？；…' or c == '.'


_LIST_NUM_MARK = re.compile(r'^\s*\d+\s*[、．.]')


def _is_inline_break(b) -> bool:
    """判断块是否为可跨越的“段落中断”（正文句子中间夹着的非正文块）。

    - image/figcaption/divider/table/blockquote：图、图注、分隔线、表格、引用。
    - 单个 li 且非编号开头的 list：OCR 常把正文续行（年份/括号残片如
      “2006年…”“1935)”）误识别成单行列表，这类碎片也要跨越，才能把句子拼全。
    真正的多行列表、编号列表（“1、2、3、”）、标题、脚注等作为边界（不跨越）。
    """
    t = b.get("type")
    if t in ("image", "figcaption", "divider", "table", "blockquote"):
        return True
    if t == "list":
        items = [x for x in (b.get("text") or "").split("\n") if x.strip()]
        return (len(items) == 1
                and len(items[0].strip()) <= 40
                and not _LIST_NUM_MARK.match(items[0].strip()))
    return False


def merge_until_sentence_end(blocks: list) -> list:
    """把不以句子结束标点结尾的正文段落向后合并，跨越图片/图注/表格/分隔线/碎片列表，
    直到遇到以句子结束标点结尾的段落或标题（h1-h4）。

    - 解决“单句零散分布”：OCR 把一句正文拆成多段（被插图/栏界/页界/碎片列表切开），
      本函数把它们重新拼成一段，直到句号/问号/感叹号/分号/英文句点结尾。
    - 参考文献条目（_REF_AUTHOR_START 开头的“作者, 缩写.”式）保持独立，不参与合并。
    - 图片/图注等夹在段落之间的块保留在合并段之后（图随文）。
    """
    out = []
    for b in blocks:
        if b.get("type") != "p":
            out.append(b)
            continue
        t = (b.get("text") or "").strip()
        if not t:
            continue
        if not out:
            out.append(b)
            continue
        # 向前找最近的正文段（跳过夹在中间的图片/图注/表格/分隔线/引用/碎片列表）
        j = len(out) - 1
        while j >= 0 and _is_inline_break(out[j]):
            j -= 1
        if j >= 0 and out[j].get("type") == "p":
            prev = out[j]
            pt = (prev.get("text") or "").strip()
            # 前一段未结束、且前后都不是参考文献条目 → 当前段并入前一段
            if (not _sentence_ended(pt)
                    and not _REF_AUTHOR_START.match(pt)
                    and not _REF_AUTHOR_START.match(t)):
                prev["text"] = _smart_join(pt + " " + t)
                continue
        out.append(b)
    return out




# ============================================================
# 8. 缓存 / 存档工具（复用 <缓存目录>/ocr 约定）
# ============================================================

from .doc_common import _OCR_CACHE_DIR


def save_reflowed_archive(source_name: str, chapters_blocks: list, book_name: str = "") -> str:
    """把重建后的结构化块保存为 JSON（供 EPUB 组装器复用，避免重复重排）。"""
    if not chapters_blocks:
        return ""
    safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', source_name)
    os.makedirs(_OCR_CACHE_DIR, exist_ok=True)
    path = os.path.join(_OCR_CACHE_DIR, f"{safe}.reflowed.json")
    data = {
        "book_name": book_name or os.path.splitext(os.path.basename(source_name))[0],
        "source_file": source_name,
        "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "chapter_count": len(chapters_blocks),
        "chapters": chapters_blocks,
    }
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        print(f"  [EPUB] 重建后结构已缓存: {path}（{len(chapters_blocks)} 章）")
        return path
    except Exception as e:
        print(f"  [EPUB] 结构缓存失败: {e}")
        return ""


def load_reflowed_archive(source_name: str):
    safe = re.sub(r'[^\w\u4e00-\u9fff.-]+', '_', source_name)
    path = os.path.join(_OCR_CACHE_DIR, f"{safe}.reflowed.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None
