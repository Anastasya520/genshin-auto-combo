# -*- coding: utf-8 -*-
"""
配队技能专用识别后端（替代 FindText）
================================================
一个常驻 Python 进程，AHK 通过 stdin/stdout 一行请求一行响应。

为什么能解决"图标半透明导致 FindText 识别差"：
  FindText 模式1 比的是**固定颜色**(DAE2DA-0.90)，而半透明图标的实际像素是
      α·图标 + (1-α)·背景
  背景一动，同一位置的 RGB 就变了 → 固定颜色必然失效。
  本后端额外提供 ZNCC 灰度模板匹配：它对 a·I+b 这种线性变化不变，
  只要图标区域内背景近似均匀，α 从 1.0 掉到 0.4 依然稳（实测分离度 0.30~0.54，
  而 FindText 颜色模式只有 0.00）。

协议（纯 ASCII，一行请求 -> 一行响应）：
  PING
  LIB|<库名>|<字库文件>                  载入 FindText 文本字库(UTF-8 文件, 避免管道中文编码)
  SCANALL|<sx1>|<sy1>|<sx2>|<sy2>|<se1>|<se0>|<ux1>|<uy1>|<ux2>|<uy2>|<ue1>|<ue0>
        -> STATE|<技能名>|<技能代价>|<大招0/1>|<大招代价>|<截图ms>|<匹配ms>|<总ms>
  TADD|<名字>|<png路径>                  注册灰度模板(ZNCC, 抗半透明)
  TSCAN|<x1>|<y1>|<x2>|<y2>|<阈值>       用已注册的 PNG 模板扫一遍
  CAPTURE|<名字>|<x1>|<y1>|<x2>|<y2>     把屏幕区域存成 PNG(用来攒模板)
  QUIT
"""
import sys
import os
import re
import time
import ctypes
import argparse

import numpy as np
import cv2

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ftcompat as ft
from screen_grab import ScreenGrab

#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     共享内存（给 AHK 读）     ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
#★名字和大小必须跟 AHK 的 CreateFileMapping/MapViewOfFile 完全一致，
#  否则 AHK 永远读到空（而且不报错，极难查）
共享内存名 = "AHKSharedMem"
共享内存大小 = 1024
共享内存脏 = False          #AHK 写指令信箱时置位（留给后续扩展）
_共享 = None
_序号 = 0

TPL_DIR = None
OUT_DIR = None
TEMPLATE_DIR = None
LIBS = {}          # 库名 -> [Pattern]
TEMPLATES = {}     # 逻辑名字 -> [[灰度图, 高通图或None], ...]
                   #   同一状态可以有多张模板：文件名用 名字__2.png / 名字__3.png
                   #   （光晕/施放动画的不同阶段像素不一样，一张模板盖不住）
_grab = None
_SUFFIX = re.compile(r"__\d+$")

#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     冷却数字 OCR     ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
#★为什么自己写 OCR 而不用现成引擎：
#  实测 RapidOCR 一次要 650~1000ms，而且喂小图反而更慢（它是完整检测+分类+识别流水线）。
#  冷却数字是固定字体、固定位置的 20px 小字，用"真实字形模板匹配"只要 2ms，又快又准。
#
#★字形库怎么来的（离线做一次）：
#  ① 采样：放技能，连续抓技能框，把带数字的帧存下来（_采样冷却.py）
#  ② 标注：拿 RapidOCR 跑整帧拿到 "14.2" 这样的字符串，
#          再把连通域切出的每个数字块按顺序对上字符 → 自动打标签
#  ③ 产出：输出\数字字形\0_001.png ... 9_0xx.png，共 256 个真实字形
#★运行时只做模板匹配，不加载任何 OCR 引擎。
#
#★★2026-11-06 优化（用户："OCR 数字容易误判"）★★
#  ① 原来只试两种白图（固定阈值 235 → 减局部均值 22），而且【第一个成功就直接返回】；
#     实测：画面一模糊/整体一变暗，固定阈值就抓不到字，退化成高通又把字切碎 →
#     读出来的数字乱跳。现在改成试 6 种白图，全部走完，取【得分最高】的那个读数。
#  ② 加【余量门】：认出第一名数字后，还要比第二名（另一个数字）高出 余量门 才认。
#     认不准就这一帧不读数 —— 宁可空一帧（HUD 那边本来就在倒计时），也不要读错。
#  ③ 字形匹配向量化（一次矩阵乘），100 个字形 1.8ms（原来逐个 numpy 运算要 25ms）。
#  ④ 实测（111 帧真实连拍，真值 14.2 → 0.0 一路下来）：
#      · 原样         读对 111/111（原来 111/111）
#      · 高斯模糊 3x3  读对 111/111（原来只有 47 帧读得出，其中 33 帧是错的）
#      · 整体变暗 -45   读对 111/111（原来只有 1 帧读得出）
#      · 缩放 92%      读对 111/111
#      · 高斯模糊 5x5  还剩 6 帧读错（极端模糊，字都糊成一坨了，HUD 的防抖会挡掉）
字形目录 = None
字形字符 = []            # 每个字形的字符，跟 字形矩阵 的行一一对应
字形矩阵 = None          # N x 560（20x28 拉平，已减均值）
字形范 = None            # N（每个模板向量的二范数）
字形宽高比 = None        # N（宽/高；'1' 很窄，不惩罚的话会跟宽字形混淆）
每类上限 = 10            # 每个数字最多留几个字形（实测 8/12/20/全留 准确率一样，10 够）
余量门 = 0.05            # ★第一名要高出第二名多少才认（认不准就不读）
#★6 种白图方式：数字都是"亮白"，但亮到什么程度跟场景、模糊、特效有关，多试几种取最好
白图方式 = ("固定235", "固定215", "固定195", "高通22", "高通12", "高通6")
_前台记忆 = None       #前台位次记忆（AUTO 用；类定义在下面，main() 里实例化）
_上次前台 = [0]        #上一次 AUTO 认到的前台位次（用来判"是不是刚切位"）
_切位后帧数 = [0]      #★切位后还要跳过几帧的 ecd（技能框比号码牌滞后，可能 2 帧以上）


def load_glyphs():
    """载入数字字形库，建成矩阵（匹配时一次乘法算完）。返回载入个数。"""
    global 字形字符, 字形矩阵, 字形范, 字形宽高比
    字形字符, 字形宽高比, 行 = [], [], []
    if not 字形目录 or not os.path.isdir(字形目录):
        字形矩阵 = 字形范 = None
        return 0
    每类已 = {}
    for fn in sorted(os.listdir(字形目录)):
        if not fn.lower().endswith(".png"):
            continue
        c = fn[0]
        if not c.isdigit():
            continue
        if 每类已.get(c, 0) >= 每类上限:
            continue
        g = cv2.imdecode(np.fromfile(os.path.join(字形目录, fn), np.uint8),
                         cv2.IMREAD_GRAYSCALE)
        if g is None or g.size == 0:
            continue
        h, w = g.shape
        归 = cv2.resize(g, (20, 28), interpolation=cv2.INTER_AREA).astype(np.float32)
        归 -= 归.mean()
        行.append(归.ravel())
        字形字符.append(c)
        字形宽高比.append(w / float(h))
        每类已[c] = 每类已.get(c, 0) + 1
    if not 行:
        字形矩阵 = 字形范 = None
        return 0
    字形矩阵 = np.array(行, np.float32)
    字形范 = np.sqrt((字形矩阵 * 字形矩阵).sum(axis=1)) + 1e-9
    字形宽高比 = np.array(字形宽高比, np.float32)
    return len(行)


def _认字形(块):
    """块 = 二值图（数字，白=255）。返回 (字符 或 None, 得分)。

    ★向量化：一次 (N x 560) @ (560) 算完所有字形，再按字符取最高分。
    ★余量门：第一名跟"第二名那个数字"差不到 余量门 就返回 None（不认）。
    """
    if 字形矩阵 is None or 块.size == 0:
        return None, -2.0
    h, w = 块.shape
    归 = cv2.resize(块.astype(np.float32), (20, 28), interpolation=cv2.INTER_AREA)
    归 -= 归.mean()
    范 = float(np.sqrt((归 * 归).sum())) + 1e-9
    分 = (字形矩阵 @ 归.ravel()) / (字形范 * 范)
    分 = 分 - np.abs(w / float(h) - 字形宽高比) * 1.2      # 宽高比罚分
    每类 = {}
    for i, c in enumerate(字形字符):
        if 分[i] > 每类.get(c, -9.0):
            每类[c] = float(分[i])
    排 = sorted(每类.items(), key=lambda kv: -kv[1])
    次 = 排[1][1] if len(排) > 1 else -2.0
    if 排[0][1] - 次 < 余量门:
        return None, 排[0][1]
    return 排[0][0], 排[0][1]


def 读冷却数字(bgr):
    """从技能框里读冷却数字。返回 (数字字符串 或 "", 最低得分)。

    ★6 种白图各读一遍，取【得分最高】的那个成功读数（不是第一个成功就返回）。
      为什么：固定阈值靠"数字比背景亮 235 以上"，画面模糊/整体变亮时抓不到；
      高通靠"数字比周围亮"，但容易把图标花纹一起切碎。两种互补，干脆都试。
    ★合理性校验（防止把图标花纹当成数字）——四条，任何一条不过就丢掉这个读数：
        ⓪ 数字块必须【高 > 宽】（数字都是竖长的；踩过：砂糖e 边缘碎块 20x15 被读成 "0.3"）
        ① 数字块最多 2 个（真实冷却只有 "X.Y"），且排成一行（中心差 ≤6、高度差 ≤4）
        ② 小数点必须夹在数字块中间，且垂直位置贴近数字中心
        ③ 结果必须是合理的冷却秒数（0 ≤ X.Y ≤ 60）
    """
    if 字形矩阵 is None:
        return "", 0.0
    灰 = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY) if bgr.ndim == 3 else bgr

    #★减局部均值的图只算一次（6 种方式里有 3 种要用）
    高图 = None
    最好 = ("", -9.0)
    for 方式 in 白图方式:
        if 方式.startswith("固定"):
            white = 灰 > int(方式[2:])
        else:
            if 高图 is None:
                均 = cv2.blur(灰.astype(np.float32), (21, 21))
                高图 = 灰.astype(np.float32) - 均
            white = 高图 > int(方式[2:])
        字, 分 = _取值认数字(灰, white)
        if 字 and 分 > 最好[1]:
            最好 = (字, 分)
    return 最好[0], (最好[1] if 最好[0] else 0.0)


def _取值认数字(灰, white):
    """给定白图（0/1），跑全部合理性校验并认数字。返回 (文字 或 "", 最低得分)。

    ★跟主函数分开：是为了让 6 种白图共用同一套校验，避免只改一处另一种绕过校验。
    """
    white = np.ascontiguousarray(white).astype(np.uint8)
    n, lab, stats, cent = cv2.connectedComponentsWithStats(white, 8)
    件 = [stats[i] for i in range(1, n) if stats[i][4] >= 8]
    件.sort(key=lambda t: t[0])
    数块 = [t for t in 件 if 12 <= t[3] <= 45 and t[2] <= 25]
    点块 = [t for t in 件 if 2 <= t[2] <= 8 and 2 <= t[3] <= 8]
    #★真实数字块最多 3 个：两位数时是 "XX.Y"
    if not 数块 or len(数块) > 3:
        return "", 0.0
    #★校验⓪：数字块必须【高 > 宽】
    for t in 数块:
        if t[2] > t[3] * 0.95:
            return "", 0.0
    #★校验①：数字块必须排成一行（同一字号、同一条基线）
    中心y = [t[1] + t[3] / 2.0 for t in 数块]
    高 = [t[3] for t in 数块]
    if max(中心y) - min(中心y) > 6 or max(高) - min(高) > 4:
        return "", 0.0

    小数x = 点块[0][0] if 点块 else None
    #★校验②：小数点必须在数字块之间，且垂直位置贴近数字中心
    if 小数x is not None:
        if not (数块[0][0] < 小数x < 数块[-1][0] + 数块[-1][2]):
            return "", 0.0
        点y = 点块[0][1] + 点块[0][3] / 2.0
        #★2026-12-29：点垂直容差随字号缩放 —— E 技能框数字高 ~20px（阈值 9）；Q 图标数字高 ~27px、点在基线更低（"9.4" 点差 10.5px）原来被挡
        if abs(点y - sum(中心y) / len(中心y)) > max(9.0, 0.46 * (sum(高) / len(高))):
            return "", 0.0

    #★校验②之二（2026-11-06 加）：【必须有点】—— 真实冷却数字永远是 "X.Y" 带小数点。
    #  没有小数点还读得出数字的，基本都是图标花纹凑出来的（踩过：现场就绪帧读出过 "9"）。
    #  宁可这一帧不读（HUD 那边本来就在倒计时），也不要拿垃圾值去改 cd。
    if 小数x is None:
        return "", 0.0

    左, 右 = [], []
    for t in 数块:
        if t[0] < 小数x:
            左.append(t)
        else:
            右.append(t)
    if len(左) > 2 or len(右) > 1:                #真冷却格式 "XX.Y"：左边最多 2 位、右边 1 位
        return "", 0.0

    字 = ""
    分 = 9.9
    for 组 in (左, 右):
        for t in 组:
            x, y, w, h = int(t[0]), int(t[1]), int(t[2]), int(t[3])
            c, s = _认字形(white[y:y + h, x:x + w])
            if c is None:                         #★余量不够 → 这一帧不认（宁可空，不要错）
                return "", 0.0
            字 += c
            分 = min(分, s)
        if 组 is 左 and 小数x is not None:
            字 += "."

    #★校验③：结果必须是合理的冷却秒数
    if not 字 or any(ch not in "0123456789." for ch in 字):
        return "", 0.0
    try:
        秒 = float(字)
    except ValueError:
        return "", 0.0
    if not (0.0 <= 秒 <= 60.0):
        return "", 0.0
    return 字, (分 if 分 < 9.9 else 0.0)


