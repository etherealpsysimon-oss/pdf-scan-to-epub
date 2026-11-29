"""epub_toc.py — EPUB 目录（TOC）清洗 / 重建共用模块。

本模块把「从 PDF/EPUB 抽出来的原始标题序列」整理成干净的两级目录树，并渲染为
EPUB3 的 ``nav.xhtml`` 与 EPUB2/DAISY 的 ``toc.ncx``。设计目标是修复旧组装器
（``epub_builder.py``）的几个真实缺陷：

1. **父/子同名重复**：章没有节标题时旧实现输出 ``(Section(章标题), [Link(章标题)])``，
   ``nav.xhtml`` 会把同一章标题显示两遍。本模块保证：有子节点的节点渲染为
   ``<li><a>标题</a><ol>…</ol></li>``，无子节点的节点只渲染一个 ``<a>``；同时
   ``clean_tree`` 会把与父标题完全相同的子节点删除。
2. **只收 h2、漏掉 h3**：``tree_from_headings`` 接受 h1–h6，凡比章标题更深的标题都可
   作为节；``clean_tree(max_depth=2)`` 再把可见层级裁成「章 → 节」两级。
3. **标题脏**：目录页带页码/点线/多余空格、章号与章名粘连（"第7章现代生活"）、
   图/表题注（"图4.1 人类神经系统"）、教材盒状小标题（"学习目标""停下来检查一下"
   "关键术语""思考题""推荐阅读"…）、超长标题、带句子标点的正文行，均在此清洗/丢弃。
4. **条目爆炸**：清洗后总条目仍 > ``MAX_ENTRIES``（250）时自动进入 **strict 模式**：
   保留全部章，只保留「看编号就能定位」的结构性节标题（``模块N.M``、``第X节``、
   ``1.2``、``Chapter/Part/Section/Unit`` 编号等），其余节全部丢弃。
   若 strict 收窄后条目数仍超过硬上限 ``MAX_ENTRIES_HARD``（400），再降级为
   **chapters-only**：章全部保留、所有节丢弃（避免全书节标题都带编号的教材产生
   400+ 条流水账目录；库修复里 B070 等书会命中该兜底）。

节点（node）schema —— 纯 JSON 可序列化，只保证以下字段：

    {"title": str, "href": str, "children": [node, ...]}

可选附加字段（本模块内部使用、也允许出现在输入里）：

    "level": int     原始标题层级（h1 → 1）
    "kind":  str     "chapter"（章）/ "section"（节）/ "front"（前置辅文）

典型用法::

    # 1) 组装器：按章分组构建原始树 → 清洗 → 转 ebooklib 目录
    tree = clean_tree(raw_nodes)
    book.toc = to_ebooklib_toc(tree)

    # 2) 重建既有 EPUB：抽出全部标题 → 建树 → 清洗 → 写 nav/ncx
    tree = clean_tree(tree_from_headings(headings))
    nav_xhtml = render_nav_xhtml(tree, "目录", "zh")
    ncx_xml = render_ncx(tree, "目录", identifier, "zh")

依赖：**仅标准库**；``to_ebooklib_toc`` 在函数内部惰性导入 ebooklib（未安装时本模块
仍可导入）。所有函数确定性（同输入必同输出），不做任何 IO。
"""

from __future__ import annotations

import hashlib
import html as _html
import re

# ============================================================
# 常量（对外公开，便于下游/测试复用一个口径）
# ============================================================

#: 目录树最大可见层级（章 → 节 两级）
MAX_DEPTH = 2
#: 清洗后条目超过该数量自动进入 strict 模式
MAX_ENTRIES = 250
#: 硬上限：strict 收窄后条目仍超过该值时降级为 chapters-only（章全保留、节全丢）
MAX_ENTRIES_HARD = 400
#: 标题最大长度（字符），超过视为正文句/异常 OCR 行丢弃
MAX_TITLE_LEN = 60
#: 同一标题在目录中出现 >= 该次数时，视为模板性重复标题（仅节级丢弃；编号型不动）
REPEAT_MIN = 3

__all__ = [
    "MAX_DEPTH",
    "MAX_ENTRIES",
    "MAX_ENTRIES_HARD",
    "MAX_TITLE_LEN",
    "REPEAT_MIN",
    "normalize_title",
    "is_noise_title",
    "is_structural_title",
    "tree_from_headings",
    "clean_tree",
    "render_nav_xhtml",
    "render_ncx",
    "to_ebooklib_toc",
    "validate_tree",
    "stats",
]

# ============================================================
# 一、标题规范化 normalize_title
# ============================================================

_FULLWIDTH_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")
_WS_RE = re.compile(r"\s+")
_ZERO_WIDTH = ("\ufeff", "\u200b", "\u200c", "\u200d")
#: 行首装饰（点线/项目符号/分隔符/空格）。注意不包含数字与汉字。
_LEAD_JUNK_RE = re.compile(r"^[\s.．·•…⋯\-—–_*＊|/\\、，,]+")
#: 行尾装饰（同上，另加冒号类悬挂标点单独处理）
_TRAIL_JUNK_RE = re.compile(r"[\s.．·•…⋯\-—–_*＊|/\\]+$")
#: 点线/省略号/连续空白 + 行尾页码（"……12"、"....12"、"  12"）
_DOTLEADER_PAGE_RE = re.compile(
    r"(?:[.．·•…⋯]{2,}|[.．·•…⋯]{1,}[ ]|[ ]{2,})[ ]*[0-9]{1,4}[ ]*$"
)
#: 单个空格 + 行尾页码（"The Brain 70"）
_BARE_PAGE_RE = re.compile(r"(?<=\S)[ ]+([0-9]{1,4})[ ]*$")
#: 单个空格 + 行尾罗马数字页码（"Preface ix"）
_ROMAN_PAGE_RE = re.compile(r"(?<=\S)[ ]+([ivxlcdm]{1,7})[ ]*$")
#: 以「编号」结尾的标题不能砍行尾数字（"CHAPTER 3" / "Part 1" / "模块 2.1" / "第1章"）
_NUMBERED_TAIL_RE = re.compile(
    r"(?:chapter|part|unit|section|module|lesson|附录|"
    r"第\s*[零〇一二三四五六七八九十百千两0-9]+\s*[章节部篇卷编回])\s*$",
    re.IGNORECASE,
)
#: 章/节/部分编号（含中文数字），用于压缩内部空格并统一补一个空格
_CN_NUM = r"零〇一二三四五六七八九十百千两"
_CHAPTER_MARKER_RE = re.compile(
    r"^第\s*(" + _CN_NUM + r"|[0-9]+)\s*([章节部篇卷编回])"
)
#: "第章 xxx"（章号丢失的 OCR 残片）
_BROKEN_MARKER_RE = re.compile(r"^第\s*[章节部篇卷编回]\s*")
#: 模块编号（MinerU 的 L3 级标题 / 模块制教材）
_MODULE_MARKER_RE = re.compile(r"^(模块|单元)\s*([0-9]+(?:[.．][0-9]+)*)")
#: 标题结尾的悬挂标点（目录行被换行截断的残留）
_TRAIL_PUNCT_RE = re.compile(r"[\s:：，,、;；]+$")
#: 中文标点前的多余空格
_SPACE_BEFORE_CJK_PUNCT_RE = re.compile(r"\s+([，。；：、！？）】》”’])")


