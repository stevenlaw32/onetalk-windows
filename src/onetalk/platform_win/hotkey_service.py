from __future__ import annotations

import threading
from collections.abc import Callable

from .hotkey import GlobalHotkey


class HotkeyService:
    """Toggle-style facade used by the desktop recording coordinator."""

    def __init__(
        self,
        on_start: Callable[[], None] | None = None,
        on_stop: Callable[[], None] | None = None,
        combo: str = "ctrl+shift+z",
    ) -> None:
        self._on_start = on_start
        self._on_stop = on_stop
        self._combo = combo
        self._global: GlobalHotkey | None = None
        self._is_active = False
        self._lock = threading.RLock()
        self._operation_lock = threading.RLock()
        self._toggle_lock = threading.Lock()

    @property
    def is_active(self) -> bool:
        with self._lock:
            return self._is_active

    @property
    def combo(self) -> str:
        with self._lock:
            return self._combo

    @property
    def is_registered(self) -> bool:
        with self._lock:
            return bool(self._global and self._global.is_running)

    def start(self) -> None:
        with self._operation_lock:
            stale = None
            with self._lock:
                if self._global is not None:
                    if self._global.is_running:
                        return
                    stale = self._global
                combo = self._combo
            if stale is not None:
                stale.stop()
                with self._lock:
                    if self._global is stale:
                        self._global = None
                        self._is_active = False
            hotkey = GlobalHotkey(combo, self._toggle)
            try:
                hotkey.start()
            except Exception:
                try:
                    hotkey.stop()
                except Exception as cleanup_error:
                    with self._lock:
                        self._global = hotkey
                    raise RuntimeError(
                        "Global hotkey startup cleanup failed"
                    ) from cleanup_error
                raise
            if not hotkey.is_running:
                hotkey.stop()
                raise RuntimeError(f"Global hotkey stopped during registration: {combo}")
            with self._lock:
                self._global = hotkey

    def stop(self) -> None:
        with self._operation_lock:
            with self._lock:
                hotkey = self._global
            if hotkey is not None:
                hotkey.stop()
            with self._lock:
                if self._global is hotkey:
                    self._global = None
                self._is_active = False

    def set_active(self, active: bool) -> None:
        with self._lock:
            self._is_active = bool(active)

    def activate(self) -> bool:
        with self._lock:
            if self._is_active:
                return True
        result = self._on_start() if self._on_start else True
        active = True if result is None else bool(result)
        self.set_active(active)
        return active

    def deactivate(self) -> bool:
        with self._lock:
            if not self._is_active:
                return False
        result = self._on_stop() if self._on_stop else False
        active = False if result is None else bool(result)
        self.set_active(active)
        return active

    def run_loop_ready(self) -> None:
        """Compatibility no-op; RegisterHotKey owns its message loop thread."""

    def set_hotkey(self, combo: str, *, ensure_running: bool = False) -> None:
        combo = str(combo or "").strip()
        if not combo:
            raise ValueError("Hotkey is empty")
        with self._operation_lock:
            stale = None
            with self._lock:
                old_combo = self._combo
                was_running = bool(self._global and self._global.is_running)
                if self._global is not None and not was_running:
                    stale = self._global
            if stale is not None:
                stale.stop()
                with self._lock:
                    if self._global is stale:
                        self._global = None
                        self._is_active = False
            if combo.casefold() == old_combo.casefold():
                if ensure_running and not was_running:
                    self.start()
                return
            if was_running:
                self.stop()
            with self._lock:
                self._combo = combo
            try:
                if was_running or ensure_running:
                    self.start()
            except Exception:
                self.stop()
                with self._lock:
                    self._combo = old_combo
                if was_running:
                    self.start()
                raise

    def _toggle(self) -> None:
        with self._toggle_lock:
            with self._lock:
                active = self._is_active
            if active:
                self.deactivate()
            else:
                self.activate()