def _logical(name):
    """薇斯纳e3__2 -> 薇斯纳e3"""
    return _SUFFIX.sub("", name)


def _highpass(img, k=15):
    """减掉局部均值：光晕、整体亮度起伏都是这种低频成分，去掉之后结构更突出。"""
    f = img.astype(np.float32)
    return f - cv2.blur(f, (k, k))


def _hp_of(entry):
    if entry[1] is None:
        entry[1] = _highpass(entry[0])
    return entry[1]


def _best_in(img, tpl):
    """返回 (最高 ZNCC 分, 最佳位置)。模板比搜索区大时直接返回 -2（matchTemplate 会报错）。"""
    th, tw = tpl.shape[:2]
    if tw >= img.shape[1] or th >= img.shape[0]:
        return -2.0, (0, 0)
    res = cv2.matchTemplate(img, tpl, cv2.TM_CCOEFF_NORMED)
    _, mx, _, loc = cv2.minMaxLoc(res)
    return float(mx), loc


def _prep_grad(gray):
    """梯度方向场：ZNCC 没过时的「结构匹配」备用判据。

    ★雪地里灰度/白部颜色都不可靠，但图标的轮廓/花纹走向不变 →
      比梯度方向对 亮度变化、背景变白、半透明叠白底、整体调色 都不敏感。
      实测（模板自测）：同角色 0.72~0.98，其它角色 ≤0.27；
      叠白 55% + 噪声后同角色仍 0.64~0.81。
    ★只保留强梯度像素（前 45% 梯度能量）→ 背景雪点/纹理不参与打分。
    """
    g = cv2.GaussianBlur(gray, (3, 3), 0).astype(np.float32)
    gx = cv2.Sobel(g, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(g, cv2.CV_32F, 0, 1, ksize=3)
    mag = np.sqrt(gx * gx + gy * gy)
    m = (mag >= max(float(np.percentile(mag, 55)), 8.0)).astype(np.float32)
    return gx * m, gy * m, (gx * gx + gy * gy) * m, m


def _grad_of(entry):
    if len(entry) < 4:
        entry.append(_prep_grad(entry[0]))
    return entry[3]


def _梯度扫描(bgr, 只看):
    """梯度方向相关匹配（备用判据）。返回 (名字, 得分, 条目, 位置)。

    得分 = Σ(gx_t·gx_w + gy_t·gy_w) / sqrt(Σ|g_t|² · Σ|g_w|²)（只算模板强梯度位置，∈[-1,1]）
    """
    if not TEMPLATES:
        return None, 0.0, None, None
    wx, wy, wen, wm = _prep_grad(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY))
    best = (-2.0, None, None, (0, 0))
    for name, lst in TEMPLATES.items():
        if 只看 is not None and not 只看(name):
            continue
        for e in lst:
            tx, ty, ten_map, tm = _grad_of(e)
            if tx.shape[0] >= wx.shape[0] or tx.shape[1] >= wx.shape[1]:
                continue
            num = cv2.matchTemplate(wx, tx, cv2.TM_CCORR) + cv2.matchTemplate(wy, ty, cv2.TM_CCORR)
            ew = cv2.matchTemplate(wen, tm, cv2.TM_CCORR)
            r = num / np.sqrt(np.maximum(float(ten_map.sum()) * ew, 1e-6))
            _, mx, _, loc = cv2.minMaxLoc(r)
            if mx > best[0]:
                best = (float(mx), name, e, loc)
    if best[1] and best[0] >= 梯度门:
        return best[1], best[0], best[2], best[3]
    return None, max(best[0], 0.0), None, None


def load_templates():
    """把模板目录里所有 png 载入 TEMPLATES（灰度给 ZNCC，彩色给掩膜）。

    ★条目结构：[灰度图, 高通缓存, 彩色图] —— 掩膜必须用彩色图（灰度分不出「白」和「绿」）。
    """
    if not TEMPLATE_DIR or not os.path.isdir(TEMPLATE_DIR):
        return 0
    n = 0
    for fn in sorted(os.listdir(TEMPLATE_DIR)):
        if not fn.lower().endswith(".png"):
            continue
        彩 = cv2.imdecode(np.fromfile(os.path.join(TEMPLATE_DIR, fn), np.uint8),
                         cv2.IMREAD_COLOR)
        if 彩 is not None and 彩.size:
            TEMPLATES.setdefault(_logical(os.path.splitext(fn)[0]), []).append(
                [cv2.cvtColor(彩, cv2.COLOR_BGR2GRAY), None, 彩])
            n += 1
    return n


def 加载队伍模板():
    """载入 输出/模板/队伍/*.png（右侧队伍栏 4 号位名字文字模板）。
    文件名含 薇斯纳 → 1（薇斯纳队）；含 安娜/女皇/冰神 → 0（女皇队）。"""
    d = os.path.join(TEMPLATE_DIR, "队伍") if TEMPLATE_DIR else ""
    if not d or not os.path.isdir(d):
        return 0
    _队伍模板.clear()
    for fn in sorted(os.listdir(d)):
        if not fn.lower().endswith(".png"):
            continue
        名 = os.path.splitext(fn)[0]
        if "薇斯纳" in 名:
            值 = 1
        elif ("安娜" in 名) or ("女皇" in 名) or ("冰神" in 名):
            值 = 0
        else:
            continue
        彩 = cv2.imdecode(np.fromfile(os.path.join(d, fn), np.uint8), cv2.IMREAD_COLOR)
        if 彩 is None or not 彩.size:
            continue
        _队伍模板.append((名, 值, np.ascontiguousarray(cv2.cvtColor(彩, cv2.COLOR_BGR2GRAY).astype(np.float32))))
    return len(_队伍模板)


def 认队伍(frame, tx1, ty1):
    """AUTO 里调用：在抓好的大图 frame（左上角 tx1,ty1）里裁 4 号位名字区，跟名字模板比 ZNCC。
    返回 1=薇斯纳队 / 0=女皇队 / 2=未知；连续 3 帧同结果才采纳（防单帧特效/转场）。
    实测：同名 ~0.97~1.00，异名 ~0.35~0.38 → 阈值 0.60 很稳。"""
    if not _队伍模板:
        return _队伍稳["值"]
    x1, y1, x2, y2 = 队伍名框
    roi = frame[y1 - ty1:y2 - ty1, x1 - tx1:x2 - tx1]
    if roi.size == 0 or roi.shape[0] < 8 or roi.shape[1] < 8:
        return _队伍稳["值"]
    g = np.ascontiguousarray(cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY).astype(np.float32))
    best, 值 = -1.0, 2
    for _nm, v, t in _队伍模板:
        if g.shape[0] < t.shape[0] or g.shape[1] < t.shape[1]:
            continue
        sc = float(cv2.matchTemplate(g, t, cv2.TM_CCOEFF_NORMED).max())
        if sc > best:
            best, 值 = sc, v
    if best < 0.60:
        值 = 2
    #★2026-12-28 22:37 提速（用户：换了队按侧键还按上一队打，要提前告诉 AHK）：
    #  · 高置信(>=0.78；实测同名 0.97~1.00、异名<=0.38) → 1 帧立即采纳（原来要连续 3 帧）
    #  · 认不出(2)绝不覆盖已经认到的队伍（转场/菜单/花屏那几帧保持上次结果，不会抖成"未知"）
    #  · 其余(0.60~0.78) 连续 2 帧采纳
    if (值 != 2) and (best >= 0.78):
        _队伍稳["值"] = 值
        _队伍稳["候选"] = 值
        _队伍稳["次"] = 2
        return _队伍稳["值"]
    if 值 == _队伍稳["候选"]:
        _队伍稳["次"] += 1
    else:
        _队伍稳["候选"] = 值
        _队伍稳["次"] = 1
    if _队伍稳["次"] >= 2 and 值 != 2:
        _队伍稳["值"] = 值
    return _队伍稳["值"]


def 亮像素占比(gray):
    """框内"亮像素"占多少 %（灰度 > 200）。

    用途：区分【同一个图标、只差亮度】的两个状态（比如 充能 / 未充能）。
    ★为什么不能用 ZNCC 区分：ZNCC 天生【减掉均值】，所以整体变暗它完全不管 ——
      实测 薇斯纳e3(充能) 与 薇斯纳e3未充能 的组间 ZNCC 高达 0.917~0.953，
      都在阈值 0.80 以上，靠匹配根本分不开（会来回跳 → 面板闪烁）。
      但两者的"亮像素占比"差得非常远，可以当硬判据：
        充能   22.9~23.5%   （图标亮白发光）
        未充能  0.00%       （整个图标发暗，一个亮点都没有）
    """
    return float((gray > 200).mean() * 100.0)


def _亮度定名(gray, 名字):
    """给"同图标不同亮度"的一组模板重新定名。

    约定：文件名满足 <基础名> 与 <基础名>未充能 成对存在时，
          用"亮像素占比 >= 2%" 决定叫哪个：
            占比 >= 2%  →  <基础名>          （充能：亮）
            占比 <  2%  →  <基础名>未充能     （未充能：暗）
    只有【两个名字都有模板】时才生效，其它状态完全不受影响。
    """
    if not 名字:
        return 名字
    if 名字.endswith("未充能"):
        基础 = 名字[: -len("未充能")]
    else:
        基础 = 名字
    if 基础 in TEMPLATES and (基础 + "未充能") in TEMPLATES:
        亮 = 亮像素占比(gray) >= 2.0
        return 基础 if 亮 else (基础 + "未充能")
    return 名字


def _是Q模板(名字):
    """★Q 模板和 E 模板放在同一个 模板 目录里，靠【名字】区分：
       Q 的名字以 "Q" 开头（Ctrl+F12 存的就叫 "Q"），E 的都是角色名（冰主e…）。
       两块各扫各的 —— 不分的话 152x152 的 Q 框会拿 56x56 的 E 模板去滑窗（反之模板比框还大）。
       """
    return 名字.startswith("Q")


def _跳过Q模板(名字):
    """E 区用：Q 模板是给 Q 区（152x152 大框）用的，别拿到 62x62 的 E 框里滑窗。"""
    return not 名字.startswith("Q")


def 掩膜(bgr, 掩色, 掩容差):
    """把"主识别色"（图标白部那种颜色）圈成 True，其它当背景。

    ★为什么用颜色不用灰度：图标底色会变（绿/蓝/橙/紫），但白的那块形状基本不变。
      圈出来再比形状 → 底色、背景、整体亮度怎么变都不影响判断
      （实测：同一图标 充能 vs 没充能，掩膜 IoU 0.98 vs 0.00）。
    """
    return np.linalg.norm(bgr.astype(np.float32) - np.array(掩色, np.float32), axis=2) <= 掩容差


def 掩膜IoU(窗, 模板, 掩色, 掩容差):
    """窗和模板的掩膜交并比：1 = 形状完全一样，0 = 完全对不上"""
    a = 掩膜(窗, 掩色, 掩容差)
    b = 掩膜(模板, 掩色, 掩容差)
    u = (a | b).sum()
    return float((a & b).sum() / u) if u else 0.0


def 掩膜召回(窗, 模板, 掩色, 掩容差, 最小占比=0.03):
    """模板的"白部"有多少比例在窗里也是白的：|a∩b| / |b|（0~1）。

    ★和 IoU 的区别：雪地/白光/亮背景会让窗里大片像素都落进"白色容差" → a 暴涨，
      IoU = a∩b / a∪b 被稀释到门以下（雪地里认不出 E 的主要原因）；
      召回率只看"模板白部还在不在"，多出来的白背景不影响它。
    ★模板白部太小（如"未充能"模板几乎全暗）→ 召回不可靠，返回 0（只信 IoU）。
    """
    b = 掩膜(模板, 掩色, 掩容差)
    if b.size <= 0 or b.mean() < 最小占比:
        return 0.0
    a = 掩膜(窗, 掩色, 掩容差)
    return float((a & b).sum() / max(int(b.sum()), 1))


