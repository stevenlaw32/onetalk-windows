from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any


@dataclass
class RecordingRun:
    generation: int
    sid: str
    source: str
    smart_paste: Any = None
    overlay_mode: str = "waveform"
    delivery_hwnd: int | None = None
    primary_texts: list[str] = field(default_factory=list)
    secondary_texts: list[str] = field(default_factory=list)
    primary_partial: str = ""
    secondary_partial: str = ""
    rms_sum: float = 0.0
    rms_count: int = 0
    rms_total_count: int = 0
    cancelled: bool = False
    accepting: bool = True
    state: str = "recording"
    started_at: float = field(default_factory=time.time)
    _lock: threading.RLock = field(default_factory=threading.RLock, repr=False)

    def collect(self, text: str, is_final: bool, is_secondary: bool) -> None:
        with self._lock:
            if not self.accepting:
                return
            if is_secondary:
                if is_final:
                    self.secondary_texts.append(text)
                    self.secondary_partial = ""
                else:
                    self.secondary_partial = text
            elif is_final:
                self.primary_texts.append(text)
                self.primary_partial = ""
            else:
                self.primary_partial = text

    def finish_collection(self) -> tuple[str, str]:
        with self._lock:
            if self.secondary_partial:
                self.secondary_texts.append(self.secondary_partial)
                self.secondary_partial = ""
            if self.primary_partial:
                self.primary_texts.append(self.primary_partial)
                self.primary_partial = ""
            self.accepting = False
            if self.state != "cancelled":
                self.state = "finalizing"
            return "".join(self.primary_texts), "".join(self.secondary_texts)

    def begin_stop(self, cancelled: bool = False) -> bool:
        cancel_paste = False
        with self._lock:
            if cancelled:
                if self.state in {"cancelled", "done"}:
                    return False
                self.cancelled = True
                self.accepting = False
                self.state = "cancelled"
                cancel_paste = True
            else:
                if self.state != "recording":
                    return False
                self.state = "stopping"
        if cancel_paste and self.smart_paste is not None:
            self.smart_paste.cancel()
        return True

    def mark_done(self) -> None:
        with self._lock:
            if self.state != "cancelled":
                self.state = "done"

    def partials(self) -> tuple[str, str]:
        with self._lock:
            return self.primary_partial, self.secondary_partial

    def collect_rms(self, rms: float) -> None:
        with self._lock:
            if self.state == "recording" and not self.cancelled:
                level = max(0.0, float(rms))
                self.rms_total_count += 1
                if level >= 0.002:
                    self.rms_sum += level
                    self.rms_count += 1

    def is_low_volume(self, threshold: float = 0.015) -> bool:
        with self._lock:
            return self.rms_count > 0 and (self.rms_sum / self.rms_count) < threshold

    def cancel(self) -> None:
        self.begin_stop(cancelled=True)

    def is_active(self) -> bool:
        with self._lock:
            return self.accepting and not self.cancelled

    def blocks_restart(self) -> bool:
        with self._lock:
            return self.state not in {"done", "cancelled"}

    def is_recording_phase(self) -> bool:
        with self._lock:
            return self.state == "recording" and self.accepting and not self.cancelled
