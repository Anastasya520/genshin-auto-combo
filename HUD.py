# -*- coding: utf-8 -*-
"""
HUD —— tkinter 版（真正的 GUI 窗口，只更新数据）

★为什么改用 tkinter：
    之前的路子是"Python 画 PNG → AHK 读图贴分层窗口"，要写盘、要轮询、要自己搞定
    中文渲染和 alpha。而 tkinter 是现成的 GUI 库：
      · 窗口置顶、透明色键（transparentcolor）→ 背景透明，只显示面板
      · 点击穿透（WS_EX_TRANSPARENT）→ 不挡游戏操作
      · 标签控件直接 set 文本 → 每秒几十次更新毫无压力
    所以数据端和显示端合成一个进程，不再需要 AHK 贴图。

数据来源（跟之前一样）：
    后端 BURST  → 4 个大招充能圆的像素数（>100 = 充能完毕）
    号码牌      → 4 个采样点最暗的那个 = 当前在场角色

用法：
    pythonw HUD窗口.py                 # 正常运行
    python HUD窗口.py --once           # 只打印一次数据（验证用）
"""
import argparse
import ctypes
import os
import subprocess
import sys
import time
import tkinter as tk

ROOT = os.path.dirname(os.path.abspath(__file__))
后端目录 = os.path.join(ROOT, "后端")
sys.path.insert(0, os.path.join(后端目录, "库"))
sys.path.insert(0, 后端目录)

from screen_grab import ScreenGrab

_抓屏 = None

#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     参数     ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
窗口x       = 1650          #屏幕坐标（游戏窗口在 0,0，所以等于游戏内坐标）
窗口y       = 400
刷新间隔    = 0             #★0 = 不等，一直刷（真·实时）。一轮 ~1.8ms（窗口 DC）
充能阈值    = 100           #已废弃（现在用霍夫圆检测，见后端 HUD 命令）
HUD隐藏     = 0             #★1 = 不建 HUD 窗口（纯跑识别，不显示面板）
拖动        = 0             #★1 = 鼠标能拖面板挪位置（--drag / drag=1）

#★窗口位置/隐藏的配置文件（★改这里不用改代码，也可以命令行传）
#      x=1650        面板左上角屏幕坐标（游戏窗口在 0,0，所以等于游戏内坐标）
#      y=400
#      hide=0        1 = 隐藏 HUD（只跑识别，不显示面板）
#      drag=0        1 = 鼠标可以拖动面板挪位置（拖完自动写回这里）
#  ★优先级：命令行参数 > 这个文件 > 代码里的默认值
配置文件    = os.path.join(ROOT, "输出", "HUD配置.ini")
HUD隐藏     = 0             #★1 = 不建 HUD 窗口（纯跑识别，不显示面板）

#★窗口位置/隐藏的配置文件（★改这里不用改代码）
#  格式（每行 键=值，# 开头是注释）：
#      x=1650        窗口左上角屏幕坐标
#      y=400
#      hide=0        1 = 隐藏 HUD（只跑识别，不显示面板）
#      drag=0        1 = 鼠标可以拖动面板挪位置（拖动时临时关掉点击穿透）
#  ★优先级：命令行参数 > 这个文件 > 代码里的默认值
配置文件    = os.path.join(ROOT, "输出", "HUD配置.ini")

字体        = "Microsoft YaHei"
字号        = 12
行高        = 26
内边距      = 12
列间距      = 18
面板宽      = 380           #窗口宽度

#配色
透底色      = "#010101"     #★透明色键：这个颜色会被抠成全透明（不能用面板会用的颜色）
面板色      = "#14181E"
隔行色      = "#1B2028"
标题色      = "#FFD24D"
正文色      = "#E8EDF2"
次要色      = "#8A94A0"
就绪色      = "#5CE08A"
前台色      = "#4FC3F7"
冷却色      = "#FF6B6B"

号码牌点 = {1: (2488, 368), 2: (2488, 490), 3: (2488, 610), 4: (2488, 732)}
#───────────────────────────────────────────────────────────────────────────


#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     跟后端说话（一行请求一行响应）     ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
class 后端:
    def __init__(self):
        env = dict(os.environ)
        env["PYTHONPATH"] = os.path.join(后端目录, "库")
        env["PYTHONIOENCODING"] = "utf-8"
        #★后端默认按 mbcs(GBK) 输出（那是给 AHK v1 用的）；
        #  HUD 是 Python 调 Python，要它按 UTF-8 输出，否则中文名字全变 '?'
        env["HUD_OUT_ENC"] = "utf-8"
        #★输入同理：后端默认按 mbcs 解码请求行（AHK 发的是系统 ANSI）。
        #  HUD 发的是 UTF-8，不设这个的话后端会把 "砂糖e" 解成 "A鐮傜硸e"，
        #  写进共享内存就是乱码，AHK 拿着乱码判技能全错（踩过）
        env["HUD_IN_ENC"] = "utf-8"
        self.p = subprocess.Popen(
            [sys.executable, os.path.join(后端目录, "peidui_server.py"),
             "--outdir", os.path.join(ROOT, "输出")],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            env=env)

    def 问(self, q):
        try:
            _t0 = time.perf_counter()
            self.p.stdin.write((q + "\n").encode())
            self.p.stdin.flush()
            _r = self.p.stdout.readline().decode("utf-8", "replace").strip()
            _dt = (time.perf_counter() - _t0) * 1000
            if _dt > 120:      #★临时打点（倒计时卡顿排查）
                try:
                    with open(os.path.join(ROOT, "_HUD卡顿调试.txt"), "a", encoding="utf-8") as _f:
                        _f.write("%.3f   问[%s] %.0fms\n" % (time.perf_counter(), q.split("|")[0], _dt))
                except Exception:
                    pass
            return _r
        except Exception:
            return ""

    def 关(self):
        try:
            self.问("QUIT")
            self.p.wait(timeout=3)
        except Exception:
            self.p.kill()


