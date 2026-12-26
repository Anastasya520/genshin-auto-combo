# -*- coding: utf-8 -*-
"""
FindText 兼容层：在 Python/OpenCV 端复刻 FindText 的匹配语义。

为什么要做这个：用户现有的 11 条"字库"是 FindText 的 1bit 文本图案，
是**边缘图案**而不是剪影。如果直接换成灰度模板匹配，这些图案全部作废、要重录。
复刻语义后，原来的字库、原来的容差参数一个字都不用改就能继续用。

FindText 语义（源自 FindText-v10.ahk 的 PicFind C 内核）：

  Text 格式:  "|<名字>**<c>$<宽>.<base64数据>"
      **  -> mode 3 = 灰度差分模式(边缘)
      c   -> 灰度差分阈值
      数据 -> 每字符 6bit，MSB 在前，字母表 "0123456789+/A-Za-z"
      位   -> 1 = 该点应是"边缘"，0 = 该点应是"非边缘"

  屏幕像素 -> 灰度:  gs = (R*38 + G*75 + B*15) >> 7          (注意 R/B 权重)
  边缘判定:          edge[i] = 任一 8 邻域 gs[j] > gs[i] + c  (严格大于)

  匹配: 图案 1 位要求屏幕是边缘，0 位要求不是；
        允许错配数 = floor(该位类总数 * err * 1024) >> 10
        (err1 管 1 位，err0 管 0 位，与 FindText 文档一致)

向量化实现:
        Σ(pattern·screen) 用 cv2.matchTemplate(TM_CCORR)
        Σ(screen 窗口和)   用积分图
      两个错配数都能从这两个量直接算出，所以一次匹配只要一次相关 + 一次积分。
"""
import re
import math
from functools import lru_cache

import numpy as np
import cv2

_ALPHABET = "0123456789+/ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
_B64_TO_BITS = {}
for _i, _ch in enumerate(_ALPHABET):
    _B64_TO_BITS[_ch] = "".join(str((_i >> _s) & 1) for _s in (5, 4, 3, 2, 1, 0))


def base64tobit(s):
    """FindText.base64tobit: 每字符 6bit，再去掉尾部 '1' + 若干个 '0' 的补齐位。"""
    out = []
    for ch in s:
        b = _B64_TO_BITS.get(ch)
        if b:
            out.append(b)
    v = "".join(out)
    v = re.sub(r"[^01]+", "", v)
    v = re.sub(r"10*$", "", v)          # 与 AHK 端 RegExReplace(...,"10*$") 等价
    return v


class Pattern:
    __slots__ = ("name", "mode", "c", "w", "h", "bits", "raw", "rgb", "tol",
                 "pf", "len1", "len0", "b1", "b0")

    def __init__(self, name, mode, c, w, h, bits, raw, rgb=None, tol=0):
        self.name, self.mode, self.c, self.w, self.h, self.bits, self.raw = \
            name, mode, c, w, h, bits, raw
        self.rgb, self.tol = rgb, tol
        # 预计算：这些量只跟图案有关，跟屏幕无关，放在每次匹配里算就是浪费
        self.pf = bits.astype(np.float32)
        self.len1 = float(bits.sum())
        self.len0 = float(w * h) - self.len1

    def budgets(self, err1, err0):
        """FindText: err1=(len1*err)>>10，err 已按 *1024 取整。"""
        return (int((self.len1 * 1024) * err1) >> 10 if self.len1 else 0,
                int((self.len0 * 1024) * err0) >> 10 if self.len0 else 0)

    def binkey(self):
        return (self.mode, self.c, self.rgb, self.tol)

    def __repr__(self):
        return "<Pattern %s %dx%d mode=%d c=%d 1位=%d>" % (
            self.name or "(无名)", self.w, self.h, self.mode, self.c, int(self.bits.sum()))


