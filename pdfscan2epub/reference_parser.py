"""参考文献解析（Shared Kernel · 纯函数）：条目解析 / 过滤 / 字母覆盖 / 结构保底。

迁移说明：本模块原为根目录 `reference_parser.py`，是"提取端与匹配端解耦"的关键资产。
现属 Shared Kernel，仅依赖标准库(re/collections)，不触碰任何全局状态。
根目录 `reference_parser.py` 与 `pdf_processor` 均再导出同一批**函数对象**（同一性由
`tests/test_reference_parser.py::TestReexport` 保证），既有调用方无需改动。
"""

import re

_YEAR_PATTERN = re.compile(r'[\[\(（【〔]?\s*\d{4}\s*[a-z]?[\]\)）】〕]?')

# 编号型条目开头：支持 [1]、1.、1)、（1）、【1】、〔1〕、1、 等
# 要求编号后有闭括号或标点分隔，避免把"1990"这类年份误判为编号；
# 分隔符不含 "-"—"—–（页码区间如 "167-195." / "619-630." 常见于扫描版 OCR，
# 会被误判为编号条目并短路后续的 APA/宽松解析）
_NUMBERED_REF_PATTERN = re.compile(
    r'(?:^|\n)\s*[\[\(（【〔]?\s*(\d+)\s*(?:[\]\)）】〕]+\s*|[\.、．:：]+\s*)'
)


def _normalize_ref_text(text: str) -> str:
    """规范化参考文献文本：合并行内空白（含全角空格），保留行结构，压缩空行"""
    lines = []
    for ln in text.split("\n"):
        ln = ln.replace("\r", " ")
        ln = re.sub(r"[ \t\u3000]+", " ", ln).strip()
        lines.append(ln)
    out = "\n".join(lines)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def _parse_reference_entries(text: str, min_entries: int = 2) -> dict:
    """从文本中解析参考文献条目，返回 {ref_number: ref_text} 映射。

    支持格式（按优先级依次尝试）：
    1. 编号型：[1] Author. / 1. Author. / (1) Author. / 1) Author.
       / 【1】 / 〔1〕 / 1、作者
    2. APA 无编号型（按作者-年份分隔并自动编号）
    3. 宽松行级列表（作者名锚定 / 年份锚定）

    **不做"先到先得"短路**（旧逻辑得到 ≥min_entries 的解析器就立刻返回，会把
    漏切的弱结果当最终结果）：
    - 编号型解析器内部有严格序列校验，仅对该章是真编号列表时返回 → 最可靠，优先采用。
    - APA（按空行切）更精确，但会**漏掉"条目间无空行分隔"的书**（如 OCR/扫描件，
      条目首尾相连无空行）→ 此时宽松解析（按首作者锚定切行）能找齐更多。
    - 因此：宽松显著多于 APA（≥1.3 倍）→ 用宽松（APA 漏切）；两者接近或宽松更少
      → 用更精确的 APA。均未达 min_entries 时返回识别最多者（best effort）。

    Args:
        text: 参考文献章节的原始文本
        min_entries: 至少识别多少条才认为有效（默认 2）

    Returns:
        dict: {ref_number: ref_text} 映射，空字典表示未找到参考文献
    """
    if not text or len(text) < 30:
        return {}

    text = _normalize_ref_text(text)

    numbered = _filter_junk_entries(_parse_numbered_references(text))
    apa = _filter_junk_entries(_parse_apa_references(text))
    loose = _filter_junk_entries(_parse_loose_references(text))

    # 编号型：真编号列表（有严格序列校验）最可靠，优先采用
    if len(numbered) >= min_entries:
        return numbered

    apa_ok = len(apa) >= min_entries
    loose_ok = len(loose) >= min_entries

    if apa_ok and loose_ok:
        # 宽松明显更多（≥1.3x）→ APA 因条目无空行分隔而漏切，宽松找回更多 → 用宽松
        if len(loose) >= len(apa) * 1.3:
            return loose
        # 两者接近 → 用更精确的 APA（避免宽松过度切分）
        return apa
    if apa_ok:
        return apa
    if loose_ok:
        return loose

    # 各解析器都未达到 min_entries 时，返回识别最多的（可为 1 条）
    best = max((numbered, apa, loose), key=len)
    return _filter_junk_entries(best)


