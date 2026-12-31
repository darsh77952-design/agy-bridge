"""Game-safe soft chime + click-through corner pill notifications (Win32 stdlib only)."""

from __future__ import annotations

import ctypes
import io
import json
import logging
import math
import os
import struct
import subprocess
import threading
import time
import urllib.request
import wave
from pathlib import Path
from typing import Any

from security import redact_secrets

logger = logging.getLogger("agy-bridge.notify")

SAMPLE_RATE = 44_100
DEFAULT_VOLUME = 0.5
MIN_VOLUME = 0.05
MAX_VOLUME = 0.85

SHELL_WINDOW_CLASSES = frozenset(
    {
        "progman",
        "workerw",
        "shell_traywnd",
        "shell_secondarytraywnd",
    }
)

DESKTOP_APP_EXES = frozenset(
    {
        "brave.exe",
        "chrome.exe",
        "msedge.exe",
        "firefox.exe",
        "antigravity.exe",
        "explorer.exe",
        "code.exe",
        "windowsterminal.exe",
        "powershell.exe",
        "pwsh.exe",
    }
)

# Win32 constants
GWL_STYLE = -16
WS_CAPTION = 0x00C00000
WS_MAXIMIZE = 0x01000000
WS_POPUP = 0x80000000
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_TOPMOST = 0x00000008
WS_EX_NOACTIVATE = 0x08000000
SW_SHOWNOACTIVATE = 4
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
LWA_ALPHA = 0x00000002
MONITOR_DEFAULTTONEAREST = 2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
SPI_GETWORKAREA = 0x0030

WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_PAINT = 0x000F
WM_ERASEBKGND = 0x0014
PM_REMOVE = 0x0001

DT_SINGLELINE = 0x00000020
DT_VCENTER = 0x00000004
DT_NOPREFIX = 0x00000800
DT_END_ELLIPSIS = 0x00008000
TRANSPARENT_BK = 1
FW_SEMIBOLD = 600
FW_NORMAL = 400
DEFAULT_CHARSET = 1
OUT_DEFAULT_PRECIS = 0
CLIP_DEFAULT_PRECIS = 0
CLEARTYPE_QUALITY = 5
DEFAULT_PITCH = 0
PS_SOLID = 0

TOAST_APP_ID = r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe"
TOAST_PS_SCRIPT = (
    "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null; "
    "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null; "
    "$t = [System.Security.SecurityElement]::Escape($env:AGY_TOAST_TITLE); "
    "$b = [System.Security.SecurityElement]::Escape($env:AGY_TOAST_BODY); "
    "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument; "
    '$xml.LoadXml("<toast><visual><binding template=`"ToastGeneric`"><text>$t</text><text>$b</text></binding></visual></toast>"); '
    "$toast = [Windows.UI.Notifications.ToastNotification]::new($xml); "
    f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{TOAST_APP_ID}').Show($toast)"
)

PILL_WIDTH = 320
PILL_HEIGHT = 64
PILL_MARGIN_RIGHT = 16  # right - 336
PILL_MARGIN_BOTTOM = 16  # bottom - 80
PILL_MAX_ALPHA = 235

# BGR COLORREF helpers
def _rgb(hex_color: str) -> int:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return (b << 16) | (g << 8) | r


PILL_BG = _rgb("#18181B")
PILL_BORDER = _rgb("#2E2E34")
PILL_TITLE_COLOR = _rgb("#FAFAFA")
PILL_BODY_COLOR = _rgb("#A1A1AA")
ACCENT_COLORS = {
    "done": _rgb("#22C55E"),
    "approval": _rgb("#F59E0B"),
    "error": _rgb("#EF4444"),
}

_wav_cache: dict[tuple[str, float], bytes] = {}
_wav_lock = threading.Lock()

_pill_lock = threading.Lock()
_pill_gen = 0
_active_pill_hwnd = 0
_active_pill_stop: threading.Event | None = None
_wndclass_registered = False
_wndproc_ref: Any = None
_PILL_CLASS_NAME = "AgyBridgeCornerPill"