def 读状态(后端进程):
    """★无监督分割：霍夫圆检测 + 号码牌颜色识别（★都不用亮度）

    响应：HUD|圆1|圆2|圆3|圆4|牌1|牌2|牌3|牌4|抓ms|判ms
          （圆N = 1/0 有没有大招圆；牌N = 1/0 是不是白牌）

    ★为什么不用亮度：用户实测"亮度"方案不准、背景一变就出错。
      · 大招圆 → Canny 边缘 + 霍夫圆（找几何结构，不看亮度）
      · 号码牌 → 用【颜色】判白/灰（白牌饱和度恒 0，灰牌 27~40）
    """
    r = 后端进程.问("HUD")
    段 = r.split("|")
    if len(段) >= 11 and 段[0] == "HUD":
        try:
            return {
                "圆": [int(段[1 + i]) for i in range(4)],
                "牌": [int(段[5 + i]) for i in range(4)],
                "抓ms": float(段[9]),
                "判ms": float(段[10]),
            }
        except (ValueError, IndexError):
            pass
    return {"圆": [0, 0, 0, 0], "牌": [0, 0, 0, 0], "抓ms": 0.0, "判ms": 0.0}


def 读技能名(后端进程):
    """读技能框字库名（给 HUD 的 "e技能" 那行用）

    响应：ENAME|<名字 或 ->|<得分>|<抓ms>|<判ms>

    ★坐标必须带上！实测技能框 = 2234,1291 ~ 2296,1353（62x62）
    """
    r = 后端进程.问("ENAME|2234|1291|2296|1353|0.75")
    段 = r.split("|")
    if len(段) >= 3 and 段[0] == "ENAME":
        return 段[1] if 段[1] != "-" else "—", float(段[2] or 0)
    return "—", 0.0


def 读AUTO(后端进程, 前台位=0):
    """★一条命令拿全部 + 后端顺手写共享内存（C 方案的核心）

    响应：
      AUTO|<字库名 或 ->|<e得分>|<ecd 秒 或 ->|<前台位>|<q1>|<q2>|<q3>|<q4>|前台q|
           圆1|圆2|圆3|圆4|牌1|牌2|牌3|牌4|抓ms|判ms

    ★为什么要合并成一条：
      · 一次抓屏就够（队伍UI 和技能区合起来抓一块），少一次 BitBlt（1.6~20ms）
      · 两边用的是【同一帧】→ 不会"HUD 显示 2 号前台、AHK 算成 3 号"
      · 后端算完直接写共享内存 → AHK 主进程零跳读内存（不用再管子进程/管道）
    """
    r = 后端进程.问("AUTO|%d" % 前台位) if 前台位 else 后端进程.问("AUTO")
    段 = r.split("|")
    #★字段数 21 = "AUTO" 标记 + 20 个内容字段
    #  · 第 20 个（段[20]）是"ecd 可信吗"，★回退后 HUD 不再用它（后端自己会在
    #    位次刚变的那几帧把 ecd 置空，所以 HUD 不需要再判一遍）。留着不解析。
    if len(段) >= 23 and 段[0] == "AUTO":      #★2026-12-28 加第 22 字段：队伍；★2026-12-29 加第 23 字段：前台 Q 冷却数字
        try:
            return {
                "名字": 段[1] if 段[1] != "-" else "—",
                "得分": float(段[2] or 0),
                "e冷却": 段[3] if 段[3] != "-" else "",
                "前台": int(段[4] or 0),
                "q": [int(段[5]), int(段[6]), int(段[7]), int(段[8])],
                "前台q": int(段[9]),
                "圆": [int(段[10]), int(段[11]), int(段[12]), int(段[13])],
                "牌": [int(段[14]), int(段[15]), int(段[16]), int(段[17])],
                "抓ms": float(段[18]),
                "判ms": float(段[19]),
                "队伍": int(段[21] or 2),      #★1=薇斯纳队 0=女皇队 2=未知（后端按 4 号位名字模板匹配）
                "q冷却": (段[22] if 段[22] != "-" else ""),   #★2026-12-29：Q 图标冷却数字（大招放出后 Q 图标上的倒计时 "9.4"）
            }
        except (ValueError, IndexError):
            pass
    return None


def 写共享(后端进程, 名字, 前台, e就绪, q, 前台q, e秒=None, 队伍=2, 前台qcd=""):
    """把【防抖后】的 e 就绪标记 + 实际剩余秒数回填共享内存（HUD 算 e，后端算 q）。

    e就绪 = {1:True/False, ...}   True = 该位次 e 技能就绪
    e秒   = {1:"12.5"/"就绪"/"", ...}
            ★用户要求："只有0和1，可以传对应数字吗"
              → 除了 0/1 标记，再带上【实际剩余秒数】，面板就能显示 12.5 这种数
            ★用 显示e 里的字符串（HUD 的秒数显示）。空/"就绪" 都当没有秒数传 "-"
    前台qcd = "9.4" 这类数字串（HUD q冷却器显示的数值；"就绪"/空 传 "-"）→ SHM 第 19 字段，AHK 判"大招已放出"
    """
    def b(v):
        return "1" if v else "0"

    def 秒(v):
        #★只传纯数字（"12.5"）；"就绪"/空/认不出来 都传 "-"
        if not v or v == "就绪":
            return "-"
        return v if v.replace(".", "", 1).isdigit() else "-"

    if e秒 is None:
        e秒 = {}
    q文 = 前台qcd if (前台qcd and str(前台qcd).replace(".", "", 1).isdigit()) else "-"
    return 后端进程.问("SHM|%s|%d|%s|%s|%s|%s|%s|%s|%s|%s|%d|%d|%d|%d|%d|%d|%s" % (
        名字 or "-", 前台,
        b(e就绪.get(1)), b(e就绪.get(2)), b(e就绪.get(3)), b(e就绪.get(4)),
        秒(e秒.get(1)), 秒(e秒.get(2)), 秒(e秒.get(3)), 秒(e秒.get(4)),
        q[0], q[1], q[2], q[3], 前台q, int(队伍), q文))      #★末位=队伍；再末位=前台 Q 冷却数字（★2026-12-29）


#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     文件信箱（AHK 攒模板用）     ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
#★★为什么要这个（用户定的方案 ②）★★
#  AHK 主进程原来自己起一份 Python 后端来跑 SNAP（截技能图标存模板）。
#  走 C 方案后识别只剩 HUD 这一份后端，如果 AHK 再起一份，就是"两份各自抓屏"。
#  所以：AHK 把请求写进 输出\指令.txt，HUD 每轮顺手转发给它【自己的后端】执行，
#        结果写进 输出\指令结果.txt。AHK 读结果文件就行，不用管管道。
#★为什么用文件而不是共享内存：多行文本好调试（结果直接是能看懂的字符串），
#  而且不会跟共享内存那套 1024 字节的固定格式打架。
#★SNAP 存完模板会【立刻注册到内存】（peidui_server 里 TEMPLATES.append），
#  所以存完马上就能用来识别，不用重启后端。
指令文件 = os.path.join(ROOT, "输出", "指令.txt")
结果文件 = os.path.join(ROOT, "输出", "指令结果.txt")