# 页面陈设噪音（目录/版权页常见，真实文献条目极少出现）
# 注意：ISBN 单独出现在英文 APA 书目引用中是合法的（如 "...McGraw-Hill. ISBN 978-0-07-..."），
# 因此不放进"命中即删"；仅当与 定价/封底/￥/¥/元 等版权页陈设同现时才视为 OCR 噪音
# （中文扫描版权页噪音如 "ISBN 7-300-01234-5 定价 58元" 仍会被删）。
_JUNK_ENTRY_RE = re.compile(r'豆瓣|微博|site\.douban|weibo\.com|定价|封底|目录|更多参考文献|请咨询|联系电话|联系方式')
_JUNK_ISBN_RE = re.compile(r'ISBN\s*[:\-]?\s*[\dXx\-]+\s*(?:定价|封底|￥|¥|元|人民币)')


def _filter_junk_entries(refs: dict) -> dict:
    """过滤含页面陈设标记的条目（扫描版 OCR 常混入目录/版权页文字）。"""
    if not refs:
        return refs
    out = {}
    for k, v in refs.items():
        if _JUNK_ENTRY_RE.search(v):
            continue
        if _JUNK_ISBN_RE.search(v):
            continue
        out[k] = v
    return out


_REF_LEADING_RE = re.compile(r'^[\[\(（【〔]?\s*\d+\s*[\]\)）】〕\.、．:：]*\s*')


def _first_author_initial(ref_text: str) -> str:
    """取条目**首作者姓氏首字母**（A-Z）；无法识别（中文条目/机构名等）返回 ""。

    处理 APA（"Abbott, D. A., & Brody..."）与编号型（"[1] Abelson, R. P. ..."）。
    """
    t = (ref_text or "").strip()
    t = _REF_LEADING_RE.sub("", t)
    m = re.match(r'^([A-ZÀ-Ý])', t)
    return m.group(1).upper() if m else ""


def analyze_ref_alphabet(refs: dict) -> dict:
    """按首作者姓氏首字母统计 A-Z 覆盖度，判断参考文献列表是否可能不完整。

    典型完整列表（几百条）覆盖 20+ 个字母；截断版（如只到 A/B、A/M）覆盖极少。
    中文文献为主的列表无拉丁首字母 → 标记 complete=True（跳过该项检查）。

    返回:
        {"total", "latin_count", "covered": {字母: 数}, "covered_letters": [...],
         "missing_letters": [...], "ratio", "complete", "note"}
    """
    import collections
    covered: collections.Counter = collections.Counter()
    for v in refs.values():
        init = _first_author_initial(v)
        if init and 'A' <= init <= 'Z':
            covered[init] += 1
    latin_count = sum(covered.values())
    total = len(refs)
    letters = [chr(c) for c in range(ord('A'), ord('Z') + 1)]
    covered_letters = [L for L in letters if covered[L] > 0]
    missing = [L for L in letters if covered[L] == 0]
    ratio = len(covered_letters) / 26.0

    if total > 0 and latin_count / total < 0.3:
        complete, note = True, "非英文文献为主，跳过 A-Z 覆盖检查"
    elif total < 5:
        complete, note = True, "条目过少（<5），不评估字母覆盖"
    else:
        # 期望覆盖 = 26 个字母被 N 条随机首字母命中的期望数；完整度阈值随列表大小自适应
        # （41 条完整小表覆盖 ~21 个字母；截断版（如只到 A/B）覆盖远低于期望）
        expected = 26.0 * (1.0 - (25.0 / 26.0) ** max(total, 1))
        need = max(0.65 * expected, 5.0)
        if len(covered_letters) >= need:
            complete, note = True, f"A-Z 覆盖 {len(covered_letters)}/26"
        else:
            complete = False
            note = (f"A-Z 覆盖仅 {len(covered_letters)}/26（缺 {','.join(missing)}），"
                    f"参考文献可能不完整")
    return {
        "total": total,
        "latin_count": latin_count,
        "covered": dict(covered),
        "covered_letters": covered_letters,
        "missing_letters": missing,
        "ratio": round(ratio, 3),
        "complete": complete,
        "note": note,
    }