def 白部对比度(窗, 模板, 掩色, 掩容差):
    """模板白部 相对 非白部 的灰度差 ÷ 窗内灰度动态范围（p97-p3）。充能≈0.6~0.8，未充能≈0。

    ★用相对值代替"亮像素占比(gray>200)" —— 后者是绝对阈值，
      雪地/白光把整个画面抬亮时，未充能图标也会被算成"亮" → 误判成充能。
    """
    b = 掩膜(模板, 掩色, 掩容差)
    if b.sum() < 20 or (~b).sum() < 20:
        return 0.0
    g = cv2.cvtColor(窗, cv2.COLOR_BGR2GRAY).astype(np.float32)
    rng = float(np.percentile(g, 97) - np.percentile(g, 3))
    if rng < 8.0:
        return 0.0
    return float((g[b].mean() - g[~b].mean()) / rng)


def _定名(窗, 模板, 名字, 掩色, 掩容差):
    """给"同图标不同亮度"的一组模板定名（<名> 充能 / <名>未充能 成对存在时才生效）。"""
    if not 名字:
        return 名字
    if 名字.endswith("未充能"):
        基础 = 名字[:-3]
    else:
        基础 = 名字
    if 基础 in TEMPLATES and (基础 + "未充能") in TEMPLATES:
        b = 掩膜(模板, 掩色, 掩容差)
        if b.mean() < 0.03:          # 模板自己几乎没白部 = 未充能模板
            return 基础 + "未充能"
        return 基础 if 白部对比度(窗, 模板, 掩色, 掩容差) >= 0.30 else (基础 + "未充能")
    return 名字


def _扫描(bgr, thr, 只看):
    """ZNCC 认模板（原图 + 高通两遍取高分），返回 (名字, 得分, 模板条目, 最佳位置)。

    · 同一状态多张模板 → 取最高分（覆盖光晕/动画的不同阶段）
    · 两遍都算、取分高的：ZNCC 本来就减均值，所以【整体明暗】对它无影响；
      高通去掉的是【背景的空间结构】，两者不重复（实测高通普遍更高：0.947 vs 0.922）
    · 只看：可选名字过滤（E 区传"跳过 Q 模板"，Q 区传"只要 Q 模板"）；None = 全用
    """
    if not TEMPLATES:
        return None, 9.9, None, None
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)

    best = (-2.0, None, None, (0, 0))
    for name, lst in TEMPLATES.items():
        if 只看 is not None and not 只看(name):
            continue
        for e in lst:
            s, loc = _best_in(gray, e[0])
            if s > best[0]:
                best = (s, name, e, loc)

    hg = _highpass(gray)
    hb = (-2.0, None, None, (0, 0))
    for name, lst in TEMPLATES.items():
        if 只看 is not None and not 只看(name):
            continue
        for e in lst:
            s, loc = _best_in(hg, _hp_of(e))
            if s > hb[0]:
                hb = (s, name, e, loc)
    if hb[0] > best[0]:
        best = hb

    if best[1] and best[0] >= thr:
        return best[1], best[0], best[2], best[3]
    return None, max(best[0], 0.0), None, None


def scan_templates(bgr, thr, 只看=None):
    """老接口：只返回 (名字, 得分)，未过阈值则名字为 None（SCANPNG 等旧命令还在用）。"""
    名, 分, e, loc = _扫描(bgr, thr, 只看)
    if not 名 or e is None:
        return None, 分
    模板 = e[2]
    x, y = loc
    窗 = bgr[y:y + 模板.shape[0], x:x + 模板.shape[1]]
    if 窗.shape[:2] != 模板.shape[:2]:
        return _亮度定名(cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY), 名), 分
    return _定名(窗, 模板, 名, E掩色, E掩容差), 分


def 认模板(bgr, thr, 只看, 掩色, 掩容差, Iou门=None, 用召回=False):
    """认模板：三道关。返回 (名字 或 None, 得分, 复核分)。

      ① ZNCC（灰度 + 高通）≥ thr —— 正常情况走这条（快）
      ② 白部复核 max(IoU, 召回) ≥ Iou门 —— 挡住"同形状不同亮度"（充能 vs 未充能）；
         雪地白背景让 IoU 被稀释时，召回率仍能过
      ③ ZNCC 没过/复核没过 → 梯度方向相关 ≥ 梯度门（雪地/强光兜底）；对
         "充能/未充能"成对模板仍要求白部复核过，否则宁可 None 交给时序保持
    """
    if Iou门 is None:
        Iou门 = 掩膜Iou门
    名, 分, e, loc = _扫描(bgr, thr, 只看)
    if not 名 or e is None or len(e) < 3:
        #★③ 梯度方向兜底：只在"ZNCC 最高分不算太离谱（≥0.50）"时才跑
        #  （真空白/纯冷却暗图标/杂物 ZNCC 一般 <0.4 → 直接 None，不白花 ~15ms）
        if 分 < 梯度兜底最低ZNCC:
            return None, 分, 0.0
        if not 用召回:
            # ★Q 不走梯度兜底（用户实拍 23:59：能量没满的 Q 被认成"就绪"，分 0.76、白部复核 0.00）
            #  原因：Q 图标都是圆环/大弧线，半充能形状高度相似 → 零间隙梯度相关轻松过 0.42，
            #  而白部复核又没拦住（兜底分支原来只对"成对模板"要求复核）。
            #  Q 恢复原逻辑：只信 ZNCC(≥0.75) + 严格白部 IoU。E（用召回=True）仍可走梯度兜底。
            return None, 分, 0.0
        名, 分, e, loc = _梯度扫描(bgr, 只看)
        if not 名 or e is None:
            return None, 分, 0.0
        模板 = e[2]
        x, y = loc
        窗 = bgr[y:y + 模板.shape[0], x:x + 模板.shape[1]]
        if 窗.shape[:2] != 模板.shape[:2]:
            return None, 分, 0.0
        io = 掩膜IoU(窗, 模板, 掩色, 掩容差)
        复 = io
        if 用召回:
            复 = max(io, 掩膜召回(窗, 模板, 掩色, 掩容差))
        基础 = 名[:-3] if 名.endswith("未充能") else 名
        成对 = (基础 in TEMPLATES) and ((基础 + "未充能") in TEMPLATES)
        if 成对 and 复 < Iou门:
            return None, 分, io
        return _定名(窗, 模板, 名, 掩色, 掩容差), 分, 复
    模板 = e[2]
    x, y = loc
    窗 = bgr[y:y + 模板.shape[0], x:x + 模板.shape[1]]
    if 窗.shape[:2] != 模板.shape[:2]:
        return None, 分, 0.0
    io = 掩膜IoU(窗, 模板, 掩色, 掩容差)
    复 = io
    if 用召回:      # ★只有 E 区用召回（雪地白背景把 IoU 稀释）；Q 用严格 IoU：
                    #   召回太宽松会把"大招已放掉/变暗"的 Q 判成还亮着 → 反复放 Q、卡动画
        复 = max(io, 掩膜召回(窗, 模板, 掩色, 掩容差))
    if 复 < Iou门:
        return None, 分, io
    return _定名(窗, 模板, 名, 掩色, 掩容差), 分, 复


def q_metrics(bgr, frac_thr=48.0, sym_thr=0.44):
    """大招(Q)"充能完成"判据。返回 (亮饱和占比%, 左右对称度, 是否充能)。

    为什么不用模板匹配：Q 的差异是颜色/亮度/完整性，不是形状；而且这个框只有 85x24、
    全是光滑弧线，ZNCC 又会减掉均值把"变亮"消掉。

    ★两个条件必须一起用（用户观察 + 17 张样本实测）：
        ① 亮色弧边  —— 亮饱和像素占比
           筛掉"暗淡/均匀"的：Q未充能 只剩 1.4%，但它的对称度是 0.86（均匀画面天然对称）
        ② 左右对称  —— 镜像自相似度
           筛掉"充能动画帧"：012001 亮饱和高达 97.7%，但对称度只有 0.252（弧只填了一边）
    实测 17 张（7 种元素颜色）：
        充能   亮饱和 60.0~100%   且  对称 0.628~0.919
        未充能 要么亮饱和 ≤37.5%  要么 对称 ≤0.252
        → 阈值 48% / 0.44 时 17/17 全对，对称度余量 ±0.19
    """
    hsv = cv2.cvtColor(bgr, cv2.COLOR_BGR2HSV)
    frac = float(((hsv[:, :, 1] > 80) & (hsv[:, :, 2] > 180)).mean() * 100.0)
    g = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY).astype(np.float32)
    d = np.abs(g - g[:, ::-1]).mean()                    # 水平翻转后的差异
    r = np.abs(g - g.mean()).mean() + 1e-6               # 归一化尺度
    sym = float(1.0 - d / (2.0 * r))                     # 1=完全对称
    return frac, sym, (1 if (frac >= frac_thr and sym >= sym_thr) else 0)


def cool_metrics(bgr):
    """技能图标上有没有"冷却倒计时数字"（比如 6.0 / 2.1 / 2.5）。

    认的是【小数点】：数字形状一直在变，但小数点尺寸和位置几乎不变。
    样本实测结构（6.0 / 2.1 / 2.5 三张）：
        数字块  宽 7~14  高 18   面积 66~138
        小数点  4×4      面积 8~14   比数字块中心低 5~7 像素
    反例（技能图标本身，e启动/e1/e2/e3/e3未充能）：
        · 白色花瓣会凑出"数字块"，但凑不出"又小又方又白的小数点"
        · 曾经有个 3×6 的竖长碎块被当成小数点 → 误判，所以要求近似正方形

    ★判据（全部要满足，宁可漏检也不误判）：
        ① 亮阈值 235 —— 关键！数字接近纯白，图标花纹最多到 238~244 但占比 ≤0.5%。
           ★绝不能做高斯模糊：4×4 的小数点糊一下峰值就掉到阈值以下（踩过）
        ② 小数点：边长 3~6、长宽比 0.7~1.4（近似正方形）、实心度 ≥ 0.55
           —— 实心度不能卡 0.7：4×4 的圆角小点实测只有 0.69~0.88
        ③ 左右各有一个数字块，两者高度接近（差 ≤ 3 像素）
        ④ 小数点与数字块垂直差 ≤ 7 像素、水平夹在中间、两侧间距 ≥ 3
    尺寸按框高取相对值，改技能框大小不用重调。
    """
    h, w = bgr.shape[:2]
    g = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    cy, cx = h // 2, w // 2
    hh, hw = int(h * 0.30), int(w * 0.40)
    strip = g[max(0, cy - hh):cy + hh, max(0, cx - hw):cx + hw]
    if strip.size == 0:
        return 0, 0
    white = (strip > 235).astype(np.uint8)
    n, lab, stats, cent = cv2.connectedComponentsWithStats(white, 8)

    #★尺寸阈值一律用【绝对像素】，不要再按框高缩放（踩过两次）：
    #  这些阈值描述的是【屏幕上的物理尺寸】，跟技能框多大无关。
    #  按框高缩放会随框尺寸失灵：
    #    框高 100 时 dig_max=0.25*100=25 够用；框缩到 62 → 16，
    #    而数字实际高 18~19 → 全被当成"不是数字"扔掉 → 小数点找不到配对 → 永远返回 0。
    #  实测（数字块 / 小数点）：
    #    数字  宽 5~15  高 18~19  面积 54~133
    #    小数点 4x4     面积 11~14  比 1.00  实心 0.88
    dot_min, dot_max = 3, 8          # 小数点边长（正方形小点）
    dig_min, dig_max = 14, 40        # 数字块高度（两个数字 + 中间的 1）
    #★垂直容差：实测小数点在数字基线上，与数字中心的垂直差 5.8 / 6.8 / 8.2 像素
    v_tol = 10.0

    dots, digs = [], []
    for i in range(1, n):
        _, _, bw, bh, area = stats[i]
        长宽比 = bw / float(bh) if bh else 0.0
        实心度 = area / float(bw * bh) if bw * bh else 0.0
        if (dot_min <= bw <= dot_max and dot_min <= bh <= dot_max
                and 0.7 <= 长宽比 <= 1.4 and 实心度 >= 0.55):
            dots.append((cent[i][0], cent[i][1], bw, bh))
        elif (dig_min <= bh <= dig_max and 3 <= bw <= w * 0.25
              and 实心度 >= 0.25 and area >= 20):
            digs.append((cent[i][0], cent[i][1], bw, bh))

    hit = 0
    for dx, dy, dbw, dbh in dots:
        left = [d for d in digs if d[0] < dx - 3 and abs(d[1] - dy) <= v_tol]
        right = [d for d in digs if d[0] > dx + 3 and abs(d[1] - dy) <= v_tol]
        if not (left and right):
            continue
        # 紧挨着的那个左数字 / 右数字，两者高度要接近（都是同一位数的字形）
        l = max(left, key=lambda d: d[0])
        r = min(right, key=lambda d: d[0])
        if abs(l[3] - r[3]) > 3 or l[2] > 4 * dbw or r[2] > 4 * dbw:
            continue
        hit = 1
        break
    return hit, len(digs)