def 看信箱(后端进程):
    """看一眼 指令.txt 有没有 AHK 写进来的请求，有就转给后端执行。

    ★执行完把结果写 指令结果.txt，并【把指令文件删掉】——
      删掉就等于"已受理"，AHK 靠这个知道该读结果了。
    """
    try:
        if not os.path.exists(指令文件):
            return
        #★utf-8-sig：去掉 AHK 写文件时可能带的 BOM —— 否则转发给后端会变成 "\ufeffSNAP"
        #  → 后端命令名对不上 → ERR|unknown: ﻿SNAP（2026-10-23 踩过）
        with open(指令文件, "r", encoding="utf-8-sig") as f:
            请求 = f.read().strip()
        if not 请求:
            os.remove(指令文件)
            return
        #★先删指令文件再执行：万一同一条被处理两次（截模板没副作用但也别重复）
        try:
            os.remove(指令文件)
        except OSError:
            pass
        应答 = 后端进程.问(请求)
        #★带 BOM 写：AHK 的 FileRead 只有看到 BOM 才按 UTF-8 解码，否则中文按 ANSI 读会乱码
        with open(结果文件, "w", encoding="utf-8-sig") as f:
            f.write(应答 or "")
    except Exception:
        pass          #信箱出错绝不能影响识别主循环


class 前台记忆:
    """★记住"谁是前台"，不每帧重算。

    ★为什么需要（用户指出）：前台角色【不显示大招圆】，这是它的固有属性。
      但如果每帧独立判，只要号码牌颜色抖一下、或某帧出现两个灰牌，
      这个位次就会从"前台"翻成"q不显示"，下一帧又翻回来 → 一直切。

    ★规则：
        · 某帧出现【正好一个灰牌】→ 认它，更新记忆
        · 某帧出现【多个灰牌】（噪声/过渡）→ 不更新，沿用记忆
        · 某帧出现【0 个灰牌】（全白，异常）→ 不更新，沿用记忆
        · 只有"另一个位次变成灰"时，才认为切人了
    """

    def __init__(self):
        self.前台 = 0

    def 喂(self, 牌):
        """牌 = [1/0, ...]（1 = 白牌，0 = 灰牌），返回记忆中的前台位次"""
        灰位 = [i + 1 for i in range(4) if not 牌[i]]
        if len(灰位) == 1:
            self.前台 = 灰位[0]          #★唯一灰牌 → 就认它
        #其他情况（0 个或多个灰牌）→ 保持上一次的记忆
        return self.前台


def 算状态(数据, 记忆):
    """算 4 个位次的显示状态（用记忆保证"前台"这一档不跳）

    ★★用户口述的规则 ★★
        · 号码牌【3 白 1 灰】→ 灰的那个是前台
        · 号码牌【都没白色】  → 在大招中，或者非战斗界面
        · ★前台角色的【大招圆不显示】（技能在屏幕右下角）
          —— 这条要【记住】，否则前台会跟 q不显示 来回切
        · 后台 + 大招就绪 → 有圆；后台 + 大招已用 → 没圆
    """
    out = {}
    白数 = sum(数据["牌"])
    圆数 = sum(数据["圆"])

    #★必须两个条件【同时】成立才判"非战斗"（防号码牌单帧噪声）
    if 白数 == 0 and 圆数 == 0:
        for i in range(4):
            out[i + 1] = ("非战斗", 次要色)
        return out, 记忆.喂(数据["牌"])

    前台 = 记忆.喂(数据["牌"])

    for i in range(4):
        if 数据["圆"][i]:
            #★有圆 = 就绪（前台角色本来就不显示圆，所以有圆的必是后台）
            out[i + 1] = ("q就绪", 就绪色)
        elif i + 1 == 前台:
            #★前台角色的大招圆不显示 → 它不是"没大招"，是"在前台"
            #  靠记忆认住，不让它翻成 q不显示
            out[i + 1] = ("前台", 前台色)
        else:
            out[i + 1] = ("q不显示", 次要色)
    return out, 前台           #★第二个返回值：前台位次（e技能cd 要填到这一行）


#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     稳定性过滤（抗闪烁）     ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
class 稳定器:
    """连续 需要次 轮结果一致才切换显示状态。

    ★为什么需要：识别总会有单帧噪声（粒子飞过、UI 动画过渡、光照突变）。
      直接显示每帧结果就会"闪"。要求连续 N 轮一致再切，噪声帧就被吃掉。
    ★为什么不是简单多数：多数法在状态真变时响应慢且难调；
      "连续 N 轮一致"语义清晰，N 就是"要连续稳住几轮"。
    ★代价：状态真变时最多滞后 N 轮。实测 95 轮/秒，N=3 约 32ms，感觉不到。
    """

    def __init__(self, 需要次):
        self.需要次 = 需要次
        self.当前 = None
        self.候选 = None
        self.连续 = 0

    def 喂(self, 状态):
        """喂一帧的状态，返回【稳定后】应该显示的状态"""
        键 = tuple(状态[i][0] for i in range(1, 5))
        if self.当前 is None:
            self.当前 = 键
            self.候选 = 键
            self.连续 = 1
            return 状态
        if 键 == self.当前:
            self.候选 = 键
            self.连续 = 1
            return 状态
        #跟显示中的不一样 → 先攒着
        if 键 == self.候选:
            self.连续 += 1
        else:
            self.候选 = 键
            self.连续 = 1
        if self.连续 >= self.需要次:
            self.当前 = 键
            self.连续 = 1
        #还不够稳 → 维持旧状态
        return {i: (self.当前[i - 1], 状态[i][1]) for i in range(1, 5)}


#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     窗口     ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     HUD 位置 / 隐藏     ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
# ★★这三样都是"显示"的事，跟识别无关 ★★
#     · 位置   --pos 1650,400   或  --x 1650 --y 400   （也可以改 输出\HUD配置.ini）
#     · 隐藏   --hide           只跑识别、不显示面板
#     · 拖动   --drag           鼠标能拖面板挪位置（拖完自动存 HUD配置.ini）
#   ★优先级：命令行 > HUD配置.ini > 代码默认值