# ============================================================
# 结构识别（保底）：不依赖标题/密度/编号排版，按学术引文结构提取
# 用于主流程（标题定位/密度）结果可疑时，对书末尾部做兜底扫描
# ============================================================
_STRUCT_ANCHORS = [
    # APA：Surname, X. / Surname, X. Y., & Surname, Z.
    re.compile(r'^[A-ZÀ-Ý][A-Za-zÀ-ÿ\'’\-]+,\s*[A-ZÀ-Ý]'),
    # 期刊式：Smith J (2010) / Hawkins SA & RHastie (1990) / Voigt R 2017
    # （要求首字母后是空白/行尾，避免 "New Republic）杂志…" 这类正文被锚住）
    re.compile(r'^[A-ZÀ-Ý][A-Za-zÀ-ÿ\'’\-]+\s+[A-ZÀ-Ý][A-Za-zÀ-ÿ\'’\-]*\.?(?=\s|$)'),
    # 中文：张三. (2019) / 王五，2019年 / 李四 (2005)
    # （年份必须带括号或以"年"结尾，避免 "一项由1100名社区成人…" 正文被锚住）
    re.compile(r'^[\u4e00-\u9fff]{2,8}(?:[，,．.、]\s*[\u4e00-\u9fff]{0,8})?\s*(?:[\(（]\d{4}[\)）]|\d{4}年)'),
    # 机构/组织：American Psychological Association (2020)
    re.compile(r'^[A-ZÀ-Ý][A-Za-zÀ-ÿ\'’\- ]{2,50}\s*[\(（]\s*\d{4}'),
]

_STRUCT_VENUE_RES = [
    re.compile(r'\b\d{1,4}\s*[-–—]\s*\d{1,4}\b'),          # 页码区间 77-81
    re.compile(r'\b\d{1,3}\s*:\s*\d{3,4}\b'),              # 卷:页 114: 6521
    re.compile(r'\b\d{1,3}\s*[\(（]\s*\d{1,3}\s*[\)）]'),  # 卷(期) 51(3)
    re.compile(r'\bpp?\.\s*\d'),                            # pp. 169
    re.compile(r'\b(?:Press|University|Univ\.?|Publishers|Journal|Review|Bulletin|'
               r'Quarterly|Annuals?|Advances|Monograph|Research|Psychological|Psychiatry|'
               r'Psycho(?:logy|logical|analysis)|Science|Nature|JAMA|Times|Newsweek|'
               r'Magazine|Wiley|Oxford|Cambridge|Sage|Routledge|Elsevier|Springer|'
               r'McGraw|Harper|Penguin|Holt|Guilford)\b', re.IGNORECASE),
    re.compile(r'[\u4e00-\u9fff]{0,10}(?:出版社|学报|杂志|期刊|大学出版社)'),  # 中文出版信号
    re.compile(r':\s*[A-ZÀ-Ý][A-Za-zÀ-ÿ]{2,}'),  # 出版地: 出版社（New York: Holt / Geneva: WHO）
]


def _is_ref_anchor(line: str) -> bool:
    """行首是否为文献作者锚（剥离编号后匹配任一种风格）。"""
    t = _REF_LEADING_RE.sub("", line)
    if not t:
        return False
    return any(pat.match(t) for pat in _STRUCT_ANCHORS)


def _valid_struct_entry(entry: str, dense: bool) -> bool:
    """校验结构识别出的条目：长度 + 年份 + 出版信息信号；锚密度高时放宽。"""
    if len(entry) < 25:
        return False
    if not _YEAR_PATTERN.search(entry[:150]):
        return False
    if any(pat.search(entry) for pat in _STRUCT_VENUE_RES):
        return True
    # 无出版信息信号：仅在整段锚密度高（确为文献区）时接受
    if dense and (entry.endswith(".") or entry.endswith("。")):
        return len(entry) >= 40
    return False


