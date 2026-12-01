from __future__ import annotations

import ctypes
import time
from ctypes import wintypes
from dataclasses import asdict, dataclass
from typing import Any

import numpy as np
import win32api
import win32con
import win32gui
import win32process
from PIL import Image


user32 = ctypes.windll.user32

user32.DrawTextW.argtypes = (
    wintypes.HDC,
    wintypes.LPCWSTR,
    ctypes.c_int,
    ctypes.POINTER(wintypes.RECT),
    wintypes.UINT,
)
user32.DrawTextW.restype = ctypes.c_int
user32.SetWindowTextW.argtypes = (wintypes.HWND, wintypes.LPCWSTR)
user32.SetWindowTextW.restype = wintypes.BOOL
user32.GetWindowTextLengthW.argtypes = (wintypes.HWND,)
user32.GetWindowTextLengthW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = (
    wintypes.HWND,
    wintypes.LPWSTR,
    ctypes.c_int,
)
user32.GetWindowTextW.restype = ctypes.c_int


class GuiThreadInfo(ctypes.Structure):
    _fields_ = (
        ("cbSize", wintypes.DWORD),
        ("flags", wintypes.DWORD),
        ("hwndActive", wintypes.HWND),
        ("hwndFocus", wintypes.HWND),
        ("hwndCapture", wintypes.HWND),
        ("hwndMenuOwner", wintypes.HWND),
        ("hwndMoveSize", wintypes.HWND),
        ("hwndCaret", wintypes.HWND),
        ("rcCaret", wintypes.RECT),
    )


user32.GetGUIThreadInfo.argtypes = (wintypes.DWORD, ctypes.POINTER(GuiThreadInfo))
user32.GetGUIThreadInfo.restype = wintypes.BOOL
user32.GetMessageW.argtypes = (
    ctypes.POINTER(wintypes.MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
)
user32.GetMessageW.restype = ctypes.c_int
user32.IsDialogMessageW.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.MSG))
user32.IsDialogMessageW.restype = wintypes.BOOL
user32.TranslateMessage.argtypes = (ctypes.POINTER(wintypes.MSG),)
user32.TranslateMessage.restype = wintypes.BOOL
user32.DispatchMessageW.argtypes = (ctypes.POINTER(wintypes.MSG),)
user32.DispatchMessageW.restype = ctypes.c_ssize_t

gdi32 = ctypes.windll.gdi32
gdi32.CreateFontW.argtypes = (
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
)
gdi32.CreateFontW.restype = wintypes.HFONT

GWL_EXSTYLE = -20
WM_DPICHANGED = 0x02E0
DEFAULT_GUI_FONT = 17
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_APPWINDOW = 0x00040000
SWP_FLAGS = (
    win32con.SWP_NOMOVE
    | win32con.SWP_NOSIZE
    | win32con.SWP_NOACTIVATE
    | win32con.SWP_FRAMECHANGED
)


@dataclass(frozen=True)
class WindowRef:
    hwnd: int
    title: str
    process_id: int

    @classmethod
    def foreground(cls) -> "WindowRef | None":
        hwnd = win32gui.GetForegroundWindow()
        return cls.from_hwnd(hwnd) if hwnd else None

    @classmethod
    def from_hwnd(cls, hwnd: int) -> "WindowRef":
        if not hwnd or not win32gui.IsWindow(hwnd):
            raise ValueError(f"Invalid window handle: {hwnd}")
        _, process_id = win32process.GetWindowThreadProcessId(hwnd)
        return cls(hwnd=hwnd, title=win32gui.GetWindowText(hwnd), process_id=process_id)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def set_process_dpi_awareness() -> bool:
    """Enable per-monitor v2 DPI before any HWND is created."""
    try:
        return bool(user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)))
    except (AttributeError, OSError):
        return False


def dpi_for_window(hwnd: int | None = None) -> int:
    try:
        if hwnd and hasattr(user32, "GetDpiForWindow"):
            dpi = int(user32.GetDpiForWindow(hwnd))
            if dpi:
                return dpi
        if hasattr(user32, "GetDpiForSystem"):
            dpi = int(user32.GetDpiForSystem())
            if dpi:
                return dpi
    except (AttributeError, OSError):
        pass
    return 96


