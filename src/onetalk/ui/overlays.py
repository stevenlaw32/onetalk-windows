from __future__ import annotations

import ctypes
import math
import os
import threading
import uuid
from collections.abc import Callable
from ctypes import wintypes

import win32api
import win32con
import win32gui
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageWin

from onetalk.platform_win.windowing import (
    WM_DPICHANGED,
    LayeredWindowSurface,
    apply_ui_font,
    apply_rounded_window_region,
    create_ui_font,
    dpi_for_window,
    draw_text_w,
    get_window_text_w,
    prepare_logical_hdc,
    pump_messages,
    scale_for_dpi,
    set_window_text_w,
    set_overlay_interactive,
    suggested_dpi_position,
)


# Render ARGB overlays at SS x resolution then downsample with LANCZOS so every
# edge is anti-aliased.
SS = 4
WM_ARGB_REPAINT = win32con.WM_APP + 120
_FONT_CACHE: dict[int, "ImageFont.FreeTypeFont"] = {}


def _rgba(red: int, green: int, blue: int, alpha: int = 255) -> tuple[int, int, int, int]:
    return (int(red), int(green), int(blue), int(alpha))


def _rgb_tuple(colorref: int) -> tuple[int, int, int]:
    """Decode a Win32 COLORREF (0x00BBGGRR) into an (R, G, B) tuple."""
    return (colorref & 0xFF, (colorref >> 8) & 0xFF, (colorref >> 16) & 0xFF)


def _pil_font(pixel_size: int) -> "ImageFont.FreeTypeFont":
    pixel_size = max(1, int(pixel_size))
    font = _FONT_CACHE.get(pixel_size)
    if font is None:
        try:
            font = ImageFont.truetype("msyh.ttc", pixel_size)
        except OSError:
            font = ImageFont.load_default()
        _FONT_CACHE[pixel_size] = font
    return font


def _truncate_to_width(
    draw: "ImageDraw.ImageDraw",
    text: str,
    font: "ImageFont.FreeTypeFont",
    max_width: float,
) -> str:
    if not text:
        return text
    if draw.textlength(text, font=font) <= max_width:
        return text
    ellipsis = "…"
    while text and draw.textlength(text + ellipsis, font=font) > max_width:
        text = text[:-1]
    return (text + ellipsis) if text else ellipsis


def _blit_aa_round_rect(
    hdc: int,
    rect: tuple[int, int, int, int],
    radius: int,
    fill: tuple[int, int, int],
    border: tuple[int, int, int],
    border_width: int,
    backdrop: tuple[int, int, int],
) -> None:
    """Draw an anti-aliased rounded rect onto a GDI DC over a solid backdrop.

    Child controls sit on an opaque parent surface, so ULW is unavailable here.
    Instead we render at SS x with PIL, flatten onto the known backdrop colour,
    and blit the RGB result — giving smooth corners without per-pixel alpha.
    """
    left, top, right, bottom = rect
    width = max(1, right - left)
    height = max(1, bottom - top)
    canvas = Image.new("RGBA", (width * SS, height * SS), _rgba(*backdrop, 255))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle(
        (0, 0, width * SS - 1, height * SS - 1),
        radius=max(1, radius) * SS,
        fill=_rgba(*fill),
        outline=_rgba(*border),
        width=max(1, border_width * SS),
    )
    flattened = canvas.resize((width, height), Image.Resampling.LANCZOS).convert("RGB")
    ImageWin.Dib(flattened).draw(hdc, (left, top, right, bottom))


def _draw_text_centered(
    draw: "ImageDraw.ImageDraw",
    text: str,
    box: tuple[float, float, float, float],
    font: "ImageFont.FreeTypeFont",
    color: tuple[int, int, int, int],
    *,
    align: str = "center",
) -> None:
    if not text:
        return
    left, top, right, bottom = box
    anchor_x = {"center": (left + right) / 2, "left": left, "right": right}[align]
    text_anchor = {"center": "mm", "left": "lm", "right": "rm"}[align]
    draw.text(
        (anchor_x, (top + bottom) / 2),
        text,
        font=font,
        fill=color,
        anchor=text_anchor,
    )


WM_TEXT_RESET = win32con.WM_APP + 101
WM_TEXT_UPDATE = win32con.WM_APP + 102
WM_TEXT_FINAL = win32con.WM_APP + 103
WM_TEXT_SHOW = win32con.WM_APP + 104
WM_TEXT_HIDE = win32con.WM_APP + 105
WM_TEXT_RESIZE = win32con.WM_APP + 106
WM_TEXT_STATUS = win32con.WM_APP + 107
WM_TEXT_CORRECTIONS = win32con.WM_APP + 108

WM_DRAWITEM = 0x002B
WM_CTLCOLOREDIT = 0x0133
WM_CTLCOLORBTN = 0x0135
WM_CTLCOLORSTATIC = 0x0138
EM_SETMARGINS = 0x00D3
EM_SETCUEBANNER = 0x1501
EC_LEFTMARGIN = 0x0001
EC_RIGHTMARGIN = 0x0002
ODS_SELECTED = 0x0001
ODS_DISABLED = 0x0004
ODS_FOCUS = 0x0010
ODS_HOTLIGHT = 0x0040


class DRAWITEMSTRUCT(ctypes.Structure):
    _fields_ = (
        ("CtlType", wintypes.UINT),
        ("CtlID", wintypes.UINT),
        ("itemID", wintypes.UINT),
        ("itemAction", wintypes.UINT),
        ("itemState", wintypes.UINT),
        ("hwndItem", wintypes.HWND),
        ("hDC", wintypes.HDC),
        ("rcItem", wintypes.RECT),
        ("itemData", wintypes.WPARAM),
    )


_send_message_w = ctypes.WINFUNCTYPE(
    wintypes.LPARAM,
    wintypes.HWND,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
)(("SendMessageW", ctypes.windll.user32))


def _color(red: int, green: int, blue: int) -> int:
    return win32api.RGB(red, green, blue)


_TRANSPARENT_KEY_RGB = (1, 2, 3)
_TRANSPARENT_KEY = _color(*_TRANSPARENT_KEY_RGB)


def _fill_rect(hdc: int, rect: tuple[int, int, int, int], color: int) -> None:
    brush = win32gui.CreateSolidBrush(color)
    try:
        win32gui.FillRect(hdc, rect, brush)
    finally:
        win32gui.DeleteObject(brush)


def _draw_filled_round_rect(
    hdc: int,
    rect: tuple[int, int, int, int],
    diameter: int,
    color: int,
) -> None:
    brush = None
    pen = None
    old_brush = None
    old_pen = None
    try:
        brush = win32gui.CreateSolidBrush(color)
        pen = win32gui.CreatePen(win32con.PS_SOLID, 1, color)
        old_brush = win32gui.SelectObject(hdc, brush)
        old_pen = win32gui.SelectObject(hdc, pen)
        win32gui.RoundRect(hdc, *rect, diameter, diameter)
    finally:
        if old_pen is not None:
            win32gui.SelectObject(hdc, old_pen)
        if old_brush is not None:
            win32gui.SelectObject(hdc, old_brush)
        if pen is not None:
            win32gui.DeleteObject(pen)
        if brush is not None:
            win32gui.DeleteObject(brush)


def _draw_round_rect(
    hdc: int,
    rect: tuple[int, int, int, int],
    diameter: int,
    fill_color: int,
    border_color: int,
    border_width: int = 1,
) -> None:
    brush = None
    pen = None
    old_brush = None
    old_pen = None
    try:
        brush = win32gui.CreateSolidBrush(fill_color)
        pen = win32gui.CreatePen(win32con.PS_SOLID, max(1, border_width), border_color)
        old_brush = win32gui.SelectObject(hdc, brush)
        old_pen = win32gui.SelectObject(hdc, pen)
        win32gui.RoundRect(hdc, *rect, diameter, diameter)
    finally:
        if old_pen is not None:
            win32gui.SelectObject(hdc, old_pen)
        if old_brush is not None:
            win32gui.SelectObject(hdc, old_brush)
        if pen is not None:
            win32gui.DeleteObject(pen)
        if brush is not None:
            win32gui.DeleteObject(brush)


