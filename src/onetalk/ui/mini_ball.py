from __future__ import annotations

import math
import os
import threading
import time
import uuid
import ctypes
from collections.abc import Callable
from pathlib import Path

import win32api
import win32con
import win32gui
from PIL import Image, ImageDraw, ImageFilter

from onetalk.platform_win.windowing import (
    WM_DPICHANGED,
    LayeredWindowSurface,
    dpi_for_window,
    scale_for_dpi,
    suggested_dpi_position,
)


WM_MOUSELEAVE = 0x02A3
TME_LEAVE = 0x00000002
WM_BALL_REPAINT = win32con.WM_APP + 1
# Render at 4x then downsample with LANCZOS so every edge is anti-aliased.
SS = 4
# Animation timebase. EFFECT_LAP_TICKS are expressed in 80 ms logical ticks
# (the original timer period), so lap durations are unchanged; the timer now
# fires at ~30 fps and _phase advances by wall-clock elapsed time in tick
# units, so motion stays even when WM_TIMER messages coalesce or arrive late.
TICK_SECONDS = 0.08
TIMER_INTERVAL_MS = 33


class _TrackMouseEvent(ctypes.Structure):
    _fields_ = (
        ("cbSize", ctypes.c_uint),
        ("dwFlags", ctypes.c_uint),
        ("hwndTrack", ctypes.c_void_p),
        ("dwHoverTime", ctypes.c_uint),
    )


def _rgba(red: int, green: int, blue: int, alpha: int = 255) -> tuple[int, int, int, int]:
    return (int(red), int(green), int(blue), int(alpha))


