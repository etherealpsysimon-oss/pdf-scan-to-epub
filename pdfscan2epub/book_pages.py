"""
book_pages.py — 书页左右识别（原书页码 → verso/recto）

目标：为将来"左右跨页内容（图/栏）拼接"提供**每页在展开书中的左右位置**。
不识别跨页内容本身，只负责把每一页正确标成 左页(left/偶数/verso) 或 右页(right/奇数/recto)。

版式依据（已用本 PDF 三个子集验证）：
- 原书页码印在**页眉翻口（外侧）**：
    * 左页(偶数书页)：页眉左端形如「10 认知神经科学」/「IV 认知神经科学」/ 独立数字「334」
    * 右页(奇数书页)：页眉右端形如「第一章 认知神经科学史11」/ 独立数字「337」/「15」
- 封面/版权/目录/章首页等不印页眉页码 → 返回 ''（unknown），可用 annotate 的翻页交替推断补全。
- 前置页(序/目录)用罗马数字页码，同样贴翻口。

用法（页面对象需带 lines[{t,x0,y0,x1,y1}] 与 w/h）：
    pno, side = detect_page_number_side(lines, page_w, page_h)   # side ∈ left/right/''
    annotate_book_page_sides(pages, infer_gaps=True)             # 就地写 pg['book_pno']/pg['side']
"""

import re

_HDR_Y = 0.095          # 页眉区：行 y0 < 9.5% 页高
_W_LEFT = 0.26          # 贴左：行 x0 < 26% 页宽
_W_RIGHT_X0 = 0.55      # 贴右候选：行 x0 > 55% 页宽
_W_RIGHT_X1 = 0.80      # 贴右：行 x1 > 80% 页宽
_W_MIN_W = 0.012        # 独立窄页码行最小宽度（页宽比例，≈20px @1656）

_ARAB_ANY = re.compile(r'\d{1,4}')
_ARAB_HEAD = re.compile(r'^\s*(\d{1,4})')
_ARAB_TAIL = re.compile(r'(\d{1,4})\s*[。．.，,]?\s*$')
_ROMAN_HEAD = re.compile(r'^\s*([IVXLCDM]{1,7})')

_ROMAN_VALS = {'I': 1, 'V': 5, 'X': 10, 'L': 50, 'C': 100, 'D': 500, 'M': 1000}


def _roman_to_int(s: str):
    """罗马数字 → 整数；非罗马返回 None。"""
    if not s:
        return None
    total = 0
    prev = 0
    for ch in reversed(s.upper()):
        v = _ROMAN_VALS.get(ch)
        if v is None:
            return None
        if v < prev:
            total -= v
        else:
            total += v
            prev = v
    return total


def _has_pno_token(text: str) -> bool:
    """行内是否含页码 token（阿拉伯数字，或行首罗马数字）。"""
    t = text.strip()
    return bool(_ARAB_ANY.search(t)) or bool(_ROMAN_HEAD.match(t))


def _num_from(text: str, at_right: bool):
    """尽力从页眉行提取页码整数（右页页码常在行尾/独立行；左页常在行首）。"""
    s = text.strip()
    if at_right:
        m = _ARAB_TAIL.search(s)
        if m:
            return int(m.group(1))
        m = _ARAB_HEAD.match(s)
        if m:
            return int(m.group(1))
    m = _ARAB_HEAD.match(s)
    if m:
        return int(m.group(1))
    m = _ROMAN_HEAD.match(s)
    if m:
        return _roman_to_int(m.group(1))
    if at_right:
        m = _ROMAN_HEAD.match(s)
        if m:
            return _roman_to_int(m.group(1))
    return None


def detect_page_number_side(lines: list, page_w: float, page_h: float):
    """识别一页的原书页码与左右侧。

    Returns:
        (book_pno, side)：book_pno 为 int 或 None（页眉无页码/识别失败）；
        side ∈ 'left'（偶/verso）| 'right'（奇/recto）| ''（无页码页眉，无法判定）。
    """
    if page_w <= 0 or page_h <= 0 or not lines:
        return None, ''
    rows = [r for r in lines
            if (r.get('t') or '').strip() and float(r['y0']) < page_h * _HDR_Y]
    if not rows:
        return None, ''
    left_c = [r for r in rows
              if _has_pno_token(r['t'])
              and r['x0'] < page_w * _W_LEFT
              and (r['x1'] - r['x0']) < page_w * 0.6]
    right_c = [r for r in rows
               if _has_pno_token(r['t'])
               and r['x1'] > page_w * _W_RIGHT_X1
               and r['x0'] > page_w * _W_RIGHT_X0
               and (r['x1'] - r['x0']) >= page_w * _W_MIN_W]
    left_c = sorted(left_c, key=lambda r: r['x0'])
    right_c = sorted(right_c, key=lambda r: r['x0'])
    if left_c:
        for r in left_c:
            pno = _num_from(r['t'], at_right=False)
            if pno is not None:
                return pno, 'left'
        return None, 'left'
    if right_c:
        for r in right_c:
            pno = _num_from(r['t'], at_right=True)
            if pno is not None:
                return pno, 'right'
        return None, 'right'
    return None, ''


def annotate_book_page_sides(pages: list, infer_gaps: bool = True) -> None:
    """就地给 pages 每一页写入 pg['book_pno'] 与 pg['side']。

    - book_pno：原书页码 int（页眉无页码时为 None）。
    - side：'left' | 'right' | ''（'' = 无页码页眉，未直接判定）。
    infer_gaps=True 时，对被"两侧已判定且页码连续"的未知页按翻页交替推断补全
    （正文书页左右必然交替；封面/目录/前置段不做推断）。
    """
    for pg in pages:
        pno, side = detect_page_number_side(
            pg.get('lines') or [], float(pg.get('w') or 0), float(pg.get('h') or 0))
        pg['book_pno'] = pno
        pg['side'] = side
    if infer_gaps:
        _infer_page_sides(pages)


def _infer_page_sides(pages: list) -> None:
    """对被夹在"两侧已判定且页码连续"之间的未知页，按书页号奇偶推断补全。

    正文书页号连续时左右必然交替（偶=left，奇=right），因此只需两端原书页码
    连续（p2 == p1 + gap + 1）即可推断；封面/目录/跳章等页码不连续的段不推断。
    """
    known = [(i, pg) for i, pg in enumerate(pages) if pg.get('side') in ('left', 'right')]
    for (i1, pg1), (i2, pg2) in zip(known, known[1:]):
        gap = i2 - i1 - 1
        if gap <= 0:
            continue
        p1, p2 = pg1.get('book_pno'), pg2.get('book_pno')
        if not p1 or not p2 or p2 != p1 + gap + 1:
            continue  # 页码不连续（跳章/插页/前置），不推断
        for k in range(i1 + 1, i2):
            expect = p1 + (k - i1)
            pages[k]['book_pno'] = expect
            pages[k]['side'] = 'right' if expect % 2 else 'left'