def scale_for_dpi(value: int | float, dpi: int) -> int:
    return max(1, round(float(value) * max(1, int(dpi)) / 96.0))


def apply_rounded_window_region(
    hwnd: int,
    width: int,
    height: int,
    radius: int,
    *,
    left: int = 0,
    top: int = 0,
) -> bool:
    if not hwnd or not win32gui.IsWindow(hwnd):
        return False
    region = ctypes.windll.gdi32.CreateRoundRectRgn(
        int(left),
        int(top),
        int(left) + int(width) + 1,
        int(top) + int(height) + 1,
        max(2, int(radius) * 2),
        max(2, int(radius) * 2),
    )
    if not region:
        return False
    if user32.SetWindowRgn(hwnd, region, True):
        return True
    ctypes.windll.gdi32.DeleteObject(region)
    return False


def suggested_dpi_position(lparam: int) -> tuple[int, int] | None:
    if not lparam:
        return None

    class Rect(ctypes.Structure):
        _fields_ = (
            ("left", ctypes.c_long),
            ("top", ctypes.c_long),
            ("right", ctypes.c_long),
            ("bottom", ctypes.c_long),
        )

    rect = ctypes.cast(lparam, ctypes.POINTER(Rect)).contents
    return int(rect.left), int(rect.top)


def prepare_logical_hdc(
    hdc: int,
    logical_width: int,
    logical_height: int,
    physical_width: int,
    physical_height: int,
) -> None:
    gdi32.SetMapMode(hdc, 8)  # MM_ANISOTROPIC
    gdi32.SetWindowExtEx(hdc, int(logical_width), int(logical_height), None)
    gdi32.SetViewportExtEx(hdc, int(physical_width), int(physical_height), None)
    win32gui.SelectObject(hdc, win32gui.GetStockObject(DEFAULT_GUI_FONT))


def draw_text_w(
    hdc: int,
    text: str,
    rect: tuple[int, int, int, int],
    flags: int,
) -> int:
    """Draw Unicode text without depending on the active Windows code page."""
    bounds = wintypes.RECT(*(int(value) for value in rect))
    return int(user32.DrawTextW(hdc, str(text), -1, ctypes.byref(bounds), int(flags)))


def set_window_text_w(hwnd: int, text: str) -> bool:
    """Set control text through the Unicode Win32 API."""
    return bool(user32.SetWindowTextW(int(hwnd), str(text)))


def apply_default_gui_font(hwnd: int, redraw: bool = True) -> None:
    """Use the current Windows UI font for a native child control."""
    win32gui.SendMessage(
        int(hwnd),
        win32con.WM_SETFONT,
        win32gui.GetStockObject(DEFAULT_GUI_FONT),
        int(bool(redraw)),
    )


def create_ui_font(dpi: int, point_size: int = 9) -> int:
    """Create a DPI-specific native child-control font."""
    height = -max(1, round(int(point_size) * max(1, int(dpi)) / 72))
    font = gdi32.CreateFontW(
        height,
        0,
        0,
        0,
        400,
        0,
        0,
        0,
        1,
        0,
        0,
        5,
        0,
        "Microsoft YaHei UI",
    )
    return ctypes.c_ssize_t(font).value if font else 0


def apply_ui_font(hwnd: int, font: int, redraw: bool = True) -> None:
    if hwnd and font:
        win32gui.SendMessage(
            int(hwnd), win32con.WM_SETFONT, int(font), int(bool(redraw))
        )


def pump_messages(hwnd: int, *, dialog_navigation: bool = False) -> None:
    """Dispatch a native window loop, optionally enabling dialog Tab navigation."""
    message = wintypes.MSG()
    while True:
        result = int(user32.GetMessageW(ctypes.byref(message), 0, 0, 0))
        if result == 0:
            return
        if result < 0:
            raise ctypes.WinError()
        escape = (
            message.message == win32con.WM_KEYDOWN
            and message.wParam == win32con.VK_ESCAPE
        )
        if (
            dialog_navigation
            and not escape
            and user32.IsDialogMessageW(hwnd, ctypes.byref(message))
        ):
            continue
        user32.TranslateMessage(ctypes.byref(message))
        user32.DispatchMessageW(ctypes.byref(message))


