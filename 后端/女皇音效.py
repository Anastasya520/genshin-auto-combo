# -*- coding: utf-8 -*-
"""
女皇第三段攻击音效识别（参考 ZZZSoundTrigger 的 NCC 思路，纯 numpy + soundcard 回环录音）

流程：循环录系统声音(loopback) → 1000Hz 高通 → 归一化互相关(与 输出/音效/女皇三击*.wav 里所有模板比，取最高分)
      → 分数 ≥ 阈值 且 距上次 ≥ 350ms → 命中：计数+1，写共享内存 "AHK音效"
AHK 读共享内存的计数变化 → 发闪避(RButton) 取消普攻后摇。

★同一个"第三击"落地音有不止一种变体（2026-12-24 实测录屏里 4.1s 与 7.0s 是同一下砸但波形完全不同，
  用单个模板只能隔一次命中一次 → 用户反馈"1闪2不闪3闪4不闪"）
  → 现在自动加载 输出/音效/女皇三击*.wav 全部模板（女皇三击.wav=A、女皇三击B.wav=B…），
    每帧对所有模板各算一次 NCC 取最高；以后发现新变体，照 女皇三击B.wav 的格式切一个 女皇三击C.wav 丢进去即可。

★2026-12-28 23:25 用户：「第二击的音效的时刻 + 一个我可调的延迟 → 到点发给 AHK 开始闪避，用来测多少时间最优不丢伤害」
  → 触发时刻 = 识别到预备(前奏/第二击)模板尾的时刻 + 延迟ms。
    ★2026-12-28 23:52 测试完毕：延迟 200ms 最稳定（≈撞击峰前 180ms 就写命中→闪避）。
    延迟ms 存在 输出/女皇音效延迟.txt（文件里就一个数字）；本脚本每次识别到预备音效时【现读】该文件；
    文件不在/读不出 → 默认延迟ms=200。想再调：改 txt 数字（或把 AHK 里注释掉的 PgUp/PgDn 热键恢复）。

用法： pythonw 女皇音效.py [阈值] [--debug]
      默认阈值 0.40，可在文件开头 THRESHOLD 改
"""
import os, sys, time, wave, ctypes, glob

BASE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(BASE, "库"))
import numpy as np

SR = 48000
THRESHOLD = 0.40          # 命中阈值（0~1，越大越严）★0.55→0.40：游戏有BGM/其他音效，纯噪声测试 rms×5 时剩 ~0.2
REFRACTORY = 0.35         # 两次命中最小间隔（秒）
预备阈值 = 0.35           # ★2026-12-28 23:10：预备(前奏)模板命中阈值（实测真命 0.79~1.0、非命中最高 0.08）
预备最小余量 = 0.30       # 预测时刻必须比上次命中晚至少这么多秒才安排（防同一击重复安排）
延迟配置 = os.path.join(BASE, "..", "输出", "女皇音效延迟.txt")   # ★用户可调延迟：文件里就一个数字(ms)（AHK PgUp/PgDn 热键写；这里每次触发前现读）
默认延迟ms = 200          # ★2026-12-28 23:52 用户测完：200ms 最稳定（A 变体触发在撞击峰前 ~180ms、B 前 ~140ms）；配置读不到时用它
延迟最小 = 50             # 合法范围（太小=闪避按太早可能被吞/丢伤害；太大=白等）
延迟最大 = 2000
CUT_OFF = 1000.0          # 高通截止频率 Hz
TEMPLATE_DIR = os.path.join(BASE, "..", "输出", "音效")
TEMPLATE_GLOB = "女皇三击*.wav"      # 多个变体模板都放这（女皇三击.wav / 女皇三击B.wav / …），全加载，取最高分
TEMPLATE = os.path.join(TEMPLATE_DIR, "女皇三击.wav")
LOG_FILE = os.path.join(BASE, "..", "输出", "音效日志.txt")
SHM_NAME = "AHK音效"
SHM_SIZE = 1024
DEBUG = "--debug" in sys.argv

