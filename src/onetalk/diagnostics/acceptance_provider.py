"""Deterministic ASR provider used only by frozen release acceptance."""

from __future__ import annotations

import os
import threading

from onetalk.core.asr_providers import ASRCapabilities, ASRProvider


_metrics_lock = threading.RLock()
_metrics = {}


def acceptance_text(prefix: str) -> str:
    canary = os.environ.get("ONETALK_ACCEPTANCE_CANARY", "").strip()
    return f"{prefix} {canary}" if canary else prefix


def reset_acceptance_metrics():
    with _metrics_lock:
        _metrics.clear()


def get_acceptance_metrics():
    with _metrics_lock:
        return {channel: dict(values) for channel, values in _metrics.items()}


class AcceptanceSession:
    def __init__(self, config, sink):
        self.config = config
        self.sink = sink
        self.frames = 0
        self.aborted = False
        self.channel = config.channel
        with _metrics_lock:
            _metrics[self.channel] = {
                "frames": 0,
                "final_emitted": False,
                "aborted": False,
            }

    def start(self):
        self.sink.on_open()

    def send_audio(self, _pcm):
        with _metrics_lock:
            if not self.aborted:
                self.frames += 1
                _metrics[self.channel]["frames"] = self.frames

    def stop(self, timeout=5.0):
        with _metrics_lock:
            if self.aborted:
                return
            has_audio = self.frames > 0
            _metrics[self.channel]["final_emitted"] = has_audio
        if not has_audio:
            self.sink.on_error("acceptance ASR received no audio frames")
            self.sink.on_completed()
            self.sink.on_closed()
            return
        self.sink.on_final(acceptance_text("自动化验收语音"))
        self.sink.on_completed()
        self.sink.on_closed()

    def abort(self):
        with _metrics_lock:
            self.aborted = True
            _metrics[self.channel]["aborted"] = True
        self.sink.on_closed()


class AcceptanceAliyunProvider(ASRProvider):
    name = "aliyun"
    display_name = "Acceptance Aliyun"

    def __init__(self, _credentials=None):
        pass

    def capabilities(self, _model):
        return ASRCapabilities(
            supports_hotwords=True,
            needs_commit_on_stop=False,
            emits_completed=True,
            async_start=False,
        )

    def list_models(self):
        return [
            {
                "id": "paraformer-realtime-v2",
                "name": "Acceptance primary",
                "roles": ["primary", "secondary"],
                "price_per_sec": 0,
            },
            {
                "id": "fun-asr-realtime",
                "name": "Acceptance secondary",
                "roles": ["primary", "secondary"],
                "price_per_sec": 0,
            },
        ]

    def build_hotword_payload(self, *_args, **_kwargs):
        return None

    def create_session(self, config, sink):
        return AcceptanceSession(config, sink)

    def test_connection(self, model=None):
        return True, f"acceptance ok: {model or '-'}"

    def health_host(self):
        return "localhost", 1