def normalize_title(title) -> str:
    """规范化目录标题文本，返回干净的一行标题（不可解析时返回 ``""``）。

    处理顺序（幂等，可重复调用）：

    1. 去 BOM/零宽字符、全角数字转半角、全角空格转半角、折叠空白；
    2. 去行首/行尾装饰（点线、省略号、项目符号、横线、竖线等）；
    3. 去行尾**点线页码**（"……12"）或 **空格+页码**（"The Brain 70"）；
       "CHAPTER 3"/"Part 1"/"第1章"/"模块 2.1" 这类编号结尾不砍；
    4. 去行尾 "（续）"/"(continued)"；
    5. 修复 OCR 残片 "第章 友谊与爱情" → "友谊与爱情"；
    6. 章号/模块号后补一个空格并把内部空格压实：
       "第 7 章现代生活" → "第7章 现代生活"，"模块1.1心理和脑" → "模块1.1 心理和脑"；
    7. 去悬挂标点、中文标点前空格，再折叠空白。

    >>> normalize_title("第7章现代生活中的心理调适")
    '第7章 现代生活中的心理调适'
    >>> normalize_title("The Brain 70")
    'The Brain'
    """
    if not isinstance(title, str):
        return ""
    s = title.translate(_FULLWIDTH_DIGITS)
    for ch in _ZERO_WIDTH:
        s = s.replace(ch, "")
    s = s.replace("\u3000", " ")
    s = _WS_RE.sub(" ", s).strip()
    if not s:
        return ""

    # 2) 首尾装饰
    s = _LEAD_JUNK_RE.sub("", s)
    s = _TRAIL_JUNK_RE.sub("", s).strip()
    if not s:
        return ""

    # 3) 行尾页码（先点线后单空格，各自带保护条件）
    s = _strip_page_suffix(s)

    # 4) "（续）"/"(continued)"
    s = re.sub(r"[（(]\s*续\s*[)）]\s*$", "", s).strip()
    s = re.sub(r"[（(]\s*[Cc]ontinued\s*[)）]\s*$", "", s).strip()

    # 5) 章号丢失的残片
    s = _BROKEN_MARKER_RE.sub("", s).strip()

    # 6) 编号内部空格压实 + 编号后补空格
    m = _CHAPTER_MARKER_RE.match(s)
    if m:
        s = f"第{m.group(1)}{m.group(2)}" + s[m.end():]
        # 章号后紧跟中文/英文/数字时补一个空格（"第7章现代生活" → "第7章 现代生活"）
        s = re.sub(
            r"^(第(?:" + _CN_NUM + r"|[0-9]+)[章节部篇卷编回])(?=[\u4e00-\u9fffA-Za-z0-9])",
            r"\1 ",
            s,
        )
    m = _MODULE_MARKER_RE.match(s)
    if m:
        num = m.group(2).replace("．", ".")
        s = f"{m.group(1)}{num}" + s[m.end():]
        s = re.sub(
            r"^((?:模块|单元)[0-9]+(?:[.][0-9]+)*)(?=[\u4e00-\u9fffA-Za-z0-9])",
            r"\1 ",
            s,
        )

    # 7) 收尾
    s = _TRAIL_PUNCT_RE.sub("", s).strip()
    s = _SPACE_BEFORE_CJK_PUNCT_RE.sub(r"\1", s)
    s = _WS_RE.sub(" ", s).strip()
    return s


def _strip_page_suffix(s: str) -> str:
    """去掉标题行尾的排版页码（点线页码 / 空格页码 / 罗马数字页码）。"""
    stripped = _DOTLEADER_PAGE_RE.sub("", s).rstrip()
    if stripped != s:
        return stripped
    m = _BARE_PAGE_RE.search(s)
    if m:
        rest = s[: m.start()].rstrip()
        # 只剩编号的标题（"第1章"/"Part 1"/"模块 2.1"）不砍；剩余太短也不砍
        if len(rest) >= 2 and not _NUMBERED_TAIL_RE.search(rest):
            return rest
        return s
    m = _ROMAN_PAGE_RE.search(s)
    if m:
        rest = s[: m.start()].rstrip()
        if len(rest) >= 2 and not _NUMBERED_TAIL_RE.search(rest):
            return rest
    return s


# ============================================================
# 二、噪声标题判定 is_noise_title
# ============================================================

#: 单字标题白名单（"序"/"跋"这类真实辅文标题）
_ONE_CHAR_OK = frozenset("序跋")