#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     区域常量（AUTO / HUD 共用）     ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
#★改坐标只改这里，别在两处命令里各写一遍（踩过：两个命令各写一份坐标，改了一个忘另一个）
队伍Y   = (370, 489, 610, 732)       #4 个位次的 y（实测，间距 119~122）
圆X, 圆半窗, 圆半高 = 2158, 60, 34    #大招圆窗
牌X1, 牌X2, 牌半高 = 2474, 2518, 16   #号码牌
技能框   = (2234, 1291, 2296, 1353)   #e 技能框（62x62：字库名 + 冷却数字）
Q技能框  = (2349, 1219, 2501, 1371)   #Q 图标整框（152x152：PNG 模板匹配用，跟 技能框 一个玩法）
#★2026-12-28 22:14 用户：HUD 直接认【队伍】（右侧队伍栏 4 号位的名字）告诉 AHK —— 用名字文字模板 ZNCC
#  （跟 E 图标一样是模板匹配，不是通用 OCR；4 号位=薇斯纳 → 薇斯纳队；=安娜丝塔夏(女皇) → 女皇队）
队伍名框   = (2212, 700, 2338, 768)   #4 号位名字 ROI（实测："薇斯纳" x2231..2312 y719..745）
_队伍模板 = []            #[(名字, 值, 灰度模板float32)]  值：1=薇斯纳队(4号位薇斯纳) / 0=女皇队(4号位安娜丝塔夏)
_队伍稳 = {"值": 2, "候选": 2, "次": 0}   #2=未知；连续 3 帧同结果才采纳


#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     掩膜（主识别色）参数：E / Q 各一套     ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
#★掩膜是什么：把"图标白部那种颜色"圈成 1、其它当背景 0。图标底色（绿/蓝/橙/紫）
#  会变，但白的那块形状基本不变 → 比形状就不受底色/背景/整体亮度影响。
#★为什么 E、Q 分开（用户要求）：两边的白不是一个色 ——
#  · E：14 个 E 图标"白部键色"的最小包围球心 = #EDEBEA（离最远的键色也只有 35.9）
#      容差细扫 28~60：37/38 是峰值（识别率 98.1%，相邻 36/39 是 96.2%）→ 取 38
#  · Q：Q 的白更亮更冷（#DFFFFF~#FFFFFF），5 张 Q 模板键色均值 = #F2FBFF
#      容差细扫 10~50：20 才勉强圈得住、22 起模板覆盖率 18%，取 24 留余量
E掩色   = (234, 235, 237)     # #EDEBEA（BGR）
E掩容差 = 48
Q掩色   = (255, 252, 242)     # #F2FBFF（BGR）
Q掩容差 = 34
#★用户 2026-12-28 20:45：部分角色放 E 时 Q 图标被技能动画染浅（变淡青/淡绿，不再是纯白）→ 白掩膜为空，
#  连浅色模板 Q__14（白掩膜占比 0%）都过不了掩膜复核。→ 严格路失败时走「形状 ZNCC + 亮饱和占比」兜底：就绪模板
#  的亮饱和(S>80&V>180)占比实测 46.8%~93.2%（Q__14=93.2%），未充能/暗图标低 → 门 45
Q亮饱门 = 45.0
#★掩膜 IoU 门：认到模板后，白部形状还要对得上才算数（实测正样本 0.81~0.94、
#  最强异名 0.26、没充能 0.00 → 门取 0.55 落在空档正中间）
掩膜Iou门 = 0.45
#★梯度方向兜底门（ZNCC 没过时用）：实测同角色 ≥0.72（叠白 55% + 噪声后仍 ≥0.64），异名 ≤0.27
梯度门   = 0.42
梯度兜底最低ZNCC = 0.50   # ZNCC 原始最高分低于这个就不跑梯度兜底（省时间）


def 扫队伍UI(frame=None, bx=0, by=0):
    """① 大招圆（霍夫圆）② 号码牌（HSV 饱和度）—— 一次抓屏

    ★★两个判据都不看亮度（用户明确要求）★★
      ① 大招圆：Canny 边缘 + 霍夫圆（找几何结构，整块画面一起变亮变暗不影响）
         ★不能"找到圆就算有"：没有大招的位次上背景边缘偶尔也能凑出个圆 →
         那一帧就闪成"q就绪"（用户实测："闪烁来源于没有大招的角色"）。
         所以三重验证：圆心贴中心(±12) + 半径在 28~40 + 累加阈 param2=30
      ② 号码牌：白牌是纯白 → HSV 饱和度恒 0；灰牌（前台，被半透明罩住）→ 15~40。
         判据 = 饱和度 P75 > 8 → 灰。
         ★取 P75 而不是中位：牌上有数字笔画，P75 更能反映"牌面底色"

    frame / bx / by：外部已经抓好的大图 + 它的左上角屏幕坐标
                     （给了就复用，不再抓屏 —— AUTO 一次抓完就靠这个）
    返回 (圆列表, 牌列表, 抓ms, 判ms)
    """
    t0 = time.perf_counter()
    if frame is None:
        X1, X2 = 圆X - 圆半窗, 牌X2
        Y1 = 队伍Y[0] - max(圆半高, 牌半高)
        Y2 = 队伍Y[-1] + max(圆半高, 牌半高)
        frame = _grab.grab(X1, Y1, X2 - X1, Y2 - Y1)
        bx, by = X1, Y1
    t1 = time.perf_counter()

    灰 = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    边 = cv2.GaussianBlur(cv2.Canny(灰, 40, 120), (5, 5), 1.2)
    圆结果 = []
    for cy in 队伍Y:
        a = cy - 圆半高 - by
        段 = 边[a:a + 圆半高 * 2, 圆X - 圆半窗 - bx:圆X + 圆半窗 - bx]
        圆 = cv2.HoughCircles(段, cv2.HOUGH_GRADIENT, dp=1, minDist=100,
                              param1=100, param2=30, minRadius=28, maxRadius=40)
        有 = 0
        if 圆 is not None:
            for c in 圆[0]:
                dx = float(c[0]) - 圆半窗
                dy = float(c[1]) - 圆半高
                r = float(c[2])
                if abs(dx) <= 12 and abs(dy) <= 12 and 28 <= r <= 40:
                    有 = 1
                    break
        圆结果.append(有)

    牌结果 = []
    for cy in 队伍Y:
        a = cy - 牌半高 - by
        段 = frame[a:a + 牌半高 * 2, 牌X1 - bx:牌X2 - bx]
        sat = cv2.cvtColor(段, cv2.COLOR_BGR2HSV)[:, :, 1]
        牌结果.append(0 if float(np.percentile(sat, 75)) > 8 else 1)

    t2 = time.perf_counter()
    return 圆结果, 牌结果, (t1 - t0) * 1000, (t2 - t1) * 1000


class 前台记忆:
    """记住谁是前台（号码牌不全时不清空）。

    ★★为什么需要记★★
      只有【3 白 1 灰】时才能看出谁是前台。切人瞬间、大招动画、个别帧抖动时
      号码牌会读到"多个灰"或"零个白"，这时如果直接清掉前台 → 前台/后台状态反复横跳
      （用户实测过闪烁）。
    ★★规则：正好一个灰牌 → 认它、更新记忆；多个/零个 → 不更新（保留上次）
    """

    def __init__(self):
        self.位 = 0

    def 喂(self, 牌):
        """牌 = 列表，1=白(后台) 0=灰(前台)。返回记住的前台位次（1~4，0=还不知道）"""
        灰 = [i + 1 for i in range(len(牌)) if not 牌[i]]
        if len(灰) == 1:
            self.位 = 灰[0]
        return self.位


def 算q状态(圆, 前台):
    """把"大招圆 + 前台位次"翻成每位次的 q 状态。

    返回 (q状态字典, 前台q就绪)
        q状态[位] = 0 q不显示   1 q就绪(后台大招好了)   2 前台
    ★前台角色的大招圆【不显示】（它的技能在屏幕右下角），所以要靠 前台 这一档认住，
      不然前台会被判成"q不显示"。
    """
    q = {}
    for i in range(4):
        位 = i + 1
        if 圆[i]:
            q[位] = 1          #有圆 = 后台 + 大招就绪
        elif 位 == 前台:
            q[位] = 2          #在前台（大招状态要从右下角的 Q 圆拿）
        else:
            q[位] = 0          #后台 + 大招还没好
    return q, (1 if 前台 and q.get(前台) == 2 else 0)


def 共享内存():
    """打开（没有就创建）AHK 共享内存，返回视图地址（int）；失败返回 None。

    ★名字和大小必须跟 AHK 两边一致：
        AHK 主进程  CreateFileMapping(..., 1024, "AHKSharedMem")
        AHK 子进程  同上（★子进程已删除，现在只有这里写）
      名字或大小不一致 → MapViewOfFile 拿不到，AHK 永远读到空（踩过会很难查）

    ★为什么用 ctypes 而不是 pywin32：打包的 Python 3.12（后端\\python）里
      **没有 pywin32**（实测 No module named 'win32file'），所以直接调 API。
    ★为什么不用 python 的 mmap 包住这段地址：
      mmap.mmap(地址, 大小) 在 Windows 上会抛
        OverflowError: Python int too large to convert to C long
      （实测：CreateFileMappingW 和 MapViewOfFile 都成功，p=2987921833984、err=0，
        是 CPython 把"地址"当 C long 处理，64 位地址放不下）
      → 所以直接用 ctypes.memmove / ctypes.string_at 读写这段地址，绕过 mmap。
    ★restype/argtypes 必须显式声明：HANDLE 是 64 位指针，
      不声明的话 ctypes 默认当 32 位 int → 句柄被截断，MapViewOfFile 必失败。
    ★句柄和视图都【故意不关闭】：关了映射就没了，AHK 后续读到空。
    """
    global _共享
    if _共享 is not None:
        return _共享 if _共享 is not False else None
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileMappingW.restype = ctypes.c_void_p
        k32.CreateFileMappingW.argtypes = [
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_uint32, ctypes.c_wchar_p]
        k32.OpenFileMappingW.restype = ctypes.c_void_p
        k32.OpenFileMappingW.argtypes = [
            ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        k32.MapViewOfFile.restype = ctypes.c_void_p
        k32.MapViewOfFile.argtypes = [
            ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
            ctypes.c_uint32, ctypes.c_size_t]

        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1)
        PAGE_READWRITE = 0x04
        FILE_MAP_ALL_ACCESS = 0xF001F
        FILE_MAP_WRITE = 0x0002
        #★★先 Open 再 Create（★这里踩过，别改回去）★★
        #  如果 AHK 先启动，它已经在顶层 CreateFileMapping 建好了映射
        #  （NULL 安全属性 → 权限只给自己的会话）。
        #  这时候我们再去 CreateFileMappingW 同名 → err=5 ERROR_ACCESS_DENIED
        #  → 写不进去 → AHK 读到空（日志："认不出 得分=0.000 位次=0"）。
        #  所以先试着 Open 已有的（要写权限）；打不开才自己建。
        h = k32.OpenFileMappingW(FILE_MAP_WRITE, False, 共享内存名)
        if h:
            log("共享内存：打开已有的映射（AHK 先起的）")
        else:
            h = k32.CreateFileMappingW(INVALID_HANDLE_VALUE, None, PAGE_READWRITE,
                                       0, 共享内存大小, 共享内存名)
        if not h:
            log("共享内存打不开也没建成 err=%d" % ctypes.get_last_error())
            _共享 = False
            return None
        p = k32.MapViewOfFile(ctypes.c_void_p(h), FILE_MAP_ALL_ACCESS, 0, 0, 共享内存大小)
        if not p:
            log("MapViewOfFile 失败 err=%d" % ctypes.get_last_error())
            _共享 = False
            return None
        _共享 = int(p)
        return _共享
    except Exception as e:
        log("共享内存打不开: %s" % e)
        _共享 = False
        return None


