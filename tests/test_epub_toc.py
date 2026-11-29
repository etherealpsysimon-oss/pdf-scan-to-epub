# -*- coding: utf-8 -*-
"""epub_toc TOC 清洗模块的单元回归测试。

覆盖 EPUB 目录的真实缺陷：

- 章无节标题时旧版 nav 出现「父 Section + 同名子 Link」重复项；
- 旧版只收 h2，h3 节标题丢失；
- 标题里的目录页页码/点线/章号空格/“（续）”未清洗；
- 图/表题注、教材盒状标题、超长句、书名页/目录页标题混进目录；
- 条目爆炸（>250）时没有 strict 收窄；
- 渲染出的 ``nav.xhtml`` / ``toc.ncx`` 必须是合法 XML 且两者目录一致。

端到端（``build_epub`` 组装出的 nav/ncx）回归测试见 ``tests/test_epub_builder_toc.py``。
测试不依赖网络/数据库；除 lxml（本项目既有依赖）外只用标准库。
"""

import lxml.etree as ET
import pytest

from pdfscan2epub import epub_toc as T

XHTML = "http://www.w3.org/1999/xhtml"
OPS = "http://www.idpf.org/2007/ops"
NCX = "http://www.daisy.org/z3986/2005/ncx/"


# ============================================================
# 解析辅助
# ============================================================

def _parse(xml):
    """解析 XML 字符串（lxml 不接受 str 里的 encoding 声明，先编码）。"""
    if isinstance(xml, str):
        xml = xml.encode("utf-8")
    return ET.fromstring(xml)


def _flatten_nav(nav_xml):
    """从 ``nav.xhtml`` 文本提取 [(depth, title, href), ...]（按先序）。"""
    root = _parse(nav_xml)
    nav = root.find(".//{%s}nav" % XHTML)
    assert nav is not None, "nav.xhtml 缺少 <nav>"
    assert nav.get("{%s}type" % OPS) == "toc", "nav 缺少 epub:type=toc"
    out = []

    def walk(ol, depth):
        for li in ol:
            if not isinstance(li.tag, str) or not li.tag.endswith("}li"):
                continue
            a = li.find("{%s}a" % XHTML)
            if a is not None:
                title = "".join(a.itertext())
                href = a.get("href") or ""
            else:  # 无 href 节点渲染为 span
                span = li.find("{%s}span" % XHTML)
                title = "".join(span.itertext()) if span is not None else ""
                href = ""
            out.append((depth, title, href))
            for child in li:
                if isinstance(child.tag, str) and child.tag.endswith("}ol"):
                    walk(child, depth + 1)

    for ol in nav:
        if isinstance(ol.tag, str) and ol.tag.endswith("}ol"):
            walk(ol, 1)
    return out


def _flatten_ncx(ncx_xml):
    """从 ``toc.ncx`` 文本提取 [(depth, title, href), ...]（按先序）。"""
    root = _parse(ncx_xml)
    assert root.tag == "{%s}ncx" % NCX, "NCX 根节点命名空间/标签错误"
    nav_map = root.find("{%s}navMap" % NCX)
    assert nav_map is not None, "NCX 缺少 navMap"
    out = []

    def walk(parent, depth):
        for np in parent:
            if not isinstance(np.tag, str) or not np.tag.endswith("}navPoint"):
                continue
            text = np.find("{%s}navLabel/{%s}text" % (NCX, NCX))
            content = np.find("{%s}content" % NCX)
            assert content is not None, "navPoint 缺少 content"
            out.append((depth, "".join(text.itertext()) if text is not None else "",
                        content.get("src") or ""))
            walk(np, depth + 1)

    walk(nav_map, 1)
    return out


# ============================================================
# normalize_title
# ============================================================