def _clamp_volume(raw_volume: float | str | None) -> float:
    if raw_volume is None or str(raw_volume).strip() == "":
        val = DEFAULT_VOLUME
    else:
        try:
            val = float(raw_volume)
        except (TypeError, ValueError):
            val = DEFAULT_VOLUME
    if not math.isfinite(val):
        val = DEFAULT_VOLUME
    return max(MIN_VOLUME, min(MAX_VOLUME, val))


def _resolve_volume(volume: float | None = None) -> float:
    if volume is not None:
        return _clamp_volume(volume)
    return _clamp_volume(os.environ.get("BRIDGE_NOTIFY_VOLUME"))


def _resolve_notify_mode(raw: str | None = None) -> str:
    val = (os.environ.get("BRIDGE_NOTIFY", "pill+chime") if raw is None else raw).strip().lower()
    if val in ("0", "off", "false", "none", "disabled"):
        return "off"
    if val in ("1", "on", "true", "pill+chime", "chime+pill"):
        return "pill+chime"
    if val in ("chime", "pill", "toast"):
        return val
    return "pill+chime"


def _normalize_kind(kind: str) -> str:
    k = (kind or "done").strip().lower()
    if k in ("approval", "warn", "warning"):
        return "approval"
    if k in ("error", "err", "failed", "fail"):
        return "error"
    return "done"


