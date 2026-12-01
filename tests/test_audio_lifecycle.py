import threading

import onetalk.core.audio as audio_mod
from onetalk.core.audio import NativeAudioCapture


class _FakeStream:
    active = True
    stopped = False
    closed = False

    def stop(self):
        self.stopped = True
        self.active = False

    def close(self):
        self.closed = True


def _capture_with_stream():
    capture = NativeAudioCapture()
    capture._stream = _FakeStream()
    capture._device_open = True
    return capture


def test_stream_without_callbacks_becomes_unhealthy_after_two_seconds(monkeypatch):
    capture = _capture_with_stream()
    now = [101.0]
    capture._device_open_time = 100.0
    monkeypatch.setattr(audio_mod._time, "time", lambda: now[0])
    try:
        assert capture._check_stream_health() is True
        now[0] = 102.1
        assert capture._check_stream_health() is False
    finally:
        capture.shutdown()


def test_stream_with_stale_callback_is_unhealthy(monkeypatch):
    capture = _capture_with_stream()
    capture._device_open_time = 90.0
    capture._callback_count = 1
    capture._last_callback_time = 100.0
    monkeypatch.setattr(audio_mod._time, "time", lambda: 102.1)
    try:
        assert capture._check_stream_health() is False
    finally:
        capture.shutdown()


def test_dispatch_worker_drops_old_generation_and_stops_cleanly():
    capture = _capture_with_stream()
    received = []
    delivered = threading.Event()

    def callback(pcm):
        received.append(pcm)
        delivered.set()

    capture.on_audio_frame(callback)
    with capture._lock:
        capture._recording = True
        capture._recording_generation = 2
    capture._dispatch_queue.put((1, b"old"))
    capture._dispatch_queue.put((2, b"current"))

    assert delivered.wait(2.0)
    capture.shutdown()

    assert received == [b"current"]
    assert capture._dispatch_thread.is_alive() is False


def test_normal_stop_drains_current_generation_before_closing():
    capture = _capture_with_stream()
    received = []
    capture.on_audio_frame(received.append)
    with capture._lock:
        capture._recording = True
        capture._recording_generation = 7
    frames = [f"frame-{index}".encode() for index in range(12)]
    for frame in frames:
        capture._dispatch_queue.put((7, frame))

    capture.stop_recording()
    capture.shutdown()

    assert received == frames
    assert capture._stream is None


def test_selecting_idle_audio_device_is_lazy():
    capture = NativeAudioCapture.__new__(NativeAudioCapture)
    capture._recording = False
    capture._device_open = False
    capture._stream = None
    capture._selected_device = None

    capture.select_device(3)

    assert capture.selected_device == 3
    assert capture._device_open is False
    assert capture._stream is None


def test_closing_stream_discards_previous_recording_lookback():
    capture = _capture_with_stream()
    capture.ring_buffer.write(b"previous-utterance")

    capture._close_stream()

    assert capture.ring_buffer.read_last(1.0) == b""
    capture.shutdown()