@pytest.mark.parametrize(
    "raw, want",
    [
        # 章号与章名粘连 → 补一个空格
        ("第7章现代生活中的心理调适", "第7章 现代生活中的心理调适"),
        ("第 7 章  现代生活中的心理调适", "第7章 现代生活中的心理调适"),
        ("第10章 婚姻与亲密关系（续）", "第10章 婚姻与亲密关系"),
        # 目录页点线 + 页码
        ("第一章..........12", "第一章"),
        ("第一章……12", "第一章"),
        ("1.2 研究方法 .... 45", "1.2 研究方法"),
        # 普通英文标题行尾页码（不能误伤 CHAPTER 3 / Part 1）
        ("The Brain 70", "The Brain"),
        ("Chapter 4 Emotional Development and Temperament 100",
         "Chapter 4 Emotional Development and Temperament"),
        ("CHAPTER 3", "CHAPTER 3"),
        ("Part 1", "Part 1"),
        # 章号丢失的 OCR 残片
        ("第章 友谊与爱情", "友谊与爱情"),
        # 模块编号补空格
        ("模块1.1心理和脑的关系", "模块1.1 心理和脑的关系"),
        ("模块 2.1  神经细胞", "模块2.1 神经细胞"),
        # 行首装饰
        ("……第一章 绪论", "第一章 绪论"),
        # 全角空格 / 悬挂冒号
        ("第一章　绪论", "第一章 绪论"),
        ("The NervousSystem andthe Endocrine System:", "The NervousSystem andthe Endocrine System"),
        # 空输入
        ("", ""),
        ("   \u3000 ", ""),
    ],
)
def test_normalize_title(raw, want):
    assert T.normalize_title(raw) == want
    # 幂等：清洗结果再次清洗不变化
    assert T.normalize_title(want) == want


def test_normalize_title_does_not_eat_numbered_title():
    for title in ("CHAPTER 3", "Part 1", "模块2.1", "第1章 绪论", "1.2 研究方法"):
        assert T.normalize_title(title) == title


# ============================================================
# is_noise_title
# ============================================================

@pytest.mark.parametrize(
    "title",
    [
        "图4.1 人类神经系统",
        "图 1.9 演化树",
        "表3.1",
        "Figure 1.2 The brain",
        "Table 2-1",
        "学习目标",
        "学习目标：",
        "停下来检查一下",
        "停下来检查一下答案",
        "关键术语",
        "思考题",
        "推荐阅读",
        "总结",
        "本章回顾",
        "本章小结",
        "TitlePage",
        "Copyright",
        "BriefContents",
        "Contents",
        "目录",
        "1.",
        "（1）",
        "① ② ③ ⑧",
        "x" * (T.MAX_TITLE_LEN + 1),          # 超长
        "这是一句完整的正文句子，不应该进目录。",  # 句号
        "这是较长的一句话，中间带逗号，明显不应当做节标题，应该被全部过滤",  # 长 + 逗号
    ],
)
def test_is_noise_title_true(title):
    assert T.is_noise_title(title) is True


@pytest.mark.parametrize(
    "title",
    [
        "第7章 现代生活中的心理调适",
        "第1章 绪论",
        "1.1 研究背景",
        "模块2.1 神经细胞",
        "心理学与身体健康",
        "自我",
        "序",
        "参考文献",
        "案例分析",
        "Abnormal Child Psychology",
        # 真实回归：英文教材合法章标题（含 ASCII 逗号/冒号）不得误判为噪声
        "2. Music, language, and meaning",
        "Chapter 3: Methods, data, and analysis",
        "1. Music as a cognitive skill",
        # 出版社原版书里合法的逗号标题（ASCII 逗号不算“长句”信号）
        "Health, Wellness, Thirteenth Edition",
    ],
)
def test_is_noise_title_false(title):
    assert T.is_noise_title(title) is False


@pytest.mark.parametrize(
    "title",
    [
        # 清理原版出版社 nav/NCX 树时：合法前后辅文不得误杀
        "前言",
        "序",
        "译者序",
        "作者序",
        "导言",
        "引言",
        "Preface",
        "Acknowledgements",
        "参考文献",
        "附录",
        "附录 A 术语表",
        "索引",
        "后记",
        "致谢",
        "内容提要",
        "出版说明",
    ],
)
def test_is_noise_title_keeps_front_back_matter(title):
    assert T.is_noise_title(title) is False, "合法前后辅文被误判为噪声: %r" % title