def _to_rgb(s):
    """FindText.ToRGB: 支持 RRGGBB 和 Black/White/Red/Yellow 等颜色名。"""
    named = {"Black": "000000", "White": "FFFFFF", "Red": "FF0000", "Green": "008000",
             "Blue": "0000FF", "Yellow": "FFFF00", "Cyan": "00FFFF", "Magenta": "FF00FF",
             "Gray": "808080", "Silver": "C0C0C0", "Maroon": "800000", "Olive": "808000",
             "Purple": "800080", "Teal": "008080", "Navy": "000080", "Lime": "00FF00",
             "Fuchsia": "FF00FF", "Aqua": "00FFFF"}
    s = named.get(s.strip(), s.strip())
    s = s.replace("0x", "").replace("0X", "")
    try:
        n = int(s, 16)
    except ValueError:
        return None
    return ((n >> 16) & 0xFF, (n >> 8) & 0xFF, n & 0xFF)


@lru_cache(maxsize=256)
def parse_one(text):
    """解析单条 '|<名字><颜色/模式>$<宽>.<数据>'，支持模式 1(颜色) / 2(灰度阈值) / 3(灰度差分)。"""
    t = text.strip().strip("|")
    if "$" not in t:
        raise ValueError("不是合法的 FindText 文本: " + text[:40])
    name = ""
    m = re.search(r"<([^>\n]*)>", t)
    if m:
        name = m.group(1).strip()
        t = t.replace(m.group(0), "")
    head, data = t.split("$", 1)
    mode = 3 if "**" in head else (2 if "*" in head else 1)
    spec = re.sub(r"[*#\s]", "", head.replace("@", "-"))
    r = data.strip().split(".", 1)
    w = int(r[0])
    bits = base64tobit(r[1])
    h = len(bits) // w
    if w < 1 or h < 1 or len(bits) != w * h:
        raise ValueError("图案尺寸不合法: w=%d h=%d len=%d" % (w, h, len(bits)))
    arr = (np.frombuffer(bits.encode("ascii"), dtype=np.uint8).reshape(h, w) - ord("0")).astype(np.uint8)

    rgb, tol, c = None, 0, 0
    if mode == 1:
        # 形如 "DAE2DA-0.90"：颜色 + 相似度(0~1)，相似度按 FindText 换算成加权色差上限
        sp = spec.split("/")[0].split("-")
        rgb = _to_rgb(sp[0])
        if len(sp) > 1 and re.fullmatch(r"\d*\.?\d+", sp[1] or ""):
            x = float(sp[1])
            tol = 0 if (x <= 0 or x > 1) else math.floor(9 * 255 * 255 * (1 - x) * (1 - x))
    else:
        c = int(float(spec) or 0)
    return Pattern(name, mode, c, w, h, arr, text, rgb, tol)


def parse_lib(text):
    """解析整条字库（多个图案用 | 分隔的多行/多段文本）。"""
    parts = [p for p in text.replace("\r", "").replace("\n", "").split("|") if p.strip()]
    out = []
    for p in parts:
        out.append(parse_one(p))
    return out


# ------------------------------------------------------------------ 匹配
def ft_gray(bgr):
    """FindText 的灰度: gs = (R*38 + G*75 + B*15) >> 7"""
    b = bgr[:, :, 0].astype(np.uint16)
    g = bgr[:, :, 1].astype(np.uint16)
    r = bgr[:, :, 2].astype(np.uint16)
    return ((r * 38 + g * 75 + b * 15) >> 7).astype(np.uint8)


def ft_edge(gray, c):
    """mode 3: 任一 8 邻域比自身大 c 以上 = 边缘。dilate 取 3x3 最大值即可（中心点不会超过自身+c）。"""
    mx = cv2.dilate(gray, np.ones((3, 3), np.uint8))
    return (mx > gray.astype(np.int16) + c).astype(np.float32)