def 写共享内存(字库名, 前台位, 谐位e就绪, q状态, 前台q就绪, e秒=None, 抓ms=0.0, 判ms=0.0, 队伍=2, 前台qcd=""):
    """把这一轮识别结果写进共享内存，供 AHK 直接读。

    ★★格式（AHK 的 读子进程状态() 按这个解析，两边必须同时改）★★
        A字库名:前台位:位1e:位2e:位3e:位4e:位1秒:位2秒:位3秒:位4秒:q1:q2:q3:q4:前台q:抓ms:判ms:队伍:前台qcd|扫描代号:时刻
                                                   ↑ 17 个字段 → 18 队伍 → ★2026-12-29 第 19 个 = 前台 Q 冷却数字（"9.4" / "-"）
    ★★改动记录★★
        · 原来 13 个字段：字库名 前台位 4个e就绪 q1~q4 前台q 抓 判
        · 2026-10-14 加了【4 个 e 剩余秒数】（用户要求："只有0和1，可以传对应数字吗"）
          → 位置在 4 个 e 就绪之后、q1 之前。AHK 那边的下标要同步改。
        · e秒 = {1:"12.5"/"", ...}；空 = 没有数字可传

    ★为什么用文件映射而不是管道：AHK 读内存 <0.1ms，不用等 Python；
      现在的链路是"Python 算完 → 子进程收 → 写内存 → 主进程读"，多两跳。
    ★写入是纯覆盖（mmap 不改变文件大小），AHK 只在"扫描代号变了"时才采用，
      所以不会读到写了一半的数据。
    """
    addr = 共享内存()
    if addr is None:
        return False
    global _序号
    _序号 += 1
    def b(v):
        return 1 if v else 0

    def 秒文本(v):
        #★纯数字才传（"12.5"）；""/None/"就绪" 都传 "-"
        if not v:
            return "-"
        s = str(v).strip()
        if s in ("", "就绪", "-"):
            return "-"
        try:
            float(s)
        except ValueError:
            return "-"
        return s

    if e秒 is None:
        e秒 = {}
    #★2026-12-28 22:14 第 18 个字段 = 队伍（1=薇斯纳队 0=女皇队 2=未知），由 认队伍() 模板匹配 4 号位名字得到
    行 = "A%s:%d:%d:%d:%d:%d:%s:%s:%s:%s:%d:%d:%d:%d:%d:%.1f:%.1f:%d:%s|%d:%d" % (
        (字库名 or "-"), int(前台位 or 0),
        b(谐位e就绪.get(1)), b(谐位e就绪.get(2)), b(谐位e就绪.get(3)), b(谐位e就绪.get(4)),
        秒文本(e秒.get(1)), 秒文本(e秒.get(2)), 秒文本(e秒.get(3)), 秒文本(e秒.get(4)),
        int(q状态.get(1, 0)), int(q状态.get(2, 0)),
        int(q状态.get(3, 0)), int(q状态.get(4, 0)),
        b(前台q就绪), float(抓ms), float(判ms),
        int(队伍),
        秒文本(前台qcd),        # ★第 19 字段：前台 Q 冷却数字（"9.4" / "-"）
        _序号, int(time.time() * 1000) & 0x7FFFFFFF)
    数据 = 行.encode("utf-8")
    if len(数据) >= 共享内存大小:
        log("★共享内存写不下: %d 字节 (上限 %d)" % (len(数据), 共享内存大小))
        return False
    #★先补 0 再写：内容变短时不能留上次的尾巴（不然 AHK 读到旧字符）
    ctypes.memset(addr, 0, 共享内存大小)
    ctypes.memmove(addr, 数据, len(数据))
    return True


#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     字库名时序稳定 + 识别失败抓图（雪地等异常排查）      ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
_字库稳定 = {"名": None, "候选": None, "次数": 0, "失配起": 0.0}
_字库保持 = 0.10          # 认不出时最多保持上一个名字多久（秒）★0.30→0.15→0.10：提速，E 按完字库更快变 — → 确认更快
_上次失败存图 = [0.0]
_上次清理失败 = [0.0]     #★2026-12-28：删旧失败图被同步盘拒绝(PermissionError)后 60s 内不再试清理（原来每次 AUTO 逐个试删 ~380 个 → 卡 1.1 秒）


def _稳定字库(原名, 分):
    """把单帧识别结果过一遍时序稳定（防雪地/光效造成的单帧认不出、误认）。

    · 认不出(None)：0.30s 内保持上一个名字（那些帧一般是雪花/光效挡住，图标没变）
    · 认成别的名字：要连续 2 帧一致，或本帧得分 ≥0.92（很确定）才切
      → 真实状态变化（长e后 / 大招后e1…）只慢 1 帧（约 30~50ms）
    """
    s = _字库稳定
    now = time.perf_counter()
    if 原名 == s["名"]:
        s["候选"] = None; s["次数"] = 0; s["失配起"] = 0.0
        return s["名"]
    if 原名 is None:
        if s["名"] is not None:
            if s["失配起"] == 0.0:
                s["失配起"] = now
            if now - s["失配起"] < _字库保持:
                return s["名"]
            s["名"] = None
        s["候选"] = None; s["次数"] = 0; s["失配起"] = 0.0
        return None
    if 原名 == s["候选"]:
        s["次数"] += 1
    else:
        s["候选"] = 原名; s["次数"] = 1
    if s["次数"] >= 2 or 分 >= 0.92:
        s["名"] = 原名; s["候选"] = None; s["次数"] = 0; s["失配起"] = 0.0
        return 原名
    return s["名"]


#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     前台 Q 图标（视觉大招）去抖      ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
_Q稳定 = {"值": 0, "失配起": 0.0}
#★★用户 2026-12-28 21:02：加了浅色模板后「充能刚好差一点」也会和浅色模板（Q__15）ZNCC 匹配上、亮饱占比也够 →
#   被当成 Q 就绪 → 按 Q 放不出来白等。修：浅色兜底【只做续期，不做 0→1】：只在最近 Q浅色允许窗 内 严格路(白掩膜)曾认到过 就绪
#   时才允许用浅色模板维持"就绪"（E 动画把就绪图标染浅的那段）；充能差一点从来没被严格路认到就绪 → 浅色匹配直接拒。
_Q严格 = {"时刻": 0.0}
Q浅色允许窗 = 1.2        # 秒：严格路认到就绪后的这么久内，浅色模板才允许把它续期（实测录屏：变浅 0.48s 和 0.98s 两种 → 取 1.2 覆盖；就绪严格认到后才会生效，差一点充能不受影响）
_Q失配保持 = 0.50        # 认不到 Q 图标连续多久才翻成 0（秒）★0.30→0.50：E 收招动画压暗图标能到 ~0.4s，0.30 挡不住假0（用户 00:55 "放不出大招了"）
# ★用户实测 00:36：放 E / 放技能时大招图标会"闪烁"（动画把 Q 图标压暗/遮住几十~两百毫秒），
#   后端单帧认不到就报 前台q=0 → AHK 的 视觉大招 闪 0 → 被当成"Q 已放出来"（其实没放）。
# ★真放大招：能量清零 + 图标变暗，会持续 0 好几秒，稳稳翻 0；假 0 只闪一下又亮起来。
# ★用户 00:50 补充：防抖只在"当前有大招(值=1)→没了"这个方向做（此时才可能被技能动画压暗骗到）；
#   当前=0（没大招）时直接返回 0，不等待、不浪费一拍；0→1 认到立刻翻（要按 Q 时响应快）。
# ★1→0 要连续认不到满 _Q失配保持(0.30s)；0→1 立刻；0 时保持 0 立刻。
def _稳定Q(认到):
    s = _Q稳定
    now = time.perf_counter()
    if 认到:
        s["值"] = 1
        s["失配起"] = 0.0
        return 1
    if s["值"] == 1:
        if s["失配起"] == 0.0:
            s["失配起"] = now
        if now - s["失配起"] < _Q失配保持:
            return 1
        s["值"] = 0
    return 0


def _存失败样本(技能, 分):
    """技能框认不出 E 模板时把这帧存下来（限频 2s、只留最近 30 张）→ 之后可用来补模板/调参数。"""
    try:
        g = cv2.cvtColor(技能, cv2.COLOR_BGR2GRAY)
        if float(g.std()) < 10.0:          # 纯色/空白框：本来就没图标（冷却/大招动画），不存
            return
        now = time.time()
        if now - _上次失败存图[0] < 2.0:
            return
        _上次失败存图[0] = now
        d = os.path.join(OUT_DIR or ".", "识别失败")
        os.makedirs(d, exist_ok=True)
        fn = os.path.join(d, time.strftime("fail_%m%d_%H%M%S", time.localtime(now))
                          + "_%03d.png" % int((now % 1) * 1000))
        cv2.imencode(".png", 技能)[1].tofile(fn)
        with open(os.path.join(d, "fail_log.txt"), "a", encoding="utf-8") as f:
            f.write("%s  score=%.3f\n" % (time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)), 分))
        #★★2026-12-28 22:02 倒计时卡顿元凶：原来每次存图都 listdir + 逐个 os.remove 删掉超过 30 张的旧图，
        #  但 D: 是同步盘 → os.remove 报 PermissionError(拒绝访问)（文件被同步客户端占着），
        #  于是每次把 ~380 个文件逐个试删一遍（每个 ~2.7ms）→ _存失败样本 每次 ~1.1 秒！
        #  它同步跑在 AUTO 请求里 → 每 2 秒把 HUD 卡住 1.1 秒（倒计时停一下再跳）。
        #  → 改为：只保留最近 40 张；每次最多试删 3 个；一遇到 OSError 就 60 秒内不再试清理。
        if now - _上次清理失败[0] > 60.0:
            fs = sorted(x for x in os.listdir(d) if x.startswith("fail_") and x.endswith(".png"))
            多 = len(fs) - 40
            删 = 0
            for x in fs[:max(0, 多)]:
                try:
                    os.remove(os.path.join(d, x))
                    删 += 1
                except OSError:
                    _上次清理失败[0] = now     # 同步盘锁住/没权限 → 别逐个试了，60s 后再说
                    break
                if 删 >= 3:
                    break
    except Exception:
        pass


def out(line):
    """按调用方要求的编码写响应。

    ★两种调用方，编码不同：
        · AHK v1  —— 它的 StdOut 按【系统 ANSI】解码，所以必须用 mbcs(GBK) 编码，
                     否则中文（比如字库名"冰主e"）会变成 '?'
        · HUD.py  —— Python 调 Python，用 UTF-8 最自然
    ★用环境变量 HUD_OUT_ENC 切换：
        没设 / =mbcs   → mbcs（AHK 用，保持原行为不变）
        =utf-8         → utf-8（HUD 用）
    """
    enc = os.environ.get("HUD_OUT_ENC", "mbcs")
    try:
        data = line.encode(enc)
    except Exception:
        try:
            data = line.encode("mbcs")
        except Exception:
            data = line.encode("ascii", "replace")
    sys.stdout.buffer.write(data + b"\n")
    sys.stdout.buffer.flush()


def log(m):
    sys.stderr.write(str(m) + "\n")
    sys.stderr.flush()


def load_ziku_file(path):
    """读字库文件。格式:  #库名  然后每行一条 FindText 文本。

    ★单条坏掉不能把整个字库废掉（踩过）：
      有一条图案数据少了一个字符 → parse_one 抛异常 → 原来会把 12 条全丢了
      （现在捕住它，只跳过这一条，并在日志里喊出来）
    """
    text = open(path, encoding="utf-8-sig").read()
    libs, cur = {}, None
    for line in text.replace("\r", "").split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            cur = line[1:].strip()
            libs[cur] = []
            continue
        if cur is None:
            cur = "DEFAULT"
            libs[cur] = []
        if "$" in line:
            try:
                libs[cur].append(ft.parse_one(line.strip().lstrip("|")))
            except Exception as e:
                log("字库坏了一条，已跳过: %s  >>  %r" % (line[:32], e))
    return {k: v for k, v in libs.items() if v}


def scan_lib(bgr, patterns, err1, err0):
    r = ft.find_lib(bgr, patterns, err1, err0)
    if r is None:
        return None, 9.9
    return r[5].name, r[0]


def _ints(f, a, b, what):
    """把 f[a:b] 转成 int，失败时给出可读的错误（而不是 int('') 这种天书）。"""
    try:
        return [int(v) for v in f[a:b]]
    except Exception:
        raise ValueError("%s 参数不合法: [%s]" % (what, "|".join(f[a:b])))


def _floats(f, a, b, what):
    try:
        return [float(v) for v in f[a:b]]
    except Exception:
        raise ValueError("%s 参数不合法: [%s]" % (what, "|".join(f[a:b])))