#: 纯数字/符号/编号（无汉字/字母）——如 "1."、"（1）"、"①②③"、"123"
_PURE_NUMBER_SYMBOL_RE = re.compile(
    r"^[\d\s.．\-—–_()（）\[\]【】,，、;；:：/\\|"
    r"\u2460-\u24ff\u2776-\u2793\u25a0-\u25ff]+$"
)
#: 纯罗马数字
_PURE_ROMAN_RE = re.compile(r"^[ivxlcdm]{1,7}$", re.IGNORECASE)

#: 图/表/地图题注：图4.1 / 表 3-1 / Figure 1.2 / Table 2.1 / Fig. 3
_FIG_TABLE_RE = re.compile(
    r"^(?:图|表|地图|附图|插图|Figure|Fig\.?|Table|Chart|Diagram|Exhibit|Plate)"
    r"\s*[\d" + _CN_NUM + r"]+(?:\s*[.\-－—．]\s*\d+)*",
    re.IGNORECASE,
)

#: 目录页/版权页/书名页等非正文版块标题（小写比较；含英文去掉空格后的 OCR 变体）
_NOISE_TITLES = frozenset(
    {
        "titlepage",
        "title page",
        "halftitle",
        "half title",
        "copyright",
        "copyright page",
        "copyrightpage",
        "statement",
        "brief contents",
        "briefcontents",
        "contents",
        "table of contents",
        "contents in brief",
        "toc",
        "nav",
        "navigation",
        "cover",
        "cover page",
        "coverpage",
        "frontmatter",
        "front matter",
        "about the author",
        "about the authors",
        "about the author(s)",
        "abouttheauthor",
        "abouttheauthors",
        "list of figures",
        "list of tables",
        "listoffigures",
        "listoftables",
        "list of figures and tables",
        "casebychapter",
        "casesbychapter",
        "casesbyclinicalaspect",
        "目录",
        "目 录",
        "扉页",
        "版权",
        "版权页",
        "书名页",
        "封面",
        "封底",
        "前置内容",
        "插图目录",
        "表格目录",
        "图表目录",
        "图目录",
        "表目录",
    }
)

#: 教材里反复出现的盒状小标题（模板组件，不属于章节结构）。精确匹配 / 带短后缀匹配。
_BOX_HEADINGS = (
    "学习目标",
    "本章目标",
    "学习指路标",
    "学习检查站",
    "停下来检查一下",
    "停下来检查一下答案",
    "关键术语",
    "关键概念",
    "思考题",
    "复习题",
    "复习与思考",
    "思考与讨论",
    "要点回顾",
    "本章小结",
    "本章回顾",
    "本章总结",
    "本章大纲",
    "本章纲要",
    "本章概览",
    "本章内容",
    "本章练习",
    "自测题",
    "练习题",
    "总结",
    "小结",
    "主要内容",
    "推荐阅读",
    "学习资源",
    "延伸阅读",
    "summary",
    "key terms",
    "key concepts",
    "review questions",
    "think about it",
    "suggested readings",
    "chapter outline",
    "chapter review",
    "learning objectives",
    "chapter preview",
    "study resources",
    "looking ahead",
)
_BOX_PREFIX_TAIL_RE = re.compile(r"^[\s:：、，,（(与和及\-—].*$")
_BOX_SUFFIX_MAX = 8

#: 目录行/正文行残留的页面装饰
_TOC_LEFTOVER_RE = re.compile(r"^[a-z]{1,7}\s*目录$", re.IGNORECASE)
_SENT_END_RE = re.compile(r"[。；;]")
#: 中文全角逗号/顿号（ASCII 逗号不参与“长句”判定：英文教材章节标题常带逗号，
#: 如 "2. Music, language, and meaning" / "Chapter 3: Methods, data, and analysis"）
_MID_PUNCT_RE = re.compile(r"[，、]")
_LONG_SENTENCE_PUNCT_LEN = 30
_ALL_LOWER_SENTENCE_RE = re.compile(r"^[a-z][a-z'’,.()\- ]{40,}$")


def is_noise_title(title) -> bool:
    """判断（已经或尚未规范化的）标题是否属于目录噪声，``True`` 表示应丢弃。

    判定规则（命中任一即噪声）：

    - 空标题；单字标题但不在白名单（``序``/``跋``）；
    - 纯数字/符号/编号行（``1.``、``（1）``、``① ② ③``）；
    - 图/表/地图题注（``图4.1 人类神经系统``、``Figure 1.2 …``、``表3-1``）；
    - 书名页/版权页/目录页等非正文版块标题（``TitlePage``/``Copyright``/``目录``…）；
    - 教材盒状小标题（``学习目标``/``停下来检查一下``/``关键术语``/``思考题``/
      ``推荐阅读``/``总结``/``本章回顾``…，含英文对应词）；
    - 超长标题（> :data:`MAX_TITLE_LEN` 字符）；
    - 句子特征：含句号/分号；或较长且含逗号/顿号；或全小写超长英文句；
    - 以连字符结尾的 OCR 断行残片；OCR 罗马页码 + "目录"（``xxiv目录``）。

    >>> is_noise_title("图4.1 人类神经系统")
    True
    >>> is_noise_title("第7章 现代生活中的心理调适")
    False
    """
    t = normalize_title(title)
    if not t:
        return True
    if len(t) == 1:
        return t not in _ONE_CHAR_OK
    if len(t) > MAX_TITLE_LEN:
        return True

    low = t.lower()
    if _PURE_NUMBER_SYMBOL_RE.match(t) or _PURE_ROMAN_RE.match(t):
        return True
    if _FIG_TABLE_RE.match(t):
        return True
    if low in _NOISE_TITLES:
        return True
    if _TOC_LEFTOVER_RE.match(t):
        return True
    if _is_box_heading(t):
        return True

    # 句子特征。结构性编号标题豁免“长句逗号/小写句”判定（否则英文教材的合法章标题
    # "2. Music, language, and meaning"、"Chapter 3: Methods, data, and analysis"
    # 会被整章误删）；句号/分号仍是任何标题的硬噪声信号。
    if _SENT_END_RE.search(t):
        return True
    if not is_structural_title(t):
        if len(t) > _LONG_SENTENCE_PUNCT_LEN and _MID_PUNCT_RE.search(t):
            return True
        if len(t) > 20 and t.endswith("-"):
            return True
        if _ALL_LOWER_SENTENCE_RE.match(t):
            return True
    elif len(t) > 20 and t.endswith("-"):
        return True
    return False


