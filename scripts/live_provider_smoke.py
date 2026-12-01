"""Live provider smoke test. Never writes credentials or response text."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import threading
import time
import wave
from datetime import datetime
from pathlib import Path

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


class _StreamingSink:
    def __init__(self) -> None:
        self.opened = threading.Event()
        self.completed = threading.Event()
        self.final_chars = 0
        self.partial_events = 0
        self.error_count = 0
        self._lock = threading.Lock()

    def on_open(self):
        self.opened.set()

    def on_partial(self, text):
        with self._lock:
            self.partial_events += 1

    def on_final(self, text):
        with self._lock:
            self.final_chars += len(str(text or "").strip())

    def on_completed(self):
        self.completed.set()

    def on_error(self, _message):
        with self._lock:
            self.error_count += 1
        self.completed.set()

    def on_closed(self):
        pass


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def load_audio_wav(path: Path, target_rate: int = 16000) -> tuple[bytes, dict]:
    """Load a PCM WAV and normalize it to signed 16-bit mono PCM."""
    with wave.open(str(path), "rb") as audio:
        channels = audio.getnchannels()
        sample_width = audio.getsampwidth()
        source_rate = audio.getframerate()
        frames = audio.readframes(audio.getnframes())

    if sample_width != 2:
        raise ValueError("live ASR fixture must use signed 16-bit PCM")
    if channels < 1:
        raise ValueError("live ASR fixture has no channels")

    samples = np.frombuffer(frames, dtype="<i2")
    if channels > 1:
        samples = samples.reshape(-1, channels).astype(np.float32).mean(axis=1)
    else:
        samples = samples.astype(np.float32)
    if not samples.size:
        raise ValueError("live ASR fixture is empty")

    if source_rate != target_rate:
        output_count = max(1, round(samples.size * target_rate / source_rate))
        positions = np.linspace(0, samples.size - 1, output_count)
        samples = np.interp(positions, np.arange(samples.size), samples)

    pcm = np.clip(np.rint(samples), -32768, 32767).astype("<i2").tobytes()
    return pcm, {
        "source_sha256": _sha256_file(path),
        "source_sample_rate": source_rate,
        "sample_rate": target_rate,
        "channels": 1,
        "sample_width": 2,
        "duration_ms": round(len(pcm) / (target_rate * 2) * 1000),
        "pcm_sha256": _sha256_bytes(pcm),
    }


def _stream_audio(provider, provider_id: str, model: str, pcm: bytes, role: str) -> dict:
    from onetalk.core.asr_providers import ASRSessionConfig

    sink = _StreamingSink()
    session = provider.create_session(
        ASRSessionConfig(
            model=model,
            sample_rate=16000,
            use_itn=True,
            channel=role,
            extras={"sid": f"live-smoke-{provider_id}-{role}"},
        ),
        sink,
    )
    started = time.monotonic()
    error_type = None
    completed = False
    try:
        session.start()
        if not sink.opened.wait(timeout=12):
            raise TimeoutError("provider did not open a streaming ASR session")
        chunk_bytes = 16000 * 2 // 5
        for offset in range(0, len(pcm), chunk_bytes):
            chunk = pcm[offset : offset + chunk_bytes]
            session.send_audio(chunk)
            time.sleep(len(chunk) / (16000 * 2))
        session.stop(timeout=20)
        completed = sink.completed.wait(timeout=8)
    except Exception as exc:
        error_type = type(exc).__name__
        try:
            session.abort()
        except Exception:
            pass

    passed = (
        bool(sink.final_chars)
        and completed
        and sink.error_count == 0
        and error_type is None
    )
    result = {
        "kind": "asr_stream",
        "role": role,
        "provider": provider_id,
        "model": model,
        "passed": passed,
        "latency_ms": round((time.monotonic() - started) * 1000),
        "final_chars": sink.final_chars,
        "partial_events": sink.partial_events,
        "error_count": sink.error_count,
        "completed": completed,
    }
    if error_type:
        result["error_type"] = error_type
    elif not sink.final_chars:
        result["error_type"] = "NoFinalResult"
    elif not completed:
        result["error_type"] = "CompletionTimeout"
    return result


def collect_checks(backend, provider_factory, *, audio_pcm: bytes | None = None) -> list[dict]:
    config = backend._load_app_config()
    channels = backend.get_configured_asr_channels()
    roles = ["primary", "secondary"] if config.get("dual_pass", True) else ["primary"]
    checks = []

    for role, (provider_id, model) in zip(roles, channels):
        credentials = backend.get_provider_credentials(provider_id)
        provider = provider_factory(provider_id, credentials)
        required = [field["key"] for field in provider.credential_fields()]
        missing = [key for key in required if not credentials.get(key)]
        if missing:
            checks.append(
                {
                    "kind": "asr",
                    "role": role,
                    "provider": provider_id,
                    "model": model,
                    "passed": False,
                    "error": "configured credentials are incomplete",
                }
            )
            continue
        if audio_pcm is not None:
            checks.append(_stream_audio(provider, provider_id, model, audio_pcm, role))
        else:
            started = time.monotonic()
            try:
                ok, message = provider.test_connection(model=model)
                checks.append(
                    {
                        "kind": "asr_handshake",
                        "role": role,
                        "provider": provider_id,
                        "model": model,
                        "passed": bool(ok),
                        "latency_ms": round((time.monotonic() - started) * 1000),
                        "response_length": len(str(message or "")),
                    }
                )
            except Exception as exc:
                checks.append(
                    {
                        "kind": "asr_handshake",
                        "role": role,
                        "provider": provider_id,
                        "model": model,
                        "passed": False,
                        "error_type": type(exc).__name__,
                    }
                )

    started = time.monotonic()
    try:
        messages = [{"role": "user", "content": "只回复 OK"}]
        output, _usage = backend._call_configured_llm(
            backend.load_llm_config(), messages
        )
        llm_config = backend.load_llm_config()
        checks.append(
            {
                "kind": "llm",
                "provider": llm_config.get("model_provider") or "openai",
                "model": llm_config.get("model_name") or "",
                "passed": bool(str(output or "").strip()),
                "latency_ms": round((time.monotonic() - started) * 1000),
                "response_length": len(str(output or "")),
            }
        )
    except Exception as exc:
        checks.append(
            {
                "kind": "llm",
                "provider": "configured",
                "passed": False,
                "error_type": type(exc).__name__,
            }
        )

    return checks


def _git_output(*args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(ROOT), *args],
        text=True,
        encoding="utf-8",
        errors="replace",
    ).strip()


def collect_provenance(exe: Path, installer: Path) -> dict:
    diff = subprocess.check_output(
        ["git", "-C", str(ROOT), "diff", "--binary", "HEAD"],
    )
    artifacts = {}
    for name, path in (("exe", exe), ("installer", installer)):
        resolved = path.resolve()
        artifacts[name] = {
            "present": resolved.is_file(),
            "sha256": _sha256_file(resolved) if resolved.is_file() else None,
        }
    return {
        "git_sha": _git_output("rev-parse", "HEAD"),
        "git_dirty": bool(_git_output("status", "--porcelain")),
        "git_diff_sha256": _sha256_bytes(diff),
        "artifacts": artifacts,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--audio-wav", type=Path)
    parser.add_argument("--exe", type=Path, default=ROOT / "dist" / "OneTalk" / "OneTalk.exe")
    parser.add_argument(
        "--installer",
        type=Path,
        default=ROOT / "dist" / "installer" / "OneTalk-Windows-Setup-1.0.0.exe",
    )
    args = parser.parse_args()

    from onetalk.core.asr_providers import get_provider
    from onetalk.web import backend

    backend._initialize()
    audio_pcm = None
    audio_metadata = None
    if args.audio_wav:
        audio_pcm, audio_metadata = load_audio_wav(args.audio_wav.resolve())
    checks = collect_checks(backend, get_provider, audio_pcm=audio_pcm)
    result = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "provenance": collect_provenance(args.exe, args.installer),
        "audio": audio_metadata,
        "checks": checks,
        "passed": bool(checks) and all(item["passed"] for item in checks),
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    args.report.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(args.report)
    for item in checks:
        print(
            f"{item['kind']} {item.get('role', '-')} {item.get('provider', '-')}/"
            f"{item.get('model', '-')}: {'PASS' if item['passed'] else 'FAIL'}"
        )
    return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