def get_window_text_w(hwnd: int) -> str:
    """Read control text through the Unicode Win32 API."""
    length = max(0, int(user32.GetWindowTextLengthW(int(hwnd))))
    buffer = ctypes.create_unicode_buffer(length + 1)
    user32.GetWindowTextW(int(hwnd), buffer, len(buffer))
    return buffer.value


def hwnd_from_pywebview(window: Any) -> int:
    native = getattr(window, "native", None)
    if native is None:
        raise RuntimeError("pywebview native window has not been created")
    return int(native.Handle.ToInt64())


def apply_overlay_style(hwnd: int) -> int:
    """Make an overlay topmost, taskbar-free, and non-activating."""
    style = win32gui.GetWindowLong(hwnd, GWL_EXSTYLE)
    style = (style | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
    win32gui.SetWindowLong(hwnd, GWL_EXSTYLE, style)
    win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, SWP_FLAGS)
    return win32gui.GetWindowLong(hwnd, GWL_EXSTYLE)


def set_overlay_interactive(hwnd: int, interactive: bool) -> int:
    """Allow a completed text overlay to activate on click, or restore no-activate mode."""
    style = win32gui.GetWindowLong(hwnd, GWL_EXSTYLE)
    if interactive:
        style &= ~WS_EX_NOACTIVATE
    else:
        style |= WS_EX_NOACTIVATE
    win32gui.SetWindowLong(hwnd, GWL_EXSTYLE, style)
    win32gui.SetWindowPos(hwnd, win32con.HWND_TOPMOST, 0, 0, 0, 0, SWP_FLAGS)
    return win32gui.GetWindowLong(hwnd, GWL_EXSTYLE)


def overlay_style_state(hwnd: int) -> dict[str, int | bool]:
    style = win32gui.GetWindowLong(hwnd, GWL_EXSTYLE)
    return {
        "style": style,
        "no_activate": bool(style & WS_EX_NOACTIVATE),
        "tool_window": bool(style & WS_EX_TOOLWINDOW),
        "app_window": bool(style & WS_EX_APPWINDOW),
        "topmost": bool(style & win32con.WS_EX_TOPMOST),
    }


def focused_window_for(hwnd: int) -> int | None:
    """Return the focused descendant remembered by a top-level window thread."""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return None
    thread_id, _ = win32process.GetWindowThreadProcessId(hwnd)
    info = GuiThreadInfo()
    info.cbSize = ctypes.sizeof(info)
    if not user32.GetGUIThreadInfo(thread_id, ctypes.byref(info)):
        return None
    focused = int(info.hwndFocus or 0)
    if not focused or not win32gui.IsWindow(focused):
        return None
    if focused != hwnd and not win32gui.IsChild(hwnd, focused):
        return None
    return focused


def activate_window(
    hwnd: int,
    timeout: float = 2.0,
    *,
    focus_hwnd: int | None = None,
) -> bool:
    """Restore and activate a remembered target HWND."""
    if not hwnd or not win32gui.IsWindow(hwnd):
        return False

    if win32gui.IsIconic(hwnd):
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)

    foreground = win32gui.GetForegroundWindow()
    current_thread = win32api.GetCurrentThreadId()
    target_thread, _ = win32process.GetWindowThreadProcessId(hwnd)
    focus_thread = 0
    if focus_hwnd and win32gui.IsWindow(focus_hwnd):
        if focus_hwnd == hwnd or win32gui.IsChild(hwnd, focus_hwnd):
            focus_thread, _ = win32process.GetWindowThreadProcessId(focus_hwnd)
        else:
            focus_hwnd = None
    foreground_thread = 0
    attached: set[int] = set()

    try:
        if foreground:
            foreground_thread, _ = win32process.GetWindowThreadProcessId(foreground)
        for thread_id in {target_thread, foreground_thread, focus_thread} - {
            0,
            current_thread,
        }:
            if user32.AttachThreadInput(current_thread, thread_id, True):
                attached.add(thread_id)
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
        if focus_hwnd:
            win32gui.SetFocus(focus_hwnd)
    except win32gui.error:
        return False
    finally:
        for thread_id in attached:
            user32.AttachThreadInput(current_thread, thread_id, False)

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        foreground_ok = win32gui.GetForegroundWindow() == hwnd
        focus_ok = not focus_hwnd or focused_window_for(hwnd) == focus_hwnd
        if foreground_ok and focus_ok:
            return True
        time.sleep(0.02)
    return False