def _append_tone(
    samples: list[int],
    freq_hz: float,
    duration_ms: float,
    amplitude: float,
    attack_ms: float = 10.0,
    release_ms: float = 35.0,
) -> None:
    count = max(1, int(SAMPLE_RATE * duration_ms / 1000.0))
    attack = max(1, min(count // 2, int(SAMPLE_RATE * attack_ms / 1000.0)))
    release = max(1, min(count - attack, int(SAMPLE_RATE * release_ms / 1000.0)))
    two_pi_f = 2.0 * math.pi * freq_hz / SAMPLE_RATE
    for i in range(count):
        if i < attack:
            env = 0.5 * (1.0 - math.cos(math.pi * i / attack))
        elif i >= count - release:
            rem = count - 1 - i
            env = 0.5 * (1.0 - math.cos(math.pi * rem / release))
        else:
            env = 1.0
        # Add subtle soft fade across the note body so it rings naturally without clicks.
        sample = math.sin(two_pi_f * i) * env * amplitude
        val = int(max(-32767, min(32767, round(sample * 32767.0))))
        samples.append(val)


def synthesize_chime_wav(kind: str = "done", volume: float | None = None) -> bytes:
    """Synthesize a smooth 16-bit 44.1kHz mono WAV chime in memory (cached)."""
    norm_kind = "done" if _normalize_kind(kind) == "done" else "alert"
    vol = round(_resolve_volume(volume), 3)
    key = (norm_kind, vol)
    with _wav_lock:
        cached = _wav_cache.get(key)
        if cached is not None:
            return cached

    samples: list[int] = []
    if norm_kind == "done":
        # Gentle ascending two-note chime: C5 523.25Hz (110ms) -> E5 659.25Hz (190ms)
        _append_tone(samples, 523.25, 110.0, vol * 0.85, attack_ms=8.0, release_ms=28.0)
        _append_tone(samples, 659.25, 190.0, vol, attack_ms=10.0, release_ms=80.0)
    else:
        # Soft two-tone chime: A4 440Hz (100ms), 55ms pause, G4 392Hz (160ms)
        _append_tone(samples, 440.0, 100.0, vol * 0.9, attack_ms=8.0, release_ms=25.0)
        pause_count = int(SAMPLE_RATE * 55.0 / 1000.0)
        samples.extend([0] * pause_count)
        _append_tone(samples, 392.0, 160.0, vol, attack_ms=8.0, release_ms=65.0)

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(struct.pack(f"<{len(samples)}h", *samples))
    wav_bytes = buf.getvalue()
    with _wav_lock:
        _wav_cache[key] = wav_bytes
    return wav_bytes


def play_soft_chime(kind: str = "done", volume: float | None = None) -> bool:
    """Play the synthesized soft chime asynchronously via winsound. Returns True on dispatch."""
    if os.name != "nt":
        return False
    try:
        import winsound

        wav_bytes = synthesize_chime_wav(kind=kind, volume=volume)
        winsound.PlaySound(
            wav_bytes,
            winsound.SND_MEMORY | winsound.SND_ASYNC | winsound.SND_NODEFAULT,
        )
        return True
    except Exception as exc:
        logger.debug("Soft chime failed: %s", exc)
        return False


if os.name == "nt":
    from ctypes import wintypes

    HWND_TOPMOST = wintypes.HWND(-1)

    class _RECT(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class _MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _RECT),
            ("rcWork", _RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    class _PAINTSTRUCT(ctypes.Structure):
        _fields_ = [
            ("hdc", wintypes.HDC),
            ("fErase", wintypes.BOOL),
            ("rcPaint", _RECT),
            ("fRestore", wintypes.BOOL),
            ("fIncUpdate", wintypes.BOOL),
            ("rgbReserved", ctypes.c_byte * 32),
        ]

    class _POINT(ctypes.Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    class _MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", _POINT),
        ]

    _LRESULT = ctypes.c_ssize_t
    _WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class _WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", _WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32
    _kernel32 = ctypes.windll.kernel32
    _shell32 = ctypes.windll.shell32

    _shell32.SHQueryUserNotificationState.argtypes = [ctypes.POINTER(ctypes.c_int)]
    _shell32.SHQueryUserNotificationState.restype = ctypes.c_long

    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.GetWindowLongW.restype = wintypes.LONG
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    _user32.MonitorFromWindow.restype = wintypes.HMONITOR
    _user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
    _user32.GetMonitorInfoW.restype = wintypes.BOOL
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.c_void_p, wintypes.UINT]
    _user32.SystemParametersInfoW.restype = wintypes.BOOL

    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    _kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE

    _user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.DefWindowProcW.restype = _LRESULT
    _user32.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
    _user32.RegisterClassW.restype = wintypes.ATOM
    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    _user32.CreateWindowExW.restype = wintypes.HWND
    _user32.DestroyWindow.argtypes = [wintypes.HWND]
    _user32.DestroyWindow.restype = wintypes.BOOL
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND,
        wintypes.HWND,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
    ]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _user32.UpdateWindow.argtypes = [wintypes.HWND]
    _user32.UpdateWindow.restype = wintypes.BOOL
    _user32.SetLayeredWindowAttributes.argtypes = [
        wintypes.HWND,
        wintypes.COLORREF,
        wintypes.BYTE,
        wintypes.DWORD,
    ]
    _user32.SetLayeredWindowAttributes.restype = wintypes.BOOL
    _user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.PostMessageW.restype = wintypes.BOOL
    _user32.PeekMessageW.argtypes = [ctypes.POINTER(_MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
    _user32.PeekMessageW.restype = wintypes.BOOL
    _user32.TranslateMessage.argtypes = [ctypes.POINTER(_MSG)]
    _user32.TranslateMessage.restype = wintypes.BOOL
    _user32.DispatchMessageW.argtypes = [ctypes.POINTER(_MSG)]
    _user32.DispatchMessageW.restype = _LRESULT
    _user32.BeginPaint.argtypes = [wintypes.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    _user32.BeginPaint.restype = wintypes.HDC
    _user32.EndPaint.argtypes = [wintypes.HWND, ctypes.POINTER(_PAINTSTRUCT)]
    _user32.EndPaint.restype = wintypes.BOOL
    _user32.FillRect.argtypes = [wintypes.HDC, ctypes.POINTER(_RECT), wintypes.HBRUSH]
    _user32.FillRect.restype = ctypes.c_int
    _user32.DrawTextW.argtypes = [
        wintypes.HDC,
        wintypes.LPCWSTR,
        ctypes.c_int,
        ctypes.POINTER(_RECT),
        wintypes.UINT,
    ]
    _user32.DrawTextW.restype = ctypes.c_int
    _user32.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(_RECT), wintypes.BOOL]
    _user32.InvalidateRect.restype = wintypes.BOOL

    _gdi32.CreateSolidBrush.argtypes = [wintypes.COLORREF]
    _gdi32.CreateSolidBrush.restype = wintypes.HBRUSH
    _gdi32.CreatePen.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.COLORREF]
    _gdi32.CreatePen.restype = wintypes.HPEN
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL
    _gdi32.SetBkMode.argtypes = [wintypes.HDC, ctypes.c_int]
    _gdi32.SetBkMode.restype = ctypes.c_int
    _gdi32.SetTextColor.argtypes = [wintypes.HDC, wintypes.COLORREF]
    _gdi32.SetTextColor.restype = wintypes.COLORREF
    _gdi32.Rectangle.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int]
    _gdi32.Rectangle.restype = wintypes.BOOL
    _gdi32.CreateFontW.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.LPCWSTR,
    ]
    _gdi32.CreateFontW.restype = wintypes.HFONT


