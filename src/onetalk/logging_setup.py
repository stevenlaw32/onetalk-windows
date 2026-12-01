from __future__ import annotations

import faulthandler
import io
import os
import sys
import threading
from datetime import datetime
from pathlib import Path
from typing import TextIO

from .paths import ensure_app_dirs


MAX_LOG_BYTES = 5 * 1024 * 1024
_fault_stream: TextIO | None = None
_fault_lock = threading.RLock()


def _rotate(log_path: Path) -> None:
    if not log_path.exists() or log_path.stat().st_size <= MAX_LOG_BYTES:
        return
    backup = log_path.with_name(f"{log_path.name}.1")
    backup.unlink(missing_ok=True)
    log_path.replace(backup)


class TimestampedTee(io.TextIOBase):
    def __init__(self, console: TextIO | None, file_stream: TextIO):
        self._console = console
        self._file = file_stream
        self._lock = threading.RLock()
        self._line_start = True

    @property
    def encoding(self) -> str:
        return "utf-8"

    def writable(self) -> bool:
        return True

    def write(self, text: str | bytes) -> int:
        if not text:
            return 0
        if isinstance(text, bytes):
            text = text.decode("utf-8", errors="replace")
        with self._lock:
            if self._console is not None:
                self._console.write(text)
            for chunk in text.splitlines(keepends=True):
                if self._line_start:
                    stamp = datetime.now().strftime("%m-%d %H:%M:%S.%f")[:-3]
                    self._file.write(f"{stamp} ")
                self._file.write(chunk)
                self._line_start = chunk.endswith(("\n", "\r"))
            self._file.flush()
        return len(text)

    def flush(self) -> None:
        with self._lock:
            if self._console is not None:
                self._console.flush()
            self._file.flush()


def setup_file_logging(*, enable_fault_handler: bool = True) -> Path:
    """Tee stdout/stderr to the rotating application log."""
    global _fault_stream
    log_path = ensure_app_dirs()["logs"] / "onetalk.log"
    if getattr(sys, "_onetalk_log_tee_installed", False):
        return log_path
    sys._onetalk_log_tee_installed = True
    _rotate(log_path)
    stream = log_path.open("a", encoding="utf-8", buffering=1)
    _fault_stream = stream
    sys.stdout = TimestampedTee(sys.__stdout__, stream)
    sys.stderr = TimestampedTee(sys.__stderr__, stream)
    if enable_fault_handler:
        faulthandler.enable(stream)
    print(f"===== startup pid={os.getpid()} =====", flush=True)
    return log_path


def pause_native_fault_logging() -> None:
    """Pause faulthandler around pywebview's handled WebView2 COM exceptions."""
    with _fault_lock:
        if faulthandler.is_enabled():
            faulthandler.disable()


def resume_native_fault_logging() -> None:
    """Restore native crash logging after WebView2 initialization."""
    with _fault_lock:
        if _fault_stream is not None and not faulthandler.is_enabled():
            faulthandler.enable(_fault_stream)