def _抓紧致模板(x1, y1, x2, y2, e1, e0, prefix, 裁剪边长, force=None, 整框兜底=False):
    """抓一块屏幕 → 用字库定位图标 → 裁出紧致模板。返回 (整框图名, 模板图 或 None, 建议名字)。

    ★SNAP（直接存）和 SNAP2（先存临时、等输名字）共用这一份，保证两条路拍出来一模一样。
    ★这里【故意没有】"字库匹不到就用已有 PNG 模板去定位"的兜底（原来有，删了）：
      那个兜底会把裁出来的图又存成新模板，下次再拿新模板去匹配 —— 自己喂自己，
      模板越裁越大，最后把背景都裁进来（实测从 58x63 一路涨到 106x90、灰度均值 230）。
    """
    frame = _grab.grab(x1, y1, x2 - x1, y2 - y1)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    full = "%s_%s.png" % (prefix, stamp)
    ok, buf = cv2.imencode(".png", frame)
    if not ok:
        return "-", None, "-"
    buf.tofile(os.path.join(OUT_DIR, full))

    name, box = "-", None
    r = ft.find_lib(frame, LIBS.get("SKILL", []), e1, e0)
    if r is not None:
        _, cx, cy, mx, my, pat = r
        name = force or pat.name or "-"
        box = (int(mx), int(my), pat.w, pat.h)
    if box is None:
        if force:
            # 手动命名了 → 字库不认识也照存：整框就是最稳的裁剪（尺寸恒定，不会乱长）
            name = force
            box = (0, 0, frame.shape[1], frame.shape[0])
            log("攒模板: 字库没匹到，按手动命名存整框 %dx%d" % (frame.shape[1], frame.shape[0]))
        elif 整框兜底:
            #★先拍后命名（SNAP2）时名字还没输、字库又认不出 → 先按整框拍（跟手动命名一样裁）
            box = (0, 0, frame.shape[1], frame.shape[0])
            log("攒模板: 字库没匹到 → 先按整框拍，等起名字")
        else:
            # 自动命名（Ctrl+F9）但字库不认识 → 没有可靠外框，不存紧致模板，只留整框图
            log("攒模板: 字库没匹到，也没手动命名 → 只留整框图")
    crop = None
    if box is not None:          #★box 有就裁（名字可能是 "-"：先拍后命名时还没起名）
        mx, my, pw, ph = box
        pad = 10
        tx1 = max(0, mx - pad)
        ty1 = max(0, my - pad)
        tx2 = min(frame.shape[1], mx + pw + pad)
        ty2 = min(frame.shape[0], my + ph + pad)
        crop = np.ascontiguousarray(frame[ty1:ty2, tx1:tx2])
        #★中心裁剪：识别用的模板必须是【图标本体大小】，而且必须【严格小于技能框】，
        #  否则 matchTemplate 会直接跳过这张模板（模板 >= 搜索区时没法滑窗匹配）。
        #  踩过：技能框 62x62 时 Ctrl+F10 存出来 62x62，永远匹配不上。
        if 裁剪边长 > 0:
            ch, cw = crop.shape[:2]
            s = min(裁剪边长, cw, ch)
            ox = (cw - s) // 2
            oy = (ch - s) // 2
            crop = np.ascontiguousarray(crop[oy:oy + s, ox:ox + s])
    return full, crop, name


def 存模板文件(crop, 名字):
    """按名字把模板存进 模板 目录（同名自动编号）并【立刻注册进内存】。返回 (文件名, "名字(N张)")。

    ★同名已存在就编号：薇斯纳e3.png / 薇斯纳e3__2.png —— 同一状态的不同阶段各存一张，识别取最高分。
    ★注册时连彩色一起存（掩膜要用彩色）。
    """
    safe = re.sub(r'[\\/:*?"<>|]', "_", 名字).strip() or "unnamed"
    tight = safe + ".png"
    i = 2
    while os.path.exists(os.path.join(TEMPLATE_DIR, tight)):
        tight = "%s__%d.png" % (safe, i)
        i += 1
    ok, buf = cv2.imencode(".png", crop)
    if not ok:
        return "-", 名字
    buf.tofile(os.path.join(TEMPLATE_DIR, tight))
    TEMPLATES.setdefault(safe, []).append(
        [cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), None, crop])
    return tight, "%s(%d张)" % (名字, len(TEMPLATES[safe]))


