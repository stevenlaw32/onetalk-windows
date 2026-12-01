from __future__ import annotations

import ctypes
import queue
import threading
from collections.abc import Callable
from ctypes import wintypes


WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000


class MSG(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND),
        ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM),
        ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD),
        ("pt", wintypes.POINT),
    ]


# Keep these bindings private to the hotkey thread. Other native UI modules
# bind GetMessageW to wintypes.MSG on the shared ctypes.windll object.
user32 = ctypes.WinDLL("user32", use_last_error=True)
user32.RegisterHotKey.argtypes = (
    wintypes.HWND,
    ctypes.c_int,
    wintypes.UINT,
    wintypes.UINT,
)
user32.RegisterHotKey.restype = wintypes.BOOL
user32.UnregisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int)
user32.UnregisterHotKey.restype = wintypes.BOOL
user32.GetMessageW.argtypes = (
    ctypes.POINTER(MSG),
    wintypes.HWND,
    wintypes.UINT,
    wintypes.UINT,
)
user32.GetMessageW.restype = ctypes.c_int
user32.PostThreadMessageW.argtypes = (
    wintypes.DWORD,
    wintypes.UINT,
    wintypes.WPARAM,
    wintypes.LPARAM,
)
user32.PostThreadMessageW.restype = wintypes.BOOL

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.GetCurrentThreadId.argtypes = ()
kernel32.GetCurrentThreadId.restype = wintypes.DWORD


def parse_hotkey(combo: str) -> tuple[int, int]:
    tokens = [token.strip().lower() for token in combo.split("+") if token.strip()]
    if not tokens:
        raise ValueError("Hotkey is empty")

    modifiers = MOD_NOREPEAT
    key: int | None = None
    modifier_map = {
        "ctrl": MOD_CONTROL,
        "control": MOD_CONTROL,
        "shift": MOD_SHIFT,
        "alt": MOD_ALT,
        "win": MOD_WIN,
        "windows": MOD_WIN,
    }
    for token in tokens:
        if token in modifier_map:
            modifiers |= modifier_map[token]
            continue
        if key is not None:
            raise ValueError(f"Hotkey has multiple keys: {combo}")
        if len(token) == 1 and token.isalnum():
            key = ord(token.upper())
        elif token.startswith("f") and token[1:].isdigit() and 1 <= int(token[1:]) <= 24:
            key = 0x70 + int(token[1:]) - 1
        elif token == "space":
            key = 0x20
        else:
            raise ValueError(f"Unsupported hotkey key: {token}")

    if key is None:
        raise ValueError(f"Hotkey has no regular key: {combo}")
    has_modifier = bool(modifiers & (MOD_ALT | MOD_CONTROL | MOD_SHIFT | MOD_WIN))
    is_function_key = 0x70 <= key <= 0x87
    if not has_modifier and not is_function_key:
        raise ValueError("Letters, numbers, and Space require a modifier")
    return modifiers, key


class GlobalHotkey:
    def __init__(self, combo: str, callback: Callable[[], None]):
        self.combo = combo
        self.callback = callback
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._ready = threading.Event()
        self._stopped = threading.Event()
        self._cancel_start = threading.Event()
        self._error: BaseException | None = None
        self._hotkey_id = 0x4F54
        self._callback_queue: queue.Queue[object] = queue.Queue()
        self._callback_stop = threading.Event()
        self._callback_thread: threading.Thread | None = None
        self._callback_sentinel = object()

    @property
    def is_running(self) -> bool:
        return bool(
            self._thread
            and self._thread.is_alive()
            and not self._stopped.is_set()
        )

    def start(self, timeout: float = 3.0) -> None:
        if self._thread and self._thread.is_alive():
            return
        parse_hotkey(self.combo)
        self._ready.clear()
        self._stopped.clear()
        self._cancel_start.clear()
        self._error = None
        self._thread_id = 0
        self._callback_stop.clear()
        self._callback_queue = queue.Queue()
        self._callback_thread = threading.Thread(
            target=self._run_callbacks,
            name="OneTalkHotkeyDispatch",
            daemon=True,
        )
        self._callback_thread.start()
        self._thread = threading.Thread(target=self._run, name="OneTalkHotkey", daemon=True)
        self._thread.start()
        if not self._ready.wait(timeout):
            self._cancel_start.set()
            if self._thread_id:
                user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
            if not self._stopped.wait(timeout):
                raise TimeoutError(
                    "Global hotkey registration timed out and cancellation did not finish"
                )
            self._thread.join(timeout=0.2)
            raise TimeoutError("Global hotkey registration timed out")
        if self._error:
            raise RuntimeError(f"Global hotkey registration failed: {self.combo}") from self._error

    def _run(self) -> None:
        modifiers, key = parse_hotkey(self.combo)
        self._thread_id = kernel32.GetCurrentThreadId()
        registered = False
        try:
            if self._cancel_start.is_set():
                return
            if not user32.RegisterHotKey(None, self._hotkey_id, modifiers, key):
                raise ctypes.WinError(ctypes.get_last_error())
            registered = True
            if self._cancel_start.is_set():
                return
            self._ready.set()
            message = MSG()
            while True:
                result = user32.GetMessageW(ctypes.byref(message), None, 0, 0)
                if result == -1:
                    raise ctypes.WinError(ctypes.get_last_error())
                if result == 0:
                    break
                if message.message == WM_HOTKEY and message.wParam == self._hotkey_id:
                    self._callback_queue.put_nowait(object())
        except BaseException as exc:
            self._error = exc
            self._ready.set()
        finally:
            if registered:
                user32.UnregisterHotKey(None, self._hotkey_id)
            self._callback_stop.set()
            self._callback_queue.put_nowait(self._callback_sentinel)
            self._stopped.set()

    def _run_callbacks(self) -> None:
        while True:
            item = self._callback_queue.get()
            if item is self._callback_sentinel or self._callback_stop.is_set():
                return
            try:
                self.callback()
            except Exception as exc:
                # A transient recording/provider failure must not unregister
                # the global hotkey for the rest of the process lifetime.
                self._error = exc

    def stop(self, timeout: float = 3.0) -> None:
        if not self._thread or not self._thread.is_alive():
            return
        posted = user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if not posted and not self._stopped.is_set():
            raise ctypes.WinError(ctypes.get_last_error())
        if not self._stopped.wait(timeout):
            raise TimeoutError("Global hotkey message thread did not stop")
        self._thread.join(timeout=0.2)
        if self._thread.is_alive():
            raise TimeoutError("Global hotkey message thread did not exit")
        self._callback_stop.set()
        self._callback_queue.put_nowait(self._callback_sentinel)

    def __enter__(self) -> "GlobalHotkey":
        self.start()
        return self

    def __exit__(self, *_: object) -> None:
        self.stop()