class NativeMiniBall:
    """Pure Win32 floating ball rendered as a per-pixel-alpha layered window.

    Artwork is drawn by PIL at SS x resolution and downsampled, then pushed with
    UpdateLayeredWindow, so the silhouette, ring and glyphs are anti-aliased and
    cast a real soft shadow instead of relying on a colour key + window region.
    """

    BTN_SIZE = 64
    # Logical geometry in a 64x64 box. The body is inset to leave room for the
    # drop shadow; hit-testing still maps clicks through the full 64-box.
    BODY_RECT = (8, 7, 56, 55)
    ICON_RECT = (16, 15, 48, 47)
    RESTORE_RECT = (42, 3, 60, 21)
    RECORDING_DOT_RECT = (46, 45, 57, 56)
    # Concentric with the circular body (centre 32,31): a 54px square whose
    # path radius is half its size, so the effect track is a true circle.
    EFFECT_RECT = (5, 4, 59, 58)
    EFFECT_LAP_TICKS = {2: 20, 3: 23, 4: 28}

    def __init__(
        self,
        icon_path: str | Path,
        on_toggle: Callable[[], object] | None = None,
        on_restore: Callable[[], object] | None = None,
    ) -> None:
        self._on_toggle = on_toggle
        self._on_restore = on_restore
        self._recording = False
        self._processing = False
        self._processing_style = 2
        self._phase = 0.0
        self._last_tick: float | None = None
        self._base_cache: tuple[tuple, Image.Image] | None = None
        self._hovered = False
        self._tracking_mouse = False
        self._is_being_dragged = False
        self._drag_origin: tuple[int, int] | None = None
        self._cursor_origin: tuple[int, int] | None = None
        self._hwnd_value = 0
        self._surface = LayeredWindowSurface()
        self._ready = threading.Event()
        self._class_name = f"OneTalkMiniBall_{os.getpid()}_{uuid.uuid4().hex}"
        self._dpi = dpi_for_window()
        self._size = scale_for_dpi(self.BTN_SIZE, self._dpi)
        self._icon_source = Image.open(icon_path).convert("RGBA")
        self._thread = threading.Thread(
            target=self._run,
            name="OneTalkMiniBall",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(10):
            raise TimeoutError("Mini ball window did not initialize")

    @property
    def ready(self) -> bool:
        return bool(self._hwnd_value and win32gui.IsWindow(self._hwnd_value))

    @property
    def display_size(self) -> int:
        return getattr(self, "_size", self.BTN_SIZE)

    def _canvas_scale(self) -> float:
        return self._size * SS / self.BTN_SIZE

    def _icon_for(self, size: int) -> Image.Image:
        return self._icon_source.resize((size, size), Image.Resampling.LANCZOS)

    @staticmethod
    def _mix(
        color: tuple[int, int, int],
        background: tuple[int, int, int],
        amount: float,
    ) -> tuple[int, int, int]:
        amount = max(0.0, min(1.0, amount))
        return tuple(
            round(background[index] + (color[index] - background[index]) * amount)
            for index in range(3)
        )

    @staticmethod
    def _circle_path(
        rect: tuple[float, float, float, float], count: int = 240
    ) -> list[tuple[float, float]]:
        """Evenly spaced points clockwise around the circle inscribed in rect,
        starting at the top — the track every stroke effect runs along."""
        left, top, right, bottom = rect
        center_x = (left + right) / 2.0
        center_y = (top + bottom) / 2.0
        radius = min(right - left, bottom - top) / 2.0
        points = []
        for index in range(count):
            angle = 2.0 * math.pi * index / count - math.pi / 2.0
            points.append(
                (
                    center_x + radius * math.cos(angle),
                    center_y + radius * math.sin(angle),
                )
            )
        return points

    def _ring_color(self) -> tuple[int, int, int]:
        if self._recording:
            return (255, 59, 48)
        if self._hovered:
            return (0, 113, 227)
        return (223, 223, 228)

    def _base_canvas(self) -> Image.Image:
        """Static part of a frame (shadow, circular body, icon) at SS scale.

        Cached per (size, recording, hovered) so the ~30 fps animation only
        redraws the moving strokes each tick instead of re-blurring the shadow
        and re-compositing the icon.
        """
        key = (self._size, self._recording, self._hovered)
        cached = getattr(self, "_base_cache", None)
        if cached is not None and cached[0] == key:
            return cached[1].copy()

        size = self._size
        scale = self._canvas_scale()

        def sx(value: float) -> float:
            return value * scale

        canvas = Image.new("RGBA", (size * SS, size * SS), _rgba(0, 0, 0, 0))

        # Soft drop shadow: draw the body silhouette onto its own layer, blur it,
        # then composite. This is what makes the ball read as a floating object.
        shadow = Image.new("RGBA", canvas.size, _rgba(0, 0, 0, 0))
        shadow_draw = ImageDraw.Draw(shadow)
        body = tuple(sx(v) for v in self.BODY_RECT)
        # Standard circle: BODY_RECT is a square, so the ellipse is a circle.
        shadow_draw.ellipse(
            (body[0], body[1] + sx(1.5), body[2], body[3] + sx(2.5)),
            fill=_rgba(17, 24, 39, 66),
        )
        shadow = shadow.filter(ImageFilter.GaussianBlur(sx(2.2)))
        canvas.alpha_composite(shadow)

        draw = ImageDraw.Draw(canvas)
        fill = (255, 245, 245) if self._recording else (255, 255, 255)
        ring = self._ring_color()
        ring_width = sx(2 if self._recording else 1.2)
        draw.ellipse(
            body,
            fill=_rgba(*fill),
            outline=_rgba(*ring),
            width=max(1, round(ring_width)),
        )

        icon_px = round(sx(self.ICON_RECT[2] - self.ICON_RECT[0]))
        if icon_px > 0:
            icon = self._icon_for(icon_px)
            canvas.alpha_composite(icon, (round(sx(self.ICON_RECT[0])), round(sx(self.ICON_RECT[1]))))

        self._base_cache = (key, canvas)
        return canvas.copy()

    def _render(self) -> Image.Image:
        size = self._size
        scale = self._canvas_scale()
        canvas = self._base_canvas()
        draw = ImageDraw.Draw(canvas)

        if self._processing and not self._recording:
            self._draw_processing_effect(draw, scale)
        if self._recording:
            self._draw_recording_dot(draw, scale)
        if self._hovered:
            self._draw_restore(draw, scale)

        return canvas.resize((size, size), Image.Resampling.LANCZOS)

    def _draw_recording_dot(self, draw: ImageDraw.ImageDraw, scale: float) -> None:
        left, top, right, bottom = (v * scale for v in self.RECORDING_DOT_RECT)
        halo = scale * (1.5 + 1.5 * (1 + math.sin(self._phase / 3.0)))
        draw.ellipse(
            (left - halo, top - halo, right + halo, bottom + halo),
            fill=_rgba(255, 59, 48, 60),
        )
        draw.ellipse(
            (left, top, right, bottom),
            fill=_rgba(255, 59, 48),
            outline=_rgba(255, 255, 255),
            width=max(1, round(scale * 1.5)),
        )

    def _draw_restore(self, draw: ImageDraw.ImageDraw, scale: float) -> None:
        left, top, right, bottom = (v * scale for v in self.RESTORE_RECT)
        draw.ellipse(
            (left, top, right, bottom),
            fill=_rgba(248, 248, 250, 235),
            outline=_rgba(209, 209, 214),
            width=max(1, round(scale)),
        )
        inset = scale * 5
        color = _rgba(99, 99, 102)
        w = max(1, round(scale * 1.4))
        draw.line((left + inset, bottom - inset, right - inset, top + inset), fill=color, width=w)
        draw.line((right - scale * 8, top + inset, right - inset, top + inset), fill=color, width=w)
        draw.line((right - inset, top + inset, right - inset, top + scale * 8), fill=color, width=w)

    def _draw_comet(
        self,
        draw: ImageDraw.ImageDraw,
        points: list[tuple[float, float]],
        head: int,
        length: float,
        color: tuple[int, int, int],
        width: float,
    ) -> None:
        count = len(points)
        span = max(8, round(count * length))
        bands = 10
        line_width = max(1, round(width))
        for band in range(bands):
            start = head - span + round(span * band / bands)
            stop = head - span + round(span * (band + 1) / bands)
            strength = 0.12 + 0.88 * ((band + 1) / bands) ** 1.5
            band_color = self._mix(color, (255, 255, 255), strength)
            segment = [points[index % count] for index in range(start, stop + 1)]
            if len(segment) >= 2:
                draw.line(segment, fill=_rgba(*band_color), width=line_width, joint="curve")
        head_x, head_y = points[head % count]
        head_radius = max(1.5, width * 0.8)
        draw.ellipse(
            (
                head_x - head_radius,
                head_y - head_radius,
                head_x + head_radius,
                head_y + head_radius,
            ),
            fill=_rgba(*self._mix(color, (255, 255, 255), 0.92)),
            outline=_rgba(*color),
        )

    def _draw_processing_effect(self, draw: ImageDraw.ImageDraw, scale: float) -> None:
        rect = tuple(v * scale for v in self.EFFECT_RECT)
        # All three stroke effects run along the circle inscribed in the
        # effect box, concentric with the body so they hug its silhouette.
        points = self._circle_path(rect)
        lap_ticks = self.EFFECT_LAP_TICKS.get(self._processing_style, 20)
        head = round((self._phase % lap_ticks) * len(points) / lap_ticks)
        if self._processing_style == 2:
            self._draw_comet(draw, points, head, 0.55, (255, 176, 18), scale * 2.4)
            self._draw_comet(draw, points, head, 0.11, (255, 224, 126), scale * 3.0)
            return
        if self._processing_style == 3:
            self._draw_comet(draw, points, head, 0.32, (0, 113, 227), scale * 2.6)
            self._draw_comet(
                draw, points, head + len(points) // 2, 0.32, (255, 149, 0), scale * 2.6
            )
            return
        palette = (
            (41, 153, 255),
            (184, 237, 255),
            (204, 107, 255),
            (255, 89, 140),
            (255, 184, 51),
            (41, 153, 255),
        )
        bands = 30
        line_width = max(1, round(scale * 2.2))
        count = len(points)
        for band in range(bands):
            start = head + round(count * band / bands)
            stop = head + round(count * (band + 1) / bands)
            palette_position = band * (len(palette) - 1) / bands
            palette_index = min(len(palette) - 2, int(palette_position))
            color = self._mix(
                palette[palette_index + 1],
                palette[palette_index],
                palette_position - palette_index,
            )
            segment = [points[index % count] for index in range(start, stop + 1)]
            if len(segment) >= 2:
                draw.line(segment, fill=_rgba(*color), width=line_width, joint="curve")
        self._draw_comet(draw, points, head, 0.10, (225, 250, 255), scale * 2.0)

    def _s(self, value: int | float) -> int:
        return scale_for_dpi(value, getattr(self, "_dpi", 96))

    def _push(self) -> None:
        if self.ready:
            self._surface.update(self._hwnd_value, self._render())

    def _request_repaint(self) -> None:
        if self.ready:
            win32gui.PostMessage(self._hwnd_value, WM_BALL_REPAINT, 0, 0)

    def _hwnd(self, timeout: float = 10.0) -> int:
        if not self._ready.wait(timeout) or not self.ready:
            raise TimeoutError("Mini ball window is unavailable")
        return self._hwnd_value

    def _run(self) -> None:
        window_class = win32gui.WNDCLASS()
        window_class.hInstance = win32api.GetModuleHandle(None)
        window_class.lpszClassName = self._class_name
        window_class.lpfnWndProc = self._wndproc
        window_class.hCursor = win32gui.LoadCursor(0, win32con.IDC_HAND)
        atom = win32gui.RegisterClass(window_class)
        try:
            self._hwnd_value = win32gui.CreateWindowEx(
                win32con.WS_EX_TOPMOST
                | win32con.WS_EX_TOOLWINDOW
                | win32con.WS_EX_NOACTIVATE
                | win32con.WS_EX_LAYERED,
                atom,
                "OneTalk Mini",
                win32con.WS_POPUP,
                -10000,
                -10000,
                self.display_size,
                self.display_size,
                0,
                0,
                window_class.hInstance,
                None,
            )
            self._dpi = dpi_for_window(self._hwnd_value)
            self._size = scale_for_dpi(self.BTN_SIZE, self._dpi)
            self._push()
            ctypes.windll.user32.SetTimer(self._hwnd_value, 1, TIMER_INTERVAL_MS, None)
            self._ready.set()
            win32gui.PumpMessages()
        finally:
            self._ready.set()
            self._surface.release()
            try:
                win32gui.UnregisterClass(self._class_name, window_class.hInstance)
            except win32gui.error:
                pass

    def _wndproc(self, hwnd, message, wparam, lparam):
        if message == WM_BALL_REPAINT:
            self._push()
            return 0
        if message == win32con.WM_TIMER:
            if self._processing or self._recording:
                # Advance by wall-clock time in 80 ms tick units: WM_TIMER is
                # low priority and coalesces under load, so a late tick lands
                # on the right spot instead of stalling the motion one slot.
                now = time.monotonic()
                last = self._last_tick
                self._last_tick = now
                if last is not None:
                    self._phase += (now - last) / TICK_SECONDS
                self._push()
            else:
                self._last_tick = None
            return 0
        if message == WM_DPICHANGED:
            self._dpi = win32api.HIWORD(wparam) or win32api.LOWORD(wparam) or 96
            self._size = scale_for_dpi(self.BTN_SIZE, self._dpi)
            left, top = suggested_dpi_position(lparam) or self.position()
            win32gui.SetWindowPos(
                hwnd,
                win32con.HWND_TOPMOST,
                left,
                top,
                self.display_size,
                self.display_size,
                win32con.SWP_NOACTIVATE,
            )
            self._push()
            return 0
        if message == win32con.WM_MOUSEMOVE:
            self._track_mouse_leave(hwnd)
            if not self._hovered:
                self._hovered = True
                self._push()
        if message == WM_MOUSELEAVE:
            self._tracking_mouse = False
            if self._hovered:
                self._hovered = False
                self._push()
            return 0
        if message == win32con.WM_LBUTTONDOWN:
            self._cursor_origin = win32gui.GetCursorPos()
            self._drag_origin = self.position()
            self._is_being_dragged = False
            win32gui.SetCapture(hwnd)
            return 0
        if message == win32con.WM_MOUSEMOVE and self._cursor_origin and wparam & win32con.MK_LBUTTON:
            cursor = win32gui.GetCursorPos()
            dx = cursor[0] - self._cursor_origin[0]
            dy = cursor[1] - self._cursor_origin[1]
            if self._is_being_dragged or math.hypot(dx, dy) >= 4:
                self._is_being_dragged = True
                origin = self._drag_origin or self.position()
                self.move(origin[0] + dx, origin[1] + dy)
            return 0
        if message == win32con.WM_LBUTTONUP:
            win32gui.ReleaseCapture()
            x = round(win32api.LOWORD(lparam) * self.BTN_SIZE / max(1, self.display_size))
            y = round(win32api.HIWORD(lparam) * self.BTN_SIZE / max(1, self.display_size))
            dragged = self._is_being_dragged
            self._cursor_origin = None
            self._drag_origin = None
            self._is_being_dragged = False
            if not dragged:
                callback = self._on_restore if x >= 38 and y <= 22 else self._on_toggle
                if callback:
                    threading.Thread(target=callback, daemon=True).start()
            return 0
        if message == win32con.WM_CLOSE:
            win32gui.DestroyWindow(hwnd)
            return 0
        if message == win32con.WM_DESTROY:
            ctypes.windll.user32.KillTimer(hwnd, 1)
            self._hwnd_value = 0
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    def _track_mouse_leave(self, hwnd: int) -> None:
        if self._tracking_mouse:
            return
        event = _TrackMouseEvent(
            ctypes.sizeof(_TrackMouseEvent),
            TME_LEAVE,
            hwnd,
            0,
        )
        self._tracking_mouse = bool(
            ctypes.windll.user32.TrackMouseEvent(ctypes.byref(event))
        )

    def setup(self) -> None:
        left = win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
        top = win32api.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
        width = win32api.GetSystemMetrics(win32con.SM_CXVIRTUALSCREEN)
        height = win32api.GetSystemMetrics(win32con.SM_CYVIRTUALSCREEN)
        self.move(left + width - self.display_size - self._s(18), top + int(height * 0.45))
        self.show()

    def set_recording_state(self, active: bool) -> None:
        self._recording = bool(active)
        if active:
            self._processing = False
        self._request_repaint()

    def set_processing_state(self, active: bool, style: int = 2) -> None:
        self._processing = bool(active)
        self._processing_style = style if style in (2, 3, 4) else 2
        self._request_repaint()

    def move(self, x: float, y: float) -> None:
        if not self.ready:
            return
        monitor = win32api.MonitorFromPoint((int(x), int(y)), win32con.MONITOR_DEFAULTTONEAREST)
        left, top, right, bottom = win32api.GetMonitorInfo(monitor)["Work"]
        x = min(max(int(x), left), right - self.display_size)
        y = min(max(int(y), top), bottom - self.display_size)
        win32gui.SetWindowPos(
            self._hwnd_value,
            win32con.HWND_TOPMOST,
            x,
            y,
            self.display_size,
            self.display_size,
            win32con.SWP_NOACTIVATE,
        )

    def position(self) -> tuple[int, int]:
        if not self.ready:
            return (0, 0)
        left, top, _right, _bottom = win32gui.GetWindowRect(self._hwnd_value)
        return left, top

    def show(self) -> None:
        if self.ready:
            win32gui.ShowWindow(self._hwnd_value, win32con.SW_SHOWNOACTIVATE)
            self._push()

    def hide(self) -> None:
        if self.ready:
            win32gui.ShowWindow(self._hwnd_value, win32con.SW_HIDE)

    def destroy(self) -> None:
        if self.ready:
            win32gui.PostMessage(self._hwnd_value, win32con.WM_CLOSE, 0, 0)
        if self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=2)