def _is_box_heading(t: str) -> bool:
    """盒状小标题：精确命中，或盒状词后跟短后缀（"学习目标与本章大纲"、"总结："）。"""
    low = t.lower()
    for box in _BOX_HEADINGS:
        if low == box:
            return True
        if (
            len(t) <= len(box) + _BOX_SUFFIX_MAX
            and low.startswith(box)
            and _BOX_PREFIX_TAIL_RE.match(t[len(box):])
        ):
            return True
    return False


# ============================================================
# 三、结构性标题判定 is_structural_title（strict 模式用）
# ============================================================

_STRUCT_NUMBERED_RE = re.compile(
    r"^(?:"
    r"(?:模块|单元)\s*[0-9]+(?:[.．][0-9]+)*"          # 模块N.M / 单元N
    r"|第\s*[" + _CN_NUM + r"0-9]+\s*[节回]"           # 第X节 / 第X回
    r"|第\s*[" + _CN_NUM + r"0-9]+\s*[章部篇卷编]"       # 第X章（作为节时也视为结构编号）
    r"|[0-9]+(?:\s*[.．]\s*[0-9]+)+"                  # 1.2 / 1.2.3
    r"|[0-9]+\s*[、.．]\s*\S"                          # 1. / 1、 标题
    r"|[" + _CN_NUM + r"]{1,3}\s*[、.．]\s*\S"          # 一、标题
    r"|[（(]\s*[" + _CN_NUM + r"0-9]+\s*[)）]"          # （1）
    r")\s*\S"
)
_STRUCT_ENGLISH_RE = re.compile(
    r"^(?:chapter|part|unit|section|lesson|module|appendix)\s+"
    r"(?:[0-9]+|[ivxlcdm]+|one|two|three|four|five|six|seven|eight|nine|ten)\b",
    re.IGNORECASE,
)
_PART_TITLE_RE = re.compile(
    r"^(?:第\s*[" + _CN_NUM + r"0-9]+\s*(?:部分|编|部|篇|卷)|part\s+[ivxlcdm0-9]+)\b",
    re.IGNORECASE,
)
_BARE_CHAPTER_RE = re.compile(
    r"^(?:第\s*[" + _CN_NUM + r"0-9]+\s*[章部篇卷编回]"
    r"|(?:part|chapter|unit)\s+(?:[0-9]+|[ivxlcdm]+))$",
    re.IGNORECASE,
)


def is_structural_title(title) -> bool:
    """标题是否「看编号就能定位」的结构性标题（strict 模式下保留的节）。

    覆盖：``模块N.M``、``单元N``、``第X节``、``第X章``、``1.2``、``1.2.3``、
    ``1.``、``一、``、``（1）``、``Chapter/Part/Unit/Section/Lesson/Module N``。

    >>> is_structural_title("模块2.1 神经细胞")
    True
    >>> is_structural_title("心理学与身体健康")
    False
    """
    t = normalize_title(title)
    if not t:
        return False
    if _STRUCT_NUMBERED_RE.match(t):
        return True
    return bool(_STRUCT_ENGLISH_RE.match(t))


# ============================================================
# 四、标题序列 → 目录树 tree_from_headings
# ============================================================

def _heading_level_of(item):
    """从 heading 里取层级（int 1–6）；非法返回 None。"""
    if isinstance(item, dict):
        lv = item.get("level", item.get("tag"))
    elif isinstance(item, (tuple, list)) and item:
        lv = item[0]
    else:
        return None
    if isinstance(lv, str):
        m = re.fullmatch(r"[hH]?([1-6])", lv.strip())
        return int(m.group(1)) if m else None
    try:
        n = int(lv)
    except (TypeError, ValueError):
        return None
    return n if 1 <= n <= 6 else None


def _heading_title_href_of(item):
    """从 heading 里取 (title, href)：dict 用 title/text、href/id/file；tuple 为 (lv,title,href)。"""
    if isinstance(item, dict):
        title = item.get("title")
        if not isinstance(title, str) or not title:
            title = item.get("text") or ""
        href = item.get("href")
        if not isinstance(href, str) or not href:
            file = item.get("file") or item.get("file_name") or ""
            hid = item.get("id") or ""
            if file:
                href = f"{file}#{hid}" if hid else file
            else:
                href = ""
        return title, href
    if isinstance(item, (tuple, list)):
        if len(item) >= 3:
            return item[1] or "", item[2] or ""
        if len(item) >= 2:
            return item[1] or "", ""
    return "", ""