def show_window_no_activate(
    hwnd: int,
    *,
    x: int | None = None,
    y: int | None = None,
    width: int | None = None,
    height: int | None = None,
) -> None:
    """Show an already-created HWND without changing the foreground window."""
    apply_overlay_style(hwnd)
    win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
    flags = win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW
    if None in (x, y, width, height):
        flags |= win32con.SWP_NOMOVE | win32con.SWP_NOSIZE
        x = y = width = height = 0
    win32gui.SetWindowPos(
        hwnd,
        win32con.HWND_TOPMOST,
        int(x),
        int(y),
        int(width),
        int(height),
        flags,
    )


def find_top_window_for_pid(process_id: int, timeout: float = 5.0) -> int | None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        matches: list[int] = []

        def callback(hwnd: int, _: object) -> bool:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
            if pid == process_id and win32gui.IsWindowVisible(hwnd):
                matches.append(hwnd)
            return True

        win32gui.EnumWindows(callback, None)
        if matches:
            return matches[0]
        time.sleep(0.05)
    return None


def find_window_matching(query: str, *, exclude_process_id: int | None = None) -> WindowRef | None:
    query_folded = query.casefold()
    matches: list[WindowRef] = []

    def callback(hwnd: int, _: object) -> bool:
        if not win32gui.IsWindowVisible(hwnd) or win32gui.IsIconic(hwnd):
            return True
        title = win32gui.GetWindowText(hwnd).strip()
        if not title or query_folded not in title.casefold():
            return True
        ref = WindowRef.from_hwnd(hwnd)
        if exclude_process_id is None or ref.process_id != exclude_process_id:
            matches.append(ref)
        return True

    win32gui.EnumWindows(callback, None)
    return matches[0] if matches else None


def window_rect(hwnd: int) -> tuple[int, int, int, int]:
    if not hwnd or not win32gui.IsWindow(hwnd):
        raise ValueError(f"Invalid window handle: {hwnd}")
    return tuple(win32gui.GetWindowRect(hwnd))


def monitor_inventory() -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for handle, _dc, rect in win32api.EnumDisplayMonitors():
        info = win32api.GetMonitorInfo(handle)
        result.append(
            {
                "monitor": tuple(rect),
                "work": tuple(info["Work"]),
                "primary": bool(info["Flags"] & win32con.MONITORINFOF_PRIMARY),
                "device": info["Device"],
            }
        )
    return result


# --- Per-pixel-alpha layered window compositing -------------------------------
#
# UpdateLayeredWindow blits a premultiplied 32-bit ARGB bitmap straight to the
# screen with per-pixel alpha. Unlike SetLayeredWindowAttributes(LWA_COLORKEY)
# plus SetWindowRgn, the silhouette and every internal edge keep their alpha, so
# anti-aliased artwork rendered by PIL stays smooth instead of being clipped to a
# 1-bit mask. Surfaces built here supply that artwork.

ULW_ALPHA = 0x00000002
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01


class _BlendFunction(ctypes.Structure):
    _fields_ = (
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    )


class _BitmapInfoHeader(ctypes.Structure):
    _fields_ = (
        ("biSize", wintypes.DWORD),
        ("biWidth", ctypes.c_long),
        ("biHeight", ctypes.c_long),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", ctypes.c_long),
        ("biYPelsPerMeter", ctypes.c_long),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    )


gdi32.CreateDIBSection.argtypes = (
    wintypes.HDC,
    ctypes.c_void_p,
    wintypes.UINT,
    ctypes.POINTER(ctypes.c_void_p),
    wintypes.HANDLE,
    wintypes.DWORD,
)
gdi32.CreateDIBSection.restype = wintypes.HBITMAP
user32.UpdateLayeredWindow.argtypes = (
    wintypes.HWND,
    wintypes.HDC,
    ctypes.c_void_p,
    ctypes.c_void_p,
    wintypes.HDC,
    ctypes.c_void_p,
    wintypes.DWORD,
    ctypes.c_void_p,
    wintypes.DWORD,
)
user32.UpdateLayeredWindow.restype = wintypes.BOOL