def _draw_filled_ellipse(
    hdc: int,
    rect: tuple[int, int, int, int],
    color: int,
) -> None:
    brush = None
    pen = None
    old_brush = None
    old_pen = None
    try:
        brush = win32gui.CreateSolidBrush(color)
        pen = win32gui.CreatePen(win32con.PS_SOLID, 1, color)
        old_brush = win32gui.SelectObject(hdc, brush)
        old_pen = win32gui.SelectObject(hdc, pen)
        win32gui.Ellipse(hdc, *rect)
    finally:
        if old_pen is not None:
            win32gui.SelectObject(hdc, old_pen)
        if old_brush is not None:
            win32gui.SelectObject(hdc, old_brush)
        if pen is not None:
            win32gui.DeleteObject(pen)
        if brush is not None:
            win32gui.DeleteObject(brush)


class NativePopup:
    width = 280
    height = 72
    corner_radius = 12

    def __init__(self, title: str) -> None:
        self.title = title
        self._logical_width = type(self).width
        self._logical_height = type(self).height
        self._base_logical_height = self._logical_height
        self._dpi = dpi_for_window()
        self.width = scale_for_dpi(self._logical_width, self._dpi)
        self.height = scale_for_dpi(self._logical_height, self._dpi)
        self._status = ""
        self._font = 0
        self._hwnd_value = 0
        self._surface = LayeredWindowSurface() if self._use_layered_argb() else None
        self._ready = threading.Event()
        self._class_name = f"{title.replace(' ', '')}_{os.getpid()}_{uuid.uuid4().hex}"
        self._thread = threading.Thread(
            target=self._run,
            name=self._class_name[:40],
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(10):
            raise TimeoutError(f"Native overlay did not initialize: {title}")

    @property
    def ready(self) -> bool:
        return bool(self._hwnd_value and win32gui.IsWindow(self._hwnd_value))

    def _hwnd(self, timeout: float = 10.0) -> int:
        if not self._ready.wait(timeout) or not self.ready:
            raise TimeoutError(f"Native overlay unavailable: {self.title}")
        return self._hwnd_value

    def _run(self) -> None:
        window_class = win32gui.WNDCLASS()
        window_class.hInstance = win32api.GetModuleHandle(None)
        window_class.lpszClassName = self._class_name
        window_class.lpfnWndProc = self._wndproc
        window_class.hCursor = win32gui.LoadCursor(0, win32con.IDC_ARROW)
        window_class.hbrBackground = win32gui.GetStockObject(win32con.WHITE_BRUSH)
        atom = win32gui.RegisterClass(window_class)
        try:
            self._hwnd_value = win32gui.CreateWindowEx(
                win32con.WS_EX_TOPMOST
                | win32con.WS_EX_TOOLWINDOW
                | win32con.WS_EX_NOACTIVATE
                | win32con.WS_EX_LAYERED,
                atom,
                self.title,
                win32con.WS_POPUP,
                -10000,
                -10000,
                self.width,
                self.height,
                0,
                0,
                window_class.hInstance,
                None,
            )
            argb = self._use_layered_argb()
            if not argb:
                # Colour-key path: a chroma key + 1-bit window region carve out
                # the rounded silhouette (aliased). ARGB overlays skip both and
                # let per-pixel alpha do it smoothly.
                win32gui.SetLayeredWindowAttributes(
                    self._hwnd_value,
                    _TRANSPARENT_KEY,
                    255,
                    win32con.LWA_COLORKEY | win32con.LWA_ALPHA,
                )
            self._dpi = dpi_for_window(self._hwnd_value)
            self.width = scale_for_dpi(self._logical_width, self._dpi)
            self.height = scale_for_dpi(self._logical_height, self._dpi)
            if not argb:
                self._apply_shape()
            self._replace_font()
            self._after_create()
            if argb:
                self._push()
            self._ready.set()
            pump_messages(
                self._hwnd_value,
                dialog_navigation=self._dialog_navigation(),
            )
        finally:
            self._ready.set()
            try:
                win32gui.UnregisterClass(self._class_name, window_class.hInstance)
            except win32gui.error:
                pass

    def _after_create(self) -> None:
        pass

    def _dialog_navigation(self) -> bool:
        return False

    def _use_layered_argb(self) -> bool:
        """Subclasses without child HWNDs override this to render via ARGB.

        UpdateLayeredWindow does not composite child windows, so overlays that
        host EDIT/BUTTON controls must stay on the colour-key GDI path.
        """
        return False

    def _render_argb(self) -> "Image.Image":
        """Return the full-window RGBA frame. Only called in ARGB mode."""
        raise NotImplementedError

    def _push(self) -> None:
        if self._surface is not None and self.ready:
            self._surface.update(self._hwnd_value, self._render_argb())

    def _request_repaint(self) -> None:
        if self.ready:
            win32gui.PostMessage(self._hwnd_value, WM_ARGB_REPAINT, 0, 0)

    def _render_scale(self) -> float:
        """Supersampled canvas units per logical (96-DPI) unit."""
        return self.width * SS / self._logical_width

    def _s(self, value: int | float) -> int:
        return scale_for_dpi(value, self._dpi)

    def _apply_shape(self, height: int | None = None) -> None:
        actual_height = height or self.height
        apply_rounded_window_region(
            self._hwnd_value,
            max(1, self.width - 2 * self._s(4)),
            max(1, actual_height - 2 * self._s(4)),
            self._s(self.corner_radius + 4),
            left=self._s(4),
            top=self._s(4),
        )

    def _prepare_hdc(self, hdc: int) -> None:
        prepare_logical_hdc(
            hdc,
            self._logical_width,
            self._logical_height,
            self.width,
            self.height,
        )

    def _clear_surface(self, hdc: int) -> None:
        _fill_rect(
            hdc,
            (0, 0, self._logical_width, self._logical_height),
            _TRANSPARENT_KEY,
        )

    def _replace_font(self, point_size: int = 9) -> None:
        # Parent surfaces draw in 96-DPI logical coordinates and are scaled by
        # prepare_logical_hdc(). Scaling the HFONT here would apply DPI twice.
        new_font = create_ui_font(96, point_size=point_size)
        if not new_font:
            return
        old_font = self._font
        self._font = new_font
        if old_font:
            win32gui.DeleteObject(old_font)

    def _on_dpi_changed(self) -> None:
        self._replace_font()

    def _work_area(self) -> tuple[int, int, int, int]:
        foreground = win32gui.GetForegroundWindow()
        if foreground:
            monitor = win32api.MonitorFromWindow(foreground, win32con.MONITOR_DEFAULTTONEAREST)
        else:
            monitor = win32api.MonitorFromPoint(
                win32gui.GetCursorPos(), win32con.MONITOR_DEFAULTTONEAREST
            )
        return tuple(win32api.GetMonitorInfo(monitor)["Work"])

    def position(self) -> tuple[int, int]:
        left, top, right, bottom = self._work_area()
        return left + (right - left - self.width) // 2, bottom - self.height - self._s(56)

    def _draw_surface(self, hdc: int, title: str = "OneTalk") -> None:
        _draw_filled_round_rect(
            hdc,
            (5, 7, self._logical_width - 5, self._logical_height - 3),
            36,
            _color(218, 218, 223),
        )
        _draw_filled_round_rect(
            hdc,
            (8, 8, self._logical_width - 8, self._logical_height - 8),
            32,
            _color(255, 255, 255),
        )
        win32gui.SetBkMode(hdc, win32con.TRANSPARENT)
        win32gui.SetTextColor(hdc, _color(90, 90, 95))
        if title:
            draw_text_w(
                hdc,
                title,
                (18, 14, self._logical_width - 18, 34),
                win32con.DT_LEFT | win32con.DT_SINGLELINE,
            )

    def _paint(self, hwnd: int) -> None:
        hdc, paint = win32gui.BeginPaint(hwnd)
        old_font = None
        try:
            self._prepare_hdc(hdc)
            self._clear_surface(hdc)
            if self._font:
                old_font = win32gui.SelectObject(hdc, self._font)
            self._draw_surface(hdc)
            win32gui.SetTextColor(hdc, _color(29, 29, 31))
            draw_text_w(
                hdc,
                self._status or "正在聆听...",
                (14, 32, self._logical_width - 14, self._logical_height - 8),
                win32con.DT_LEFT | win32con.DT_VCENTER,
            )
        finally:
            if old_font is not None:
                win32gui.SelectObject(hdc, old_font)
            win32gui.EndPaint(hwnd, paint)

    def _wndproc(self, hwnd, message, wparam, lparam):
        if message == WM_ARGB_REPAINT:
            self._push()
            return 0
        if message == win32con.WM_PAINT:
            if self._surface is not None:
                # Validate the update region, then repaint via UpdateLayeredWindow.
                _hdc, paint = win32gui.BeginPaint(hwnd)
                win32gui.EndPaint(hwnd, paint)
                self._push()
                return 0
            self._paint(hwnd)
            return 0
        if message == win32con.WM_ERASEBKGND:
            return 1
        if message == WM_DPICHANGED:
            new_dpi = win32api.HIWORD(wparam) or win32api.LOWORD(wparam) or 96
            position = suggested_dpi_position(lparam)
            self._dpi = new_dpi
            self.width = scale_for_dpi(self._logical_width, self._dpi)
            self.height = scale_for_dpi(self._logical_height, self._dpi)
            left, top = position or self.position()
            win32gui.SetWindowPos(
                hwnd,
                win32con.HWND_TOPMOST,
                left,
                top,
                self.width,
                self.height,
                win32con.SWP_NOACTIVATE,
            )
            if self._surface is None:
                self._apply_shape()
            self._on_dpi_changed()
            if self._surface is not None:
                self._push()
            else:
                win32gui.InvalidateRect(hwnd, None, True)
            return 0
        if message == win32con.WM_KEYDOWN and wparam == win32con.VK_ESCAPE:
            self._escape()
            return 0
        if message == win32con.WM_CLOSE:
            win32gui.DestroyWindow(hwnd)
            return 0
        if message == win32con.WM_DESTROY:
            self._hwnd_value = 0
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    def set_status(self, text: str) -> None:
        self._status = str(text or "")
        if self.ready:
            win32gui.InvalidateRect(self._hwnd_value, None, False)

    def reset(self) -> None:
        self._status = ""
        if self.ready:
            win32gui.InvalidateRect(self._hwnd_value, None, False)

    def _escape(self) -> None:
        self.hide()

    def show(self) -> None:
        self.reset()
        hwnd = self._hwnd()
        x, y = self.position()
        monitor = win32api.MonitorFromPoint((x, y), win32con.MONITOR_DEFAULTTONEAREST)
        left, top, right, bottom = win32api.GetMonitorInfo(monitor)["Work"]
        x = min(max(x, left), right - self.width)
        y = min(max(y, top), bottom - self.height)
        win32gui.SetWindowPos(
            hwnd,
            win32con.HWND_TOPMOST,
            x,
            y,
            self.width,
            self.height,
            win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW,
        )

    def hide(self) -> None:
        if self.ready:
            win32gui.ShowWindow(self._hwnd_value, win32con.SW_HIDE)

    def destroy(self) -> None:
        if self.ready:
            win32gui.PostMessage(self._hwnd_value, win32con.WM_CLOSE, 0, 0)
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)
        if self._font:
            win32gui.DeleteObject(self._font)
            self._font = 0
        if self._surface is not None:
            self._surface.release()