def tree_from_headings(headings, chapter_level=None):
    """把「按文档顺序排列的原始标题序列」构建成两级目录树（未清洗）。

    Args:
        headings: 可迭代的标题项，按 EPUB spine 文档顺序排列。每项可以是

            - ``dict``：``{"level": 1|"h1"|…, "title"/"text": str, "href": str}``，
              ``href`` 也可由 ``file`` + ``id`` 组合；``level`` 支持 ``"h1"`` 或 1；
            - ``tuple``/``list``：``(level, title, href)`` 或 ``(level, title)``。

        chapter_level: 章级标题的层级（1–6）。默认取出现的最小层级（通常是 h1）。
            出版社原版书若用 h1 表示「部分」、h2 表示「章」，可传 ``chapter_level=2``。

    Returns:
        节点列表（树根数组）。规则：

        - 层级 ``<= chapter_level`` 的标题开启新的顶层章节点（比章级更浅的也算章）；
        - 比章级更深的标题挂到当前章下作为节（h3/h4 也会被收为节，
          可见层级由 :func:`clean_tree` 的 ``max_depth`` 裁剪）；
        - 第一个章级标题之前的标题按「前置辅文」处理：各自成为顶层 ``kind="front"``
          节点，比它更深的标题挂到该前置节点下（供下游按 allowlist 保留前言/序等）。

    本函数**不做**噪声过滤与去重（那是 :func:`clean_tree` 的职责），
    只负责结构归位，因此输出可能仍含重复/脏标题，便于统计「清洗前」形态。
    """
    items = []
    for h in headings or []:
        level = _heading_level_of(h)
        if level is None:
            continue
        title, href = _heading_title_href_of(h)
        if not isinstance(title, str) or not title.strip():
            continue
        items.append((level, title, href))
    if not items:
        return []

    if chapter_level is None:
        base = min(level for level, _, _ in items)
    else:
        try:
            base = int(chapter_level)
        except (TypeError, ValueError):
            base = min(level for level, _, _ in items)

    nodes = []
    cur = None          # 当前上下文节点（章或前置辅文）
    cur_level = None    # 当前上下文节点的标题层级
    cur_is_front = False

    for level, title, href in items:
        if cur is None:
            # 全书第一个标题：深层标题 → 前置辅文；否则直接开章
            if level > base:
                cur = _make_node(title, href, level, "front")
                cur_is_front = True
                cur_level = level
                nodes.append(cur)
            else:
                cur = _make_node(title, href, level, "chapter")
                cur_is_front = False
                cur_level = level
                nodes.append(cur)
            continue

        if cur_is_front:
            # 真正的章级标题出现 → 退出前置辅文模式（否则显式 chapter_level 比首个标题
            # 更浅时，后面所有章都会被误标成 front，整本书被 allowlist 过滤误删）
            if level <= base:
                cur = _make_node(title, href, level, "chapter")
                cur_is_front = False
                cur_level = level
                nodes.append(cur)
                continue
            # 前置区：同级或更浅 → 新的前置条目；更深 → 挂到前置条目下
            if level <= cur_level:
                cur = _make_node(title, href, level, "front")
                cur_level = level
                nodes.append(cur)
            else:
                cur["children"].append(_make_node(title, href, level, "section"))
            continue

        if level <= base:
            cur = _make_node(title, href, level, "chapter")
            cur_is_front = False
            cur_level = level
            nodes.append(cur)
        else:
            cur["children"].append(_make_node(title, href, level, "section"))

    return nodes


def _make_node(title: str, href: str, level=None, kind=None) -> dict:
    """构造一个符合 schema 的节点（children 恒为 list）。"""
    node = {"title": title, "href": href or "", "children": []}
    if level is not None:
        node["level"] = level
    if kind:
        node["kind"] = kind
    return node


# ============================================================
# 五、目录树清洗 clean_tree
# ============================================================

def clean_tree(tree, repeated=None, max_depth=MAX_DEPTH, strict=False,
               hard_limit=MAX_ENTRIES_HARD):
    """清洗目录树：规范化标题、丢噪声、去重、压缩到最多 ``max_depth`` 级、必要时收窄。

    清洗流水线（顺序固定，纯函数、不修改入参）：

    1. 递归规范化每个节点标题（:func:`normalize_title`），空标题节点直接丢弃；
    2. 丢噪声标题（:func:`is_noise_title`）、丢与父标题完全相同的子节点；
    3. 同一父节点下同名子节点只保留第一次出现；顶层同名章同样只保留第一次；
    4. 节级「模板性重复标题」丢弃：标题在树中出现 >= :data:`REPEAT_MIN` 次且
       不是结构性编号标题（编号题可能在不同章下合法重名）；``repeated`` 参数可
       由调用方补充「已知重复」标题集合，其中的标题在节级一律丢弃；
    5. 裁到 ``max_depth`` 级（超深节点保留自身、砍掉其子节点）；
    6. **strict 模式**：显式 ``strict=True``，或清洗后总条目 > :data:`MAX_ENTRIES`
       （250）时自动生效 —— 保留全部章（顶层节点），节只保留
       :func:`is_structural_title` 为真的编号/结构性标题，其余节丢弃；
    7. **硬上限降级**：经过第 6 步后总条目仍 > ``hard_limit``（默认
       :data:`MAX_ENTRIES_HARD` = 400）时，降级为 **chapters-only** —— 章全部保留、
       所有节（children）丢弃。用于「全书每一条节标题都带编号」的教材：strict 过滤
       不掉编号节时，用它把目录压回可读规模（库修复里 B070 等超长 TOC 书命中）。

    Args:
        tree: 节点列表（或单个节点 dict）；节点 schema 见模块 docstring。
        repeated: 可选，调用方已知的重复标题集合。可为
            ``set/list/tuple``（标题集合）、``dict``/``Counter``（标题 → 次数，
            次数 >= :data:`REPEAT_MIN` 的算重复）。标题会先规范化再比较。
        max_depth: 最大可见层级，默认 2（章 → 节）。
        strict: 强制 strict 模式（默认 False；但总条目 > 250 会自动开启）。
        hard_limit: strict 收窄后的条目硬上限，默认 :data:`MAX_ENTRIES_HARD`
            （400）。超过则降级 chapters-only（章全保留、节全丢）。传 ``None``
            或 ``<=0`` 关闭该降级。

    Returns:
        新的节点列表，JSON 可序列化；只含 ``title``/``href``/``children``
        及输入里保留的 ``level``/``kind``。

    Notes:
        - 返回的树满足 :func:`validate_tree` 的基本 schema（空标题/父子同名等已消除）；
        - 章数本身超过 ``hard_limit`` 时无法再压缩：章全保留，结果条目数 = 章数；
        - 总条目在 251–400 之间的目录保持 strict 后的形态（最多 :data:`MAX_ENTRIES_HARD`
          条），这是「章全保留 + 编号节」的合理上限。
    """
    nodes = _as_node_list(tree)
    if not nodes:
        return []
    try:
        depth_limit = max(1, int(max_depth))
    except (TypeError, ValueError):
        depth_limit = MAX_DEPTH
    repeated_set = _normalize_repeated(repeated)
    title_counts = {}
    _count_titles(nodes, title_counts)

    cleaned = _clean_nodes(
        nodes,
        parent_title="",
        depth=1,
        max_depth=depth_limit,
        repeated_set=repeated_set,
        title_counts=title_counts,
    )
    cleaned = _dedupe_siblings(cleaned)

    total = _count_entries(cleaned)
    if strict or total > MAX_ENTRIES:
        cleaned = _apply_strict(cleaned)
        total = _count_entries(cleaned)

    # 7) 硬上限：strict 后仍超限 → chapters-only（章全保留、节全丢）
    try:
        hard = int(hard_limit) if hard_limit is not None else 0
    except (TypeError, ValueError):
        hard = MAX_ENTRIES_HARD
    if hard > 0 and total > hard:
        cleaned = _drop_all_children(cleaned)
    return cleaned