def _premultiplied_bgra(image: "Image.Image") -> tuple[np.ndarray, int, int]:
    """Convert a PIL RGBA image to a top-down premultiplied BGRA byte buffer."""
    if image.mode != "RGBA":
        image = image.convert("RGBA")
    width, height = image.size
    rgba = np.frombuffer(image.tobytes(), dtype=np.uint8).reshape(height, width, 4)
    alpha = rgba[:, :, 3:4].astype(np.uint16)
    # Premultiply colour by alpha; UpdateLayeredWindow expects premultiplied ARGB.
    premultiplied = (rgba[:, :, :3].astype(np.uint16) * alpha // 255).astype(np.uint8)
    bgra = np.empty((height, width, 4), dtype=np.uint8)
    bgra[:, :, 0] = premultiplied[:, :, 2]  # B
    bgra[:, :, 1] = premultiplied[:, :, 1]  # G
    bgra[:, :, 2] = premultiplied[:, :, 0]  # R
    bgra[:, :, 3] = rgba[:, :, 3]  # A (unpremultiplied)
    return np.ascontiguousarray(bgra), width, height


class LayeredWindowSurface:
    """Owns the GDI resources needed to push ARGB frames via UpdateLayeredWindow.

    The DIB section is recreated only when the frame size changes, so repeated
    pushes during animation reuse the same memory DC and bitmap.
    """

    def __init__(self) -> None:
        self._screen_dc = 0
        self._mem_dc = 0
        self._bitmap = 0
        self._old_bitmap = 0
        self._bits = None
        self._size: tuple[int, int] = (0, 0)

    def _ensure_bitmap(self, width: int, height: int) -> None:
        if self._size == (width, height) and self._bitmap:
            return
        self._release_bitmap()
        if not self._screen_dc:
            self._screen_dc = win32gui.GetDC(0)
        self._mem_dc = win32gui.CreateCompatibleDC(self._screen_dc)
        header = _BitmapInfoHeader()
        header.biSize = ctypes.sizeof(_BitmapInfoHeader)
        header.biWidth = width
        header.biHeight = -height  # negative = top-down DIB
        header.biPlanes = 1
        header.biBitCount = 32
        header.biCompression = 0  # BI_RGB
        bits_ptr = ctypes.c_void_p()
        self._bitmap = gdi32.CreateDIBSection(
            self._mem_dc,
            ctypes.byref(header),
            0,  # DIB_RGB_COLORS
            ctypes.byref(bits_ptr),
            None,
            0,
        )
        if not self._bitmap:
            raise ctypes.WinError()
        self._bits = bits_ptr
        self._old_bitmap = win32gui.SelectObject(self._mem_dc, self._bitmap)
        self._size = (width, height)

    def _release_bitmap(self) -> None:
        if self._mem_dc:
            if self._old_bitmap:
                win32gui.SelectObject(self._mem_dc, self._old_bitmap)
                self._old_bitmap = 0
            win32gui.DeleteDC(self._mem_dc)
            self._mem_dc = 0
        if self._bitmap:
            win32gui.DeleteObject(self._bitmap)
            self._bitmap = 0
        self._bits = None
        self._size = (0, 0)

    def update(self, hwnd: int, image: "Image.Image") -> None:
        """Blit an RGBA image to a WS_EX_LAYERED window at its current position."""
        if not hwnd or not win32gui.IsWindow(hwnd):
            return
        buffer, width, height = _premultiplied_bgra(image)
        self._ensure_bitmap(width, height)
        ctypes.memmove(
            self._bits, buffer.ctypes.data, width * height * 4
        )
        left, top, _right, _bottom = win32gui.GetWindowRect(hwnd)
        size = wintypes.SIZE(width, height)
        source = wintypes.POINT(0, 0)
        dest = wintypes.POINT(left, top)
        blend = _BlendFunction(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
        user32.UpdateLayeredWindow(
            hwnd,
            self._screen_dc,
            ctypes.byref(dest),
            ctypes.byref(size),
            self._mem_dc,
            ctypes.byref(source),
            0,
            ctypes.byref(blend),
            ULW_ALPHA,
        )

    def release(self) -> None:
        self._release_bitmap()
        if self._screen_dc:
            win32gui.ReleaseDC(0, self._screen_dc)
            self._screen_dc = 0
