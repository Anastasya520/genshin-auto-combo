# -*- coding: utf-8 -*-
"""
快速截屏：原生 GDI BitBlt + GetDIBits，复用 DC 和位图。

★两种来源 DC，差 7 倍（实测区域 380x465，各 200 次）：
    来源                                 平均      中位      最快
    GetDC(None)（桌面 DC）               9.05 ms   9.55 ms   2.71 ms
    GetDC(hwnd)（窗口 DC）               1.28 ms   0.48 ms   0.32 ms
    GetDCEx(hwnd, DCX_CACHE|CLIPSIBLINGS) 1.26 ms  0.48 ms   0.32 ms
    PrintWindow(PW_RENDERFULLCONTENT)   16.55 ms  17.27 ms  10.55 ms

  ★为什么差这么多：桌面 DC 要等 DWM 把整个桌面合成完才给你 BitBlt；
    窗口 DC 直接取那一个窗口的表面，不用等合成。
  ★所以抓游戏画面【优先用窗口 DC】(use_window_dc=True)。
  ★PrintWindow 反而最慢，别用。
  ★开销 100% 在 BitBlt：只 BitBlt 8.80ms，只 GetDIBits 0.04ms。
"""
import ctypes
from ctypes import wintypes as wt

import numpy as np

_u32 = ctypes.WinDLL('user32', use_last_error=True)
_g32 = ctypes.WinDLL('gdi32', use_last_error=True)

_u32.GetDC.restype = wt.HDC
_u32.GetDC.argtypes = [wt.HWND]
_u32.ReleaseDC.argtypes = [wt.HWND, wt.HDC]
_u32.FindWindowW.restype = wt.HWND
_u32.FindWindowW.argtypes = [wt.LPCWSTR, wt.LPCWSTR]
_g32.CreateCompatibleDC.restype = wt.HDC
_g32.CreateCompatibleDC.argtypes = [wt.HDC]
_g32.CreateCompatibleBitmap.restype = wt.HBITMAP
_g32.CreateCompatibleBitmap.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int]
_g32.SelectObject.restype = wt.HGDIOBJ
_g32.SelectObject.argtypes = [wt.HDC, wt.HGDIOBJ]
_g32.BitBlt.argtypes = [wt.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                        wt.HDC, ctypes.c_int, ctypes.c_int, wt.DWORD]
_g32.GetDIBits.argtypes = [wt.HDC, wt.HBITMAP, wt.UINT, wt.UINT, ctypes.c_void_p,
                           ctypes.c_void_p, wt.UINT]
_g32.DeleteObject.argtypes = [wt.HGDIOBJ]
_g32.DeleteDC.argtypes = [wt.HDC]

SRCCOPY = 0x00CC0020
DIB_RGB_COLORS = 0


class _BMIH(ctypes.Structure):
    _fields_ = [("biSize", wt.DWORD), ("biWidth", wt.LONG), ("biHeight", wt.LONG),
                ("biPlanes", wt.WORD), ("biBitCount", wt.WORD), ("biCompression", wt.DWORD),
                ("biSizeImage", wt.DWORD), ("biXPelsPerMeter", wt.LONG),
                ("biYPelsPerMeter", wt.LONG), ("biClrUsed", wt.DWORD),
                ("biClrImportant", wt.DWORD)]


def 找游戏窗口(标题="原神", 类名="UnityWndClass"):
    """找原神窗口句柄：先按标题，再按窗口类"""
    h = _u32.FindWindowW(None, 标题)
    if not h and 类名:
        h = _u32.FindWindowW(类名, None)
    return h


class ScreenGrab:
    """用法:
        g = ScreenGrab()                       # 桌面 DC（默认，兼容旧代码）
        g = ScreenGrab(use_window_dc=True)     # ★窗口 DC，快 7 倍
        img = g.grab(x, y, w, h)               # 返回 BGR uint8 (h,w,3)

    ★用窗口 DC 时，坐标是【窗口客户区内的坐标】（原神窗口在 0,0，所以跟屏幕坐标相同）
    """

    def __init__(self, use_window_dc=False, hwnd=None):
        self._hwnd = None
        if use_window_dc:
            self._hwnd = hwnd or 找游戏窗口()
            if not self._hwnd:
                # 找不到窗口就退回桌面 DC，不要报错中断
                self._hwnd = None
        if self._hwnd:
            self._hdc = _u32.GetDC(self._hwnd)
            self._释放目标 = self._hwnd
        else:
            self._hdc = _u32.GetDC(None)
            self._释放目标 = None
        self._mem = _g32.CreateCompatibleDC(self._hdc)
        self._bmp = None
        self._buf = None
        self._bi = None
        self._w = self._h = 0

    def _ensure(self, w, h):
        if (w, h) == (self._w, self._h):
            return
        if self._bmp:
            _g32.DeleteObject(self._bmp)
        self._bmp = _g32.CreateCompatibleBitmap(self._hdc, w, h)
        _g32.SelectObject(self._mem, self._bmp)
        # biHeight 取负 = 自上而下，省一次翻转
        self._bi = _BMIH(ctypes.sizeof(_BMIH), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
        self._buf = ctypes.create_string_buffer(w * h * 4)
        self._w, self._h = w, h

    def grab(self, x, y, w, h):
        self._ensure(int(w), int(h))
        _g32.BitBlt(self._mem, 0, 0, w, h, self._hdc, int(x), int(y), SRCCOPY)
        _g32.GetDIBits(self._mem, self._bmp, 0, h, self._buf, ctypes.byref(self._bi),
                       DIB_RGB_COLORS)
        arr = np.frombuffer(self._buf.raw, np.uint8).reshape(h, w, 4)
        return arr[:, :, :3]          # BGRA -> BGR (视图, 不复制)

    def close(self):
        try:
            if self._bmp:
                _g32.DeleteObject(self._bmp)
            _g32.DeleteDC(self._mem)
            _u32.ReleaseDC(self._释放目标, self._hdc)
        except Exception:
            pass