def _as_node_list(tree) -> list:
    """把输入统一成节点 list（单个 dict 包成 [dict]；非法项忽略）。"""
    if isinstance(tree, dict):
        return [tree]
    if isinstance(tree, (list, tuple)):
        return [n for n in tree if isinstance(n, dict)]
    return []


def _normalize_repeated(repeated) -> set:
    """把 ``repeated`` 参数统一成「应丢弃标题」集合（标题已规范化）。"""
    out = set()
    if not repeated:
        return out
    if isinstance(repeated, dict):  # dict / collections.Counter
        for k, v in repeated.items():
            try:
                cnt = int(v)
            except (TypeError, ValueError):
                cnt = 0
            if cnt >= REPEAT_MIN:
                t = normalize_title(k)
                if t:
                    out.add(t)
        return out
    for item in repeated:
        if isinstance(item, (tuple, list)) and len(item) >= 2:
            # (title, count) 序列
            title, cnt = item[0], item[1]
            try:
                n = int(cnt)
            except (TypeError, ValueError):
                n = 0
            if n >= REPEAT_MIN:
                t = normalize_title(title)
                if t:
                    out.add(t)
        else:
            t = normalize_title(item)
            if t:
                out.add(t)
    return out


def _count_titles(nodes, counts, depth=1) -> None:
    """统计全树规范化标题出现次数（用于识别模板性重复标题）。"""
    for raw in nodes:
        if not isinstance(raw, dict):
            continue
        title = normalize_title(raw.get("title") or raw.get("text") or "")
        if title:
            counts[title] = counts.get(title, 0) + 1
        children = raw.get("children") or []
        if isinstance(children, (list, tuple)):
            _count_titles(children, counts, depth + 1)


def _count_entries(nodes) -> int:
    """统计节点数（含所有后代）。"""
    total = 0
    for n in nodes:
        total += 1
        total += _count_entries(n.get("children") or [])
    return total


def _clean_nodes(nodes, parent_title, depth, max_depth, repeated_set,
                 title_counts) -> list:
    """递归清洗节点列表（:func:`clean_tree` 的内部实现）。"""
    out = []
    seen = set()
    for raw in nodes:
        if not isinstance(raw, dict):
            continue
        raw_title = raw.get("title")
        if not isinstance(raw_title, str) or not raw_title:
            raw_title = raw.get("text") or ""
        title = normalize_title(raw_title)
        if not title:
            continue  # 空标题
        if is_noise_title(title):
            continue
        # 与父标题完全相同 → 删（消除 Section+Link 同名重复）
        if parent_title and title == parent_title:
            continue
        # 同一父节点下同名只留第一个
        if title in seen:
            continue
        # 节级模板性重复标题
        if depth > 1 and not is_structural_title(title):
            if title in repeated_set:
                continue
            if title_counts.get(title, 0) >= REPEAT_MIN:
                continue
        # 节级的裸"第X章"/"Part N"页眉（父节点是"部分"级时除外：那可能是真章）
        if depth > 1 and _BARE_CHAPTER_RE.match(title):
            if not _PART_TITLE_RE.match(parent_title or ""):
                continue

        children = []
        raw_children = raw.get("children") or []
        if depth < max_depth and isinstance(raw_children, (list, tuple)):
            children = _clean_nodes(
                raw_children,
                parent_title=title,
                depth=depth + 1,
                max_depth=max_depth,
                repeated_set=repeated_set,
                title_counts=title_counts,
            )
        node = {"title": title, "href": raw.get("href") or ""}
        if "level" in raw:
            lv = raw.get("level")
            if isinstance(lv, (int, str)):
                node["level"] = lv
        if "kind" in raw:
            kind = raw.get("kind")
            if isinstance(kind, str):
                node["kind"] = kind
        node["children"] = children
        out.append(node)
        seen.add(title)
    return out


def _dedupe_siblings(nodes) -> list:
    """递归去重同一父下的同名节点（保留第一次出现）。"""
    out = []
    seen = set()
    for node in nodes:
        title = node.get("title") or ""
        if title in seen:
            continue
        seen.add(title)
        node = dict(node)
        node["children"] = _dedupe_siblings(node.get("children") or [])
        out.append(node)
    return out


def _apply_strict(nodes) -> list:
    """strict 模式：保留全部顶层章，节只保留结构性编号标题。"""
    out = []
    for node in nodes:
        node = dict(node)
        children = node.get("children") or []
        kept = [c for c in children if is_structural_title(c.get("title") or "")]
        node["children"] = kept
        out.append(node)
    return out


def _drop_all_children(nodes) -> list:
    """chapters-only 降级：保留所有顶层章，丢弃全部节（children 清空）。"""
    out = []
    for node in nodes:
        node = dict(node)
        node["children"] = []
        out.append(node)
    return out


# ============================================================
# 六、渲染：EPUB3 nav.xhtml / EPUB2 NCX
# ============================================================

def _esc(s, quote: bool = False) -> str:
    """XML/HTML 转义（``quote=True`` 用于属性值）。"""
    return _html.escape("" if s is None else str(s), quote=quote)


def _iter_nodes(nodes):
    """深度优先遍历节点（供渲染/统计复用）。"""
    for n in nodes:
        yield n
        yield from _iter_nodes(n.get("children") or [])


