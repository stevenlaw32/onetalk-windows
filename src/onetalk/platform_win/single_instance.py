from __future__ import annotations

import ctypes
import os
import threading
import time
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
kernel32.K32EnumProcesses.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
kernel32.K32EnumProcesses.restype = wintypes.BOOL
kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL

SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _process_ids() -> list[int]:
    size = 1024
    while True:
        buffer = (wintypes.DWORD * size)()
        returned = wintypes.DWORD()
        if not kernel32.K32EnumProcesses(buffer, ctypes.sizeof(buffer), ctypes.byref(returned)):
            raise ctypes.WinError(ctypes.get_last_error())
        count = returned.value // ctypes.sizeof(wintypes.DWORD)
        if count < size:
            return list(buffer[:count])
        size *= 2


def _process_image(handle) -> str:
    length = wintypes.DWORD(32768)
    buffer = ctypes.create_unicode_buffer(length.value)
    if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
        return ""
    return buffer.value


def wait_for_peer_processes_exit(executable: str, timeout: float) -> bool:
    """Wait until no other process runs from ``executable``.

    The primary releases its mutex before Python and WebView teardown finish,
    so an installer that only watches the mutex can still find files in use.
    """
    target = os.path.normcase(os.path.abspath(executable))
    own_pid = os.getpid()
    deadline = time.monotonic() + max(0.0, timeout)
    handles = []
    try:
        for pid in _process_ids():
            if pid in (0, own_pid):
                continue
            handle = kernel32.OpenProcess(
                SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid
            )
            if not handle:
                continue
            image = _process_image(handle)
            if image and os.path.normcase(os.path.abspath(image)) == target:
                handles.append(handle)
            else:
                kernel32.CloseHandle(handle)
        for handle in handles:
            remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
            if kernel32.WaitForSingleObject(handle, remaining_ms) != WAIT_OBJECT_0:
                return False
        return True
    finally:
        for handle in handles:
            kernel32.CloseHandle(handle)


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