def is_borderless_fullscreen_game(
    class_name: str,
    style: int,
    win_rect: tuple[int, int, int, int],
    mon_rect: tuple[int, int, int, int],
    exe_name: str,
) -> bool:
    """Pure decision helper for borderless fullscreen game detection (unit-testable)."""
    if (class_name or "").strip().lower() in SHELL_WINDOW_CLASSES:
        return False
    if (style & WS_MAXIMIZE) or (style & WS_CAPTION):
        return False
    wl, wt, wr, wb = win_rect
    ml, mt, mr, mb = mon_rect
    if not (wl <= ml and wt <= mt and wr >= mr and wb >= mb):
        return False
    base = Path(exe_name or "").name.strip().lower()
    if not base:
        return False
    return base not in DESKTOP_APP_EXES


def _get_foreground_exe_name() -> str:
    """Return the lowercase executable basename of the current foreground window, or ''."""
    if os.name != "nt":
        return ""
    try:
        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return ""
        pid = wintypes.DWORD(0)
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if not pid.value:
            return ""
        hproc = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid.value)
        if not hproc:
            return ""
        try:
            exe_buf = ctypes.create_unicode_buffer(1024)
            exe_len = wintypes.DWORD(1024)
            if not _kernel32.QueryFullProcessImageNameW(hproc, 0, exe_buf, ctypes.byref(exe_len)):
                return ""
            return Path(exe_buf.value or "").name.strip().lower()
        finally:
            _kernel32.CloseHandle(hproc)
    except Exception as exc:
        logger.debug("Foreground exe lookup failed: %s", exc)
        return ""


def is_antigravity_focused() -> bool:
    """Return True if Antigravity.exe currently holds foreground focus."""
    return _get_foreground_exe_name() == "antigravity.exe"


def is_fullscreen_game_active() -> bool:
    """Return True if a fullscreen or borderless-fullscreen game/presentation is active."""
    if os.name != "nt":
        return False
    try:
        state = ctypes.c_int(0)
        hr = _shell32.SHQueryUserNotificationState(ctypes.byref(state))
        if hr == 0 and state.value in (2, 3, 4):
            # 2=QUNS_BUSY, 3=QUNS_RUNNING_D3D_FULL_SCREEN, 4=QUNS_PRESENTATION_MODE
            return True

        hwnd = _user32.GetForegroundWindow()
        if not hwnd:
            return False

        cls_buf = ctypes.create_unicode_buffer(256)
        _user32.GetClassNameW(hwnd, cls_buf, 256)
        cls_name = cls_buf.value or ""
        if cls_name.strip().lower() in SHELL_WINDOW_CLASSES:
            return False

        style = _user32.GetWindowLongW(hwnd, GWL_STYLE)
        if (style & WS_MAXIMIZE) or (style & WS_CAPTION):
            return False

        w_rect = _RECT()
        if not _user32.GetWindowRect(hwnd, ctypes.byref(w_rect)):
            return False

        hmon = _user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if not hmon:
            return False
        mi = _MONITORINFO()
        mi.cbSize = ctypes.sizeof(_MONITORINFO)
        if not _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return False

        mr = mi.rcMonitor
        if not (
            w_rect.left <= mr.left
            and w_rect.top <= mr.top
            and w_rect.right >= mr.right
            and w_rect.bottom >= mr.bottom
        ):
            return False

        exe_name = _get_foreground_exe_name()
        if not exe_name:
            return False

        return is_borderless_fullscreen_game(
            class_name=cls_name,
            style=style,
            win_rect=(w_rect.left, w_rect.top, w_rect.right, w_rect.bottom),
            mon_rect=(mr.left, mr.top, mr.right, mr.bottom),
            exe_name=exe_name,
        )
    except Exception as exc:
        logger.debug("Fullscreen game detection failed: %s", exc)
        return False