def extract_refs_structural(text: str, strict: bool = False) -> list:
    """按学术引文结构识别参考文献条目（保底，不依赖标题/密度/编号排版）。

    行级扫描：剥离行首编号 → 作者锚（APA/期刊式/中文/机构）→ 累积续行到下一个锚 →
    校验（年份 + 出版信息信号；锚密度高且非 strict 时放宽）。返回条目文本列表（按内容去重）。

    strict=True：主流程已找到较多条目时使用——强制要求出版信息信号（不因锚密度放宽），
    并过滤页面陈设噪音，避免正文段落混入。
    """
    if not text or len(text) < 200:
        return []
    lines = text.split("\n")
    anchors = [i for i, ln in enumerate(lines) if ln.strip() and _is_ref_anchor(ln)]
    if len(anchors) < 2:
        return []
    dense = len(anchors) >= 15

    out, seen = [], set()
    for k, i in enumerate(anchors):
        end = anchors[k + 1] if k + 1 < len(anchors) else len(lines)
        entry = re.sub(r"\s+", " ", " ".join(l.strip() for l in lines[i:end] if l.strip())).strip()
        if not _valid_struct_entry(entry, dense and not strict):
            continue
        if _JUNK_ENTRY_RE.search(entry) or _JUNK_ISBN_RE.search(entry):
            continue
        key = re.sub(r"\s+", " ", entry).strip().lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(entry)
    return out


def _norm_ref_key(text: str) -> str:
    """条目内容去重键（合并空白 + 小写）。"""
    return re.sub(r"\s+", " ", text or "").strip().lower()


def _merge_structural(base: dict, struct_entries: list) -> tuple:
    """把结构识别出的条目并入 base（按内容去重，保留 base 原编号；新增追加新序号）。

    Returns: (merged, added_count)
    """
    merged = dict(base)
    seen = {_norm_ref_key(v) for v in base.values()}
    nxt = 1
    while str(nxt) in merged:
        nxt += 1
    added = 0
    for e in struct_entries:
        key = _norm_ref_key(e)
        if key in seen:
            continue
        seen.add(key)
        while str(nxt) in merged:
            nxt += 1
        merged[str(nxt)] = e
        added += 1
    return merged, added


def _parse_numbered_references(text: str) -> dict:
    """解析编号型参考文献：[1], 1., (1), 1), 【1】, 〔1〕, 1、 等。

    防误判：条目内容必须在前 100 字符内含年份（真实编号条目如
    "[1] Festinger, L. (1957). ..." 满足；而 OCR 文本中"1999. Effects..."这类
    年份开头的续行/页码不会被当成条目编号）。
    """
    matches = list(_NUMBERED_REF_PATTERN.finditer(text))

    if len(matches) < 2:
        return {}

    refs: dict = {}
    for i, m in enumerate(matches):
        num = m.group(1)
        # 伪编号过滤：≥1000 的"编号"实为年份或页码（真实文献列表编号不会上千）
        if num.isdigit() and int(num) >= 1000:
            continue
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        content = text[start:end].strip()
        content = ' '.join(content.split())  # 合并多余空白和换行
        if not content or len(content) <= 15:
            continue
        # 真实编号条目的内容以作者/标题开头，不会以闭括号或句号/逗号续行开头
        # （扫描版 OCR 中 "). Beautycheck..."、". London: Wiley..." 是上一条的尾部；
        #  逗号开头是期刊卷/期号残片被误判为编号条目，如 "（1），153-169． Fitzgerald…"）
        if re.match(r'^[\)\]）】〕\.、．:：，,]', content):
            continue
        # OCR 双数字残片：真实编号条目内容不会以数字开头
        # （形如 "914. 922. Rowe, ..." → 条目号后仍跟数字，判为残片跳过）
        if re.match(r'^\d{1,4}[\.\s]+', content):
            continue
        # 条目内容须含年份（前 100 字符内）才视为有效编号条目
        if not _YEAR_PATTERN.search(content[:100]):
            continue
        if num in refs:
            # 编号冲突：内容相同 → 重复条目去重；
            # 内容不同（"每章各自编号"的书：Chapter 1: 1..N / Chapter 2: 1..N）
            # → 保留为新序号，避免跨章文献全部丢失
            if refs[num] == content:
                continue
            n = 1
            while str(n) in refs:
                n += 1
            refs[str(n)] = content
        else:
            refs[num] = content

    # 序列校验：真实编号列表的编号是连续/近连续的（OCR 偶尔漏号 → 允许间隔≤2）；
    # 扫描版 OCR 的页码/卷号/日期残片（如 0,1,4,9,14,27,122,516,521）间隔巨大，
    # 判为误匹配并整体回退到 APA/宽松解析。
    nums = [int(k) for k in refs if k.isdigit()]
    if len(nums) >= 2:
        nums.sort()
        max_gap = max(nums[i + 1] - nums[i] for i in range(len(nums) - 1))
        if max_gap > 2:
            return {}

    # 至少 2 条有效编号条目才采用（否则回退到 APA/宽松解析）
    return refs if len(refs) >= 2 else {}


