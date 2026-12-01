from __future__ import annotations

import threading
import time
from dataclasses import asdict, dataclass

import numpy as np
import sounddevice as sd


@dataclass(frozen=True)
class AudioProbeResult:
    device_count: int
    default_input: object
    frames: int
    peak_rms: float
    stream_started: bool
    error: str | None = None

    def to_dict(self) -> dict[str, object]:
        return asdict(self)


def probe_default_input(duration: float = 0.6, sample_rate: int = 16000) -> AudioProbeResult:
    frames_seen = 0
    peak_rms = 0.0
    lock = threading.Lock()

    def callback(indata, frames, _time_info, _status):
        nonlocal frames_seen, peak_rms
        samples = np.asarray(indata, dtype=np.float32)
        rms = float(np.sqrt(np.mean(np.square(samples)))) if samples.size else 0.0
        with lock:
            frames_seen += int(frames)
            peak_rms = max(peak_rms, rms)

    try:
        with sd.InputStream(
            samplerate=sample_rate,
            channels=1,
            dtype="float32",
            blocksize=1600,
            callback=callback,
        ):
            time.sleep(duration)
        return AudioProbeResult(
            device_count=len(sd.query_devices()),
            default_input=sd.default.device[0],
            frames=frames_seen,
            peak_rms=peak_rms,
            stream_started=frames_seen > 0,
        )
    except Exception as exc:
        return AudioProbeResult(
            device_count=len(sd.query_devices()),
            default_input=sd.default.device[0],
            frames=frames_seen,
            peak_rms=peak_rms,
            stream_started=False,
            error=f"{type(exc).__name__}: {exc}",
        )