def 读配置():
    表 = {}
    if not os.path.exists(配置文件):
        return 表
    try:
        for s in open(配置文件, encoding="utf-8"):
            s = s.split("#")[0].strip()
            if not s or "=" not in s:
                continue
            键, _, 值 = s.partition("=")
            表[键.strip().lower()] = 值.strip()
    except Exception:
        pass
    return 表


def 存配置():
    """把当前 窗口x/窗口y/HUD隐藏/拖动 写回 HUD配置.ini"""
    try:
        行表 = ["# HUD 位置 / 隐藏（★HUD.py 启动时会读这个文件）",
                "#   x / y  = 面板左上角的屏幕坐标（游戏窗口在 0,0）",
                "#   hide   = 1 只跑识别不显示面板",
                "#   drag   = 1 鼠标可以拖动面板挪位置（拖完自动写回这里）",
                "x=%d" % 窗口x,
                "y=%d" % 窗口y,
                "hide=%d" % HUD隐藏,
                "drag=%d" % 拖动, ""]
        with open(配置文件, "w", encoding="utf-8") as f:
            f.write("\n".join(行表))
    except Exception as e:
        print("★写 HUD配置.ini 失败: %s" % e, flush=True)


def 应用参数(a):
    """★优先级：命令行参数 > HUD配置.ini > 代码默认值"""
    global 窗口x, 窗口y, HUD隐藏, 拖动
    表 = 读配置()
    try:
        if "x" in 表:
            窗口x = int(表["x"])
        if "y" in 表:
            窗口y = int(表["y"])
    except ValueError:
        pass
    if 表.get("hide") == "1":
        HUD隐藏 = 1
    if 表.get("drag") == "1":
        拖动 = 1

    if a.pos:
        try:
            段 = a.pos.replace("，", ",").split(",")
            窗口x = int(段[0].strip())
            窗口y = int(段[1].strip())
        except Exception:
            print("★--pos 格式不对，应该像 1650,400", flush=True)
    if a.x is not None:
        窗口x = a.x
    if a.y is not None:
        窗口y = a.y
    if a.hide:
        HUD隐藏 = 1
    if a.drag:
        拖动 = 1