def test_clean_tree_keeps_front_back_matter_but_drops_nav_pages():
    tree = [
        {"title": "TitlePage", "href": "t0.xhtml"},
        {"title": "Copyright", "href": "t1.xhtml"},
        {"title": "Contents", "href": "t2.xhtml"},
        {"title": "前言", "href": "f1.xhtml"},
        {"title": "Preface", "href": "f2.xhtml"},
        {"title": "Acknowledgements", "href": "f3.xhtml"},
        {"title": "第1章 绪论", "href": "c1.xhtml"},
        {"title": "参考文献", "href": "b1.xhtml"},
        {"title": "附录", "href": "b2.xhtml"},
        {"title": "索引", "href": "b3.xhtml"},
        {"title": "后记", "href": "b4.xhtml"},
        {"title": "致谢", "href": "b5.xhtml"},
    ]
    titles = [n["title"] for n in T.clean_tree(tree)]
    for drop in ("TitlePage", "Copyright", "Contents"):
        assert drop not in titles, "目录/书名/版权页标题不应进目录: %r" % drop
    for keep in ("前言", "Preface", "Acknowledgements", "第1章 绪论",
                 "参考文献", "附录", "索引", "后记", "致谢"):
        assert keep in titles, "合法前后辅文被 clean_tree 丢弃: %r" % keep


# ============================================================
# tree_from_headings
# ============================================================

def _heading(level, title, href=None):
    node = {"level": level, "title": title}
    if href is not None:
        node["href"] = href
    return node


def test_tree_from_headings_keeps_h3_sections():
    headings = [
        _heading("h1", "第1章 绪论", "text/c1.xhtml"),
        _heading("h2", "1.1 研究背景", "text/c1.xhtml#s1"),
        _heading("h3", "1.1.1 方法与数据", "text/c1.xhtml#s2"),  # h3 也必须成为节
        _heading("h1", "第2章 方法", "text/c2.xhtml"),
        _heading("h3", "2.1.1 实验设计", "text/c2.xhtml#s3"),
    ]
    tree = T.tree_from_headings(headings)
    assert [n["title"] for n in tree] == ["第1章 绪论", "第2章 方法"]
    assert [c["title"] for c in tree[0]["children"]] == ["1.1 研究背景", "1.1.1 方法与数据"]
    assert [c["title"] for c in tree[1]["children"]] == ["2.1.1 实验设计"]
    # 清洗后 h3 节仍保留（只裁可见层级，不按标签深度丢节）
    clean = T.clean_tree(tree)
    assert [c["title"] for c in clean[0]["children"]] == ["1.1 研究背景", "1.1.1 方法与数据"]


def test_tree_from_headings_front_matter_and_tuple_input():
    headings = [
        (2, "出版说明", "text/front.xhtml#a"),   # 章前 h2 → 前置辅文
        (2, "作者中文版序", "text/front.xhtml#b"),
        (1, "第1章 绪论", "text/c1.xhtml"),
        (2, "1.1 研究背景", "text/c1.xhtml#s1"),
    ]
    tree = T.tree_from_headings(headings)
    assert [n["title"] for n in tree] == ["出版说明", "作者中文版序", "第1章 绪论"]
    assert tree[0].get("kind") == "front"
    assert [c["title"] for c in tree[2]["children"]] == ["1.1 研究背景"]
    # 无 level/title 的脏项应被忽略而不是崩溃
    assert T.tree_from_headings([None, {"level": 9, "title": "x"}, {"title": "无层级"}]) == []


def test_tree_from_headings_chapter_level_override():
    headings = [
        _heading(1, "Part 1 Beginning", "text/p1.xhtml"),
        _heading(2, "Chapter 1 Start", "text/c1.xhtml"),
        _heading(2, "Chapter 2 More", "text/c2.xhtml"),
    ]
    tree = T.tree_from_headings(headings, chapter_level=2)
    assert [n["title"] for n in tree] == ["Part 1 Beginning", "Chapter 1 Start", "Chapter 2 More"]


def test_tree_from_headings_exits_front_mode_on_chapter_level():
    """回归：首个标题比 chapter_level 深时，front 模式必须在第一个章级标题处退出，
    后面的章不能继续被标成 kind=front（否则按 kind 过滤前置辅文时会把整本书的章误删）。"""
    items = [
        _heading(2, "前言", "text/f1.xhtml"),
        _heading(2, "总序", "text/f2.xhtml"),
        _heading(2, "一、学术生平", "text/f3.xhtml"),
        _heading(2, "二、著作", "text/f4.xhtml"),
        _heading(1, "第一章 开始", "text/c1.xhtml"),
        _heading(2, "1.1 小节", "text/c1.xhtml#s1"),
        _heading(1, "第二章 继续", "text/c2.xhtml"),
        _heading(2, "2.1 小节", "text/c2.xhtml#s2"),
    ]
    tree = T.tree_from_headings(items, chapter_level=1)
    assert [n["title"] for n in tree] == [
        "前言", "总序", "一、学术生平", "二、著作", "第一章 开始", "第二章 继续"]
    assert [n.get("kind") for n in tree[:4]] == ["front"] * 4
    assert tree[4].get("kind") == "chapter"
    assert [c["title"] for c in tree[4]["children"]] == ["1.1 小节"]
    assert tree[5].get("kind") == "chapter"
    assert [c["title"] for c in tree[5]["children"]] == ["2.1 小节"]