for a in sys.argv[1:]:
    if not a.startswith("--"):
        try:
            THRESHOLD = float(a)
        except ValueError:
            pass


def log(msg):
    try:
        with open(LOG_FILE, "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S") + " " + msg + "\n")
    except Exception:
        pass


def load_wav(path):
    w = wave.open(path, "rb")
    ch, sw, fr, n = w.getnchannels(), w.getsampwidth(), w.getframerate(), w.getnframes()
    raw = w.readframes(n)
    w.close()
    if sw == 2:
        x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    elif sw == 4:
        x = np.frombuffer(raw, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        x = np.frombuffer(raw, dtype=np.uint8).astype(np.float32) / 128.0 - 1.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    if fr != SR:
        t_old = np.arange(len(x)) / float(fr)
        t_new = np.arange(0, t_old[-1], 1.0 / SR)
        x = np.interp(t_new, t_old, x).astype(np.float32)
    return x


def highpass(x, fc=CUT_OFF):
    """频域 4 阶 Butterworth 高通（零相位），纯 numpy。"""
    n = len(x)
    if n < 16:
        return x
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(n, 1.0 / SR)
    H = np.zeros_like(f)
    nz = f > 0
    H[nz] = 1.0 / np.sqrt(1.0 + (fc / f[nz]) ** 4)   # (fc/f)^(2*order) order=2 → 4 阶幅频
    return np.fft.irfft(X * H, n).astype(np.float32)


def ncc_max(buf, tpl, tpl_norm):
    """滑动归一化互相关（去均值）最大值。buf/tpl 已高通。"""
    N, M = len(buf), len(tpl)
    if N < M:
        return 0.0
    nb = 1
    while nb < N:
        nb <<= 1
    F = np.fft.rfft(buf, nb)
    T = np.fft.rfft(tpl, nb)
    corr = np.fft.irfft(F * np.conj(T), nb)[:N - M + 1]
    # 窗口能量（去均值）
    x = buf.astype(np.float64)
    cs1 = np.concatenate(([0.0], np.cumsum(x)))
    cs2 = np.concatenate(([0.0], np.cumsum(x * x)))
    sw = cs1[M:] - cs1[:-M]
    sw2 = cs2[M:] - cs2[:-M]
    ew = sw2 - (sw * sw) / M
    ew = np.maximum(ew, 1e-9)
    r = corr / (np.sqrt(ew) * tpl_norm)
    idx = int(np.argmax(r))
    return float(r[idx])


class ShmWriter:
    def __init__(self, name=SHM_NAME, size=SHM_SIZE):
        self.k32 = ctypes.windll.kernel32
        self.k32.CreateFileMappingW.restype = ctypes.c_void_p
        self.k32.CreateFileMappingW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32,
                                                ctypes.c_uint32, ctypes.c_uint32, ctypes.c_wchar_p]
        self.k32.MapViewOfFile.restype = ctypes.c_void_p
        self.k32.MapViewOfFile.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_uint32,
                                           ctypes.c_uint32, ctypes.c_size_t]
        self.h = self.k32.CreateFileMappingW(ctypes.c_void_p(-1), None, 0x04, 0, size, name)
        self.p = self.k32.MapViewOfFile(self.h, 0x0002 | 0x0004, 0, 0, size) if self.h else 0
        self.size = size

    def write(self, text):
        if not self.p:
            return
        b = text.encode("utf-8")
        if len(b) > self.size - 1:
            b = b[:self.size - 1]
        ctypes.memset(self.p, 0, self.size)
        ctypes.memmove(self.p, b, len(b))