class HUD窗口:
    def __init__(self):
        self.root = tk.Tk()
        self.root.overrideredirect(True)                    #无边框
        self.root.attributes("-topmost", True)              #置顶
        self.root.attributes("-transparentcolor", 透底色)     #★透明色键
        self.root.configure(bg=透底色)
        self.root.geometry("+%d+%d" % (窗口x, 窗口y))

        #面板（圆角靠边框颜色模拟）
        self.面板 = tk.Frame(self.root, bg=面板色, highlightthickness=1,
                            highlightbackground="#3A424E")
        self.面板.pack(fill="both", expand=True)

        #标题
        tk.Label(self.面板, text="配队 HUD  v2.0.0", bg=面板色, fg=标题色,
                 font=(字体, 14, "bold"), anchor="w").pack(
                     fill="x", padx=内边距, pady=(8, 2))

        #表头
        表头 = tk.Frame(self.面板, bg=面板色)
        表头.pack(fill="x", padx=内边距)
        for 文字, 宽 in [("位", 4), ("状态", 8), ("e技能cd", 9), ("q技能cd", 9)]:
            tk.Label(表头, text=文字, bg=面板色, fg=次要色, font=(字体, 字号),
                     width=宽, anchor="w").pack(side="left", padx=(0, 列间距))

        #分隔线
        tk.Frame(self.面板, bg="#3A424E", height=1).pack(fill="x", padx=内边距, pady=(2, 4))

        #★4 行数据：先把标签建好，之后只 set 文本（不重建控件）
        self.行 = {}
        for 位 in (1, 2, 3, 4):
            底 = 隔行色 if 位 % 2 == 0 else 面板色
            行框 = tk.Frame(self.面板, bg=底)
            行框.pack(fill="x", padx=内边距)
            位标 = tk.Label(行框, text=str(位), bg=底, fg=正文色,
                           font=(字体, 字号), width=4, anchor="w")
            位标.pack(side="left", padx=(0, 列间距))
            态标 = tk.Label(行框, text="—", bg=底, fg=次要色,
                           font=(字体, 字号), width=8, anchor="w")
            态标.pack(side="left", padx=(0, 列间距))
            #★e技能cd 那一列：技能框只显示【前台角色】的 e 技能，
            #  所以 OCR 读到的 ecd 要填到前台那一位的行里
            e标 = tk.Label(行框, text="—", bg=底, fg=次要色,
                          font=(字体, 字号), width=9, anchor="w")
            e标.pack(side="left", padx=(0, 列间距))
            q标 = tk.Label(行框, text="—", bg=底, fg=次要色,
                          font=(字体, 字号), width=9, anchor="w")
            q标.pack(side="left")
            self.行[位] = (态标, e标, q标, 底)

        #分隔线
        tk.Frame(self.面板, bg="#3A424E", height=1).pack(fill="x", padx=内边距, pady=(6, 4))

        #结尾 3 行
        self.尾 = {}
        for 名 in ("e技能", "q技能", "ecd", "队伍"):   #★2026-12-28 加“队伍”行（HUD 认到的队：薇斯纳队/女皇队/未知）
            行框 = tk.Frame(self.面板, bg=面板色)
            行框.pack(fill="x", padx=内边距)
            tk.Label(行框, text=名, bg=面板色, fg=次要色, font=(字体, 字号),
                     width=6, anchor="w").pack(side="left", padx=(0, 列间距))
            值 = tk.Label(行框, text="—", bg=面板色, fg=正文色,
                         font=(字体, 字号), anchor="w")
            值.pack(side="left")
            self.尾[名] = 值

        tk.Frame(self.面板, bg=面板色, height=8).pack()

        self.root.update_idletasks()
        self.点击穿透()
        if 拖动:
            self.绑定拖动()

    def 点击穿透(self):
        """★让鼠标点击穿过 HUD，不挡游戏操作（WS_EX_TRANSPARENT | WS_EX_LAYERED）"""
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_TOOLWINDOW = 0x00000080
        hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
        if not hwnd:
            hwnd = self.root.winfo_id()
        样式 = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        ctypes.windll.user32.SetWindowLongW(
            hwnd, GWL_EXSTYLE,
            样式 | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW)


    def 设点击穿透(self, 开):
        """★开关点击穿透：拖动时要关掉，不然鼠标拖不到面板"""
        GWL_EXSTYLE = -20
        WS_EX_LAYERED = 0x00080000
        WS_EX_TRANSPARENT = 0x00000020
        WS_EX_TOOLWINDOW = 0x00000080
        hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
        if not hwnd:
            hwnd = self.root.winfo_id()
        样式 = ctypes.windll.user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if 开:
            样式 = 样式 | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOOLWINDOW
        else:
            样式 = 样式 & ~WS_EX_TRANSPARENT
        ctypes.windll.user32.SetWindowLongW(hwnd, GWL_EXSTYLE, 样式)

    def 设位置(self, x, y):
        """挪窗口（并记住）"""
        global 窗口x, 窗口y
        窗口x, 窗口y = x, y
        self.root.geometry("+%d+%d" % (x, y))

    def 绑定拖动(self):
        """★鼠标拖动面板挪位置（拖完自动存进 HUD配置.ini）

        ★为什么要 设点击穿透(False)：HUD 默认【点击穿透】（鼠标穿过去打游戏），
          那种状态鼠标事件到不了面板 → 拖不动。所以拖动模式要临时关掉穿透。
        ★只在 --drag / drag=1 时绑，平时完全不影响打游戏。
        """
        状态 = {"起点": None, "窗": None}

        def 按下(e):
            状态["起点"] = (e.x_root, e.y_root)
            状态["窗"] = (self.root.winfo_x(), self.root.winfo_y())

        def 拖动中(e):
            if 状态["起点"] is None:
                return
            x = 状态["窗"][0] + (e.x_root - 状态["起点"][0])
            y = 状态["窗"][1] + (e.y_root - 状态["起点"][1])
            self.root.geometry("+%d+%d" % (x, y))

        def 松开(e):
            if 状态["起点"] is None:
                return
            状态["起点"] = None
            self.设位置(self.root.winfo_x(), self.root.winfo_y())
            存配置()
            print("★HUD 位置已保存: (%d, %d)（下次启动还用这里）" % (窗口x, 窗口y), flush=True)

        self.设点击穿透(False)
        self.root.bind_all("<Button-1>", 按下)
        self.root.bind_all("<B1-Motion>", 拖动中)
        self.root.bind_all("<ButtonRelease-1>", 松开)

    def 更新(self, 状态, e剩=None, q剩=None):
        """更新 4 行数据。

        ★e技能cd 那一列：技能框只显示【前台角色】的 e 技能，
          所以只有在场时才能读到数字。角色一切走就读不到了 ——
          所以【每个位次各自记着最后读到的秒数并自己倒计时】，
          切走也继续倒数，到 0 显示"就绪"。

        e剩 = {位次: 显示文字}，比如 {1:"—", 2:"就绪", 3:"8.4", 4:"—"}
        q剩 = 同上，给「q技能cd」列（★2026-12-29：Q 图标冷却数字 OCR + 每位独立倒数，跟 e技能cd 同一套）
        """
        if e剩 is None:
            e剩 = {}
        if q剩 is None:
            q剩 = {}
        for 位, (态标, e标, q标, 底) in self.行.items():
            文字, 色 = 状态[位]
            if 态标.cget("text") != 文字 or 态标.cget("fg") != 色:
                态标.config(text=文字, fg=色)
            显示 = e剩.get(位, "")
            色e = 就绪色 if 显示 == "就绪" else (正文色 if 显示 else 次要色)
            if e标.cget("text") != 显示:
                e标.config(text=显示, fg=色e)
            elif e标.cget("fg") != 色e:
                e标.config(fg=色e)
            显示q = q剩.get(位, "")
            色q = 就绪色 if 显示q == "就绪" else (正文色 if 显示q else 次要色)
            if q标.cget("text") != 显示q:
                q标.config(text=显示q, fg=色q)
            elif q标.cget("fg") != 色q:
                q标.config(fg=色q)

    def 更新尾(self, 值表):
        """更新结尾 3 行（e技能 / q技能 / ecd）"""
        for 名, 值 in 值表.items():
            标 = self.尾.get(名)
            if 标 is not None and 标.cget("text") != 值:
                标.config(text=值)

    def 主循环(self, 间隔, 回调):
        """★间隔=0 时用 after_idle：一轮做完立刻排下一轮，中间不等待"""
        出错数 = [0]

        def 一轮():
            try:
                回调()                      #★直接调传进来的函数，不要 self._回调（踩过：没这个属性）
            except Exception as e:
                出错数[0] += 1
                if 出错数[0] <= 3:           #只记前 3 次，避免刷爆日志
                    日志 = os.path.join(ROOT, "_HUD错误.txt")
                    with open(日志, "a", encoding="utf-8") as f:
                        f.write("%s 第%d次: %r\n" % (time.strftime("%H:%M:%S"), 出错数[0], e))
            if 间隔 <= 0:
                self.root.after_idle(一轮)
            else:
                self.root.after(间隔, 一轮)

        self.root.after(0, 一轮)
        self.root.mainloop()


#▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄     main     ▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄▄
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true", help="只打印一次数据")
    ap.add_argument("--interval", type=int, default=刷新间隔)
    ap.add_argument("--stats", action="store_true", help="每 2 秒把实测帧率/延迟写 _HUD性能.txt")
    #★★ HUD 位置 / 隐藏（★跟识别无关，只是显示）★★
    ap.add_argument("--pos", default=None, help="面板位置，如 1650,400（屏幕坐标）")
    ap.add_argument("--x", type=int, default=None, help="面板左上角 x")
    ap.add_argument("--y", type=int, default=None, help="面板左上角 y")
    ap.add_argument("--hide", action="store_true", help="不显示面板，只跑识别")
    ap.add_argument("--drag", action="store_true", help="鼠标可拖面板挪位置（自动存 HUD配置.ini）")
    args = ap.parse_args()
    应用参数(args)          #★先应用位置/隐藏（--once 也要能用）

    后端进程 = 后端()
    后端进程.问("PING")

    if args.once:
        #★走新路径：一条 AUTO 拿全部（顺便写共享内存），不再分别调 HUD + HUD2
        A = 读AUTO(后端进程)
        if A is None:
            print("★AUTO 没响应（后端没起来？）", flush=True)
            后端进程.关()
            return
        数据 = {"圆": A["圆"], "牌": A["牌"], "抓ms": A["抓ms"], "判ms": A["判ms"]}
        状态, 前台位 = 算状态(数据, 前台记忆())
        牌文 = "".join("白" if x else "灰" for x in 数据["牌"])
        q名 = {0: "q不显示", 1: "q就绪", 2: "前台"}
        print("大招圆 = %s        （1 = 有圆）" % 数据["圆"], flush=True)
        print("号码牌 = %s        （白=后台 灰=前台；全灰=大招/非战斗）" % 牌文, flush=True)
        print("判定 = %s" % "  ".join("%d:%s" % (i + 1, 状态[i + 1][0])
                                      for i in range(4)), flush=True)
        print("位次q = %s   （0=q不显示 1=q就绪 2=前台）"
              % "  ".join("%d:%s" % (i + 1, q名.get(A["q"][i], "?")) for i in range(4)), flush=True)
        print("前台位次 = %d      前台q就绪 = %d" % (A["前台"], A["前台q"]), flush=True)
        print("e技能字库名 = %-14s （得分 %.4f）" % (A["名字"], A["得分"]), flush=True)
        print("q技能       = %s" % ("就绪" if A["前台q"] else "冷却中"), flush=True)
        print("ecd         = %s   （空 = 技能可用）" % (A["e冷却"] or "（无）"), flush=True)
        print("后端耗时: 抓 %.2fms  判 %.2fms" % (A["抓ms"], A["判ms"]), flush=True)
        后端进程.关()
        return

    窗口 = None if HUD隐藏 else HUD窗口()

    #★前台记忆：认住"谁是前台"，不让它跟 q不显示 来回切
    记忆 = 前台记忆()

    #★稳定性过滤：连续 3 轮一致才切换显示（兜住残余单帧噪声）
    #  实测 95 轮/秒，3 轮 ≈ 32ms 延迟，感觉不到
    稳定 = 稳定器(3)

    #★技能名/ecd/q状态 每 5 轮读一次：AUTO 要跑模板匹配 + 字形匹配（约 10~20ms），
    #  每轮都读会把刷新率砍半。这些信息变化没那么快，5 轮 ≈ 50ms 足够。
    #  ★尾[0] 存最近一次 AUTO 的完整结果（列表是为了在闭包里能改）
    尾 = [None]
    #★q状态 的时序稳定过滤状态
    上次q = [None]
    稳定q = [None]
    同q = [0]
    需要次 = 3            #连续 3 次读到的 q状态 一样才切（5 轮/次 ≈ 每 250ms 一次读）

    #性能统计（--stats 时开）
    计数 = [0]
    上次报时 = [time.perf_counter()]
    耗时累计 = []
    闪烁计数 = [0]        #原始判定翻转次数（用来量化"闪不闪"）
    上次原始 = [None]

    #★★每个位次一个独立的 e 冷却跟踪器★★
    #  技能框只显示【前台】角色的 e 技能，角色一切走就读不到了 →
    #  所以每个位次自己记着"结束时刻"，自己按时间倒数，切走也不丢。
    #★★★ ecd 跟踪器：★已按用户要求【回退成基线版】★★★
    #  基线 = 备份\1014-1939\HUD.py 里那一份，一行不改地搬回来。
    #
    #★为什么回退：我把这个类重写了 5 遍（容差比较 → 连续确认 → 切位跳过计数
    #  → 数值交叉校验 → HUD 侧再一个计数），机制一层层叠上去互相打架，
    #  还引出两个新 bug（位次被永久锁死、计数卡住不递减）。用户说"感觉bug更多了"。
    #
    #★基线的已知特性（不是我的 bug，是它原来就有的，用户知情）：
    #  · 防抖要"连续两次读到同一个原始值"。而 cd 数字是【实时倒数】的
    #    （13.0 → 12.9 → 12.8），所以这个条件很难满足 → cd 数字经常不显示 / 显示滞后。
    #  · 前台位刚切换时跳过第一次读数（唯一的"切位防护"，在类内部）。
    class _E冷却:
        #★★防抖参数（★要"调高/调低防抖"就改这 4 个值，别去改下面的逻辑）★★
        #  需要次  ：要连续读到几次"同一段"才采纳。★调大 = 防抖更强（更稳、但认新数字更慢）
        #            2 = 原来那样（一次跳变就能改掉 cd）
        #  容差秒  ：两次读数相差多少以内算"同一段倒数"
        #            （正常间隔约 50ms，数字只变 0.1~0.2；调小 = 更严）
        #  锁定时长：采纳一次后，这么长时间内【不接受别的值】。
        #            ★这条是关键：原来的防抖看的是"相邻两次"，一次误读就能把 cd 改掉；
        #              加了锁定后，必须连着错够 需要次 次才能改，误判基本进不来。
        #  跳值阈值：新值比"推算剩余"大这么多秒 → 直接丢（别人剩下的数字）
        #            原来是 2.0，调小 = 更严
        需要次 = 3
        容差秒 = 0.8
        锁定时长 = 0.4
        跳值阈值 = 1.5
        免校正秒 = 0.45   #★2026-12-28 21:49：每 0.4s 采纳一次 OCR 数字时，若与推算剩余差≤0.45s 就不重设"结束时刻"——否则每锁定期满把结束时刻往后推(OCR 只有 0.1 精度+抓屏滞后) → 倒计时走一段停一下/回跳
        __slots__ = ("结束", "原始", "上次原始", "相同数", "上次位",
                     "稳定值", "锁到")

        def __init__(self):
            self.结束 = None          #冷却结束时刻（None = 没有冷却）
            self.原始 = ""            #当前生效的原始文字（最后一次被采纳的）
            self.上次原始 = None      #上一次读到的原始文字
            self.相同数 = 0           #连续读到"同一段"的次数
            self.上次位 = 0           #上一次处理时的前台位次
            self.稳定值 = None        #正在攒的候选值（攒够 需要次 次才转成 原始）
            self.锁到 = 0.0           #★锁定到什么时候（这之前不接受别的值）

        def 读(self, 现在位, 原始文字):
            """喂一次读数。原始文字 = OCR 读到的（空字符串 = 没数字）

            ★防抖（调强过，见上面 4 个参数）：
                ① 位次刚切换 → 跳过（技能框可能还是上一位的画面）
                ② 采纳一次后【锁定 锁定时长】—— 锁定期内来别的值，只攒计数、不动 cd
                ③ 连续 需要次 次读到"同一段"（差 ≤ 容差秒）才采纳
              ★调大 需要次 / 锁定时长、调小 容差秒 与 跳值阈值 = 防抖更强
            """
            现在 = time.perf_counter()

            #★前台位刚切换 → 这次读数不可信（技能框可能还是上一位的）
            切换了 = (现在位 != self.上次位)
            self.上次位 = 现在位
            if 切换了:
                self.上次原始 = None
                self.相同数 = 0
                self.稳定值 = None
                刚切位[0] = True       #★告诉外面：这次的 ecd 别显示（可能是旧数字）
                return False

            #★① 锁定中：只攒计数，绝不动 cd（★这条是"防抖调高"的主力）
            if 现在 < self.锁到:
                if 原始文字 == self.上次原始:
                    self.相同数 += 1
                elif self.稳定值 is None:
                    self.稳定值 = 原始文字
                    self.相同数 = 1
                else:
                    try:
                        近 = abs(float(原始文字) - float(self.稳定值)) <= self.容差秒
                    except ValueError:
                        近 = (原始文字 == self.稳定值)
                    if 近:
                        self.相同数 += 1
                    else:
                        self.稳定值 = 原始文字
                        self.相同数 = 1
                self.上次原始 = 原始文字
                return False

            #★② 攒"同一段"：跟【稳定值】比（不是跟相邻一次比），差 ≤ 容差秒 算同一段
            if 原始文字 == self.上次原始 or self.稳定值 == 原始文字:
                self.相同数 += 1
            elif self.稳定值 is None:
                self.稳定值 = 原始文字
                self.相同数 = 1
            else:
                try:
                    近 = abs(float(原始文字) - float(self.稳定值)) <= self.容差秒
                except ValueError:
                    近 = (原始文字 == self.稳定值)
                if 近:
                    self.相同数 += 1
                else:
                    self.稳定值 = 原始文字     #★明显换了段 → 重新攒
                    self.相同数 = 1
            self.上次原始 = 原始文字
            if self.相同数 < self.需要次:
                return False          #还没稳，不动（原来的 cd 继续走，不会被改掉）

            旧 = self.原始
            if 原始文字 == "":
                #★该位没有冷却数字 → 就绪。但只有"本来就没cd"才清，
                #  否则会出现"切走 cd 就消失"（错误 cd 也会被误清）
                if 旧 == "" or self.结束 is None:
                    self.结束 = None
                    self.原始 = ""
                    self.稳定值 = ""
                    self.锁到 = 现在 + self.锁定时长
                    return True
                return False
            #★跳值防御：新值比推算剩余大很多 → 是别人剩下的数字
            try:
                秒 = float(原始文字)
            except ValueError:
                return False
            if 秒 <= 0.05:
                self.结束 = None
                self.原始 = ""
                self.稳定值 = ""
                self.锁到 = 现在 + self.锁定时长
                return True
            if self.结束 is not None:
                推算 = self.结束 - 现在
                if 秒 > 推算 + self.跳值阈值:
                    self.相同数 = 0       #★明显是垃圾值 → 计数清零，重新攒
                    self.稳定值 = None
                    return False
            新结束 = 现在 + 秒
            if self.结束 is not None and abs(新结束 - self.结束) <= self.免校正秒:
                #★小幅偏差（OCR 0.1 精度 + 抓屏时刻滞后）→ 只续锁、不重置结束时刻（结束时刻靠 perf_counter 准着走）
                self.原始 = 原始文字
                self.稳定值 = 原始文字
                self.锁到 = 现在 + self.锁定时长
                return True
            self.结束 = 新结束
            self.原始 = 原始文字
            self.稳定值 = 原始文字
            self.锁到 = 现在 + self.锁定时长    #★采纳后锁定
            return True

        def 显示(self):
            """这一位现在该显示什么"""
            if self.结束 is None:
                #★没读到过 / 冷却已结束 → 都显示"就绪"
                #  （技能框没数字就是可用；没切过去看过也当可用，不能显示"未知"）
                return "就绪"
            剩 = self.结束 - time.perf_counter()
            if 剩 <= 0:
                self.结束 = None
                self.原始 = ""
                return "就绪"
            return "%.1f" % 剩

    冷却器 = {i: _E冷却() for i in (1, 2, 3, 4)}
    #★2026-12-29：Q 技能冷却数字（Q 图标上的倒计时 "9.4"）—— 跟 e 同一套每位跟踪器，填「q技能cd」列
    q冷却器 = {i: _E冷却() for i in (1, 2, 3, 4)}
    刚切位 = [False]      #★本轮是否有位次切换（切换那次读到的 ecd 不可信）
    #★注意：_E冷却.读() 只会把 刚切位[0] 置 True、不会置回 False，
    #  所以每轮开始要清一次（基线的调用方就是这么做的，见下）

    def 更新一轮():
        t0 = time.perf_counter()

        #★★一条 AUTO 拿全部 + 后端顺手写共享内存（C 方案的核心）★★
        #  节流：模板匹配 + 字形匹配约 10~20ms，每轮做会把 HUD 刷新率砍半。
        #  这些信息变化没那么快（q状态 还要连续 3 次一致才切），5 轮 ≈ 50ms 足够。
        计数[0] += 1
        if 计数[0] % 5 == 1 or 尾[0] is None:
            刚切位[0] = False      #★基线的调用方就是每轮先清（_E冷却.读() 只会置 True）
            #★不传位次，让后端用它【当帧】的号码牌自己算 —— 这样"前台位次"和
            #  "技能框里的 ecd"是【同一次抓屏】的结果，不会出现
            #  "号码牌已经跳到 4、技能框还是位3 的画面" 的错配。
            #  ★踩过（用户报的 bug）：原来把【上一帧】喂给记忆、再拿它的返回值传给后端，
            #    等于用了更旧的数据，位3 的 cd 被记到位4 头上（两个位显示同一个数）。
            新尾 = 读AUTO(后端进程)
            if 新尾 is not None:
                尾[0] = 新尾

        if 尾[0] is None:
            #★第一次还没读到 → 显示占位，别崩（后端没起来时也会走到这）
            if 窗口:
                窗口.更新尾({"e技能": "—", "q技能": "?", "ecd": "", "队伍": "未知"})
            耗时累计.append((time.perf_counter() - t0) * 1000)
            return
        A = 尾[0]

        #★HUD 侧的显示数据直接用 AUTO 返回的原始值（同一帧，不会再抓一次屏）
        数据 = {"圆": A["圆"], "牌": A["牌"], "抓ms": A["抓ms"], "判ms": A["判ms"]}
        #★先把【当帧】的号码牌喂给记忆，再算状态 —— 这样 前台位次 和 共享内存里
        #  后端算的 前台 用的是同一帧，不会一个显示位3、一个显示位4。
        记忆.喂(数据["牌"])
        原始, 前台位 = 算状态(数据, 记忆)

        if 计数[0] % 5 == 1:
            #★时序稳定过滤：q状态 连续 需要次 次一致才认（防单帧误判）
            新q = "就绪" if A["前台q"] else "冷却中"
            if 新q == 上次q[0]:
                同q[0] += 1
            else:
                同q[0] = 1
            if 同q[0] >= 需要次:
                稳定q[0] = 新q
            elif 稳定q[0] is None:
                稳定q[0] = 新q           #第一次给个初值，别一直空着
            A["q状态显示"] = 稳定q[0]
            上次q[0] = 新q
            #★★把 ecd 喂给【在场那一位】的跟踪器（★回退成基线写法）★★
            #  技能框里的 e 技能只属于【此刻在场】的角色。
            #  号码牌不是"3白1灰"（正在切人/过渡）就整轮不喂，等看清了再说。
            #  ★传 灰位[0] 当"现在位"：跟踪器靠它判"前台位刚切换 → 跳过第一次读数"
            #    （这是基线里唯一的切位防护，在类内部）。
            #  ★这一版删掉了我加的 切位跳过计数 / 数值交叉校验 / 极简版那套 ——
            #    那些是我重写时叠上去的，用户要求全部退回基线。
            灰位 = [i + 1 for i in range(4) if not A["牌"][i]]
            if len(灰位) == 1:
                冷却器[灰位[0]].读(灰位[0], A["e冷却"])
                q冷却器[灰位[0]].读(灰位[0], A.get("q冷却", ""))     #★2026-12-29：Q 冷却数字（前台 Q 图标）

        #★先过一次稳定性过滤再显示
        稳定后 = 稳定.喂(原始)
        #★e技能cd 列：每一位由自己的跟踪器给出（各自倒数 + 防抖 + 切走不丢）
        显示e = {i: 冷却器[i].显示() for i in (1, 2, 3, 4)}
        显示q = {i: q冷却器[i].显示() for i in (1, 2, 3, 4)}     #★2026-12-29：每位 Q 技能cd（倒数/就绪）
        if 窗口:
            窗口.更新(稳定后, 显示e, 显示q)
        #★底部 ecd 行 = 【当前 OCR 到的原始值】（不是推算的倒数）
        #  只显示"当场读到的那一个数"，方便核对 OCR 准不准。
        #  ★前台位切换时留空：那次读数可能是上一位的旧数字，别显示出来误导。
        if 窗口:
            窗口.更新尾({
                "e技能": A["名字"],
                "q技能": A.get("q状态显示", "?"),
                "ecd": A["e冷却"] if not 刚切位[0] else "",
                "队伍": {1: "薇斯纳队", 0: "女皇队"}.get(A.get("队伍", 2), "未知"),   #★HUD 认到的队伍（4 号位名字模板）
            })

        #★★把【防抖后】的 e 就绪回填共享内存（AHK 靠这个判"该位的 e 好了没"）★★
        #  分工：后端算"前台位次 + q状态"，HUD 算"e 就绪"（防抖 + 各自倒数）。
        #  回填要每轮做（AUTO 只在节流轮跑），不然中途 e 跑完了 AHK 不知道。
        if 计数[0] % 5 == 1 or 计数[0] % 5 == 3:
            写共享(后端进程, A["名字"], A["前台"],
                  {i: (显示e[i] == "就绪") for i in (1, 2, 3, 4)},
                  A["q"], A["前台q"],
                  {i: 显示e[i] for i in (1, 2, 3, 4)},   #★再把实际秒数带上（用户要求）
                  队伍=A.get("队伍", 2),                  #★2026-12-28：队伍透传给 SHM（AHK 读）
                  前台qcd=(显示q.get(A["前台"], "") if 显示q.get(A["前台"], "") not in ("就绪", "") else ""))   #★2026-12-29：前台 Q 冷却数字（"9.4"/空）→ AHK 判大招已放

        #★顺手处理 AHK 的文件信箱（攒模板用）
        看信箱(后端进程)

        #统计原始判定的翻转（这个数大说明识别本身在抖）
        键 = tuple(原始[i][0] for i in range(1, 5))
        if 上次原始[0] is not None and 键 != 上次原始[0]:
            闪烁计数[0] += 1
        上次原始[0] = 键
        _总 = (time.perf_counter() - t0) * 1000
        耗时累计.append(_总)
        if _总 > 250:      #★临时打点：一轮超过 250ms 记一笔
            try:
                with open(os.path.join(ROOT, "_HUD卡顿调试.txt"), "a", encoding="utf-8") as _f:
                    _f.write("%.3f   一轮 %.0fms (第%d轮)\n" % (time.perf_counter(), _总, 计数[0]))
            except Exception:
                pass
        if args.stats:
            now = time.perf_counter()
            if now - 上次报时[0] >= 2.0:
                秒 = now - 上次报时[0]
                帧 = 计数[0]
                import statistics
                排序 = sorted(耗时累计)
                中位 = statistics.median(排序) if 排序 else 0.0
                P95 = 排序[int(len(排序) * 0.95)] if len(排序) > 1 else 中位
                行 = ("实测 %.1f 帧/秒   一轮 %.2fms(中位) %.2fms(P95)   后端抓%.2fms\n"
                      % (帧 / 秒, 中位, P95, 数据["抓ms"]))
                #★写文件而不是 print：pythonw 没有 stdout，print 会丢
                with open(os.path.join(ROOT, "_HUD性能.txt"), "a", encoding="utf-8") as f:
                    f.write(行)
                try:
                    print(行, end="", flush=True)
                except Exception:
                    pass
                计数[0] = 0
                上次报时[0] = now
                耗时累计.clear()

    try:
        if 窗口:
            窗口.主循环(args.interval, 更新一轮)
        else:
            #★--hide：没有窗口，自己 while（识别、写共享内存、信箱全照常）
            while True:
                更新一轮()
                time.sleep(0.002)          #2ms 一轮（跟 interval=0 时差不多）
    finally:
        后端进程.关()


if __name__ == "__main__":
    #★pythonw.exe 没有控制台，一报错就静默退出、什么都看不到。
    #  所以把顶层异常写进日志（踩过：查了半天不知道为什么起不来）
    import traceback
    try:
        main()
    except Exception:
        日志 = os.path.join(ROOT, "_HUD错误.txt")
        with open(日志, "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\n")
            traceback.print_exc(file=f)
        raise