# ============================================================
# clean_tree
# ============================================================

def test_clean_tree_removes_same_title_child():
    """根因 (a)：章无节标题时不能出现「父 + 同名子」。"""
    tree = [{
        "title": "第1章 只有一个标题的章",
        "href": "text/c1.xhtml",
        "children": [{"title": "第1章 只有一个标题的章", "href": "text/c1.xhtml"}],
    }]
    clean = T.clean_tree(tree)
    assert clean == [{"title": "第1章 只有一个标题的章", "href": "text/c1.xhtml", "children": []}]
    # 不修改入参
    assert tree[0]["children"], "clean_tree 不应原地修改输入树"


def test_clean_tree_filters_noise_dedups_and_drops_bare_headers():
    tree = [{
        "title": "第1章 绪论",
        "href": "text/c1.xhtml",
        "children": [
            {"title": "图4.1 人类神经系统", "href": "text/c1.xhtml#f"},
            {"title": "学习目标", "href": "text/c1.xhtml#b"},
            {"title": "1.1 研究背景", "href": "text/c1.xhtml#s1"},
            {"title": "1.1 研究背景", "href": "text/c1.xhtml#s1-dup"},  # 同父重复
            {"title": "x" * (T.MAX_TITLE_LEN + 10), "href": "text/c1.xhtml#long"},
            {"title": "这是一句正文。", "href": "text/c1.xhtml#sent"},
            {"title": "第2章", "href": "text/c1.xhtml#pagerunning"},  # 裸章号页眉
        ],
    }]
    clean = T.clean_tree(tree)
    assert [c["title"] for c in clean[0]["children"]] == ["1.1 研究背景"]


def test_clean_tree_dedups_top_level_and_repeated_sections():
    tree = [
        {"title": "第1章 甲", "href": "c1.xhtml", "children": [
            {"title": "应用和扩展", "href": "c1.xhtml#a"}]},
        {"title": "第1章 甲", "href": "c1.xhtml"},  # 顶层同名（如书内分卷重复）
        {"title": "第2章 乙", "href": "c2.xhtml", "children": [
            {"title": "应用和扩展", "href": "c2.xhtml#b"}]},
        {"title": "第3章 丙", "href": "c3.xhtml", "children": [
            {"title": "应用和扩展", "href": "c3.xhtml#c"}]},
        {"title": "第4章 丁", "href": "c4.xhtml", "children": [
            {"title": "应用和扩展", "href": "c4.xhtml#d"}]},
    ]
    clean = T.clean_tree(tree)
    assert [n["title"] for n in clean] == ["第1章 甲", "第2章 乙", "第3章 丙", "第4章 丁"]
    # 非编号节标题出现 >=REPEAT_MIN 次 → 视为模板性重复丢弃
    assert all(n["children"] == [] for n in clean)


def test_clean_tree_repeated_arg_drops_named_sections():
    tree = [{"title": "第1章 甲", "href": "c1.xhtml", "children": [
        {"title": "讨论", "href": "c1.xhtml#a"},
        {"title": "1.1 研究背景", "href": "c1.xhtml#b"},
    ]}]
    clean = T.clean_tree(tree, repeated={"讨论": 2})  # dict 次数不足 REPEAT_MIN
    assert [c["title"] for c in clean[0]["children"]] == ["讨论", "1.1 研究背景"]
    clean = T.clean_tree(tree, repeated={"讨论": 5})
    assert [c["title"] for c in clean[0]["children"]] == ["1.1 研究背景"]
    clean = T.clean_tree(tree, repeated=["讨论"])
    assert [c["title"] for c in clean[0]["children"]] == ["1.1 研究背景"]