def 加载模板们():
    """加载 输出/音效/女皇三击*.wav 全部变体模板（高通 + 去均值 + 范数）。
       返回 [(文件名, tpl, tpl_norm), ...]；没有就返回空。"""
    paths = sorted(glob.glob(os.path.join(TEMPLATE_DIR, TEMPLATE_GLOB)))
    if not paths and os.path.exists(TEMPLATE):
        paths = [TEMPLATE]
    out = []
    for p in paths:
        try:
            t = load_wav(p)
        except Exception:
            continue
        if len(t) < 1000:
            continue
        t = highpass(t)
        t = t - t.mean()
        out.append((os.path.basename(p), t, float(np.sqrt(np.sum(t.astype(np.float64) ** 2)))))
    return out


def 加载预备():
    """加载 输出/音效/女皇预备*.wav 前奏模板 + 各自 Δ（模板尾 → 第三击撞击峰，秒）。
    ★2026-12-28 23:10 用户：「第三击音效出来再闪避迟了，能不能识别前两击音效给出时间，让第三击一出就闪」
      实测新录屏（女皇主C只普攻 4 套，无闪避）：第三击撞击峰之前 0.62~0.34s 有一段【高度确定】的声音
      （同变体两套之间波形 NCC 0.85~0.99，对齐抖动 ±1ms），且它离撞击峰的间距固定：
        预备B(对应 女皇三击B.wav 的变体) Δ=0.340s ；分析A(对应 女皇三击.wav) Δ=0.380s
      → 匹配到预备模板后：预测撞击时刻 = 模板尾时刻 + Δ，到点直接写命中（比等第三击真实音效早 ~0.3s）
      第三击真实音效仍保留：作为兜底 + 预测误差自检。
    命名约定：文件名含 'A' → Δ=0.380；否则(含B) → Δ=0.340。"""
    out = []
    for fn in ("女皇预备A.wav", "女皇预备B.wav"):
        p = os.path.join(TEMPLATE_DIR, fn)
        if not os.path.exists(p):
            continue
        try:
            t = load_wav(p)
        except Exception:
            continue
        if len(t) < 1000:
            continue
        t = highpass(t)
        t = t - t.mean()
        tn = float(np.sqrt(np.sum(t.astype(np.float64) ** 2)))
        Δ = 0.380 if "A" in fn else 0.340
        out.append((fn, t, tn, Δ))
    return out


def 匹配最高(seg, tpls):
    """对每个变体模板算 ncc_max，返回 (最高分, 模板名)。（离线/测试用；实时循环用 多模板匹配 类更快）"""
    best, name = -1.0, ""
    for tname, tt, tn in tpls:
        if len(seg) < len(tt):
            continue
        s = ncc_max(seg, tt, tn)
        if s > best:
            best, name = s, tname
    return best, name


class 多模板匹配:
    """固定窗口长度的多模板 NCC（= 原 ncc_max 的数学，只是把模板 FFT 和缓冲能量预计算复用）。
       每帧：1 次缓冲高通 + 1 次缓冲 FFT + 每模板 1 次逆 FFT。"""
    def __init__(self, tpls, buf_len):
        nb = 1
        while nb < buf_len:
            nb <<= 1
        self.nb = nb
        self.tpls = []
        for name, t, tn in tpls:
            self.tpls.append((name, np.conj(np.fft.rfft(t, nb)), tn, len(t)))

    def score_all(self, seg):
        """seg=高通后的缓冲 → {模板名: (最高分, 最高分对应的起点下标)}"""
        N = len(seg)
        nb = self.nb
        F = np.fft.rfft(seg, nb)
        x = seg.astype(np.float64)
        cs1 = np.concatenate(([0.0], np.cumsum(x)))
        cs2 = np.concatenate(([0.0], np.cumsum(x * x)))
        out = {}
        for name, Tc, tn, M in self.tpls:
            if N < M:
                continue
            corr = np.fft.irfft(F * Tc, nb)[:N - M + 1]
            sw = cs1[M:] - cs1[:-M]
            sw2 = cs2[M:] - cs2[:-M]
            ew = np.maximum(sw2 - (sw * sw) / M, 1e-9)
            r = corr / (np.sqrt(ew) * tn)
            k = int(np.argmax(r))
            out[name] = (float(r[k]), k)
        return out

    def score(self, seg):
        """兼容旧调用：返回 (最高分, 模板名)"""
        res = self.score_all(seg)
        best, bn = -1.0, ""
        for name, (s, k) in res.items():
            if s > best:
                best, bn = s, name
        return best, bn