class NativeVoicePrompt(NativePopup):
    width = 296
    height = 72
    corner_radius = 28
    wave_bar_count = 18
    wave_origin_x = 76
    wave_step = 5
    status_rect = (168, 18, 242, 62)

    def __init__(
        self,
        on_cancel: Callable[[], object] | None = None,
        on_confirm: Callable[[], object] | None = None,
    ) -> None:
        self._level = 0.0
        self._phase = 0
        self._on_cancel = on_cancel
        self._on_confirm = on_confirm
        super().__init__("OneTalk Voice Prompt")

    def _use_layered_argb(self) -> bool:
        return True

    def _after_create(self) -> None:
        ctypes.windll.user32.SetTimer(self._hwnd_value, 3, 80, None)

    def set_level(self, rms: float) -> None:
        self._level = max(0.0, min(float(rms), 1.0))
        self._request_repaint()

    def reset(self) -> None:
        super().reset()
        self._level = 0.0

    def _escape(self) -> None:
        if self._on_cancel:
            threading.Thread(target=self._on_cancel, daemon=True).start()
        else:
            self.hide()

    def _render_argb(self) -> "Image.Image":
        scale = self._render_scale()

        def s(value: float) -> float:
            return value * scale

        canvas = Image.new(
            "RGBA", (self.width * SS, self.height * SS), _rgba(0, 0, 0, 0)
        )

        # Soft shadow beneath the pill so it lifts off whatever is behind it.
        shadow = Image.new("RGBA", canvas.size, _rgba(0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle(
            (s(12), s(18), s(284), s(69)), radius=s(26), fill=_rgba(0, 0, 0, 90)
        )
        canvas.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(s(3.0))))

        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle(
            (s(12), s(16), s(284), s(64)), radius=s(24), fill=_rgba(28, 28, 32, 250)
        )

        status = self._status or "录音中"
        terminal_error = "失败" in status or "错误" in status or "不可用" in status
        empty = status == "未检测到语音"
        busy = status in {"识别中", "整理中"}
        dot_color = (
            (255, 69, 58)
            if terminal_error or status == "录音中"
            else (120, 120, 126)
        )
        if status == "录音中":
            pulse = s(2 + 2.2 * (1 + math.sin(self._phase / 3.0)))
            draw.ellipse(
                (s(62) - pulse, s(40) - pulse, s(63) + pulse, s(41) + pulse),
                fill=_rgba(255, 69, 58, 70),
            )
        draw.ellipse((s(58), s(35), s(67), s(44)), fill=_rgba(*dot_color))

        center = 40
        if busy:
            wave_color = (150, 150, 156)
        elif terminal_error or empty:
            wave_color = (96, 96, 102)
        else:
            wave_color = (240, 240, 245)
        bar_w = max(1, round(s(2.6)))
        for index in range(self.wave_bar_count):
            idle = 3 + 3.5 * abs(math.sin(self._phase / 4 + index * 0.7))
            bar_h = idle + min(20, self._level * 205 * (0.3 + (index % 5) * 0.13))
            x = s(self.wave_origin_x + index * self.wave_step)
            half = s(bar_h) / 2
            draw.rounded_rectangle(
                (x - bar_w / 2, s(center) - half, x + bar_w / 2, s(center) + half),
                radius=bar_w / 2,
                fill=_rgba(*wave_color),
            )

        status_color = (
            (255, 105, 97)
            if terminal_error
            else (120, 220, 130)
            if busy
            else (170, 170, 176)
            if empty
            else (228, 228, 233)
        )
        font = _pil_font(round(s(13)))
        status_box = tuple(s(v) for v in self.status_rect)
        status_text = _truncate_to_width(
            draw, status, font, status_box[2] - status_box[0]
        )
        _draw_text_centered(draw, status_text, status_box, font, _rgba(*status_color))

        # Cancel (×) and confirm (✓) drawn as vector strokes — the UI font has no
        # glyph for these, so text rendering would show tofu boxes.
        glyph = _rgba(235, 235, 240)
        stroke = max(1, round(s(1.8)))
        cancel = tuple(s(v) for v in (24, 27, 50, 53))
        draw.ellipse(cancel, fill=_rgba(58, 58, 64))
        cx, cy = (cancel[0] + cancel[2]) / 2, (cancel[1] + cancel[3]) / 2
        r = (cancel[2] - cancel[0]) * 0.22
        draw.line((cx - r, cy - r, cx + r, cy + r), fill=glyph, width=stroke)
        draw.line((cx - r, cy + r, cx + r, cy - r), fill=glyph, width=stroke)
        confirm = tuple(s(v) for v in (246, 27, 272, 53))
        draw.ellipse(confirm, fill=_rgba(58, 58, 64))
        fx, fy = (confirm[0] + confirm[2]) / 2, (confirm[1] + confirm[3]) / 2
        w = (confirm[2] - confirm[0]) * 0.26
        draw.line(
            (fx - w, fy, fx - w * 0.25, fy + w * 0.75, fx + w, fy - w * 0.7),
            fill=glyph,
            width=stroke,
            joint="curve",
        )

        return canvas.resize((self.width, self.height), Image.Resampling.LANCZOS)

    def _wndproc(self, hwnd, message, wparam, lparam):
        if message == win32con.WM_LBUTTONUP:
            x = win32api.LOWORD(lparam)
            y = win32api.HIWORD(lparam)
            logical_x = round(x * self._logical_width / max(1, self.width))
            logical_y = round(y * self._logical_height / max(1, self.height))
            callback = None
            if 24 <= logical_y <= 56:
                if 20 <= logical_x < 54:
                    callback = self._on_cancel
                elif 242 <= logical_x <= 276:
                    callback = self._on_confirm
            if callback:
                threading.Thread(target=callback, daemon=True).start()
            return 0
        if message == win32con.WM_TIMER and wparam == 3:
            self._phase += 1
            win32gui.InvalidateRect(hwnd, None, False)
            return 0
        if message == win32con.WM_DESTROY:
            ctypes.windll.user32.KillTimer(hwnd, 3)
        return super()._wndproc(hwnd, message, wparam, lparam)