def handle(line):
    f = line.split("|")
    cmd = f[0].upper()

    if cmd == "PING":
        out("PONG|%s" % cv2.__version__)
        return True

    if cmd == "QUIT":
        out("BYE")
        return False

    if cmd == "LIB":
        path = f[1]
        libs = load_ziku_file(path)
        for k, v in libs.items():
            LIBS[k] = v
        out("OK|%s" % ",".join("%s=%d" % (k, len(v)) for k, v in libs.items()))
        return True

    if cmd == "SCANALL":
        sx1, sy1, sx2, sy2 = _ints(f, 1, 5, "SCANALL 技能框")
        se1, se0 = _floats(f, 5, 7, "SCANALL 技能容差")
        ux1, uy1, ux2, uy2 = _ints(f, 7, 11, "SCANALL 大招框")
        ue1, ue0 = _floats(f, 11, 13, "SCANALL 大招容差")
        t0 = time.perf_counter()
        # 两块区域合成一次截图（截图是本机最大的固定开销 ~5.9ms，能省一次是一次）
        bx, by = min(sx1, ux1), min(sy1, uy1)
        bw, bh = max(sx2, ux2) - bx, max(sy2, uy2) - by
        frame = _grab.grab(bx, by, bw, bh)
        t1 = time.perf_counter()
        skill = frame[sy1 - by:sy2 - by, sx1 - bx:sx2 - bx]
        ult = frame[uy1 - by:uy2 - by, ux1 - bx:ux2 - bx]
        sname, scost = scan_lib(skill, LIBS.get("SKILL", []), se1, se0)
        uname, ucost = scan_lib(ult, LIBS.get("ULT", []), ue1, ue0)
        t2 = time.perf_counter()
        out("STATE|%s|%.4f|%d|%.4f|%.2f|%.2f|%.2f" % (
            sname or "-", scost, 1 if uname else 0, ucost,
            (t1 - t0) * 1000, (t2 - t1) * 1000, (t2 - t0) * 1000))
        return True

    if cmd == "TADD":
        name, path = f[1], f[2]
        彩 = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
        if 彩 is None:
            out("ERR|template not found: " + name)
            return True
        TEMPLATES.setdefault(_logical(name), []).append(
            [cv2.cvtColor(彩, cv2.COLOR_BGR2GRAY), None, 彩])
        out("OK|%s|%dx%d" % (name, 彩.shape[1], 彩.shape[0]))
        return True
        out("OK|%s|%dx%d" % (name, img.shape[1], img.shape[0]))
        return True

    if cmd == "TRELOAD":
        TEMPLATES.clear()
        cnt = load_templates()
        out("OK|%d|%s" % (cnt, ",".join("%s%s" % (k, "" if len(v) == 1 else "x%d" % len(v))
                                        for k, v in sorted(TEMPLATES.items()))))
        return True

    if cmd == "COOL":
        """技能框里有没有"冷却倒计时数字"（6.0 / 2.1 …）。
        响应：COOL|<有没有数字 0/1>|<小数点候选数>|<数字块数>
        用途：薇斯纳 e3 放完盯它，数字一出现就说明 e3 进 CD 了，连招收工。"""
        x1, y1, x2, y2 = _ints(f, 1, 5, "COOL 技能框")
        t0 = time.perf_counter()
        frame = _grab.grab(x1, y1, x2 - x1, y2 - y1)
        dot, nbig = cool_metrics(np.ascontiguousarray(frame))
        ms = (time.perf_counter() - t0) * 1000
        out("COOL|%d|%d|%d|%.1f" % (dot, dot, nbig, ms))
        return True

    if cmd == "BURST":
        """队伍UI 4 个大招充能标志，一次判完。
        响应：BURST|<位1像素>|<位2像素>|<位3像素>|<位4像素>|<抓ms>|<判ms>

        ★标志长什么样：每个头像【左边】一个青蓝色发光块（菱形/星形），
          充能完毕才显示；没充能或用掉了就没有 → 这块的青像素数 ≈ 0。
          所以判据就是"青像素数 > 阈值"，没有 = 没充能。
        ★判据用"亮 + 饱和"而不是固定颜色：实测标志是青蓝色，
          但按"亮+饱和"能同时兼容其他元素色（白蓝/绿都抓得住）。
        ★采样区（从游戏截图实测的，之前用 x2110~2205 是错的 —— 那是头像区）：
            x 2355~2445
            4 个标志中心 y = 368 / 489 / 609 / 726，各取 ±40
          4 个带连成一条竖条，一次截图就够（截图是大头开销）
        ★实测：充能 673~1869 像素，没充能 ≈ 0（空档极大）
        """
        X1, X2 = 2355, 2445
        YS = (368, 489, 609, 726)
        HALF = 40
        Y1 = YS[0] - HALF
        Y2 = YS[-1] + HALF
        t0 = time.perf_counter()
        strip = _grab.grab(X1, Y1, X2 - X1, Y2 - Y1)
        t1 = time.perf_counter()
        cnts = []
        for cy in YS:
            a = cy - HALF - Y1
            sub = strip[a:a + HALF * 2, :].astype(np.int32)
            b, g, r = sub[:, :, 0], sub[:, :, 1], sub[:, :, 2]
            lum = (r * 3 + g * 6 + b) // 10
            mx = np.maximum(np.maximum(r, g), b)
            mn = np.minimum(np.minimum(r, g), b)
            cnts.append(int(((lum > 150) & ((mx - mn) > 60)).sum()))
        t2 = time.perf_counter()
        out("BURST|%d|%d|%d|%d|%.2f|%.2f" % (cnts[0], cnts[1], cnts[2], cnts[3],
                                             (t1 - t0) * 1000, (t2 - t0) * 1000))
        return True

    if cmd == "HUD":
        """HUD 一次拿全部队伍状态（★无监督分割：霍夫圆 + 号码牌颜色）

        响应：HUD|圆1|圆2|圆3|圆4|牌1|牌2|牌3|牌4|抓ms|判ms
              （圆N = 1/0 有没有大招圆；牌N = 1/0 是不是白牌）

        ★判据都在 扫队伍UI() 里，注释也写在那（跟 AUTO 共用同一份，
          避免两处判据不一致 —— 踩过：两个命令各写一份坐标，最后判得不一样）
        """
        圆结果, 牌结果, 抓ms, 判ms = 扫队伍UI()
        out("HUD|%d|%d|%d|%d|%d|%d|%d|%d|%.2f|%.2f" % (
            圆结果[0], 圆结果[1], 圆结果[2], 圆结果[3],
            牌结果[0], 牌结果[1], 牌结果[2], 牌结果[3],
            抓ms, 判ms))
        return True

    if cmd == "AUTO":
        """★一条命令算完所有识别 + 写进共享内存（HUD 和 AHK 都靠这个）

        响应：
          AUTO|<字库名 或 ->|<e得分>|<ecd 秒 或 ->|<前台位>|<q1>|<q2>|<q3>|<q4>|前台q|
               圆1|圆2|圆3|圆4|牌1|牌2|牌3|牌4|抓ms|判ms

        可选参数（不给就用后端自己的前台记忆）：
          AUTO|<前台位>   —— HUD 传它自己维持的位次，保证两边一致

        ★★这就是 C 方案的核心★★
          以前：AHK 子进程 → 管道 → 后端 → 子进程 → 共享内存 → 主进程（两跳）
          现在：后端算完【直接写共享内存】，AHK 主进程直接读内存（零跳）
        ★一次抓屏就够：队伍UI区 和 技能区 合起来抓一块再切片。
          两次抓屏会各耗 1.6~20ms，没必要。
        ★把圆/牌原始数据也返回：HUD 就不用再调 HUD 命令重复抓屏，
          而且两边用的是【同一帧】，不会出现"HUD 显示 2 号前台、AHK 算成 3 号"。
        """
        global _前台记忆
        if _前台记忆 is None:
            _前台记忆 = 前台记忆()
        #HUD 可以把它那边的前台位次传过来（两边保持一致）
        外部前台 = int(f[1]) if len(f) > 1 and f[1].strip() else 0

        #合起来的大框
        tx1 = min(圆X - 圆半窗, 技能框[0], Q技能框[0])
        ty1 = min(队伍Y[0] - 圆半高, 技能框[1], Q技能框[1])
        tx2 = max(牌X2, 技能框[2], Q技能框[2])
        ty2 = max(队伍Y[-1] + 圆半高, 技能框[3], Q技能框[3])

        t0 = time.perf_counter()
        frame = _grab.grab(tx1, ty1, tx2 - tx1, ty2 - ty1)
        t1 = time.perf_counter()

        #① 队伍UI（复用已抓的大图）
        圆结果, 牌结果, _, _ = 扫队伍UI(frame, tx1, ty1)
        前台 = 外部前台 if 外部前台 else _前台记忆.喂(牌结果)
        q状态, _ = 算q状态(圆结果, 前台)

        #★★位次变了 → 把这个信息告诉调用方（HUD 用【时间】判要不要信）★★
        #  根因：号码牌和技能框是【不同渲染层】，切人时号码牌先变、技能框还是上一位的画面。
        #  用户定的修法：切人之后【等 100ms】再把 ecd 同步到 e技能cd。
        #  ★后端这里【不再把 ecd 置空】—— 那是错的：
        #    空字符串在跟踪器里的意思是"技能可用"，置空会把该位正在走的 cd 清成"就绪"，
        #    正是"切角色让已经cd的突然变就绪"的来源之一（我前面在这里栽过）。
        #    正确做法是照实返回 OCR 读到的值，由 HUD 按时间决定"先不听"。
        #  ★ecd不可信 字段仍然输出（第 20 个字段），只是 HUD 现在不用它；
        #    留着是为了以后调试/别的调用方想用还能用。
        位变了 = 1 if (前台 and _上次前台[0] and 前台 != _上次前台[0]) else 0
        if 位变了:
            _切位后帧数[0] = 3
            _Q严格["时刻"] = 0.0        # ★换人：上一个角色的"严格认到就绪"不作数（浅色续期窗口清掉）
        elif _切位后帧数[0] > 0:
            _切位后帧数[0] -= 1
        ecd不可信 = 1 if _切位后帧数[0] > 0 else 0
        _上次前台[0] = 前台

        _t_mid = time.perf_counter()      #★打点：抓屏+队伍UI 之后
        #② 技能区：字库名 + e冷却数字（★照实返回，不做任何清空）
        sx1, sy1, sx2, sy2 = 技能框
        技能 = np.ascontiguousarray(frame[sy1 - ty1:sy2 - ty1, sx1 - tx1:sx2 - tx1])
        _te0 = time.perf_counter()
        name, sscore, _ = 认模板(技能, 0.75, 只看=_跳过Q模板, 掩色=E掩色, 掩容差=E掩容差, 用召回=True)
        _te1 = time.perf_counter()
        if name is None:
            _存失败样本(技能, sscore)      #★认不出时存样本（雪地/异常场景调参用）
        _te2 = time.perf_counter()
        name = _稳定字库(name, sscore)     #★时序保持 + 2 帧确认（防单帧误认/闪断）
        _te3 = time.perf_counter()
        冷却, _ = 读冷却数字(技能)
        _te4 = time.perf_counter()

        _tq0 = time.perf_counter()
        #③ Q 图标整框 → 前台角色的大招能不能放
        #  ★★规则（用户定的 2026-10-31）：认到 Q 模板【且白部形状对得上】= 有，否则没有★★
        #    · 不看"成对"、不用老弧判兜底
        #    · 加掩膜复核是为了挡"没充能"：ZNCC 天生减均值，充能/没充能还有 0.92~0.95
        #      照样过 0.75；掩膜比形状，同样两组实测 0.98 vs 0.00，一刀分开
        qx1, qy1, qx2, qy2 = Q技能框
        大招 = np.ascontiguousarray(frame[qy1 - ty1:qy2 - ty1, qx1 - tx1:qx2 - tx1])
        q名, _, _ = 认模板(大招, 0.75, 只看=_是Q模板, 掩色=Q掩色, 掩容差=Q掩容差)
        if q名:
            _Q严格["时刻"] = time.perf_counter()      # 严格路认到就绪 → 记时刻（浅色兜底只许在这之后的窗口内续期）
        if q名 is None:
            _浅色允许 = (time.perf_counter() - _Q严格["时刻"] <= Q浅色允许窗)
            # ★E 动画把 Q 图标染浅时（白掩膜=0、严格复核过不了）的兜底：形状 ZNCC≥0.70 + 亮饱和占比≥Q亮饱门
            try:
                _q2, _s2, _e2, _l2 = _扫描(大招, 0.70, 只看=_是Q模板)
                if _q2 and _e2 is not None:
                    _th, _tw = _e2[2].shape[:2]
                    _qx, _qy = _l2
                    _win = 大招[_qy:_qy + _th, _qx:_qx + _tw]
                    if _win.shape[:2] == (_th, _tw):
                        _hsv = cv2.cvtColor(_win, cv2.COLOR_BGR2HSV)
                        _frac = float(((_hsv[:, :, 1] > 80) & (_hsv[:, :, 2] > 180)).mean() * 100.0)
                        if _浅色允许 and _frac >= Q亮饱门:
                            q名 = _q2   # ★只续期：刚被严格路认到过就绪（E 动画染浅）才认；差一点充能不会走到这
                        # 否则：浅色模板匹配到也拒（如 Q__15 匹配"充能差一点"）
            except Exception:
                pass
        前台q = _稳定Q(bool(q名))     #★去抖：技能动画压暗图标造成的短促"假 0"不再输出
        #★2026-12-29 00:15 用户：大招放出后 Q 图标会出现冷却数字（如 9.4）→ 复用 读冷却数字（同一个字库）读 Q 框
        #  → HUD 填「q技能cd」列；SHM 给 AHK：按 Q 后看到数字 = 大招确实放出来了（不用等 视觉大招 0.5s 去抖）
        q冷却 = ""
        if not q名:
            try:
                q冷却, _ = 读冷却数字(大招)
            except Exception:
                q冷却 = ""
        _tq1 = time.perf_counter()
        t2 = time.perf_counter()
        #  ★e 冷却的"就绪/数字"不在后端定：它要【防抖 + 每位次自己倒数】，
        #    那套状态机在 HUD.py 里（实测 111/111 全对）。
        #    所以这里 e 就绪先全 True，HUD.py 每轮用真实结果回填（见 SHM 命令）。
        队伍值 = 认队伍(frame, tx1, ty1)    #★2026-12-28：4 号位名字模板匹配 → 1=薇斯纳队 0=女皇队 2=未知（复用同一帧）
        写共享内存(name or "-", 前台, {i: True for i in (1, 2, 3, 4)},
                 {i: q状态.get(i, 0) for i in (1, 2, 3, 4)}, 前台q,
                 e秒=None,                                  #★e 秒数这里没有（HUD 才算得出）
                 抓ms=(t1 - t0) * 1000, 判ms=(t2 - t1) * 1000, 队伍=队伍值, 前台qcd=q冷却)   #★必须用关键字：e秒 是后加的参数，写位置会串位

        #★临时打点（倒计时卡顿排查）：AUTO 总耗时 >150ms 记一笔，分段看慢在哪
        try:
            _tot = (time.perf_counter() - t0) * 1000
            if _tot > 150:
                with open(os.path.join(OUT_DIR or ".", "_后端卡顿调试.txt"), "a", encoding="utf-8") as _f:
                    _f.write("%.3f AUTO 总%.0fms | 抓%.0f 队伍/锁%.0f | E认%.0f 失败存图%.0f 稳字%.0f 冷却%.0f | Q%.0f\n" % (
                        time.perf_counter(), _tot, (t1 - t0) * 1000, (_t_mid - t1) * 1000,
                        (_te1 - _te0) * 1000, (_te2 - _te1) * 1000, (_te3 - _te2) * 1000, (_te4 - _te3) * 1000,
                        (_tq1 - _tq0) * 1000))
        except Exception:
            pass
        #★字段（严格 20 个，一行一个，方便核对 —— 踩过：参数少一个 → 后面全错位）
        #   1 字库名  2 e得分  3 ecd  4 前台位
        #   5-8 q1..q4   9 前台q
        #   10-13 圆1..4  14-17 牌1..4  18 抓ms  19 判ms  20 ecd可信(0/1)
        #  ★20 个字段 → 格式串必须正好 20 个占位符
        out("AUTO|%s|%.4f|%s|%d|%d|%d|%d|%d|%d|%d|%d|%d|%d|%d|%d|%d|%d|%.2f|%.2f|%d|%d|%s" % (
            #★2026-12-29：最后加第 22 字段 = 前台 Q 冷却数字（Q 图标上的倒计时 "9.4" / "-"）
            name or "-",             # 1 字库名
            sscore,                  # 2 e得分
            冷却 or "-",             # 3 ecd 秒
            前台,                    # 4 前台位次
            q状态.get(1, 0),         # 5
            q状态.get(2, 0),         # 6
            q状态.get(3, 0),         # 7
            q状态.get(4, 0),         # 8
            前台q,                   # 9
            圆结果[0],               # 10
            圆结果[1],               # 11
            圆结果[2],               # 12
            圆结果[3],               # 13
            牌结果[0],               # 14
            牌结果[1],               # 15
            牌结果[2],               # 16
            牌结果[3],               # 17
            (t1 - t0) * 1000,        # 18 抓ms
            (t2 - t1) * 1000,        # 19 判ms
            ecd不可信,      # 20 ecd 可信吗（0=可信 1=刚切位不可信）
            队伍值,         # 21 队伍（★2026-12-28 新加：1=薇斯纳队 0=女皇队 2=未知；HUD 透传给 SHM）
            (q冷却 or "-")))   # 22 前台 Q 冷却数字（★2026-12-29 新加；给 HUD q技能cd 列）
        return True

    if cmd == "SHM":
        """更新共享内存里的【e 就绪标记 + e 剩余秒数】（HUD 那边防抖算完回填）。

        请求：SHM|<字库名>|<前台位>|<位1就绪>|<位2就绪>|<位3就绪>|<位4就绪>|
                  <位1秒>|<位2秒>|<位3秒>|<位4秒>|<q1>|<q2>|<q3>|<q4>|<前台q>
              ★秒数字段：纯数字如 "12.5"，没有就写 "-"
        响应：SHM|OK 或 SHM|ERR

        ★为什么要单独一条：e 冷却的"就绪"要防抖 + 每位次自己倒数，
          那套状态机在 HUD.py 里（实测 111/111）。后端不重复实现一遍，
          免得两处判据不一致（那种 bug 最难查）。
          分工：后端算"位次 + q状态"，HUD 算"e 就绪 + e 剩余秒"，合起来写共享内存。
        ★秒数字段是后加的（用户要求："只有0和1，可以传对应数字吗"）——
          ★改字段位置时 AHK 那边的 读子进程状态() 必须同步改（两边是死约定）
        """
        name = f[1] if len(f) > 1 else "-"
        前台 = int(f[2]) if len(f) > 2 and f[2].strip() else 0
        e就绪 = {}
        for i in range(4):
            e就绪[i + 1] = (f[3 + i].strip() == "1") if len(f) > 3 + i else True
        #★4 个位次的 e 剩余秒数（"-" = 没有数字可传）
        e秒 = {}
        for i in range(4):
            v = f[7 + i].strip() if len(f) > 7 + i else "-"
            e秒[i + 1] = v if (v and v != "-") else ""
        q状态 = {}
        for i in range(4):
            q状态[i + 1] = int(f[11 + i]) if len(f) > 11 + i and f[11 + i].strip() else 0
        前台q = int(f[15]) if len(f) > 15 and f[15].strip() else 0
        队伍 = int(f[16]) if len(f) > 16 and f[16].strip() else 2    #★队伍（HUD 从 AUTO 拿到的，原样回传）
        前台qcd = f[17].strip() if len(f) > 17 else ""                #★2026-12-29：前台 Q 冷却数字（"9.4" / "-"）
        if 前台qcd == "-":
            前台qcd = ""
        ok = 写共享内存(name, 前台, e就绪, q状态, 前台q, e秒=e秒, 队伍=队伍, 前台qcd=前台qcd)
        out("SHM|%s" % ("OK" if ok else "ERR"))
        return True

    if cmd == "ENAME":
        """技能框里当前显示的是哪个技能的模板（给 HUD 实时显示字库名用）。

        响应：ENAME|<名字 或 ->|<得分>|<抓ms>|<判ms>

        ★技能框坐标 = 2234,1291 ~ 2296,1353（62x62，跟主脚本 技能框x1 一致）
        ★用 scan_templates（ZNCC + 高通，抗半透明、抗整体明暗变化）
        ★实测：30/30 稳定返回 冰主e，得分 0.9992
        """
        sx1, sy1, sx2, sy2 = _ints(f, 1, 5, "ENAME 技能框")
        sthr = float(f[5]) if len(f) > 5 and f[5] else 0.75
        t0 = time.perf_counter()
        frame = _grab.grab(sx1, sy1, sx2 - sx1, sy2 - sy1)
        t1 = time.perf_counter()
        name, score = scan_templates(np.ascontiguousarray(frame), sthr)
        t2 = time.perf_counter()
        out("ENAME|%s|%.4f|%.2f|%.2f" % (name or "-", score,
                                         (t1 - t0) * 1000, (t2 - t1) * 1000))
        return True

    if cmd == "GTEST":
        """自检：字形库载了多少、某个区域能读出什么数字

        响应：GTEST|<字形模板数>|<字符种类>|<读出的数字 或 ->|<得分>|<数字块数>|<小数点>|<目录>
        """
        x1, y1, x2, y2 = _ints(f, 1, 5, "GTEST 区域")
        frame = np.ascontiguousarray(_grab.grab(x1, y1, x2 - x1, y2 - y1))
        数字, 分 = 读冷却数字(frame)
        灰 = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        white = (灰 > 235).astype(np.uint8)
        n, lab, stats, cent = cv2.connectedComponentsWithStats(white, 8)
        件 = [stats[i] for i in range(1, n) if stats[i][4] >= 8]
        数块 = len([t for t in 件 if 12 <= t[3] <= 45 and t[2] <= 25])
        点块 = len([t for t in 件 if 2 <= t[2] <= 8 and 2 <= t[3] <= 8])
        out("GTEST|%d|%d|%s|%.3f|%d|%d|%s" % (
            len(字形字符), len(set(字形字符)),
            数字 or "-", 分, 数块, 点块, 字形目录 or "-"))
        return True

    if cmd == "SCANPNG":
        """和 SCANALL 同样的响应格式，只是技能区改用 PNG 模板 + ZNCC（抗半透明）。
        大招区没有 PNG 模板时，自动退回 FindText 兼容字库。"""
        sx1, sy1, sx2, sy2 = _ints(f, 1, 5, "SCANPNG 技能框")
        sthr = float(f[5]) if f[5] else 0.75
        ux1, uy1, ux2, uy2 = _ints(f, 6, 10, "SCANPNG 大招框")
        qf = float(f[10]) if len(f) > 10 and f[10] else 48.0     # 大招①亮饱和占比阈值(%)
        qs = float(f[11]) if len(f) > 11 and f[11] else 0.44     # 大招②左右对称度阈值
        t0 = time.perf_counter()
        bx, by = min(sx1, ux1), min(sy1, uy1)
        bw, bh = max(sx2, ux2) - bx, max(sy2, uy2) - by
        frame = _grab.grab(bx, by, bw, bh)                        # ★两块区域共用一次截图
        t1 = time.perf_counter()
        skill = frame[sy1 - by:sy2 - by, sx1 - bx:sx2 - bx]
        ult = frame[uy1 - by:uy2 - by, ux1 - bx:ux2 - bx]
        sname, sscore = scan_templates(np.ascontiguousarray(skill), sthr)
        qfrac, qsym, qready = q_metrics(np.ascontiguousarray(ult), qf, qs)   # ★大招：量颜色+对称
        t2 = time.perf_counter()
        out("STATE|%s|%.4f|%d|%.1f|%.3f|%.2f|%.2f|%.2f" % (
            sname or "-", sscore, qready, qfrac, qsym,
            (t1 - t0) * 1000, (t2 - t1) * 1000, (t2 - t0) * 1000))
        return True

    if cmd == "TSCAN":
        x1, y1, x2, y2 = (int(v) for v in f[1:5])
        thr = float(f[5])
        if not TEMPLATES:
            out("MISS|-|0|0")
            return True
        t0 = time.perf_counter()
        frame = _grab.grab(x1, y1, x2 - x1, y2 - y1)
        gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
        best = (-2.0, None, 0, 0)
        for name, tmpl in TEMPLATES.items():
            th, tw = tmpl.shape[:2]
            if tw >= gray.shape[1] or th >= gray.shape[0]:
                continue
            res = cv2.matchTemplate(gray, tmpl, cv2.TM_CCOEFF_NORMED)
            _, mx, _, loc = cv2.minMaxLoc(res)
            if mx > best[0]:
                best = (float(mx), name, loc[0] + tw / 2, loc[1] + th / 2)
        ms = (time.perf_counter() - t0) * 1000
        if best[1] and best[0] >= thr:
            out("HIT|%s|%.1f|%.1f|%.4f|%.1f" % (best[1], best[2], best[3], best[0], ms))
        else:
            out("MISS|%s|%.4f|%.1f" % (best[1] or "-", best[0], ms))
        return True

    if cmd == "SNAP":
        """抓技能区 + 用字库定位图标 + 裁出紧致 PNG 模板（Ctrl+F9 自动命名用）。

        请求：SNAP|<x1>|<y1>|<x2>|<y2>|<e1>|<e0>|<整框图前缀>|<名字 或 空>|<裁剪边长>
        响应：SNAP|<整框图>|<模板文件名 或 ->|<名字(N张) 或 ->
        """
        x1, y1, x2, y2 = _ints(f, 1, 5, "SNAP 坐标")
        e1, e0 = _floats(f, 5, 7, "SNAP 容差")
        if x2 <= x1 or y2 <= y1:
            out("ERR|SNAP 区域不合法: %d,%d,%d,%d" % (x1, y1, x2, y2))
            return True
        prefix = re.sub(r"[^\w\-]", "_", f[7]) if len(f) > 7 and f[7] else "skill"
        #★手动命名的优先级最高，而且【跟字库匹不匹得到无关】（踩过）：原来名字只在
        #  字库匹到时才赋值 → 字库没匹到就把玩家输入的名字丢了，结果"输了名字却什么都没存"
        force = f[8].strip() if len(f) > 8 and f[8].strip() else None
        裁剪边长 = int(float(f[9])) if len(f) > 9 and f[9].strip() else 0
        full, crop, name = _抓紧致模板(x1, y1, x2, y2, e1, e0, prefix, 裁剪边长, force)
        tight = "-"
        if crop is not None:
            tight, name = 存模板文件(crop, name)
        out("SNAP|%s|%s|%s" % (full, tight, name))
        return True

    if cmd == "SNAP2":
        """★先拍照，先不起名（用户要求 2026-11-01）。

        为什么分两步：起名字要弹 InputBox，等几秒画面就换了 —— 原来"先起名后截图"，
        存下来的可能已经不是按下热键那一刻的图。现在：SNAP2 立刻拍下来存临时文件，
        名字输完再发 NAME 把它改名入册。

        请求：SNAP2|<x1>|<y1>|<x2>|<y2>|<e1>|<e0>|<整框图前缀>|<裁剪边长>
        响应：SNAPCAP|<整框图>|<临时模板文件名 或 ->|<建议名字 或 ->|<模板宽x高>
        """
        x1, y1, x2, y2 = _ints(f, 1, 5, "SNAP2 坐标")
        e1, e0 = _floats(f, 5, 7, "SNAP2 容差")
        if x2 <= x1 or y2 <= y1:
            out("ERR|SNAP2 区域不合法: %d,%d,%d,%d" % (x1, y1, x2, y2))
            return True
        prefix = re.sub(r"[^\w\-]", "_", f[7]) if len(f) > 7 and f[7] else "skill"
        裁剪边长 = int(float(f[8])) if len(f) > 8 and f[8].strip() else 0
        full, crop, 建议 = _抓紧致模板(x1, y1, x2, y2, e1, e0, prefix, 裁剪边长, 整框兜底=True)
        temp, w, h = "-", 0, 0
        if crop is not None:
            temp = "_待命名_%s.png" % time.strftime("%Y%m%d_%H%M%S")
            ok, buf = cv2.imencode(".png", crop)
            if ok:
                buf.tofile(os.path.join(OUT_DIR, temp))
                w, h = crop.shape[1], crop.shape[0]
            else:
                temp = "-"
        out("SNAPCAP|%s|%s|%s|%dx%d" % (full, temp, 建议, w, h))
        return True

    if cmd == "NAME":
        """给 SNAP2 存下的临时模板起名：改名存进 模板 目录 + 注册进内存（存完立刻能用）。

        请求：NAME|<临时文件名>|<名字>
        响应：NAMED|<最终模板文件名>|<名字(N张)>
        """
        临时 = os.path.basename(f[1]) if len(f) > 1 else ""
        名字 = f[2].strip() if len(f) > 2 and f[2].strip() else "未命名"
        p = os.path.join(OUT_DIR, 临时)
        crop = cv2.imdecode(np.fromfile(p, np.uint8), cv2.IMREAD_COLOR) if os.path.exists(p) else None
        if crop is None:
            out("ERR|临时模板没了: " + 临时)
            return True
        crop = np.ascontiguousarray(crop)
        tight, 说明 = 存模板文件(crop, 名字)
        try:
            os.remove(p)          # 临时文件用完就删
        except OSError:
            pass
        out("NAMED|%s|%s" % (tight, 说明))
        return True

    if cmd == "DELTEMP":
        """不要了：把 SNAP2 的临时文件删掉（取消输入名字时用）。请求：DELTEMP|<文件名>"""
        try:
            os.remove(os.path.join(OUT_DIR, os.path.basename(f[1])))
        except OSError:
            pass
        out("OK|已删")
        return True

    if cmd == "CAPTURE":
        name = f[1]
        x1, y1, x2, y2 = (int(v) for v in f[2:6])
        frame = _grab.grab(x1, y1, x2 - x1, y2 - y1)
        safe = re.sub(r"[^\w\-.]", "_", name) or "shot"
        p = os.path.join(OUT_DIR, safe + ".png")
        i = 2                                   # ★同名自动编号，不会互相覆盖
        while os.path.exists(p):
            p = os.path.join(OUT_DIR, "%s_%d.png" % (safe, i))
            i += 1
        ok, buf = cv2.imencode(".png", frame)
        if ok:
            buf.tofile(p)
            out("SAVED|%s|%dx%d" % (os.path.basename(p), frame.shape[1], frame.shape[0]))
        else:
            out("ERR|encode failed")
        return True

    out("ERR|unknown: " + cmd)
    return True