def to_binary(bgr, pat):
    """按图案的模式把屏幕图二值化：1 = 该点"符合图案要求"。"""
    if pat.mode == 1:
        # 颜色模式：3dR² + 4dG² + 2dB² <= tol
        b = bgr[:, :, 0].astype(np.int32)
        g = bgr[:, :, 1].astype(np.int32)
        r = bgr[:, :, 2].astype(np.int32)
        dr = r - pat.rgb[0]
        dg = g - pat.rgb[1]
        db = b - pat.rgb[2]
        return (3 * dr * dr + 4 * dg * dg + 2 * db * db <= pat.tol).astype(np.float32)
    if pat.mode == 2:
        # 灰度阈值模式：R*38 + G*75 + B*15 < (c+1)*128
        b = bgr[:, :, 0].astype(np.int32)
        g = bgr[:, :, 1].astype(np.int32)
        r = bgr[:, :, 2].astype(np.int32)
        return ((r * 38 + g * 75 + b * 15) < (pat.c + 1) * 128).astype(np.float32)
    return ft_edge(ft_gray(bgr), pat.c)


def find_one(binary, pat, err1=0.1, err0=0.1, integral=None):
    """
    在二值图里找 pat。返回 (cost, cx, cy, x, y) 或 None，cost 越小越好。
    为了速度，只在 **误差最小** 的那个位置上校验容差预算（和 FindText 返回误差最小结果一致）。
    """
    ph, pw = pat.h, pat.w
    H, W = binary.shape[:2]
    if pw > W or ph > H:
        return None
    if integral is None:
        integral = cv2.integral(binary, sdepth=cv2.CV_32F)

    cps = cv2.matchTemplate(binary, pat.pf, cv2.TM_CCORR)          # Σ(图案·屏幕)
    sums = integral[ph:, pw:] - integral[:-ph, pw:] \
        - integral[ph:, :-pw] + integral[:-ph, :-pw]              # 窗口内屏幕 1 的个数

    inv = 1.0 / max(pat.len1 + pat.len0, 1.0)
    cost = (pat.len1 + sums - 2.0 * cps) * inv                     # = (mism1+mism0)/总数
    mn, _, mnl, _ = cv2.minMaxLoc(cost)                            # C++ 里找最小值，比 numpy 掩码快
    x, y = mnl
    b1, b0 = pat.budgets(err1, err0)
    mism1 = pat.len1 - cps[y, x]
    mism0 = sums[y, x] - cps[y, x]
    if mism1 > b1 + 1e-6 or mism0 > b0 + 1e-6:
        return None
    return (float(mn), float(x + pw / 2.0), float(y + ph / 2.0), float(x), float(y))


def find_lib(bgr, patterns, err1=0.1, err0=0.1):
    """
    一次截图匹配整个字库，返回错配最少且满足容差的图案。

    性能要点（实测占了大部分耗时，必须共享/批量化）：
      · 模式3 的 6 个图案阈值各不相同，但 (3x3最大值 - 灰度) 只算一次，
        之后每个阈值只是一次比较 —— 省掉 5 次 dilate。
      · 模式1 的 6 个颜色用一次广播运算批量算色差 —— 省掉 5 轮 numpy 调用开销。
      · 二值图 + 积分图按"二值化参数"缓存，同一参数只算一次。
    """
    H, W = bgr.shape[:2]
    gray = dil = None
    cache_bin, cache_ii, best = {}, {}, None
    for p in patterns:
        k = p.binkey()
        b = cache_bin.get(k)
        if b is None:
            if p.mode == 3:
                # 6 个模式3图案阈值各不相同，但 (3x3最大值 - 灰度) 只算一次，
                # 之后每个阈值只是一次比较 —— 省掉 5 次 dilate + 5 次 cvtColor
                if gray is None:
                    gray = ft_gray(bgr)
                    dil = cv2.dilate(gray, np.ones((3, 3), np.uint8)).astype(np.int16)
                    gs = gray.astype(np.int16)
                b = (dil - gs > p.c).astype(np.float32)
            else:
                b = to_binary(bgr, p)          # 模式1/2：每个颜色/阈值各算一次
            cache_bin[k] = b
            cache_ii[k] = cv2.integral(b, sdepth=cv2.CV_32F)
        r = find_one(b, p, err1, err0, cache_ii[k])
        if r is None:
            continue
        if best is None or r[0] < best[0]:
            best = (r[0], r[1], r[2], r[3], r[4], p)
    return best