_paint_state: dict[int, tuple[str, str, str]] = {}


def _ensure_pill_class() -> int:
    global _wndclass_registered, _wndproc_ref
    hinst = _kernel32.GetModuleHandleW(None)
    if _wndclass_registered:
        return hinst

    def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_ERASEBKGND:
            return 1
        if msg == WM_PAINT:
            ps = _PAINTSTRUCT()
            hdc = _user32.BeginPaint(hwnd, ctypes.byref(ps))
            try:
                title, body, kind = _paint_state.get(hwnd, ("", "", "done"))
                accent = ACCENT_COLORS.get(_normalize_kind(kind), ACCENT_COLORS["done"])

                # Background + 1px border
                bg_brush = _gdi32.CreateSolidBrush(PILL_BG)
                border_pen = _gdi32.CreatePen(PS_SOLID, 1, PILL_BORDER)
                old_brush = _gdi32.SelectObject(hdc, bg_brush)
                old_pen = _gdi32.SelectObject(hdc, border_pen)
                _gdi32.Rectangle(hdc, 0, 0, PILL_WIDTH, PILL_HEIGHT)
                _gdi32.SelectObject(hdc, old_brush)
                _gdi32.SelectObject(hdc, old_pen)
                _gdi32.DeleteObject(bg_brush)
                _gdi32.DeleteObject(border_pen)

                # 4px left accent bar
                accent_brush = _gdi32.CreateSolidBrush(accent)
                accent_rect = _RECT(1, 1, 5, PILL_HEIGHT - 1)
                _user32.FillRect(hdc, ctypes.byref(accent_rect), accent_brush)
                _gdi32.DeleteObject(accent_brush)

                _gdi32.SetBkMode(hdc, TRANSPARENT_BK)
                flags = DT_SINGLELINE | DT_VCENTER | DT_NOPREFIX | DT_END_ELLIPSIS

                # Title
                title_font = _gdi32.CreateFontW(
                    -13,
                    0,
                    0,
                    0,
                    FW_SEMIBOLD,
                    0,
                    0,
                    0,
                    DEFAULT_CHARSET,
                    OUT_DEFAULT_PRECIS,
                    CLIP_DEFAULT_PRECIS,
                    CLEARTYPE_QUALITY,
                    DEFAULT_PITCH,
                    "Segoe UI",
                )
                old_font = _gdi32.SelectObject(hdc, title_font)
                _gdi32.SetTextColor(hdc, PILL_TITLE_COLOR)
                title_rect = _RECT(14, 10, PILL_WIDTH - 12, 31)
                _user32.DrawTextW(hdc, title, -1, ctypes.byref(title_rect), flags)
                _gdi32.SelectObject(hdc, old_font)
                _gdi32.DeleteObject(title_font)

                # Body
                body_font = _gdi32.CreateFontW(
                    -12,
                    0,
                    0,
                    0,
                    FW_NORMAL,
                    0,
                    0,
                    0,
                    DEFAULT_CHARSET,
                    OUT_DEFAULT_PRECIS,
                    CLIP_DEFAULT_PRECIS,
                    CLEARTYPE_QUALITY,
                    DEFAULT_PITCH,
                    "Segoe UI",
                )
                old_font = _gdi32.SelectObject(hdc, body_font)
                _gdi32.SetTextColor(hdc, PILL_BODY_COLOR)
                body_rect = _RECT(14, 31, PILL_WIDTH - 12, 54)
                _user32.DrawTextW(hdc, body, -1, ctypes.byref(body_rect), flags)
                _gdi32.SelectObject(hdc, old_font)
                _gdi32.DeleteObject(body_font)
            finally:
                _user32.EndPaint(hwnd, ctypes.byref(ps))
            return 0
        if msg == WM_CLOSE:
            _user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_DESTROY:
            _paint_state.pop(hwnd, None)
            return 0
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    _wndproc_ref = _WNDPROC(_wndproc)
    wc = _WNDCLASSW()
    wc.lpfnWndProc = _wndproc_ref
    wc.hInstance = hinst
    wc.lpszClassName = _PILL_CLASS_NAME
    atom = _user32.RegisterClassW(ctypes.byref(wc))
    if atom:
        _wndclass_registered = True
    return hinst


