import wave
from types import SimpleNamespace

import numpy as np

from scripts.live_provider_smoke import collect_checks, load_audio_wav


class _Provider:
    def __init__(self, provider_id):
        self.provider_id = provider_id

    def credential_fields(self):
        if self.provider_id == "aliyun":
            return [{"key": "api_key"}]
        return [{"key": key} for key in ("app_id", "secret_id", "secret_key")]

    def test_connection(self, model=None):
        return True, "ok"


def test_stale_removed_fields_never_create_provider_smoke_checks():
    provider_calls = []
    credentials = {
        "aliyun": {"api_key": "ali"},
        "tencent": {"app_id": "1", "secret_id": "id", "secret_key": "key"},
    }
    backend = SimpleNamespace(
        _load_app_config=lambda: {
            "dual_pass": True,
            "rpa_llm_key": "stale",
            "asr": {"providers": {"rpa": {"credentials": {}}}},
        },
        get_configured_asr_channels=lambda: [
            ("aliyun", "fun-asr"),
            ("tencent", "16k_zh"),
        ],
        get_provider_credentials=lambda provider_id: credentials[provider_id],
        load_llm_config=lambda: {
            "model_provider": "qwen",
            "model_name": "deepseek-v3.1",
        },
        _call_configured_llm=lambda _config, _messages: ("OK", {}),
    )

    def provider_factory(provider_id, _credentials):
        provider_calls.append(provider_id)
        return _Provider(provider_id)

    checks = collect_checks(backend, provider_factory)

    assert provider_calls == ["aliyun", "tencent"]
    assert {item["provider"] for item in checks} == {"aliyun", "tencent", "qwen"}
    assert all(item["passed"] for item in checks)


class _StreamingSession:
    def __init__(self, sink):
        self.sink = sink
        self.frames = []

    def start(self):
        self.sink.on_open()

    def send_audio(self, pcm):
        self.frames.append(pcm)

    def stop(self, timeout=5):
        self.sink.on_final("正文不得进入报告")
        self.sink.on_completed()

    def abort(self):
        pass


def test_streaming_smoke_records_only_lengths(monkeypatch):
    provider = _Provider("aliyun")
    provider.create_session = lambda _config, sink: _StreamingSession(sink)
    monkeypatch.setattr("scripts.live_provider_smoke.time.sleep", lambda _seconds: None)

    result = __import__(
        "scripts.live_provider_smoke", fromlist=["_stream_audio"]
    )._stream_audio(provider, "aliyun", "fun-asr", b"\x00\x00" * 3200, "primary")

    assert result["passed"] is True
    assert result["completed"] is True
    assert result["final_chars"] == len("正文不得进入报告")
    assert "正文不得进入报告" not in str(result)


def test_streaming_smoke_requires_provider_completion(monkeypatch):
    class IncompleteSession(_StreamingSession):
        def stop(self, timeout=5):
            self.sink.on_final("已有最终文本但会话未完成")

    provider = _Provider("aliyun")
    provider.create_session = lambda _config, sink: IncompleteSession(sink)
    monkeypatch.setattr("scripts.live_provider_smoke.time.sleep", lambda _seconds: None)
    monkeypatch.setattr(
        "scripts.live_provider_smoke.threading.Event.wait",
        lambda event, timeout=None: event.is_set(),
    )

    result = __import__(
        "scripts.live_provider_smoke", fromlist=["_stream_audio"]
    )._stream_audio(provider, "aliyun", "fun-asr", b"\x00\x00" * 3200, "primary")

    assert result["passed"] is False
    assert result["completed"] is False
    assert result["error_type"] == "CompletionTimeout"


def test_audio_fixture_is_resampled_to_16k_mono(tmp_path):
    path = tmp_path / "speech.wav"
    samples = (np.sin(np.linspace(0, 20, 8000)) * 12000).astype("<i2")
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(8000)
        audio.writeframes(samples.tobytes())

    pcm, metadata = load_audio_wav(path)

    assert len(pcm) == 16000 * 2
    assert metadata["source_sample_rate"] == 8000
    assert metadata["sample_rate"] == 16000
    assert metadata["duration_ms"] == 1000
    assert "speech.wav" not in str(metadata)