def 读延迟ms():
    """现读 输出/女皇音效延迟.txt 里的数字(ms)（AHK PgUp/PgDn 热键实时改，不用重启）。
       文件里只放一个数字即可；BOM/换行/其它字符都忽略；文件不在或读不出数字 → 默认延迟ms。"""
    try:
        b = open(延迟配置, "rb").read()
    except Exception:
        return 默认延迟ms
    txt = b.decode("ascii", "ignore")
    d = "".join(ch for ch in txt if ch.isdigit())
    if not d:
        return 默认延迟ms
    return max(延迟最小, min(延迟最大, int(d[:6])))


def main():
    # 单实例：同名互斥量
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.restype = ctypes.c_void_p
    mutex = k32.CreateMutexW(None, False, "Global\\女皇音效识别")
    if k32.GetLastError() == 183:
        return
    _ = mutex  # 保活

    tpls = 加载模板们()
    if not tpls:
        log("[启动失败] 没找到模板：%s" % os.path.join(TEMPLATE_DIR, TEMPLATE_GLOB))
        return
    预备 = 加载预备()           # ★前奏模板 [(名, tpl, norm, Δ)]
    预备Δ = {p[0]: p[3] for p in 预备}
    预备长 = {p[0]: len(p[1]) for p in 预备}
    主名 = set(t[0] for t in tpls)
    M = max([len(t[1]) for t in tpls] + [len(p[1]) for p in 预备])

    shm = ShmWriter()
    shm.write("0|0.000")
    log("[启动] 模板 %d 个[%s] 各 %d 采样(%.0fms) 阈值=%.2f 高通=%.0fHz 共享内存=%s"
        % (len(tpls), ", ".join(t[0] for t in tpls), M, M * 1000.0 / SR, THRESHOLD, CUT_OFF, SHM_NAME))
    if 预备:
        log("[启动] 预备模板 %d 个[%s] 阈值=%.2f 延迟=%dms（识别到预备音效时刻+延迟→写命中；配置=%s）"
            % (len(预备), ", ".join("%s Δ=%.0fms" % (p[0], p[3] * 1000) for p in 预备), 预备阈值, 读延迟ms(), 延迟配置))

    import soundcard as sc
    count = 0
    last_hit = 0.0
    last_near_log = 0.0
    near_peak = 0.0
    chunk = int(SR * 0.010)          # 10ms 一块
    margin = int(SR * 0.10)          # 模板之后还留 100ms 裕量
    max_buf = M + margin
    matcher = 多模板匹配(tpls + [(p[0], p[1], p[2]) for p in 预备], max_buf)
    pending = None     # ★挂起：(触发时刻, 预备分, 延迟ms, 预备名, 撞击峰时刻)
    预测峰 = 0.0       # ★上次预测触发那一击的撞击峰预计时刻（屏蔽同一击的真实音效重复触发）
    buf = np.zeros(0, dtype=np.float32)
    step = 0

    while True:
        try:
            spk = sc.default_speaker()
            mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
            rec = mic.recorder(samplerate=SR, channels=2)
            with rec as r:
                log("[录音] 回环设备: " + str(spk.name))
                buf = np.zeros(0, dtype=np.float32)
                pending = None
                预测峰 = 0.0
                while True:
                    data = r.record(numframes=chunk)
                    mono = data.mean(axis=1).astype(np.float32)
                    buf = np.concatenate((buf, mono))
                    if len(buf) > max_buf:
                        buf = buf[-max_buf:]
                    step += 1
                    #★2026-12-28 22:37 提速：原来每 20ms(step%2) 才算一次 → 每 10ms(每块) 都算（实测单次 ~3.2ms，只占 1 核 32%），少等最多 20ms
                    if len(buf) < max_buf:   # 等缓冲攒满（固定 377ms 窗口，FFT 长度固定好预计算）
                        continue
                    seg = highpass(buf)
                    res = matcher.score_all(seg)
                    now = time.time()
                    # ① 到了「预备(第二击)音效时刻 + 可调延迟」→ 直接写“命中”（AHK 立刻闪避/顶替）
                    if pending is not None and now >= pending[0]:
                        last_hit = now
                        count += 1
                        shm.write("%d|%.3f" % (count, pending[1]))
                        near_peak = 0.0
                        预测峰 = pending[4]
                        log("[命中·预测] 第 %d 次  预备=%s 分=%.3f  延迟=%dms(相对撞击峰%+.0fms)  到点误差=%+.0fms"
                            % (count, pending[3], pending[1], pending[2], (now - pending[4]) * 1000, (now - pending[0]) * 1000))
                        pending = None
                    # ② 第三击真实音效（兜底 + 自检）
                    主分, 主模板 = -1.0, ""
                    for n in 主名:
                        if n in res and res[n][0] > 主分:
                            主分, 主模板 = res[n][0], n
                    预分, 预名 = -1.0, ""
                    for n in 预备Δ:
                        if n in res and res[n][0] > 预分:
                            预分, 预名 = res[n][0], n
                    if DEBUG:
                        print("%.3f %s | 预 %.3f %s" % (主分, 主模板, 预分, 预名), flush=True)
                    fired = False
                    if 主分 >= THRESHOLD and now - last_hit >= REFRACTORY:
                        if pending is not None:
                            pass      # 这一击已按「预备时刻+可调延迟」挂起 → 真实音效只当自检，不重复触发、也不取消挂起（延迟大小由用户定）
                        elif 预测峰 and now - 预测峰 < 0.45:
                            pass      # 同一击已经由预测触发过（延迟调得很小时真实音效会晚到）→ 屏蔽，防连按两次
                        else:
                            last_hit = now
                            count += 1
                            shm.write("%d|%.3f" % (count, 主分))
                            near_peak = 0.0
                            log("[命中] 第 %d 次  分数=%.3f  阈值=%.2f  模板=%s" % (count, 主分, THRESHOLD, 主模板))
                            fired = True
                    # ③ 预备(第二击)音效 → 安排「模板尾时刻 + 可调延迟」后写命中
                    if (not fired) and pending is None and 预名 and 预分 >= 预备阈值:
                        k = res[预名][1]
                        距尾 = (len(seg) - (k + 预备长[预名])) / float(SR)
                        尾时刻 = now - 距尾
                        延迟 = 读延迟ms()                      # ★现读 输出/女皇音效延迟.txt（AHK 热键改完下一击就生效）
                        峰时刻 = 尾时刻 + 预备Δ[预名]          # 第三击撞击峰预计时刻（日志/自检用）
                        pred = 尾时刻 + 延迟 / 1000.0
                        if pred - last_hit >= 预备最小余量:
                            pending = (pred, 预分, 延迟, 预名, 峰时刻)
                            log("[预备] %s 分=%.3f  识别到(模板尾) → 延迟 %dms → %+.0fms 后写命中（预计撞击峰 %+.0fms）"
                                % (预名, 预分, 延迟, (pred - now) * 1000.0, (峰时刻 - now) * 1000.0))
                    # 接近阈值（真实音效）记录，方便调阈值
                    if 主分 >= THRESHOLD * 0.65 and 主分 < THRESHOLD:
                        if 主分 > near_peak:
                            near_peak = 主分
                        if now - last_near_log >= 2.0:
                            last_near_log = now
                            log("[接近] 峰值分=%.3f（阈值 %.2f，没触发）模板=%s" % (near_peak, THRESHOLD, 主模板))
                            near_peak = 0.0
        except Exception as e:
            log("[异常] %s: %s（1 秒后重试）" % (type(e).__name__, e))
            time.sleep(1.0)


if __name__ == "__main__":
    main()