def _pump_messages(hwnd: int) -> None:
    msg = _MSG()
    while _user32.PeekMessageW(ctypes.byref(msg), hwnd, 0, 0, PM_REMOVE):
        _user32.TranslateMessage(ctypes.byref(msg))
        _user32.DispatchMessageW(ctypes.byref(msg))


def show_corner_pill(
    title: str,
    body: str,
    kind: str = "done",
    duration_s: float = 4.0,
) -> bool:
    """Show a dark click-through floating corner pill without stealing focus."""
    if os.name != "nt":
        return False
    global _pill_gen, _active_pill_hwnd, _active_pill_stop

    safe_title = redact_secrets(str(title or "")).replace("\r", " ").replace("\n", " ").strip()[:80]
    safe_body = redact_secrets(str(body or "")).replace("\r", " ").replace("\n", " ").strip()[:160]
    norm_kind = _normalize_kind(kind)

    with _pill_lock:
        _pill_gen += 1
        my_gen = _pill_gen
        prev_stop = _active_pill_stop
        prev_hwnd = _active_pill_hwnd
        stop_ev = threading.Event()
        _active_pill_stop = stop_ev
        if prev_stop is not None:
            prev_stop.set()
        if prev_hwnd:
            try:
                _user32.PostMessageW(prev_hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass

    hwnd = 0
    try:
        with _pill_lock:
            if my_gen != _pill_gen:
                return False
            hinst = _ensure_pill_class()

        rc_work = _RECT()
        if _user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rc_work), 0):
            x = rc_work.right - (PILL_WIDTH + PILL_MARGIN_RIGHT)
            y = rc_work.bottom - (PILL_HEIGHT + PILL_MARGIN_BOTTOM)
        else:
            x, y = 100, 100

        ex_style = (
            WS_EX_TOPMOST
            | WS_EX_TOOLWINDOW
            | WS_EX_NOACTIVATE
            | WS_EX_TRANSPARENT
            | WS_EX_LAYERED
        )
        hwnd = _user32.CreateWindowExW(
            ex_style,
            _PILL_CLASS_NAME,
            "",
            WS_POPUP,
            x,
            y,
            PILL_WIDTH,
            PILL_HEIGHT,
            None,
            None,
            hinst,
            None,
        )
        if not hwnd:
            return False

        with _pill_lock:
            if my_gen != _pill_gen:
                _user32.DestroyWindow(hwnd)
                return False
            _active_pill_hwnd = hwnd
            _paint_state[hwnd] = (safe_title, safe_body, norm_kind)

        _user32.SetLayeredWindowAttributes(hwnd, 0, 0, LWA_ALPHA)
        _user32.SetWindowPos(
            hwnd,
            HWND_TOPMOST,
            x,
            y,
            PILL_WIDTH,
            PILL_HEIGHT,
            SWP_NOACTIVATE | SWP_SHOWWINDOW,
        )
        _user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
        _user32.InvalidateRect(hwnd, None, True)
        _user32.UpdateWindow(hwnd)
        _pump_messages(hwnd)

        # Fade in: 0 -> 235
        fade_in_steps = 12
        for i in range(1, fade_in_steps + 1):
            if stop_ev.is_set() or my_gen != _pill_gen:
                return True
            alpha = int(round(PILL_MAX_ALPHA * (i / fade_in_steps)))
            _user32.SetLayeredWindowAttributes(hwnd, 0, alpha, LWA_ALPHA)
            _pump_messages(hwnd)
            if stop_ev.wait(0.015):
                return True

        # Hold
        hold_end = time.monotonic() + max(0.2, float(duration_s))
        while time.monotonic() < hold_end:
            if stop_ev.is_set() or my_gen != _pill_gen:
                return True
            _pump_messages(hwnd)
            if stop_ev.wait(0.05):
                return True

        # Fade out: 235 -> 0
        fade_out_steps = 14
        for i in range(fade_out_steps - 1, -1, -1):
            if stop_ev.is_set() or my_gen != _pill_gen:
                return True
            alpha = int(round(PILL_MAX_ALPHA * (i / fade_out_steps)))
            _user32.SetLayeredWindowAttributes(hwnd, 0, alpha, LWA_ALPHA)
            _pump_messages(hwnd)
            if stop_ev.wait(0.018):
                return True
        return True
    except Exception as exc:
        logger.debug("Corner pill failed: %s", exc)
        return False
    finally:
        if hwnd:
            try:
                _user32.DestroyWindow(hwnd)
            except Exception:
                pass
            _paint_state.pop(hwnd, None)
        with _pill_lock:
            if _active_pill_hwnd == hwnd:
                _active_pill_hwnd = 0
            if _active_pill_stop is stop_ev:
                _active_pill_stop = None


