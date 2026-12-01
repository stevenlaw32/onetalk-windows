from onetalk.desktop_state import RecordingRun
from onetalk.desktop import (
    _delivery_run_is_current,
    _resolve_audio_device,
    _stop_audio_generation,
)
from types import SimpleNamespace
import threading


class _Paste:
    def __init__(self):
        self.cancelled = False

    def cancel(self):
        self.cancelled = True


def test_recording_runs_keep_text_isolated():
    old = RecordingRun(1, "sid", "hotkey")
    new = RecordingRun(2, "sid", "ball")

    old.collect("旧", True, False)
    new.collect("新", False, False)
    old.collect("副路", True, True)

    assert old.finish_collection() == ("旧", "副路")
    assert new.finish_collection() == ("新", "")


def test_finished_run_rejects_late_callbacks():
    run = RecordingRun(1, "sid", "hotkey")
    run.collect("完成", True, False)
    assert run.finish_collection() == ("完成", "")

    run.collect("迟到", True, False)
    assert run.finish_collection() == ("完成", "")


def test_cancel_only_clears_own_paste_target():
    old_paste = _Paste()
    new_paste = _Paste()
    old = RecordingRun(1, "sid", "hotkey", smart_paste=old_paste)
    new = RecordingRun(2, "sid", "hotkey", smart_paste=new_paste)

    old.cancel()

    assert old.cancelled is True
    assert old_paste.cancelled is True
    assert new.cancelled is False
    assert new_paste.cancelled is False


def test_normal_stop_has_single_owner():
    run = RecordingRun(1, "sid", "overlay")

    assert run.begin_stop() is True
    assert run.state == "stopping"
    assert run.begin_stop() is False
    assert run.begin_stop() is False


def test_cancel_can_upgrade_a_stopping_run():
    paste = _Paste()
    run = RecordingRun(1, "sid", "overlay", smart_paste=paste)

    assert run.begin_stop() is True
    assert run.begin_stop(cancelled=True) is True
    assert run.state == "cancelled"
    assert run.cancelled is True
    assert run.accepting is False
    assert paste.cancelled is True
    assert run.begin_stop(cancelled=True) is False


def test_stopping_run_is_not_in_recording_phase():
    run = RecordingRun(1, "sid", "overlay")

    assert run.is_recording_phase() is True
    assert run.begin_stop() is True
    assert run.is_recording_phase() is False


def test_finalizing_run_blocks_restart_until_done():
    run = RecordingRun(1, "sid", "overlay")
    run.collect("待整理", True, False)

    run.begin_stop()
    run.finish_collection()
    assert run.state == "finalizing"
    assert run.is_active() is False
    assert run.blocks_restart() is True

    run.mark_done()
    assert run.blocks_restart() is False


def test_cancel_during_slow_microphone_open_keeps_owner_until_starter_cleans_up():
    class BlockingAudio:
        def __init__(self):
            self.is_recording = False
            self.entered = threading.Event()
            self.release = threading.Event()
            self.stop_calls = 0

        def begin_recording(self):
            self.entered.set()
            assert self.release.wait(2)
            self.is_recording = True

        def stop_recording(self):
            self.stop_calls += 1
            self.is_recording = False

    lock = threading.RLock()
    api = SimpleNamespace(_audio_owner_generation=7)
    audio = BlockingAudio()

    def starter():
        audio.begin_recording()
        _stop_audio_generation(api, audio, lock, 7, starter_done=True)

    thread = threading.Thread(target=starter)
    thread.start()
    assert audio.entered.wait(1)

    assert _stop_audio_generation(api, audio, lock, 7, starter_done=False) is False
    assert api._audio_owner_generation == 7
    assert api._audio_owner_generation is not None  # A second start must remain rejected.

    audio.release.set()
    thread.join(timeout=2)

    assert not thread.is_alive()
    assert audio.is_recording is False
    assert audio.stop_calls == 1
    assert api._audio_owner_generation is None


def test_recording_run_detects_low_volume_from_native_rms_samples():
    run = RecordingRun(1, "sid", "hotkey")
    run.collect_rms(0.004)
    run.collect_rms(0.010)

    assert run.is_low_volume() is True

    run.collect_rms(0.08)
    assert run.is_low_volume() is False


def test_low_volume_ignores_long_silence_around_normal_voice():
    run = RecordingRun(1, "sid", "hotkey")
    for _ in range(50):
        run.collect_rms(0.0005)
    run.collect_rms(0.04)
    run.collect_rms(0.05)

    assert run.rms_total_count == 52
    assert run.rms_count == 2
    assert run.is_low_volume() is False


def test_delayed_delivery_rejects_an_older_generation():
    old = RecordingRun(7, "desktop-7", "hotkey")
    api = SimpleNamespace(_latest_recording_generation=8)

    assert _delivery_run_is_current(api, old) is False
    api._latest_recording_generation = 7
    assert _delivery_run_is_current(api, old) is True
    old.cancel()
    assert _delivery_run_is_current(api, old) is False


def test_recording_run_snapshots_overlay_and_delivery_target():
    run = RecordingRun(
        3,
        "desktop-3",
        "hotkey",
        overlay_mode="text",
        delivery_hwnd=123,
    )

    assert run.overlay_mode == "text"
    assert run.delivery_hwnd == 123


def test_audio_device_name_rebinds_after_enum_index_changes():
    devices = [
        {"id": 2, "name": "Other Mic", "is_default": True},
        {"id": 7, "name": "Studio Mic", "is_default": False},
    ]

    assert _resolve_audio_device(devices, 2, "Studio Mic") == (7, "Studio Mic")
    assert _resolve_audio_device(devices, 2, "Missing Mic") == (None, "")
