from __future__ import annotations

import ctypes
import threading
from ctypes import wintypes

import win32con
import win32gui


ERROR_ALREADY_EXISTS = 183
WAIT_OBJECT_0 = 0
MUTEX_NAME = "Local\\OneTalk.Windows.Desktop"

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateMutexW.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
kernel32.CreateEventW.restype = wintypes.HANDLE
kernel32.SetEvent.argtypes = [wintypes.HANDLE]
kernel32.SetEvent.restype = wintypes.BOOL
kernel32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
kernel32.WaitForSingleObject.restype = wintypes.DWORD


class SingleInstance:
    def __init__(self, name: str = MUTEX_NAME) -> None:
        ctypes.set_last_error(0)
        self._handle = kernel32.CreateMutexW(None, False, name)
        if not self._handle:
            raise ctypes.WinError()
        self.is_primary = ctypes.get_last_error() != ERROR_ALREADY_EXISTS
        self._activation_event = kernel32.CreateEventW(None, False, False, f"{name}.Activate")
        if not self._activation_event:
            kernel32.CloseHandle(self._handle)
            raise ctypes.WinError()
        self._shutdown_event = kernel32.CreateEventW(None, False, False, f"{name}.Shutdown")
        if not self._shutdown_event:
            kernel32.CloseHandle(self._activation_event)
            kernel32.CloseHandle(self._handle)
            raise ctypes.WinError()
        self._listener_stop = threading.Event()
        self._listener: threading.Thread | None = None

    def start_activation_listener(self, callback, shutdown_callback=None) -> None:
        if not self.is_primary or (self._listener and self._listener.is_alive()):
            return

        def listen():
            while not self._listener_stop.is_set():
                if kernel32.WaitForSingleObject(self._activation_event, 250) == WAIT_OBJECT_0:
                    if self._listener_stop.is_set():
                        break
                    callback()
                if (
                    shutdown_callback is not None
                    and kernel32.WaitForSingleObject(self._shutdown_event, 0)
                    == WAIT_OBJECT_0
                ):
                    shutdown_callback()

        self._listener = threading.Thread(
            target=listen,
            name="OneTalkSingleInstanceActivation",
            daemon=True,
        )
        self._listener.start()

    def activate_existing(self, title: str = "OneTalk") -> bool:
        if self._activation_event and kernel32.SetEvent(self._activation_event):
            return True
        hwnd = win32gui.FindWindow(None, title)
        if not hwnd:
            return False
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except win32gui.error:
            pass
        return True

    def request_existing_shutdown(self) -> bool:
        return bool(self._shutdown_event and kernel32.SetEvent(self._shutdown_event))

    def close(self) -> None:
        self._listener_stop.set()
        if self._activation_event and self._listener and self._listener.is_alive():
            kernel32.SetEvent(self._activation_event)
            kernel32.SetEvent(self._shutdown_event)
        if self._listener and self._listener.is_alive():
            self._listener.join(timeout=1)
        if self._activation_event:
            kernel32.CloseHandle(self._activation_event)
            self._activation_event = None
        if self._shutdown_event:
            kernel32.CloseHandle(self._shutdown_event)
            self._shutdown_event = None
        if self._handle:
            kernel32.CloseHandle(self._handle)
            self._handle = None

    def __enter__(self) -> "SingleInstance":
        return self

    def __exit__(self, *_args) -> None:
        self.close()