def test_clean_tree_keeps_numbered_english_chapter_with_comma():
    """回归：带逗号的编号英文章标题不得整章被删。"""
    tree = [
        {
            "title": "2. Music, language, and meaning",
            "href": "text/c2.xhtml",
            "children": [
                {"title": "2.1 Music as a cognitive skill", "href": "text/c2.xhtml#s1"},
                {"title": "2.2 Musical universals", "href": "text/c2.xhtml#s2"},
            ],
        },
        {
            "title": "Chapter 3: Methods, data, and analysis",
            "href": "text/c3.xhtml",
            "children": [
                {"title": "3.1 Experiments", "href": "text/c3.xhtml#s3"},
            ],
        },
    ]
    clean = T.clean_tree(tree)
    assert [n["title"] for n in clean] == [
        "2. Music, language, and meaning",
        "Chapter 3: Methods, data, and analysis",
    ]
    assert [c["title"] for c in clean[0]["children"]] == [
        "2.1 Music as a cognitive skill",
        "2.2 Musical universals",
    ]
    assert [c["title"] for c in clean[1]["children"]] == ["3.1 Experiments"]


def test_clean_tree_max_depth_two():
    tree = [{"title": "第1章 甲", "href": "c1.xhtml", "children": [
        {"title": "1.1 节", "href": "c1.xhtml#s", "children": [
            {"title": "1.1.1 子节", "href": "c1.xhtml#ss"}]}]}]
    clean = T.clean_tree(tree)
    assert clean[0]["children"][0]["children"] == []
    assert T.stats(clean)["max_depth"] == 2


def test_clean_tree_strict_explicit():
    tree = [{"title": "第1章 甲", "href": "c1.xhtml", "children": [
        {"title": "1.2 编号节", "href": "c1.xhtml#a"},
        {"title": "讨论与思考", "href": "c1.xhtml#b"},
    ]}]
    clean = T.clean_tree(tree, strict=True)
    assert [c["title"] for c in clean[0]["children"]] == ["1.2 编号节"]
    # 非 strict 且总量很小 → 两个节都保留
    assert len(T.clean_tree(tree)[0]["children"]) == 2


def _many_sections_tree(chapters, per_chapter):
    """构造 chapters 章、每章 per_chapter 个非编号节（标题各不相同）的树。"""
    return [
        {
            "title": "第%d章 章%d" % (i + 1, i + 1),
            "href": "c%d.xhtml" % (i + 1),
            "children": [
                {"title": "分析话题%d" % j, "href": "c%d.xhtml#%d" % (i + 1, j)}
                for j in range(per_chapter)
            ],
        }
        for i in range(chapters)
    ]


def test_clean_tree_strict_auto_when_over_250_entries():
    tree = _many_sections_tree(2, 125)  # 2 + 250 = 252 > 250 → 自动 strict
    clean = T.clean_tree(tree)
    s = T.stats(clean)
    assert s["entries"] == 2, "超过 250 条时应自动 strict，只保留章"
    assert s["top_level"] == 2

    under = _many_sections_tree(2, 124)  # 2 + 248 = 250，未超过 → 不收窄
    clean_under = T.clean_tree(under)
    assert T.stats(clean_under)["entries"] == 250


def _all_numbered_sections_tree(chapters=8, per_chapter=40, module_per_chapter=4):
    """构造「节标题全是编号型」的树：每章 per_chapter 个 1.1 式节 + module 个 模块N.M 节。

    对应 Lead A/B 实验 D 的输入形态：strict 过滤不掉编号节，需要硬上限兜底。
    """
    tree = []
    for i in range(chapters):
        ch = i + 1
        children = [
            {"title": "%d.%d 小节标题" % (ch, j + 1), "href": "c%d.xhtml#s%d" % (ch, j + 1)}
            for j in range(per_chapter)
        ]
        children += [
            {"title": "模块%d.%d 重点" % (ch, k + 1), "href": "c%d.xhtml#m%d" % (ch, k + 1)}
            for k in range(module_per_chapter)
        ]
        tree.append({
            "title": "第%d章 章%d" % (ch, ch),
            "href": "c%d.xhtml" % ch,
            "children": children,
        })
    return tree


def test_clean_tree_all_numbered_sections_respect_hard_limit():
    """编号型节很多时 strict 不会收缩，但结果必须受硬上限约束（<= MAX_ENTRIES_HARD）。"""
    tree = _all_numbered_sections_tree()  # 8 + 8×(40+4) = 360 条
    clean = T.clean_tree(tree)
    s = T.stats(clean)
    assert s["top_level"] == 8
    assert s["entries"] == 360, "360 条（<= 硬上限 400）应保留编号节的 strict 形态"
    assert s["entries"] <= T.MAX_ENTRIES_HARD