def _send_windows_toast_sync(title: str, body: str) -> int | None:
    """Fallback native Windows 11 WinRT toast notification when BRIDGE_NOTIFY=toast."""
    if os.name != "nt":
        return None
    safe_title = redact_secrets(str(title or "")).replace("\r", " ").replace("\n", " ").strip()[:80]
    safe_body = redact_secrets(str(body or "")).replace("\r", " ").replace("\n", " ").strip()[:160]
    if not safe_title and not safe_body:
        return None
    env = os.environ.copy()
    env["AGY_TOAST_TITLE"] = safe_title
    env["AGY_TOAST_BODY"] = safe_body
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-NonInteractive",
                "-WindowStyle",
                "Hidden",
                "-Command",
                TOAST_PS_SCRIPT,
            ],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=8,
            creationflags=creationflags,
            check=False,
        )
        return proc.returncode
    except Exception as exc:
        logger.debug("Windows toast failed: %s", exc)
        return None


def _post_webhook(url: str, title: str, body: str, kind: str) -> None:
    if not url or not url.startswith(("https://", "http://")):
        return
    payload = json.dumps(
        {
            "title": title,
            "body": body,
            "kind": kind,
            "source": "agy-bridge",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5):
            pass
    except Exception as exc:
        logger.debug("Webhook notification failed: %s", exc)


def _dispatch_notify(title: str, body: str, kind: str, mode: str) -> None:
    safe_title = redact_secrets(str(title or "")).replace("\r", " ").replace("\n", " ").strip()[:80]
    safe_body = redact_secrets(str(body or "")).replace("\r", " ").replace("\n", " ").strip()[:160]
    norm_kind = _normalize_kind(kind)
    if not safe_title and not safe_body:
        return

    webhook_url = os.environ.get("BRIDGE_WEBHOOK_URL", "").strip()
    if webhook_url:
        _post_webhook(webhook_url, safe_title, safe_body, norm_kind)

    if os.name != "nt" or mode == "off":
        return

    if is_fullscreen_game_active():
        logger.debug("Skipping local notification while fullscreen game is active.")
        return

    if mode == "toast":
        _send_windows_toast_sync(safe_title, safe_body)
        return

    if mode in ("chime", "pill+chime"):
        play_soft_chime(kind=norm_kind)
    if mode in ("pill", "pill+chime") and not is_antigravity_focused():
        show_corner_pill(safe_title, safe_body, kind=norm_kind)


def notify_event(title: str, body: str, kind: str = "done") -> None:
    """Fire-and-forget game-safe alert according to BRIDGE_NOTIFY (default: pill+chime)."""
    mode = _resolve_notify_mode()
    webhook_url = os.environ.get("BRIDGE_WEBHOOK_URL", "").strip()
    if mode == "off" and not webhook_url:
        return
    threading.Thread(
        target=_dispatch_notify,
        args=(title, body, kind, mode),
        daemon=True,
        name="agy-notify",
    ).start()