def _tree_depth(nodes) -> int:
    """树的最大层级（空树 → 0；章 → 1）。"""
    depth = 0
    for n in nodes:
        depth = max(depth, 1 + _tree_depth(n.get("children") or []))
    return depth


def render_nav_xhtml(tree, title="目录", lang="zh") -> str:
    """把目录树渲染为 EPUB3 Navigation Document（``nav.xhtml``）字符串。

    输出为合法 XML 的 XHTML5：``html`` 带 xhtml 命名空间与 ``epub`` 命名空间，
    ``<nav epub:type="toc" id="toc">`` + ``<h2>`` 标题 + 嵌套 ``<ol>``；每个节点渲染
    为 ``<li><a href="…">标题</a>``，有子节点时追加嵌套 ``<ol>``（因此不会出现
    「父标题 + 同名子标题」的重复）；``href`` 为空的节点退化为 ``<span>``。

    Args:
        tree: 清洗后的节点列表（:func:`clean_tree` 的输出）。
        title: 导航标题（同时用作 ``<title>`` 与 ``<h2>``），默认 ``"目录"``。
        lang: 语言标签，默认 ``"zh"``。

    Returns:
        完整 XHTML 文本（带 XML 声明）。可由下游直接写入 zip。
    """
    nodes = _as_node_list(tree)
    body = _render_ol(nodes, 0)
    head_title = _esc(title or "目录")
    lang_attr = _esc(lang or "zh", quote=True)
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        "<!DOCTYPE html>\n"
        '<html xmlns="http://www.w3.org/1999/xhtml" '
        'xmlns:epub="http://www.idpf.org/2007/ops" '
        f'lang="{lang_attr}" xml:lang="{lang_attr}">\n'
        "<head>\n"
        '<meta charset="utf-8"/>\n'
        f"<title>{head_title}</title>\n"
        "</head>\n"
        "<body>\n"
        '<nav epub:type="toc" id="toc">\n'
        f"<h2>{head_title}</h2>\n"
        f"{body}"
        "</nav>\n"
        "</body>\n"
        "</html>"
    )


def _render_ol(nodes, depth: int) -> str:
    """递归渲染 ``<ol>…</ol>``；depth>=MAX_DEPTH 时不再展开子节点。"""
    pad = "  " * (depth + 1)
    lines = [pad + "<ol>"]
    for node in nodes:
        title = _esc(node.get("title") or "")
        href = node.get("href") or ""
        children = node.get("children") or []
        if href:
            a = f'<a href="{_esc(href, quote=True)}">{title}</a>'
        else:
            a = f"<span>{title}</span>"
        inner = _render_ol(children, depth + 1) if children else ""
        if inner:
            lines.append(pad + "  <li>" + a)
            lines.append(inner)
            lines.append(pad + "  </li>")
        else:
            lines.append(pad + "  <li>" + a + "</li>")
    lines.append(pad + "</ol>")
    return "\n".join(lines) + "\n"


def render_ncx(tree, title="目录", identifier="", lang="zh") -> str:
    """把目录树渲染为 DAISY/EPUB2 NCX（``toc.ncx``, version 2005-1）字符串。

    输出结构：``ncx`` 命名空间 ``http://www.daisy.org/z3986/2005/ncx/``，
    ``head`` 内 ``dtb:uid`` = 传入的 identifier、``dtb:depth`` = 实际层级，
    ``docTitle``，``navMap`` 下按先序递归生成 ``navPoint``（``playOrder`` 从 1 连续递增，
    id 为 ``navPoint-1`` … 确定性生成）。

    Args:
        tree: 清洗后的节点列表。
        title: 书名（写入 ``docTitle``）。
        identifier: 电子书唯一标识（EPUB OPF 的 unique-identifier），一般由调用方传入。
        lang: 语言标签，默认 ``"zh"``。

    Returns:
        完整 NCX XML 文本（带 XML 声明）。
    """
    nodes = _as_node_list(tree)
    lang_attr = _esc(lang or "zh", quote=True)
    depth = max(1, _tree_depth(nodes))
    counter = [0]

    def _nav_points(items, pad):
        chunks = []
        for node in items:
            counter[0] += 1
            order = counter[0]
            title_txt = _esc(node.get("title") or "")
            href = node.get("href") or ""
            href = href or _first_href(node) or "#"
            chunks.extend(
                [
                    f'{pad}<navPoint id="navPoint-{order}" playOrder="{order}">',
                    f"{pad}  <navLabel><text>{title_txt}</text></navLabel>",
                    f'{pad}  <content src="{_esc(href, quote=True)}"/>',
                ]
            )
            children = node.get("children") or []
            if children:
                chunks.extend(_nav_points(children, pad + "  "))
            chunks.append(pad + "</navPoint>")
        return chunks

    nav_map = "\n".join(_nav_points(nodes, "    "))
    if nav_map:
        nav_map += "\n"
    return (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1" '
        f'lang="{lang_attr}" xml:lang="{lang_attr}">\n'
        "<head>\n"
        f'  <meta name="dtb:uid" content="{_esc(identifier, quote=True)}"/>\n'
        f'  <meta name="dtb:depth" content="{depth}"/>\n'
        '  <meta name="dtb:totalPageCount" content="0"/>\n'
        '  <meta name="dtb:maxPageNumber" content="0"/>\n'
        "</head>\n"
        f'<docTitle><text>{_esc(title or "")}</text></docTitle>\n'
        "<navMap>\n"
        f"{nav_map}"
        "</navMap>\n"
        "</ncx>"
    )


def _first_href(node) -> str:
    """取节点自身或后代的第一个可用 href（渲染 NCX 空 href 时兜底）。"""
    href = node.get("href") or ""
    if href:
        return href
    for child in node.get("children") or []:
        href = _first_href(child)
        if href:
            return href
    return ""


# ============================================================
# 七、转换为 ebooklib toc：to_ebooklib_toc
# ============================================================