def test_clean_tree_hard_limit_falls_back_to_chapters_only():
    """strict 后仍超硬上限 → chapters-only：章全保留、节全丢。"""
    tree = _all_numbered_sections_tree(per_chapter=60, module_per_chapter=0)  # 8 + 480 = 488 > 400
    clean = T.clean_tree(tree)
    s = T.stats(clean)
    assert s["top_level"] == 8
    assert s["entries"] == 8
    assert s["sections"] == 0
    assert [len(n["children"]) for n in clean] == [0] * 8


def test_clean_tree_hard_limit_custom_and_disable():
    tree = _all_numbered_sections_tree()  # 360 条
    # 自定义更低硬上限 → 直接 chapters-only
    assert T.stats(T.clean_tree(tree, hard_limit=100))["entries"] == 8
    # None / <=0 关闭降级
    assert T.stats(T.clean_tree(tree, hard_limit=None))["entries"] == 360
    assert T.stats(T.clean_tree(tree, hard_limit=0))["entries"] == 360


def test_clean_tree_strict_keeps_structural_sections():
    tree = [{"title": "第1章 甲", "href": "c1.xhtml", "children": [
        {"title": "模块1.1 神经细胞", "href": "c1.xhtml#a"},
        {"title": "第2节 研究方法", "href": "c1.xhtml#b"},
        {"title": "Chapter 3 Method", "href": "c1.xhtml#c"},
        {"title": "普通描述性标题", "href": "c1.xhtml#d"},
    ]}]
    clean = T.clean_tree(tree, strict=True)
    assert [c["title"] for c in clean[0]["children"]] == [
        "模块1.1 神经细胞", "第2节 研究方法", "Chapter 3 Method"]


# ============================================================
# 渲染：nav.xhtml / toc.ncx
# ============================================================

def _sample_clean_tree():
    tree = [
        {"title": "第1章 绪论", "href": "text/chap_0001.xhtml", "children": [
            {"title": "1.1 研究背景", "href": "text/chap_0001.xhtml#sec-a"},
            {"title": "1.2 研究方法", "href": "text/chap_0001.xhtml#sec-b"},
        ]},
        {"title": "第2章 方法", "href": "text/chap_0002.xhtml", "children": []},
    ]
    return T.clean_tree(tree)


def test_render_nav_xhtml_structure():
    tree = _sample_clean_tree()
    nav = T.render_nav_xhtml(tree, "目录", "zh")
    root = _parse(nav)
    assert root.tag == "{%s}html" % XHTML
    assert root.get("lang") == "zh"
    nav_el = root.find(".//{%s}nav" % XHTML)
    assert nav_el is not None
    assert nav_el.get("{%s}type" % OPS) == "toc"
    h2 = nav_el.find("{%s}h2" % XHTML)
    assert "".join(h2.itertext()) == "目录"
    entries = _flatten_nav(nav)
    assert [t for _, t, _ in entries] == ["第1章 绪论", "1.1 研究背景", "1.2 研究方法", "第2章 方法"]
    assert [d for d, _, _ in entries] == [1, 2, 2, 1]


def test_render_ncx_parse_playorder_and_uid():
    tree = _sample_clean_tree()
    ncx = T.render_ncx(tree, "测试书", "urn:uuid:1234", "zh")
    root = _parse(ncx)
    assert root.tag == "{%s}ncx" % NCX
    uid = root.find(".//{%s}meta[@name='dtb:uid']" % NCX)
    assert uid is not None and uid.get("content") == "urn:uuid:1234"
    depth = root.find(".//{%s}meta[@name='dtb:depth']" % NCX)
    assert depth is not None and depth.get("content") == "2"
    doc_title = root.find("{%s}docTitle/{%s}text" % (NCX, NCX))
    assert "".join(doc_title.itertext()) == "测试书"
    points = root.findall(".//{%s}navPoint" % NCX)
    assert [p.get("playOrder") for p in points] == [str(i) for i in range(1, len(points) + 1)]
    assert len({p.get("id") for p in points}) == len(points), "navPoint id 必须唯一"


