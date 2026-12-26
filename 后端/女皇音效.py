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

    def score(self, seg):
        """seg=高通后的缓冲（和原 ncc_max 的数学完全一致：相关和窗口能量都用它）"""
        N = len(seg)
        nb = self.nb
        F = np.fft.rfft(seg, nb)
        x = seg.astype(np.float64)
        cs1 = np.concatenate(([0.0], np.cumsum(x)))
        cs2 = np.concatenate(([0.0], np.cumsum(x * x)))
        best, bestname = -1.0, ""
        for name, Tc, tn, M in self.tpls:
            if N < M:
                continue
            corr = np.fft.irfft(F * Tc, nb)[:N - M + 1]
            sw = cs1[M:] - cs1[:-M]
            sw2 = cs2[M:] - cs2[:-M]
            ew = np.maximum(sw2 - (sw * sw) / M, 1e-9)
            s = float(np.max(corr / (np.sqrt(ew) * tn)))
            if s > best:
                best, bestname = s, name
        return best, bestname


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
    M = max(len(t[1]) for t in tpls)

    shm = ShmWriter()
    shm.write("0|0.000")
    log("[启动] 模板 %d 个[%s] 各 %d 采样(%.0fms) 阈值=%.2f 高通=%.0fHz 共享内存=%s"
        % (len(tpls), ", ".join(t[0] for t in tpls), M, M * 1000.0 / SR, THRESHOLD, CUT_OFF, SHM_NAME))

    import soundcard as sc
    count = 0
    last_hit = 0.0
    last_near_log = 0.0
    near_peak = 0.0
    chunk = int(SR * 0.010)          # 10ms 一块
    margin = int(SR * 0.10)          # 模板之后还留 100ms 裕量
    max_buf = M + margin
    matcher = 多模板匹配(tpls, max_buf)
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
                while True:
                    data = r.record(numframes=chunk)
                    mono = data.mean(axis=1).astype(np.float32)
                    buf = np.concatenate((buf, mono))
                    if len(buf) > max_buf:
                        buf = buf[-max_buf:]
                    step += 1
                    if step % 2:          # 每 20ms 算一次（省 CPU）
                        continue
                    if len(buf) < max_buf:   # 等缓冲攒满（固定 377ms 窗口，FFT 长度固定好预计算）
                        continue
                    seg = highpass(buf)
                    score, 模板名 = matcher.score(seg)
                    if DEBUG:
                        print("%.3f %s" % (score, 模板名), flush=True)
                    now = time.time()
                    if score >= THRESHOLD and now - last_hit >= REFRACTORY:
                        last_hit = now
                        count += 1
                        shm.write("%d|%.3f" % (count, score))
                        near_peak = 0.0
                        log("[命中] 第 %d 次  分数=%.3f  阈值=%.2f  模板=%s" % (count, score, THRESHOLD, 模板名))
                    elif (score >= THRESHOLD * 0.65 and score < THRESHOLD):   # 只统计真·没到阈值的分（>=阈值的多数是刚命中后余震帧）
                        # 接近阈值也记一下（每 2 秒最多一条）→ 方便按真实游戏声音调阈值
                        #  ★只在"没命中"的分里统计峰值（命中会把 near_peak 清 0，不再把命中分写成"接近"）
                        if score > near_peak:
                            near_peak = score
                        if now - last_near_log >= 2.0:
                            last_near_log = now
                            log("[接近] 峰值分=%.3f（阈值 %.2f，没触发）模板=%s" % (near_peak, THRESHOLD, 模板名))
                            near_peak = 0.0
        except Exception as e:
            log("[异常] %s: %s（1 秒后重试）" % (type(e).__name__, e))
            time.sleep(1.0)


if __name__ == "__main__":
    main()