def to_ebooklib_toc(tree):
    """把目录树转换为 ``ebooklib`` 的 ``book.toc`` 结构。

    - 有子节点的节点 → ``(epub.Section(title, href), (子项, …))``；
    - 无子节点 → ``epub.Link(href, title, uid)``（uid 由标题+href 的 md5 派生，
      确定且唯一）；
    - 防御性兜底：若某节点唯一的子节点与它同名（未经过 :func:`clean_tree` 的脏树），
      直接输出 ``Link``，绝不产生「父 Section + 同名子 Link」的重复目录项。

    Args:
        tree: 节点列表（:func:`clean_tree` 的输出最理想）。

    Returns:
        ``tuple``，可直接赋值给 ``book.toc``。注意本函数需要已安装 ebooklib；
        未安装时抛出 ``ImportError``（模块其余部分仅依赖标准库）。
    """
    from ebooklib import epub  # 惰性导入：保持本模块在无 ebooklib 环境可导入

    nodes = _as_node_list(tree)
    used_uids = set()

    def _uid(kind: str, title: str, href: str) -> str:
        base = "toc-" + hashlib.md5(
            f"{kind}|{title}|{href}".encode()
        ).hexdigest()[:10]
        cand = base
        i = 2
        while cand in used_uids:
            cand = f"{base}-{i}"
            i += 1
        used_uids.add(cand)
        return cand

    def _convert(items):
        out = []
        for node in items:
            title = node.get("title") or ""
            href = node.get("href") or ""
            children = node.get("children") or []
            # 脏树兜底：唯一子节点与父同名 → 只保留一个链接
            if len(children) == 1 and normalize_title(
                children[0].get("title") or ""
            ) == normalize_title(title):
                children = []
            if children:
                section = epub.Section(title, href)
                out.append((section, tuple(_convert(children))))
            else:
                out.append(epub.Link(href, title, _uid("link", title, href)))
        return out

    return tuple(_convert(nodes))


# ============================================================
# 八、校验 validate_tree / 统计 stats
# ============================================================

def validate_tree(tree):
    """校验目录树的 schema 与质量，返回问题字符串列表（空列表 = 通过）。

    检查项：

    - 输入是节点 list / 单个节点 dict；节点是 dict；
    - ``title`` 为非空字符串（规范化后非空、不含换行）；
    - ``href`` 为字符串（允许空串，但会以 warning 形式列出）；
    - ``children`` 为 list；
    - 可见层级不超过 :data:`MAX_DEPTH`；
    - 同一父节点下无同名节点；子节点标题不与父节点相同；
    - 全树无完全相同的 ``(title, href)`` 重复项。

    Returns:
        list[str]：问题描述（中文）。空列表表示无问题。
    """
    problems = []
    if isinstance(tree, dict):
        nodes = [tree]
    elif isinstance(tree, (list, tuple)):
        nodes = list(tree)
    else:
        return ["根节点必须是节点列表或节点 dict"]

    seen_pairs = set()

    def _walk(items, depth, parent_title):
        if depth > MAX_DEPTH:
            problems.append(f"目录层级超过 {MAX_DEPTH} 级（{depth} 级尚存节点）")
            return
        local = set()
        for node in items:
            if not isinstance(node, dict):
                problems.append(f"第 {depth} 级存在非法节点（不是 dict）")
                continue
            title = node.get("title")
            if not isinstance(title, str):
                problems.append(f"第 {depth} 级节点 title 不是字符串")
                continue
            norm = normalize_title(title)
            if not norm:
                problems.append(f"第 {depth} 级存在空标题节点")
                continue
            if "\n" in title or "\r" in title:
                problems.append(f"标题含换行：{title[:40]!r}")
            if is_noise_title(norm):
                problems.append(f"噪声标题：{title[:40]!r}")
            if parent_title and norm == parent_title:
                problems.append(f"子节点标题与父节点相同：{title[:40]!r}")
            if norm in local:
                problems.append(f"同一父节点下重复标题：{title[:40]!r}")
            local.add(norm)
            href = node.get("href")
            if not isinstance(href, str):
                problems.append(f"节点 href 不是字符串：{title[:40]!r}")
            elif not href:
                problems.append(f"节点缺少 href：{title[:40]!r}")
            children = node.get("children")
            if not isinstance(children, (list, tuple)):
                problems.append(f"节点 children 不是列表：{title[:40]!r}")
                continue
            pair = (norm, href if isinstance(href, str) else "")
            if pair in seen_pairs:
                problems.append(f"重复目录项（同标题同 href）：{title[:40]!r}")
            seen_pairs.add(pair)
            if children:
                _walk(children, depth + 1, norm)

    _walk(nodes, 1, "")
    return problems


def stats(tree):
    """统计目录树规模，返回 dict（便于 before/after 报告与测试断言）。

    Returns:
        dict，键含义：

        - ``entries``：总条目数（含所有层级）；
        - ``top_level``：顶层条目数（章/前置辅文）；
        - ``sections``：节级条目数（entries - top_level）；
        - ``max_depth``：实际最大层级（空树 0）；
        - ``duplicate_titles``：规范化后重复标题的条数（重复次数之和 - 去重数）；
        - ``empty_titles``：空标题节点数；
        - ``long_titles``：超过 :data:`MAX_TITLE_LEN` 的标题数。
    """
    nodes = _as_node_list(tree)
    titles = []
    empty = 0
    long_titles = 0
    for n in _iter_nodes(nodes):
        raw = n.get("title") or ""
        t = normalize_title(raw)
        if not t:
            empty += 1
        if len(t) > MAX_TITLE_LEN:
            long_titles += 1
        titles.append(t)
    unique = len(set(titles))
    entries = len(titles)
    top_level = len(nodes)
    return {
        "entries": entries,
        "top_level": top_level,
        "sections": max(0, entries - top_level),
        "max_depth": _tree_depth(nodes),
        "duplicate_titles": max(0, entries - unique),
        "empty_titles": empty,
        "long_titles": long_titles,
    }