class NativeMarqueeOverlay(NativePopup):
    width = 216
    height = 42
    corner_radius = 13

    def __init__(self, ball_getter=None) -> None:
        self._ball_getter = ball_getter
        self._text = ""
        self._final_text = ""
        self._partial_text = ""
        self._anchor = "below"
        super().__init__("OneTalk Marquee")

    def _use_layered_argb(self) -> bool:
        return True

    def _after_create(self) -> None:
        ctypes.windll.user32.SetTimer(self._hwnd_value, 4, 100, None)

    def _on_dpi_changed(self) -> None:
        pass

    def _dot_color(self) -> tuple[int, int, int]:
        status = self._status
        if status == "识别中":
            return (255, 149, 0)
        if status == "整理中":
            return (0, 122, 255)
        if status == "未检测到语音":
            return (174, 174, 178)
        if "失败" in status or "错误" in status:
            return (255, 59, 48)
        if status and status != "录音中":
            return (52, 199, 89)
        return (255, 59, 48)

    def _display_text(self) -> str:
        status = self._status
        if not status or status == "录音中":
            return self._text or "正在聆听..."
        if status == "识别中":
            return self._text or "识别中..."
        if status == "整理中":
            return "整理中..."
        return status

    def position(self) -> tuple[int, int]:
        ball = self._ball_getter() if self._ball_getter else None
        if ball and ball.ready:
            x, y = ball.position()
            ball_size = getattr(ball, "display_size", ball.BTN_SIZE)
            if self._anchor == "side":
                monitor = win32api.MonitorFromPoint(
                    (int(x), int(y)), win32con.MONITOR_DEFAULTTONEAREST
                )
                left, top, right, bottom = win32api.GetMonitorInfo(monitor)["Work"]
                candidate_x = x + ball_size + self._s(4)
                if candidate_x + self.width > right:
                    candidate_x = x - self.width - self._s(4)
                return candidate_x, y + (ball_size - self.height) // 2
            return x + (ball_size - self.width) // 2, y + ball_size + self._s(6)
        return super().position()

    def show(self, anchor: str | None = None) -> None:
        if anchor in {"side", "below"}:
            self._anchor = anchor
        super().show()

    def set_text(self, text: str, is_final: bool = False) -> None:
        if is_final:
            self._final_text += str(text or "")
            self._partial_text = ""
        else:
            self._partial_text = str(text or "")
        self._text = self._final_text + self._partial_text
        if self.ready:
            win32gui.InvalidateRect(self._hwnd_value, None, False)

    def _follow_ball(self) -> None:
        ball = self._ball_getter() if self._ball_getter else None
        if not ball or not ball.ready or not win32gui.IsWindowVisible(self._hwnd_value):
            return
        x, y = self.position()
        monitor = win32api.MonitorFromPoint((x, y), win32con.MONITOR_DEFAULTTONEAREST)
        left, top, right, bottom = win32api.GetMonitorInfo(monitor)["Work"]
        x = min(max(x, left), right - self.width)
        y = min(max(y, top), bottom - self.height)
        current_left, current_top, _right, _bottom = win32gui.GetWindowRect(
            self._hwnd_value
        )
        if (current_left, current_top) != (x, y):
            win32gui.SetWindowPos(
                self._hwnd_value,
                win32con.HWND_TOPMOST,
                x,
                y,
                self.width,
                self.height,
                win32con.SWP_NOACTIVATE,
            )

    def set_final_text(self, text: str) -> None:
        self._final_text = str(text or "")
        self._partial_text = ""
        self._text = self._final_text
        if self.ready:
            win32gui.InvalidateRect(self._hwnd_value, None, False)

    def reset(self) -> None:
        super().reset()
        self._text = ""
        self._final_text = ""
        self._partial_text = ""

    def _render_argb(self) -> "Image.Image":
        scale = self._render_scale()

        def s(value: float) -> float:
            return value * scale

        canvas = Image.new(
            "RGBA", (self.width * SS, self.height * SS), _rgba(0, 0, 0, 0)
        )

        shadow = Image.new("RGBA", canvas.size, _rgba(0, 0, 0, 0))
        ImageDraw.Draw(shadow).rounded_rectangle(
            (s(7), s(9), s(209), s(38)), radius=s(15), fill=_rgba(17, 24, 39, 60)
        )
        canvas.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(s(2.2))))

        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle(
            (s(7), s(7), s(209), s(35)),
            radius=s(14),
            fill=_rgba(255, 255, 255, 250),
            outline=_rgba(226, 226, 231, 255),
            width=max(1, round(s(1))),
        )
        draw.ellipse((s(16), s(17), s(23), s(24)), fill=_rgba(*self._dot_color()))

        status = self._status
        muted = (not self._text and status in {"", "录音中", "识别中"}) or status in {
            "整理中",
            "未检测到语音",
        }
        text_color = (
            (255, 59, 48)
            if "失败" in status or "错误" in status
            else (134, 134, 139)
            if muted
            else (29, 29, 31)
        )
        font = _pil_font(round(s(12)))
        text = _truncate_to_width(draw, self._display_text(), font, s(202 - 28))
        _draw_text_centered(
            draw,
            text,
            (s(28), s(7), s(202), s(35)),
            font,
            _rgba(*text_color),
            align="left",
        )

        return canvas.resize((self.width, self.height), Image.Resampling.LANCZOS)

    def _wndproc(self, hwnd, message, wparam, lparam):
        if message == win32con.WM_TIMER and wparam == 4:
            self._follow_ball()
            return 0
        if message == win32con.WM_DESTROY:
            ctypes.windll.user32.KillTimer(hwnd, 4)
        return super()._wndproc(hwnd, message, wparam, lparam)

