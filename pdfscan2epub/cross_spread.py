"""
cross_spread.py — 相邻展开页（左页+右页）是否存在跨页内容

背景：书页一页一页扫描会**把横跨中缝的内容切成两半**（左页右半贴右缘=中缝，
右页左半贴左缘=中缝）。本模块检测"相邻展开页对"之间是否存在这类跨页内容
（灰底横幅里的跨页文本/图、被中缝切开的宽图），供上层"左右合为整体再走正常流程"。

不负责：识别左右书页（见 book_pages.py）、跨页内容的合并细节。
只负责：判定 "这一对相邻展开页是否跨页"，并给出跨页内容在 y 方向的范围。

统一判据（对块级 content，不区分灰底/图/文本）：
    left_page  存在块 x1/w >= 0.97   → 顶到右缘(中缝)
    right_page 存在块 x0/w <= 0.03   → 顶到左缘(中缝)
    且两者 y 带重叠 / min(带高) >= 0.5
"""

W_INNER_L = 0.97   # 左页贴中缝(右缘)：x1/w
W_INNER_R = 0.03   # 右页贴中缝(左缘)：x0/w
YO_MIN = 0.5       # y 带重叠比阈值


def _y_bands(blocks, w, inner_side):
    """返回符合'贴中缝'的块的 y 带列表（合并重叠带）。blocks: [{x0,y0,x1,y1}]"""
    ys = []
    for b in blocks:
        if b.get('x1', 0) <= b.get('x0', 0):
            continue
        if inner_side == 'L' and b['x1'] >= w * W_INNER_L:
            ys.append((b['y0'], b['y1']))
        elif inner_side == 'R' and b['x0'] <= w * W_INNER_R:
            ys.append((b['y0'], b['y1']))
    if not ys:
        return []
    ys.sort()
    merged = [list(ys[0])]
    for y0, y1 in ys[1:]:
        if y0 <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], y1)
        else:
            merged.append([y0, y1])
    return [(a, b) for a, b in merged]


def _overlap_frac(a0, a1, b0, b1):
    ov = min(a1, b1) - max(a0, b0)
    if ov <= 0:
        return 0.0
    return ov / (min(a1 - a0, b1 - b0) or 1.0)


def detect_cross_spread(l_blocks, r_blocks, w):
    """判断一对相邻展开页（l=左页, r=右页）是否跨页。

    l_blocks/r_blocks：每页的"content 块" [{x0,y0,x1,y1}]，输入侧负责给出
    （来自版面块/图像框/背景带/贴中缝行等）。块坐标与 w 同尺度。

    Returns:
        (crossed: bool, y0, y1)：crossed=True 时 y0/y1 为跨页内容合并后的 y 范围，
        否则 y0=y1=None。
    """
    if w <= 0 or not l_blocks or not r_blocks:
        return False, None, None
    lb = _y_bands(l_blocks, w, 'L')
    rb = _y_bands(r_blocks, w, 'R')
    if not lb or not rb:
        return False, None, None
    best = None
    for (a0, a1) in lb:
        for (b0, b1) in rb:
            f = _overlap_frac(a0, a1, b0, b1)
            if f >= YO_MIN:
                if best is None:
                    best = (min(a0, b0), max(a1, b1), f)
                elif f > best[2]:
                    best = (min(a0, b0), max(a1, b1), f)
    if best is None:
        return False, None, None
    return True, best[0], best[1]