def main():
    #★字形目录 必须声明 global！
    #  不声明的话 main() 里的赋值只作用在局部，load_glyphs() 看到的还是 None
    #  → 字形库载 0 个 → 冷却数字永远读不出来（踩过）
    global TPL_DIR, OUT_DIR, TEMPLATE_DIR, _grab, 字形目录
    ap = argparse.ArgumentParser()
    ap.add_argument("--outdir", required=True)
    ap.add_argument("--templates", default=None, help="PNG 模板目录（ZNCC 用），默认 <outdir>\\模板")
    ap.add_argument("--libs", nargs="*", default=[],
                    help="字库文件路径（UTF-8 文本，内含 #SKILL / #ULT 分节）")
    a = ap.parse_args()
    OUT_DIR = a.outdir
    TEMPLATE_DIR = a.templates or os.path.join(OUT_DIR, "模板")
    #★数字字形库（冷却数字 OCR 用）—— 跟模板同级的 数字字形 目录
    字形目录 = os.path.join(OUT_DIR, "数字字形")
    os.makedirs(OUT_DIR, exist_ok=True)
    os.makedirs(TEMPLATE_DIR, exist_ok=True)
    os.makedirs(字形目录, exist_ok=True)
    #★用【窗口 DC】抓屏 —— 实测比桌面 DC 快 7 倍（1.28ms vs 9.05ms）
    #  桌面 DC 要等 DWM 合成完整个桌面；窗口 DC 直接取游戏窗口的表面。
    #  找不到游戏窗口时自动退回桌面 DC（ScreenGrab 内部处理），不会中断。
    _grab = ScreenGrab(use_window_dc=True)
    for path in a.libs:
        try:
            for k, v in load_ziku_file(path).items():
                LIBS[k] = v
        except Exception as e:
            log("载入字库失败 %s: %s" % (path, e))
    n = load_templates()
    ng = load_glyphs()
    n队 = 加载队伍模板()
    log("peidui_server ready, libs=%s, templates=%d(%s), glyphs=%d(%s), 队伍模板=%d"
        % (list(LIBS.keys()), n, TEMPLATE_DIR, ng, 字形目录, n队))

    #★输入编码也必须能切（跟输出的 HUD_OUT_ENC 同一个坑）：
    #    · AHK v1 的 StdIn.WriteLine 按【系统 ANSI】发 → 必须 mbcs 解码
    #    · HUD.py 是 Python，发的是 UTF-8 → 按 mbcs 解会乱码
    #  踩过：HUD 发 "SHM|砂糖e|..."，后端按 mbcs 解成 "A鐮傜硸e"，
    #        结果共享内存里的字库名是乱码，AHK 拿着它判技能全错。
    #  → 用 HUD_IN_ENC 切：没设/mbcs = AHK；utf-8 = HUD
    输入编码 = os.environ.get("HUD_IN_ENC", "mbcs")
    for raw in sys.stdin.buffer:
        try:
            line = raw.decode(输入编码).strip()
        except Exception:
            try:
                line = raw.decode("mbcs").strip()
            except Exception:
                line = raw.decode("ascii", "replace").strip()
        if not line:
            continue
        try:
            if not handle(line):
                break
        except Exception as e:
            out("ERR|%s: %s" % (type(e).__name__, str(e).replace("|", "/").replace("\n", " ")[:120]))
    log("exit")


if __name__ == "__main__":
    main()