class NativeTextOverlay(NativePopup):
    width = 416
    height = 236
    corner_radius = 14
    expanded_height = 388
    correction_row_top = 250
    correction_row_height = 24
    correction_footer_y = 350
    correction_page_size = 4
    output_card_rect = (18, 56, 398, 188)
    edit_rect = (25, 85, 391, 182)
    correction_panel_rect = (18, 230, 398, 344)
    button_layout = (
        (1101, "清空", 18, 194, 56),
        (1102, "人工校对", 80, 194, 82),
        (1103, "复制", 242, 194, 56),
        (1104, "复制并粘贴", 304, 194, 94),
        (1105, "取消", 270, 17, 58),
        (1106, "完成", 334, 17, 68),
        (1107, "关闭", 334, 17, 68),
    )

    def __init__(
        self,
        on_cancel: Callable[[], object] | None = None,
        on_confirm: Callable[[], object] | None = None,
        on_close: Callable[[], object] | None = None,
        on_copy: Callable[[str, bool], object] | None = None,
        on_human_edit: Callable[[str, str], object] | None = None,
        on_add_corrections: Callable[[list[dict]], object] | None = None,
        is_recording: Callable[[], bool] | None = None,
    ) -> None:
        self._on_cancel = on_cancel
        self._on_confirm = on_confirm
        self._on_close = on_close
        self._on_copy = on_copy
        self._on_human_edit = on_human_edit
        self._on_add_corrections = on_add_corrections
        self._is_recording = is_recording
        self._edit_hwnd = 0
        self._escape_down = False
        self._buttons: dict[int, int] = {}
        self._finals: list[str] = []
        self._partial = ""
        self._original_text = ""
        self._level = 0.0
        self._correction_pairs: list[dict] = []
        self._correction_selected: list[bool] = []
        self._correction_page = 0
        self._correction_controls: list[int] = []
        self._correction_pair_controls: list[int] = []
        self._control_font = 0
        self._edit_font = 0
        self._surface_brush = 0
        self._edit_brush = 0
        self._correction_brush = 0
        self._decor_dib = None
        self._decor_key = None
        super().__init__("OneTalk Text Overlay")

    def _after_create(self) -> None:
        self._replace_control_resources()
        self._edit_hwnd = win32gui.CreateWindowEx(
            0,
            "EDIT",
            "",
            win32con.WS_CHILD
            | win32con.WS_VISIBLE
            | win32con.WS_TABSTOP
            | win32con.WS_VSCROLL
            | 0x0004
            | 0x0040
            | 0x1000,
            self._s(self.edit_rect[0]),
            self._s(self.edit_rect[1]),
            self._s(self.edit_rect[2] - self.edit_rect[0]),
            self._s(self.edit_rect[3] - self.edit_rect[1]),
            self._hwnd_value,
            1001,
            win32api.GetModuleHandle(None),
            None,
        )
        apply_ui_font(self._edit_hwnd, self._edit_font)
        self._apply_edit_insets()
        ctypes.windll.user32.SetTimer(self._hwnd_value, 2, 50, None)
        for control_id, label, x, y, width in self.button_layout:
            handle = win32gui.CreateWindowEx(
                0,
                "BUTTON",
                "",
                win32con.WS_CHILD
                | win32con.WS_VISIBLE
                | win32con.WS_TABSTOP
                | win32con.BS_OWNERDRAW,
                self._s(x),
                self._s(y),
                self._s(width),
                self._s(26),
                self._hwnd_value,
                control_id,
                win32api.GetModuleHandle(None),
                None,
            )
            set_window_text_w(handle, label)
            apply_ui_font(handle, self._control_font)
            self._buttons[control_id] = handle
        self._sync_controls()

    def _layout_controls(self) -> None:
        if self._edit_hwnd and win32gui.IsWindow(self._edit_hwnd):
            win32gui.MoveWindow(
                self._edit_hwnd,
                self._s(self.edit_rect[0]),
                self._s(self.edit_rect[1]),
                self._s(self.edit_rect[2] - self.edit_rect[0]),
                self._s(self.edit_rect[3] - self.edit_rect[1]),
                True,
            )
        for control_id, _label, x, y, width in self.button_layout:
            handle = self._buttons.get(control_id)
            if handle and win32gui.IsWindow(handle):
                win32gui.MoveWindow(
                    handle,
                    self._s(x),
                    self._s(y),
                    self._s(width),
                    self._s(26),
                    True,
                )

    def _on_dpi_changed(self) -> None:
        super()._on_dpi_changed()
        self._replace_control_fonts()
        self._apply_edit_insets()
        self._layout_controls()
        if self._correction_pairs:
            self._apply_corrections()

    def _dialog_navigation(self) -> bool:
        return True

    def _replace_control_resources(self) -> None:
        self._surface_brush = win32gui.CreateSolidBrush(_color(245, 245, 247))
        self._edit_brush = win32gui.CreateSolidBrush(_color(255, 255, 255))
        self._correction_brush = win32gui.CreateSolidBrush(_color(243, 248, 255))
        self._replace_control_fonts()

    def _replace_control_fonts(self) -> None:
        new_control_font = create_ui_font(self._dpi, point_size=9)
        new_edit_font = create_ui_font(self._dpi, point_size=10)
        if not new_control_font or not new_edit_font:
            if new_control_font:
                win32gui.DeleteObject(new_control_font)
            if new_edit_font:
                win32gui.DeleteObject(new_edit_font)
            return
        old_control_font = self._control_font
        old_edit_font = self._edit_font
        self._control_font = new_control_font
        self._edit_font = new_edit_font
        for handle in (
            *self._buttons.values(),
            *self._correction_controls,
        ):
            if handle and win32gui.IsWindow(handle):
                apply_ui_font(handle, self._control_font)
        if self._edit_hwnd and win32gui.IsWindow(self._edit_hwnd):
            apply_ui_font(self._edit_hwnd, self._edit_font)
        if old_control_font:
            win32gui.DeleteObject(old_control_font)
        if old_edit_font:
            win32gui.DeleteObject(old_edit_font)

    def _apply_edit_insets(self) -> None:
        if not self._edit_hwnd or not win32gui.IsWindow(self._edit_hwnd):
            return
        margin = self._s(5)
        win32gui.SendMessage(
            self._edit_hwnd,
            EM_SETMARGINS,
            EC_LEFTMARGIN | EC_RIGHTMARGIN,
            (margin << 16) | margin,
        )
        cue_text = ctypes.create_unicode_buffer("正在聆听…")
        _send_message_w(
            self._edit_hwnd,
            EM_SETCUEBANNER,
            1,
            ctypes.addressof(cue_text),
        )

    def _sync_edit_scrollbar(self) -> None:
        if not self._edit_hwnd or not win32gui.IsWindow(self._edit_hwnd):
            return
        _left, top, _right, bottom = win32gui.GetClientRect(self._edit_hwnd)
        visible_lines = max(1, (bottom - top) // max(1, self._s(19)))
        line_count = win32gui.SendMessage(self._edit_hwnd, win32con.EM_GETLINECOUNT, 0, 0)
        ctypes.windll.user32.ShowScrollBar(
            self._edit_hwnd,
            win32con.SB_VERT,
            line_count > visible_lines,
        )

    def position(self) -> tuple[int, int]:
        left, top, right, bottom = self._work_area()
        return (
            left + (right - left - self.width) // 2,
            top + (bottom - top - self.height) // 2,
        )

    def _set_edit_text(self, text: str) -> None:
        if self._edit_hwnd and win32gui.IsWindow(self._edit_hwnd):
            set_window_text_w(self._edit_hwnd, text)

    def _get_edit_text(self) -> str:
        if self._edit_hwnd and win32gui.IsWindow(self._edit_hwnd):
            return get_window_text_w(self._edit_hwnd)
        return ""

    def _recording(self) -> bool:
        try:
            return bool(self._is_recording and self._is_recording())
        except Exception:
            return False

    @staticmethod
    def _status_is_busy(status: str) -> bool:
        return status in {"识别中", "整理中"}

    @staticmethod
    def _status_is_terminal(status: str) -> bool:
        return bool(status) and (
            status in {"未检测到语音", "网络不可用", "语音服务连接失败", "整理失败"}
            or "失败" in status
            or "出错" in status
            or "不可用" in status
        )

    def _sync_controls(self) -> None:
        self._sync_edit_scrollbar()
        if not self._buttons:
            return
        recording = self._recording()
        busy = recording or self._status_is_busy(self._status)
        for control_id in (1105, 1106):
            win32gui.ShowWindow(
                self._buttons[control_id], win32con.SW_SHOW if recording else win32con.SW_HIDE
            )
        win32gui.ShowWindow(
            self._buttons[1107], win32con.SW_HIDE if recording else win32con.SW_SHOW
        )
        footer_enabled = not busy and bool(self._get_edit_text().strip())
        for control_id in (1101, 1102, 1103, 1104):
            win32gui.EnableWindow(self._buttons[control_id], footer_enabled)

    @staticmethod
    def _invoke(callback, *args) -> None:
        if callback:
            threading.Thread(target=callback, args=args, daemon=True).start()

    def set_level(self, rms: float) -> None:
        self._level = max(0.0, min(1.0, float(rms or 0.0)))
        if self.ready:
            win32gui.InvalidateRect(
                self._hwnd_value,
                (self._s(250), self._s(4), self._s(330), self._s(35)),
                False,
            )

    def set_status(self, text: str) -> None:
        self._status = str(text or "")
        if self.ready:
            win32gui.PostMessage(self._hwnd_value, WM_TEXT_STATUS, 0, 0)

    def append_text(self, text: str, is_final: bool) -> None:
        if is_final:
            self._finals.append(str(text or ""))
            self._partial = ""
        else:
            self._partial = str(text or "")
        if self.ready:
            win32gui.PostMessage(self._hwnd_value, WM_TEXT_UPDATE, 0, 0)

    def set_final_text(self, text: str) -> None:
        self._finals = [str(text or "")]
        self._partial = ""
        self._original_text = self._finals[0]
        self._status = ""
        if self.ready:
            win32gui.PostMessage(self._hwnd_value, WM_TEXT_FINAL, 0, 0)

    def reset(self) -> None:
        super().reset()
        self._finals = []
        self._partial = ""
        self._original_text = ""
        if self.ready:
            win32gui.PostMessage(self._hwnd_value, WM_TEXT_RESET, 0, 0)

    def _apply_reset(self) -> None:
        self._destroy_correction_controls()
        self._correction_pairs = []
        self._correction_selected = []
        self._correction_page = 0
        self._set_edit_text("")
        set_overlay_interactive(self._hwnd_value, False)
        left, top, _right, _bottom = win32gui.GetWindowRect(self._hwnd_value)
        self._logical_height = self._base_logical_height
        self.height = self._s(self._logical_height)
        win32gui.SetWindowPos(
            self._hwnd_value,
            win32con.HWND_TOPMOST,
            left,
            top,
            self.width,
            self.height,
            win32con.SWP_NOACTIVATE,
        )
        self._apply_shape()
        self._layout_controls()
        self._sync_controls()

    def _apply_status(self) -> None:
        if self._status_is_terminal(self._status):
            retained_text = self._get_edit_text().strip()
            if retained_text:
                self._original_text = retained_text
                set_overlay_interactive(self._hwnd_value, True)
        self._sync_controls()
        win32gui.InvalidateRect(self._hwnd_value, None, False)

    def show(self) -> None:
        self._status = ""
        self._finals = []
        self._partial = ""
        self._original_text = ""
        win32gui.PostMessage(self._hwnd(), WM_TEXT_SHOW, 0, 0)

    def hide(self) -> None:
        if self.ready:
            win32gui.PostMessage(self._hwnd_value, WM_TEXT_HIDE, 0, 0)

    def resize_for_corrections(self) -> None:
        if not self.ready:
            return
        win32gui.PostMessage(self._hwnd_value, WM_TEXT_RESIZE, 0, 0)

    def show_corrections(self, pairs: list[dict]) -> None:
        self._correction_pairs = [dict(pair) for pair in pairs]
        self._correction_selected = [
            bool(pair.get("recommended", True)) for pair in self._correction_pairs
        ]
        self._correction_page = 0
        if self.ready:
            win32gui.PostMessage(self._hwnd_value, WM_TEXT_CORRECTIONS, 0, 0)

    def _correction_page_count(self) -> int:
        count = len(self._correction_pairs)
        return max(1, (count + self.correction_page_size - 1) // self.correction_page_size)

    def _visible_correction_pairs(self) -> list[tuple[int, dict]]:
        start = self._correction_page * self.correction_page_size
        stop = min(len(self._correction_pairs), start + self.correction_page_size)
        return [(index, self._correction_pairs[index]) for index in range(start, stop)]

    def _save_visible_correction_checks(self) -> None:
        for (index, _pair), handle in zip(
            self._visible_correction_pairs(), self._correction_pair_controls
        ):
            self._correction_selected[index] = (
                win32gui.SendMessage(handle, win32con.BM_GETCHECK, 0, 0)
                == win32con.BST_CHECKED
            )

    def _apply_resize_for_corrections(self) -> None:
        left, top, right, bottom = win32gui.GetWindowRect(self._hwnd_value)
        self._logical_height = self.expanded_height
        self.height = self._s(self._logical_height)
        win32gui.SetWindowPos(
            self._hwnd_value,
            win32con.HWND_TOPMOST,
            left,
            bottom - self.height,
            self.width,
            self.height,
            win32con.SWP_NOACTIVATE,
        )
        self._apply_shape(self.height)
        self._layout_controls()

    def _destroy_correction_controls(self) -> None:
        for handle in self._correction_controls:
            if handle and win32gui.IsWindow(handle):
                win32gui.DestroyWindow(handle)
        self._correction_controls = []
        self._correction_pair_controls = []

    def _apply_corrections(self) -> None:
        self._destroy_correction_controls()
        self._apply_resize_for_corrections()
        set_overlay_interactive(self._hwnd_value, True)
        instance = win32api.GetModuleHandle(None)
        page_count = self._correction_page_count()
        self._correction_page = min(max(0, self._correction_page), page_count - 1)
        for row, (index, pair) in enumerate(self._visible_correction_pairs()):
            similarity = pair.get("pinyin_sim", pair.get("similarity"))
            similarity_label = ""
            if isinstance(similarity, (int, float)):
                similarity_label = f"  拼音相似 {float(similarity):.0%}"
            label = (
                f"{pair.get('from', '')}  →  {pair.get('to', '')}"
                f"{similarity_label}"
            )
            handle = win32gui.CreateWindowEx(
                0,
                "BUTTON",
                "",
                win32con.WS_CHILD
                | win32con.WS_VISIBLE
                | win32con.WS_TABSTOP
                | win32con.BS_AUTOCHECKBOX
                | win32con.BS_FLAT,
                self._s(27),
                self._s(self.correction_row_top + row * self.correction_row_height),
                self.width - self._s(54),
                self._s(22),
                self._hwnd_value,
                1200 + row,
                instance,
                None,
            )
            set_window_text_w(handle, label)
            apply_ui_font(handle, self._control_font)
            win32gui.SendMessage(
                handle,
                win32con.BM_SETCHECK,
                win32con.BST_CHECKED if self._correction_selected[index] else win32con.BST_UNCHECKED,
                0,
            )
            self._correction_controls.append(handle)
            self._correction_pair_controls.append(handle)
        if page_count > 1:
            for control_id, label, x, width in (
                (1112, "上一页", 16, 64),
                (1113, "下一页", 152, 64),
            ):
                handle = win32gui.CreateWindowEx(
                    0,
                    "BUTTON",
                    "",
                    win32con.WS_CHILD
                    | win32con.WS_VISIBLE
                    | win32con.WS_TABSTOP
                    | win32con.BS_OWNERDRAW,
                    self._s(x),
                    self._s(self.correction_footer_y),
                    self._s(width),
                    self._s(26),
                    self._hwnd_value,
                    control_id,
                    instance,
                    None,
                )
                set_window_text_w(handle, label)
                apply_ui_font(handle, self._control_font)
                win32gui.EnableWindow(
                    handle,
                    self._correction_page > 0 if control_id == 1112 else self._correction_page < page_count - 1,
                )
                self._correction_controls.append(handle)
            page_label = win32gui.CreateWindowEx(
                0,
                "STATIC",
                f"{self._correction_page + 1}/{page_count}",
                win32con.WS_CHILD | win32con.WS_VISIBLE | win32con.SS_CENTER,
                self._s(84),
                self._s(self.correction_footer_y + 5),
                self._s(64),
                self._s(18),
                self._hwnd_value,
                1114,
                instance,
                None,
            )
            set_window_text_w(page_label, f"{self._correction_page + 1}/{page_count}")
            apply_ui_font(page_label, self._control_font)
            self._correction_controls.append(page_label)
        for control_id, label, x, width in (
            (1110, "加入纠错库", 220, 92),
            (1111, "暂不保存", 316, 86),
        ):
            handle = win32gui.CreateWindowEx(
                0,
                "BUTTON",
                "",
                win32con.WS_CHILD
                | win32con.WS_VISIBLE
                | win32con.WS_TABSTOP
                | win32con.BS_OWNERDRAW,
                self._s(x),
                self._s(self.correction_footer_y),
                self._s(width),
                self._s(26),
                self._hwnd_value,
                control_id,
                instance,
                None,
            )
            set_window_text_w(handle, label)
            apply_ui_font(handle, self._control_font)
            self._correction_controls.append(handle)

        win32gui.InvalidateRect(self._hwnd_value, None, False)

    @staticmethod
    def _button_kind(control_id: int) -> str:
        if control_id in {1104, 1106, 1110}:
            return "primary"
        if control_id == 1101:
            return "danger"
        return "secondary"

    def _draw_button(self, draw_item: DRAWITEMSTRUCT) -> None:
        control_id = int(draw_item.CtlID)
        state = int(draw_item.itemState)
        disabled = bool(state & ODS_DISABLED)
        pressed = bool(state & ODS_SELECTED)
        hot = bool(state & ODS_HOTLIGHT)
        kind = self._button_kind(control_id)
        if disabled:
            fill = _color(238, 238, 241)
            border = _color(229, 229, 234)
            text_color = _color(174, 174, 178)
        elif kind == "primary":
            if pressed:
                fill = _color(0, 94, 203)
            elif hot:
                fill = _color(0, 105, 215)
            else:
                fill = _color(0, 113, 227)
            border = fill
            text_color = _color(255, 255, 255)
        elif kind == "danger":
            fill = _color(255, 228, 226) if pressed else _color(255, 241, 240)
            border = _color(255, 214, 210)
            text_color = _color(255, 59, 48)
        else:
            fill = _color(224, 224, 228) if pressed else _color(240, 240, 242)
            border = _color(229, 229, 234)
            text_color = _color(58, 58, 60)

        rect = draw_item.rcItem
        left, top, right, bottom = rect.left, rect.top, rect.right, rect.bottom
        focus = bool(state & ODS_FOCUS)
        if focus and not disabled:
            border = _color(0, 113, 227)
        _blit_aa_round_rect(
            draw_item.hDC,
            (left, top, right, bottom),
            self._s(9),
            _rgb_tuple(fill),
            _rgb_tuple(border),
            self._s(2) if focus and not disabled else 1,
            (245, 245, 247),
        )
        old_font = None
        if self._control_font:
            old_font = win32gui.SelectObject(draw_item.hDC, self._control_font)
        try:
            win32gui.SetBkMode(draw_item.hDC, win32con.TRANSPARENT)
            win32gui.SetTextColor(draw_item.hDC, text_color)
            draw_text_w(
                draw_item.hDC,
                get_window_text_w(draw_item.hwndItem),
                (left + self._s(4), top, right - self._s(4), bottom),
                win32con.DT_CENTER | win32con.DT_VCENTER | win32con.DT_SINGLELINE,
            )
        finally:
            if old_font is not None:
                win32gui.SelectObject(draw_item.hDC, old_font)

    def auto_hide_if_empty(self) -> None:
        if not ("".join(self._finals) + self._partial).strip():
            self.hide()

    def _build_decor(
        self,
        accent: tuple[int, int, int],
        feedback_bg: tuple[int, int, int],
        expanded: bool,
    ) -> "Image.Image":
        """Render the aliasing-prone decoration (cards, panel, mic, dot) once.

        Child controls block UpdateLayeredWindow, so this device-size bitmap is
        blitted over the colour-key surface. Axis-aligned waveform/divider lines
        and ClearType text stay on GDI where they are already smooth.
        """
        sx = self.width * SS / self._logical_width
        sy = self.height * SS / self._logical_height
        lw, lh = self._logical_width, self._logical_height

        def box(coords: tuple[float, float, float, float]) -> tuple[float, float, float, float]:
            return (coords[0] * sx, coords[1] * sy, coords[2] * sx, coords[3] * sy)

        # Draw on a backing-grey canvas so anti-aliased edges blend toward the
        # real neighbouring colour. Blending toward the colour key would leave a
        # dark half-transparent rim that the 1-bit key cannot remove.
        canvas = Image.new("RGBA", (self.width * SS, self.height * SS), _rgba(218, 218, 223))
        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle(box((5, 7, lw - 5, lh - 3)), radius=18 * sx, fill=_rgba(218, 218, 223))
        draw.rounded_rectangle(box((8, 8, lw - 8, lh - 8)), radius=16 * sx, fill=_rgba(245, 245, 247))
        draw.rounded_rectangle(box((18, 16, 260, 44)), radius=14 * sy, fill=_rgba(*feedback_bg))

        # Mic glyph as anti-aliased strokes.
        stroke = max(1, round(2 * sx))
        draw.rounded_rectangle(box((28, 20, 35, 33)), radius=3.5 * sx, outline=_rgba(*accent), width=stroke)
        cup = [(25, 31), (28, 35), (31, 36), (34, 35), (37, 31)]
        draw.line([(x * sx, y * sy) for x, y in cup], fill=_rgba(*accent), width=stroke, joint="curve")
        draw.line((31 * sx, 36 * sy, 31 * sx, 40 * sy), fill=_rgba(*accent), width=stroke)
        draw.line((28 * sx, 40 * sy, 35 * sx, 40 * sy), fill=_rgba(*accent), width=stroke)

        draw.rounded_rectangle(
            box(self.output_card_rect), radius=6 * sx,
            fill=_rgba(255, 255, 255), outline=_rgba(229, 229, 234), width=max(1, round(sx)),
        )
        draw.ellipse(box((29, 67, 36, 74)), fill=_rgba(*accent))
        if expanded:
            draw.rounded_rectangle(
                box(self.correction_panel_rect), radius=5 * sx,
                fill=_rgba(243, 248, 255), outline=_rgba(207, 226, 249), width=max(1, round(sx)),
            )
        return canvas.resize((self.width, self.height), Image.Resampling.LANCZOS).convert("RGB")

    def _paint(self, hwnd: int) -> None:
        hdc, paint = win32gui.BeginPaint(hwnd)
        old_font = None
        try:
            recording = self._recording()
            status = self._status
            terminal = self._status_is_terminal(status)
            busy = self._status_is_busy(status)
            if terminal:
                feedback_bg = (255, 239, 238)
                accent = (255, 59, 48)
                label = status
            elif busy:
                feedback_bg = (255, 247, 235)
                accent = (255, 149, 0)
                label = status
            elif recording:
                feedback_bg = (240, 240, 245)
                accent = (142, 142, 147)
                label = "录音中"
            else:
                feedback_bg = (238, 249, 241)
                accent = (52, 199, 89)
                label = "识别完成" if self._get_edit_text().strip() else "实时转写"

            expanded = self._logical_height > self._base_logical_height
            # Blit the anti-aliased decoration in device pixels before the logical
            # viewport transform is applied. Cached: only rebuilt on state change.
            key = (self.width, self.height, accent, feedback_bg, expanded)
            if key != getattr(self, "_decor_key", None):
                self._decor_dib = ImageWin.Dib(
                    self._build_decor(accent, feedback_bg, expanded)
                )
                self._decor_key = key
            self._decor_dib.draw(hdc, (0, 0, self.width, self.height))

            self._prepare_hdc(hdc)
            if self._font:
                old_font = win32gui.SelectObject(hdc, self._font)
            win32gui.SetBkMode(hdc, win32con.TRANSPARENT)

            # Waveform: axis-aligned vertical lines do not alias, keep on GDI.
            for index in range(9):
                idle = 3 + int(2.5 * abs(math.sin(self._level * 5 + index * 0.8)))
                height = idle + int(
                    min(10, self._level * 125 * (0.4 + (index % 3) * 0.2))
                )
                x = 48 + index * 8
                pen = win32gui.CreatePen(win32con.PS_SOLID, 2, _color(*accent))
                old = win32gui.SelectObject(hdc, pen)
                win32gui.MoveToEx(hdc, x, 30 - height // 2)
                win32gui.LineTo(hdc, x, 30 + height // 2)
                win32gui.SelectObject(hdc, old)
                win32gui.DeleteObject(pen)

            win32gui.SetTextColor(hdc, _color(*accent))
            draw_text_w(
                hdc,
                label,
                (128, 16, 252, 44),
                win32con.DT_CENTER
                | win32con.DT_VCENTER
                | win32con.DT_SINGLELINE
                | win32con.DT_END_ELLIPSIS,
            )
            win32gui.SetTextColor(hdc, _color(110, 110, 115))
            draw_text_w(
                hdc,
                "转写内容",
                (42, 59, 150, 82),
                win32con.DT_LEFT | win32con.DT_VCENTER | win32con.DT_SINGLELINE,
            )

            # Dividers: horizontal lines, also alias-free on GDI.
            divider_pen = win32gui.CreatePen(
                win32con.PS_SOLID, 1, _color(232, 232, 236)
            )
            old_divider = win32gui.SelectObject(hdc, divider_pen)
            try:
                win32gui.MoveToEx(hdc, 18, 52)
                win32gui.LineTo(hdc, 398, 52)
                win32gui.MoveToEx(hdc, 18, 82)
                win32gui.LineTo(hdc, 398, 82)
            finally:
                win32gui.SelectObject(hdc, old_divider)
                win32gui.DeleteObject(divider_pen)
            if expanded:
                win32gui.SetTextColor(hdc, _color(0, 94, 203))
                draw_text_w(
                    hdc,
                    "识别纠错建议",
                    (28, 232, 180, 251),
                    win32con.DT_LEFT | win32con.DT_VCENTER | win32con.DT_SINGLELINE,
                )
        finally:
            if old_font is not None:
                win32gui.SelectObject(hdc, old_font)
            win32gui.EndPaint(hwnd, paint)

    def _close_or_cancel(self) -> None:
        if self._recording():
            self._invoke(self._on_cancel)
        else:
            self.hide()
            self._invoke(self._on_close)

    def _escape(self) -> None:
        self._close_or_cancel()

    def _wndproc(self, hwnd, message, wparam, lparam):
        if message == WM_DRAWITEM:
            draw_item = ctypes.cast(lparam, ctypes.POINTER(DRAWITEMSTRUCT)).contents
            if int(draw_item.CtlID) in {
                1101, 1102, 1103, 1104, 1105, 1106, 1107,
                1110, 1111, 1112, 1113,
            }:
                self._draw_button(draw_item)
                return 1
        if message == WM_CTLCOLOREDIT:
            win32gui.SetBkColor(wparam, _color(255, 255, 255))
            win32gui.SetTextColor(wparam, _color(29, 29, 31))
            return self._edit_brush
        if message == WM_CTLCOLORBTN:
            control_id = win32gui.GetDlgCtrlID(lparam)
            if 1200 <= control_id < 1300:
                win32gui.SetBkColor(wparam, _color(243, 248, 255))
                win32gui.SetTextColor(wparam, _color(58, 58, 60))
                return self._correction_brush
            win32gui.SetBkColor(wparam, _color(245, 245, 247))
            return self._surface_brush
        if message == WM_CTLCOLORSTATIC:
            win32gui.SetBkColor(wparam, _color(245, 245, 247))
            win32gui.SetTextColor(wparam, _color(134, 134, 139))
            return self._surface_brush
        if message == WM_TEXT_RESET:
            self._apply_reset()
            return 0
        if message == WM_TEXT_UPDATE:
            self._set_edit_text("".join(self._finals) + self._partial)
            win32gui.InvalidateRect(hwnd, None, False)
            return 0
        if message == WM_TEXT_FINAL:
            self._set_edit_text(self._original_text)
            set_overlay_interactive(hwnd, True)
            self._sync_controls()
            win32gui.InvalidateRect(hwnd, None, False)
            return 0
        if message == WM_TEXT_STATUS:
            self._apply_status()
            return 0
        if message == WM_TEXT_SHOW:
            self._apply_reset()
            x, y = self.position()
            left, top, right, bottom = self._work_area()
            x = min(max(x, left), right - self.width)
            y = min(max(y, top), bottom - self.height)
            win32gui.SetWindowPos(
                hwnd,
                win32con.HWND_TOPMOST,
                x,
                y,
                self.width,
                self.height,
                win32con.SWP_NOACTIVATE | win32con.SWP_SHOWWINDOW,
            )
            return 0
        if message == WM_TEXT_HIDE:
            win32gui.ShowWindow(hwnd, win32con.SW_HIDE)
            return 0
        if message == WM_TEXT_RESIZE:
            self._apply_resize_for_corrections()
            return 0
        if message == WM_TEXT_CORRECTIONS:
            self._apply_corrections()
            return 0
        if message == win32con.WM_TIMER and wparam == 2:
            down = bool(win32api.GetAsyncKeyState(win32con.VK_ESCAPE) & 0x8000)
            if (
                down
                and not self._escape_down
                and win32gui.IsWindowVisible(hwnd)
                and win32gui.GetForegroundWindow() == hwnd
            ):
                self._escape()
            self._escape_down = down
            return 0
        if message == win32con.WM_COMMAND:
            control_id = win32api.LOWORD(wparam)
            notification = win32api.HIWORD(wparam)
            if control_id == 1001 and notification == win32con.EN_CHANGE:
                self._sync_controls()
            elif control_id == 1101:
                self._finals = []
                self._partial = ""
                self._set_edit_text("")
                self._sync_controls()
            elif control_id == 1102:
                edited = self._get_edit_text().strip()
                if edited:
                    self._invoke(self._on_human_edit, self._original_text, edited)
            elif control_id in (1103, 1104):
                text = self._get_edit_text().strip()
                if text:
                    self._invoke(self._on_copy, text, control_id == 1104)
            elif control_id == 1105:
                self._invoke(self._on_cancel)
            elif control_id == 1106:
                self._invoke(self._on_confirm)
            elif control_id == 1107:
                self._close_or_cancel()
            elif control_id == 1110:
                self._save_visible_correction_checks()
                selected = []
                for pair, checked in zip(
                    self._correction_pairs, self._correction_selected
                ):
                    if checked:
                        selected.append(
                            {
                                "from": pair.get("from", ""),
                                "to": pair.get("to", ""),
                                "type": pair.get("type", "hard"),
                            }
                        )
                if selected:
                    self._invoke(self._on_add_corrections, selected)
                self.hide()
            elif control_id == 1111:
                self.hide()
            elif control_id in (1112, 1113):
                self._save_visible_correction_checks()
                delta = -1 if control_id == 1112 else 1
                self._correction_page = min(
                    max(0, self._correction_page + delta),
                    self._correction_page_count() - 1,
                )
                self._apply_corrections()
            return 0
        if message == win32con.WM_DESTROY:
            ctypes.windll.user32.KillTimer(hwnd, 2)
            self._destroy_correction_controls()
        return super()._wndproc(hwnd, message, wparam, lparam)

    def destroy(self) -> None:
        super().destroy()
        if self._control_font:
            win32gui.DeleteObject(self._control_font)
            self._control_font = 0
        if self._edit_font:
            win32gui.DeleteObject(self._edit_font)
            self._edit_font = 0
        for attribute in ("_surface_brush", "_edit_brush", "_correction_brush"):
            handle = getattr(self, attribute, 0)
            if handle:
                win32gui.DeleteObject(handle)
                setattr(self, attribute, 0)