def test_nav_and_ncx_equivalent():
    tree = _sample_clean_tree()
    nav_entries = _flatten_nav(T.render_nav_xhtml(tree, "目录", "zh"))
    ncx_entries = _flatten_ncx(T.render_ncx(tree, "目录", "id-1", "zh"))
    assert [(d, t) for d, t, _ in nav_entries] == [(d, t) for d, t, _ in ncx_entries]
    assert [h for _, _, h in nav_entries] == [h for _, _, h in ncx_entries]


def test_render_escapes_special_characters():
    tree = [{"title": 'A & B <C> "D"', "href": 'text/a.xhtml#x&y', "children": []}]
    nav = T.render_nav_xhtml(tree, "目录 & 更多", "zh")
    ncx = T.render_ncx(tree, "书 & 名", "id&1", "zh")
    nav_entries = _flatten_nav(nav)
    ncx_entries = _flatten_ncx(ncx)
    assert nav_entries[0][1] == 'A & B <C> "D"'
    assert nav_entries[0][2] == "text/a.xhtml#x&y"
    assert ncx_entries[0][1] == 'A & B <C> "D"'


def test_render_empty_tree_is_valid_xml():
    nav = T.render_nav_xhtml([], "目录", "zh")
    ncx = T.render_ncx([], "目录", "id", "zh")
    assert _flatten_nav(nav) == []
    assert _flatten_ncx(ncx) == []


# ============================================================
# to_ebooklib_toc / validate_tree / stats
# ============================================================

def _iter_toc_entries(entries):
    """递归展开 ebooklib toc，产出 (title, is_section, depth)。"""
    for item in entries:
        if isinstance(item, (tuple, list)):
            section, children = item[0], item[1]
            yield section.title, True, 1
            for sub in _iter_toc_entries(children):
                yield sub[0], sub[1], sub[2] + 1
        else:
            yield item.title, False, 1


def test_to_ebooklib_toc_no_same_title_section_link_pair():
    # 脏树：父 Section 的唯一子节点与父同名 → 只能输出 Link
    dirty = [{
        "title": "第1章 只有一个标题的章",
        "href": "text/c1.xhtml",
        "children": [{"title": "第1章 只有一个标题的章", "href": "text/c1.xhtml"}],
    }]
    toc = T.to_ebooklib_toc(dirty)
    assert len(toc) == 1 and not isinstance(toc[0], tuple), "同名父子应合成为单个 Link"

    clean = T.to_ebooklib_toc(_sample_clean_tree())
    pairs = list(_iter_toc_entries(clean))
    # 有子节点的 Section 与子 Link 不同名
    for item in clean:
        if isinstance(item, tuple):
            section, children = item
            child_titles = [c.title for c in children if not isinstance(c, tuple)]
            assert section.title not in child_titles
    # 全部标题与 clean 树一致、无重复
    assert [t for t, _, _ in pairs] == ["第1章 绪论", "1.1 研究背景", "1.2 研究方法", "第2章 方法"]
    assert len({t for t, _, _ in pairs}) == len(pairs)


def test_validate_tree_accepts_clean_rejects_bad():
    assert T.validate_tree(_sample_clean_tree()) == []
    bad = [
        {"title": "第1章 甲", "href": "c1.xhtml", "children": [
            {"title": "第1章 甲", "href": "c1.xhtml"},
            {"title": "1.1 节", "href": "c1.xhtml#a"},
            {"title": "1.1 节", "href": "c1.xhtml#b"},
            {"title": "", "href": "c1.xhtml#empty"},
        ]},
        {"title": "第2章 乙", "href": "c2.xhtml", "children": [
            {"title": "学习目标", "href": "c2.xhtml#noise"}]},
    ]
    problems = T.validate_tree(bad)
    assert any("父节点相同" in p for p in problems)
    assert any("重复标题" in p for p in problems)
    assert any("空标题" in p for p in problems)
    assert any("噪声标题" in p for p in problems)


def test_stats_counts():
    tree = _sample_clean_tree()
    s = T.stats(tree)
    assert s == {
        "entries": 4,
        "top_level": 2,
        "sections": 2,
        "max_depth": 2,
        "duplicate_titles": 0,
        "empty_titles": 0,
        "long_titles": 0,
    }
    assert T.stats([]) == {
        "entries": 0,
        "top_level": 0,
        "sections": 0,
        "max_depth": 0,
        "duplicate_titles": 0,
        "empty_titles": 0,
        "long_titles": 0,
    }
