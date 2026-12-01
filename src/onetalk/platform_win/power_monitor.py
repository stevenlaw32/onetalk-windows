from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Callable

import win32api
import win32con
import win32gui


WM_POWERBROADCAST = 0x0218
PBT_APMSUSPEND = 0x0004
PBT_APMRESUMEAUTOMATIC = 0x0012
PBT_APMRESUMESUSPEND = 0x0007


class PowerMonitor:
    """Receive Windows suspend/resume broadcasts on a hidden message window."""

    def __init__(
        self,
        on_suspend: Callable[[], None] | None = None,
        on_resume: Callable[[], None] | None = None,
    ) -> None:
        self._on_suspend = on_suspend
        self._on_resume = on_resume
        self._thread: threading.Thread | None = None
        self._hwnd = 0
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._suspended = False
        self._callback_lock = threading.Lock()
        self._class_name = f"OneTalkPower_{os.getpid()}_{uuid.uuid4().hex}"

    def start(self, timeout: float = 3.0) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._ready.clear()
        self._startup_error = None
        self._thread = threading.Thread(
            target=self._run,
            name="OneTalkPowerMonitor",
            daemon=True,
        )
        self._thread.start()
        if not self._ready.wait(timeout):
            raise TimeoutError("Power monitor startup timed out")
        if self._startup_error is not None:
            raise RuntimeError("Power monitor startup failed") from self._startup_error
        if not self._hwnd or not self._thread.is_alive():
            raise RuntimeError("Power monitor did not create its message window")

    def stop(self, timeout: float = 3.0) -> None:
        hwnd = self._hwnd
        if hwnd:
            win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
        thread = self._thread
        if thread and thread.is_alive():
            thread.join(timeout)

    def _dispatch(self, callback: Callable[[], None] | None) -> None:
        if callback:
            def invoke():
                with self._callback_lock:
                    callback()

            threading.Thread(target=invoke, daemon=True).start()

    def _wndproc(self, hwnd, message, wparam, lparam):
        if message == WM_POWERBROADCAST:
            if wparam == PBT_APMSUSPEND:
                if not self._suspended:
                    self._suspended = True
                    self._dispatch(self._on_suspend)
            elif wparam in (PBT_APMRESUMEAUTOMATIC, PBT_APMRESUMESUSPEND):
                if self._suspended:
                    self._suspended = False
                    self._dispatch(self._on_resume)
            return 1
        if message == win32con.WM_DESTROY:
            self._hwnd = 0
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, message, wparam, lparam)

    def _run(self) -> None:
        window_class = win32gui.WNDCLASS()
        window_class.hInstance = win32api.GetModuleHandle(None)
        window_class.lpszClassName = self._class_name
        window_class.lpfnWndProc = self._wndproc
        atom = 0
        try:
            atom = win32gui.RegisterClass(window_class)
            self._hwnd = win32gui.CreateWindow(
                atom,
                self._class_name,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                window_class.hInstance,
                None,
            )
            self._ready.set()
            win32gui.PumpMessages()
        except BaseException as exc:
            self._startup_error = exc
        finally:
            self._ready.set()
            if atom:
                try:
                    win32gui.UnregisterClass(self._class_name, window_class.hInstance)
                except win32gui.error:
                    pass
