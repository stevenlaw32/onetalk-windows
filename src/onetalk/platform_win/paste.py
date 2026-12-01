from __future__ import annotations

import time
from dataclasses import dataclass

import pyperclip
import win32gui
import win32process

from .keyboard import send_ctrl_v
from .windowing import WindowRef, activate_window, focused_window_for


@dataclass(frozen=True)
class PasteResult:
    activated: bool
    pasted: bool
    target: WindowRef | None


class SmartPaste:
    def __init__(self) -> None:
        self._target: WindowRef | None = None
        self._focus_hwnd: int | None = None

    @property
    def target(self) -> WindowRef | None:
        return self._target

    def arm(
        self,
        *,
        exclude_process_id: int | None = None,
        fallback_hwnd: int | None = None,
    ) -> WindowRef | None:
        target = WindowRef.foreground()
        if target is not None and exclude_process_id is not None:
            if target.process_id == exclude_process_id:
                target = None
        if target is None and fallback_hwnd and win32gui.IsWindow(fallback_hwnd):
            target = WindowRef.from_hwnd(fallback_hwnd)
        self._target = target
        self._focus_hwnd = focused_window_for(target.hwnd) if target else None
        return self._target

    def set_target(self, hwnd: int) -> WindowRef:
        self._target = WindowRef.from_hwnd(hwnd)
        self._focus_hwnd = focused_window_for(hwnd)
        return self._target

    def paste(self, text: str, focus_delay: float = 0.08) -> PasteResult:
        target = self._target
        return self._paste_to_target(target, self._focus_hwnd, text, focus_delay)

    @staticmethod
    def _target_is_current(
        target: WindowRef | None,
        focus_hwnd: int | None,
    ) -> bool:
        if target is None or not win32gui.IsWindow(target.hwnd):
            return False
        try:
            _, process_id = win32process.GetWindowThreadProcessId(target.hwnd)
        except win32gui.error:
            return False
        if process_id != target.process_id:
            return False
        if focus_hwnd:
            if not win32gui.IsWindow(focus_hwnd):
                return False
            if focus_hwnd != target.hwnd and not win32gui.IsChild(
                target.hwnd, focus_hwnd
            ):
                return False
        return True

    @staticmethod
    def _paste_to_target(
        target: WindowRef | None,
        focus_hwnd: int | None,
        text: str,
        focus_delay: float,
    ) -> PasteResult:
        if not SmartPaste._target_is_current(target, focus_hwnd):
            return PasteResult(False, False, target)

        pyperclip.copy(text)
        activated = activate_window(target.hwnd, focus_hwnd=focus_hwnd)
        if not activated:
            return PasteResult(False, False, target)
        time.sleep(focus_delay)
        if not SmartPaste._target_is_current(target, focus_hwnd):
            return PasteResult(True, False, target)
        if win32gui.GetForegroundWindow() != target.hwnd:
            return PasteResult(True, False, target)
        if focus_hwnd and focused_window_for(target.hwnd) != focus_hwnd:
            return PasteResult(True, False, target)
        send_ctrl_v()
        return PasteResult(True, True, target)

    def trigger(self, text: str | None = None) -> PasteResult:
        target = self._target
        focus_hwnd = self._focus_hwnd
        self._target = None
        self._focus_hwnd = None
        expected_text = pyperclip.paste() if text is None else text
        return self._paste_to_target(target, focus_hwnd, expected_text, 0.08)

    def cancel(self) -> None:
        self._target = None
        self._focus_hwnd = None
