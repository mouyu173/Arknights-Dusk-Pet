#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读的桌面窗口支撑面探测（Windows）。

只取窗口几何/可见状态，不控制其他窗口，也不保存窗口标题。
坐标是 Windows 物理像素；pet_window 负责按窗口所在屏幕 DPI 转成 Qt 逻辑坐标。
"""
import os
import ctypes
from ctypes import wintypes

IS_WINDOWS = os.name == "nt"
DEFAULT_DPI = 96

if IS_WINDOWS:
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _dwmapi = ctypes.WinDLL("dwmapi")
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.IsWindow.argtypes = [wintypes.HWND]
    _user32.IsWindow.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _dwmapi.DwmGetWindowAttribute.argtypes = [
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
    _dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.MonitorFromWindow.restype = wintypes.HANDLE

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    _user32.GetMonitorInfoW.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    try:
        _get_dpi_for_window = _user32.GetDpiForWindow
        _get_dpi_for_window.argtypes = [wintypes.HWND]
        _get_dpi_for_window.restype = wintypes.UINT
    except (AttributeError, OSError):
        _get_dpi_for_window = None
else:
    _user32 = _dwmapi = None
    _get_dpi_for_window = None

_GWL_EXSTYLE = -20
_GW_OWNER = 4
_WS_EX_TOOLWINDOW = 0x00000080
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_DWMWA_CLOAKED = 14
_EXCLUDED_CLASSES = {
    "progman", "workerw", "shell_traywnd", "shell_secondarytraywnd",
    "applicationframewindow",
}


def _class_name(hwnd):
    buf = ctypes.create_unicode_buffer(256)
    _user32.GetClassNameW(hwnd, buf, 256)
    return buf.value


def _title_len(hwnd):
    return int(_user32.GetWindowTextLengthW(hwnd))


def _pid_of(hwnd):
    pid = wintypes.DWORD()
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _is_cloaked(hwnd):
    val = ctypes.c_int(0)
    hr = _dwmapi.DwmGetWindowAttribute(
        hwnd, _DWMWA_CLOAKED, ctypes.byref(val), ctypes.sizeof(val))
    return bool(val.value) if hr == 0 else False


def _rect(hwnd):
    # DWM 可见外框不含 Win10 的不可见阴影/拉伸热区；取不到时退回普通矩形。
    r = wintypes.RECT()
    hr = _dwmapi.DwmGetWindowAttribute(
        hwnd, _DWMWA_EXTENDED_FRAME_BOUNDS, ctypes.byref(r), ctypes.sizeof(r))
    if hr != 0:
        if not _user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return None
    return int(r.left), int(r.top), int(r.right), int(r.bottom)


def _monitor_rect(hwnd):
    try:
        mon = _user32.MonitorFromWindow(hwnd, 2)  # MONITOR_DEFAULTTONEAREST
        if not mon:
            return None
        info = _MONITORINFO()
        info.cbSize = ctypes.sizeof(info)
        if not _user32.GetMonitorInfoW(mon, ctypes.byref(info)):
            return None
        r = info.rcMonitor
        return int(r.left), int(r.top), int(r.right), int(r.bottom)
    except Exception:
        return None


def window_info(hwnd):
    """返回仍合格的窗口几何信息；失效/最小化/隐藏/工具窗返回 None。"""
    if not IS_WINDOWS or not hwnd:
        return None
    try:
        hwnd = int(hwnd)
        if not _user32.IsWindow(hwnd):
            return None
        # 最小化窗口的普通可见性仍是 True，而 DWM 矩形会变成 -32000，必须先排除。
        if not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd):
            return None
        if _is_cloaked(hwnd):
            return None
        if _user32.GetWindow(hwnd, _GW_OWNER):
            return None
        if _user32.GetWindowLongPtrW(hwnd, _GWL_EXSTYLE) & _WS_EX_TOOLWINDOW:
            return None
        if _title_len(hwnd) <= 0:
            return None
        if _class_name(hwnd).lower() in _EXCLUDED_CLASSES:
            return None
        r = _rect(hwnd)
        if not r:
            return None
        l, t, rr, b = r
        if rr - l < 100 or b - t < 50:
            return None
        dpi = DEFAULT_DPI
        if _get_dpi_for_window is not None:
            try:
                dpi = int(_get_dpi_for_window(hwnd)) or DEFAULT_DPI
            except Exception:
                dpi = DEFAULT_DPI
        return {
            "hwnd": hwnd, "left": l, "top": t, "right": rr, "bottom": b,
            "dpi": dpi, "monitor": _monitor_rect(hwnd),
        }
    except Exception:
        return None


def list_support_windows():
    """按 Z 序（从上到下）返回当前可作为支撑面的普通窗口，排除本进程。"""
    if not IS_WINDOWS:
        return []
    hwnds = []

    @_WNDENUMPROC
    def _cb(hwnd, _lparam):
        hwnds.append(int(hwnd))
        return True

    try:
        _user32.EnumWindows(_cb, 0)
    except Exception:
        return []
    own_pid = os.getpid()
    out = []
    for hwnd in hwnds:
        try:
            if _pid_of(hwnd) == own_pid:
                continue
        except Exception:
            continue
        info = window_info(hwnd)
        if info is not None:
            out.append(info)
    return out