def _parse_apa_references(text: str) -> dict:
    """解析 APA 无编号型参考文献（按双换行分割条目，自动编号）"""
    entries = re.split(r'\n\s*\n+', text)
    refs: dict = {}
    idx = 1
    for entry in entries:
        entry = ' '.join(entry.split()).strip()
        # 检查是否包含年份（这是参考文献的基本特征）
        if _YEAR_PATTERN.search(entry) and len(entry) > 20:
            refs[str(idx)] = entry
            idx += 1
    return refs if len(refs) >= 2 else {}


def _parse_loose_references(text: str) -> dict:
    """宽松行级切分：无空行/无编号的连续条目。

    策略一（APA 换行式，作者名锚定）：条目以"姓氏, 首字母."开头（如
    "Watkins, D., Akande, A., & Fleming,"），续行（标题/期刊/页码）并入当前条目。
    策略二（年份锚定）：行内含年份视为新条目开头（中文 APA 或无作者名模式）。
    """
    refs = _split_loose_by_author(text)
    if len(refs) >= 2:
        return refs
    refs = _split_loose_by_year(text)
    return refs if len(refs) >= 2 else refs


_AUTHOR_START_RE = re.compile(r'^[A-ZÀ-Ý][A-Za-zÀ-ÿ\'’\-]+,\s*[A-ZÀ-Ý]\.')


def _split_loose_by_author(text: str) -> dict:
    """按"作者名开头"切分 APA 换行式参考文献条目。"""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if not lines:
        return {}
    entries: list = []
    current: list = []
    for ln in lines:
        prev_tail = current[-1].rstrip() if current else ""
        # 作者列表未完（上一行以 "&" 或 "," 结尾，如 "Holland, R. W., Hendriks, M., &"）
        # → 本行必为同一条目的续行（扫描版 3 栏 OCR 常在作者姓处换行），不切分
        if current and prev_tail.endswith(("&", ",")):
            current.append(ln)
        elif current and _AUTHOR_START_RE.match(ln):
            entries.append(" ".join(current))
            current = [ln]
        else:
            current.append(ln)
    if current:
        entries.append(" ".join(current))

    refs: dict = {}
    idx = 1
    for e in entries:
        e = re.sub(r"\s+", " ", e).strip()
        if _YEAR_PATTERN.search(e) and len(e) > 25:
            refs[str(idx)] = e
            idx += 1
    return refs if len(refs) >= 2 else {}


def _split_loose_by_year(text: str) -> dict:
    """按"行内含年份"切分条目（无作者名模式时的兜底）。"""
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if not lines:
        return {}
    entries: list = []
    current: list = []
    for ln in lines:
        if _YEAR_PATTERN.search(ln):
            if current:
                entries.append(" ".join(current))
            current = [ln]
        elif current:
            current.append(ln)

    if current:
        entries.append(" ".join(current))

    refs: dict = {}
    idx = 1
    for e in entries:
        e = re.sub(r"\s+", " ", e).strip()
        if _YEAR_PATTERN.search(e) and len(e) > 20:
            refs[str(idx)] = e
            idx += 1
    return refs if len(refs) >= 2 else {}
