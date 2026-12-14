import ctypes
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from onetalk.platform_win.hotkey import (
    GlobalHotkey,
    MOD_CONTROL,
    MOD_NOREPEAT,
    MOD_SHIFT,
    parse_hotkey,
)
from onetalk.platform_win.keyboard import VK_CONTROL, VK_V, send_ctrl_v
from onetalk.platform_win.paste import SmartPaste
from onetalk.platform_win.hotkey_service import HotkeyService
from onetalk.platform_win.power_monitor import (
    PBT_APMRESUMEAUTOMATIC,
    PBT_APMSUSPEND,
    WM_POWERBROADCAST,
    PowerMonitor,
)
from onetalk.platform_win.single_instance import (
    SingleInstance,
    wait_for_peer_processes_exit,
)


def test_parse_default_hotkey():
    modifiers, key = parse_hotkey("Ctrl+Shift+Z")
    assert modifiers == MOD_CONTROL | MOD_SHIFT | MOD_NOREPEAT
    assert key == ord("Z")


def test_parse_allows_bare_function_key():
    modifiers, key = parse_hotkey("F8")
    assert modifiers == MOD_NOREPEAT
    assert key == 0x77


@pytest.mark.parametrize(
    "combo",
    ["", "ctrl+shift", "ctrl+a+b", "ctrl+unknown", "a", "1", "space"],
)
def test_parse_hotkey_rejects_invalid_combo(combo):
    with pytest.raises(ValueError):
        parse_hotkey(combo)


def test_hotkey_native_bindings_are_isolated_from_window_message_loop():
    from onetalk.platform_win import hotkey, windowing

    assert hotkey.user32 is not windowing.user32
    assert hotkey.user32.GetMessageW.argtypes[0] is ctypes.POINTER(hotkey.MSG)


def test_global_hotkey_rejects_invalid_combo_before_starting_thread():
    hotkey = GlobalHotkey("Ctrl+Shift", lambda: None)

    with pytest.raises(ValueError, match="no regular key"):
        hotkey.start(timeout=0.01)

    assert hotkey._thread is None


def test_global_hotkey_stop_reports_message_thread_timeout(monkeypatch):
    class StuckThread:
        @staticmethod
        def is_alive():
            return True

        @staticmethod
        def join(_timeout):
            pass

    hotkey = GlobalHotkey("Ctrl+Shift+Z", lambda: None)
    hotkey._thread = StuckThread()
    hotkey._thread_id = 123
    monkeypatch.setattr(
        "onetalk.platform_win.hotkey.user32.PostThreadMessageW",
        lambda *_args: 1,
    )

    with pytest.raises(TimeoutError, match="did not stop"):
        hotkey.stop(timeout=0.01)


def test_global_hotkey_start_timeout_cancels_delayed_registration():
    class DelayedHotkey(GlobalHotkey):
        def __init__(self):
            super().__init__("Ctrl+Shift+Z", lambda: None)
            self.release = threading.Event()

        def _run(self):
            assert self.release.wait(1)
            super()._run()

    hotkey = DelayedHotkey()

    def release_after_cancel():
        assert hotkey._cancel_start.wait(1)
        hotkey.release.set()

    helper = threading.Thread(target=release_after_cancel)
    helper.start()
    with pytest.raises(TimeoutError, match="registration timed out"):
        hotkey.start(timeout=0.1)
    helper.join(1)

    assert hotkey._stopped.is_set()
    assert not hotkey._thread.is_alive()


def test_global_hotkey_dispatch_worker_does_not_block_message_shutdown(monkeypatch):
    callback_started = threading.Event()
    callback_release = threading.Event()
    callback_finished = threading.Event()

    def slow_callback():
        callback_started.set()
        callback_release.wait(2)
        callback_finished.set()

    hotkey = GlobalHotkey("Ctrl+Shift+Z", slow_callback)
    hotkey._callback_stop.clear()
    hotkey._callback_thread = threading.Thread(
        target=hotkey._run_callbacks, daemon=True
    )
    hotkey._callback_thread.start()
    hotkey._callback_queue.put_nowait(object())
    assert callback_started.wait(1)

    hotkey._callback_stop.set()
    hotkey._callback_queue.put_nowait(hotkey._callback_sentinel)
    assert callback_finished.is_set() is False

    callback_release.set()
    assert callback_finished.wait(1)


def test_hotkey_service_serializes_concurrent_toggles():
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def start():
        calls.append("start")
        entered.set()
        release.wait(2)
        return True

    service = HotkeyService(on_start=start, on_stop=lambda: calls.append("stop"))
    first = threading.Thread(target=service._toggle)
    second = threading.Thread(target=service._toggle)
    first.start()
    assert entered.wait(1)
    second.start()
    assert calls == ["start"]
    release.set()
    first.join(1)
    second.join(1)

    assert calls == ["start", "stop"]


def test_smart_paste_without_target_is_safe():
    result = SmartPaste().paste("ignored")
    assert result.activated is False
    assert result.pasted is False
    assert result.target is None


def test_ctrl_v_uses_native_send_input(monkeypatch):
    chords = []
    monkeypatch.setattr(
        "onetalk.platform_win.keyboard.send_chord",
        lambda *keys: chords.append(keys),
    )

    send_ctrl_v()

    assert chords == [(VK_CONTROL, VK_V)]


def test_smart_paste_uses_previous_external_window_when_onetalk_is_foreground(
    monkeypatch,
):
    current = SimpleNamespace(hwnd=100, process_id=42)
    previous = SimpleNamespace(hwnd=200, process_id=84)
    monkeypatch.setattr(
        "onetalk.platform_win.paste.WindowRef.foreground", lambda: current
    )
    monkeypatch.setattr(
        "onetalk.platform_win.paste.WindowRef.from_hwnd", lambda hwnd: previous
    )
    monkeypatch.setattr("onetalk.platform_win.paste.win32gui.IsWindow", lambda hwnd: True)
    monkeypatch.setattr(
        "onetalk.platform_win.paste.focused_window_for", lambda _hwnd: 201
    )

    paste = SmartPaste()

    assert paste.arm(exclude_process_id=42, fallback_hwnd=200) is previous
    assert paste.target is previous
    assert paste._focus_hwnd == 201


def test_hotkey_service_toggle_callbacks():
    calls = []
    service = HotkeyService(on_start=lambda: calls.append("start"), on_stop=lambda: calls.append("stop"))
    service._toggle()
    assert service.is_active is True
    service._toggle()
    assert service.is_active is False
    assert calls == ["start", "stop"]


def test_hotkey_service_callback_result_controls_state():
    service = HotkeyService(on_start=lambda: False, on_stop=lambda: True)

    service._toggle()
    assert service.is_active is False

    service.set_active(True)
    service._toggle()
    assert service.is_active is True


def test_hotkey_service_callback_exception_does_not_flip_state():
    def fail():
        raise RuntimeError("start failed")

    service = HotkeyService(on_start=fail)
    with pytest.raises(RuntimeError, match="start failed"):
        service._toggle()
    assert service.is_active is False


def test_hotkey_service_allows_idle_shortcut_changes():
    service = HotkeyService(combo="Ctrl+Shift+Z")

    service.set_hotkey("Alt+Shift+X")

    assert service.combo == "Alt+Shift+X"


def test_hotkey_service_can_register_after_startup_conflict(monkeypatch):
    started = []

    class FakeGlobalHotkey:
        def __init__(self, combo, _callback):
            self.combo = combo
            self.is_running = False

        def start(self):
            started.append(self.combo)
            self.is_running = True

        def stop(self):
            self.is_running = False

    monkeypatch.setattr(
        "onetalk.platform_win.hotkey_service.GlobalHotkey", FakeGlobalHotkey
    )
    service = HotkeyService(combo="Ctrl+Shift+Z")

    service.set_hotkey("Alt+Shift+X", ensure_running=True)

    assert service.combo == "Alt+Shift+X"
    assert started == ["Alt+Shift+X"]


def test_hotkey_service_exposes_registration_state(monkeypatch):
    class FakeGlobalHotkey:
        def __init__(self, _combo, _callback):
            self.is_running = False

        def start(self):
            self.is_running = True

        def stop(self):
            self.is_running = False

    monkeypatch.setattr(
        "onetalk.platform_win.hotkey_service.GlobalHotkey", FakeGlobalHotkey
    )
    service = HotkeyService(combo="Ctrl+Shift+Z")

    assert service.is_registered is False
    service.start()
    assert service.is_registered is True
    service.stop()
    assert service.is_registered is False


def test_hotkey_service_retains_registration_when_stop_times_out():
    class StuckGlobalHotkey:
        is_running = True

        @staticmethod
        def stop():
            raise TimeoutError("message thread busy")

    service = HotkeyService(combo="Ctrl+Shift+Z")
    hotkey = StuckGlobalHotkey()
    service._global = hotkey
    service.set_active(True)

    with pytest.raises(TimeoutError, match="message thread busy"):
        service.stop()

    assert service._global is hotkey
    assert service.is_registered is True
    assert service.is_active is True


def test_hotkey_service_retains_unpublished_instance_when_start_cleanup_fails(
    monkeypatch,
):
    instances = []

    class UncertainGlobalHotkey:
        is_running = True

        def __init__(self, _combo, _callback):
            instances.append(self)

        @staticmethod
        def start():
            raise TimeoutError("registration timed out")

        @staticmethod
        def stop():
            raise TimeoutError("cancellation timed out")

    monkeypatch.setattr(
        "onetalk.platform_win.hotkey_service.GlobalHotkey", UncertainGlobalHotkey
    )
    service = HotkeyService(combo="Ctrl+Shift+Z")

    with pytest.raises(RuntimeError, match="startup cleanup failed"):
        service.start()

    assert service._global is instances[0]
    assert service.is_registered is True


def test_hotkey_service_does_not_publish_pending_registration(monkeypatch):
    start_entered = threading.Event()
    release_start = threading.Event()
    stop_completed = threading.Event()
    stopped = []

    class BlockingGlobalHotkey:
        def __init__(self, _combo, _callback):
            self.is_running = False

        def start(self):
            start_entered.set()
            assert release_start.wait(1)
            self.is_running = True

        def stop(self):
            self.is_running = False
            stopped.append(True)

    monkeypatch.setattr(
        "onetalk.platform_win.hotkey_service.GlobalHotkey", BlockingGlobalHotkey
    )
    service = HotkeyService(combo="Ctrl+Shift+Z")
    start_thread = threading.Thread(target=service.start)
    start_thread.start()
    assert start_entered.wait(1)

    assert service.is_registered is False

    def stop_service():
        service.stop()
        stop_completed.set()

    stop_thread = threading.Thread(target=stop_service)
    stop_thread.start()
    assert not stop_completed.wait(0.05)
    release_start.set()
    start_thread.join(1)
    stop_thread.join(1)

    assert not start_thread.is_alive()
    assert not stop_thread.is_alive()
    assert service.is_registered is False
    assert stopped == [True]


def test_hotkey_service_retries_same_shortcut_when_not_registered(monkeypatch):
    started = []

    class FakeGlobalHotkey:
        def __init__(self, combo, _callback):
            self.combo = combo
            self.is_running = False

        def start(self):
            started.append(self.combo)
            self.is_running = True

        def stop(self):
            self.is_running = False

    monkeypatch.setattr(
        "onetalk.platform_win.hotkey_service.GlobalHotkey", FakeGlobalHotkey
    )
    service = HotkeyService(combo="Ctrl+Shift+Z")

    service.set_hotkey("ctrl+shift+z", ensure_running=True)

    assert started == ["Ctrl+Shift+Z"]


def test_hotkey_service_recovers_after_same_shortcut_registration_failure(monkeypatch):
    attempts = []

    class FlakyGlobalHotkey:
        def __init__(self, combo, _callback):
            self.combo = combo
            self.is_running = False

        def start(self):
            attempts.append(self.combo)
            if len(attempts) == 1:
                raise RuntimeError("shortcut busy")
            self.is_running = True

        def stop(self):
            self.is_running = False

    monkeypatch.setattr(
        "onetalk.platform_win.hotkey_service.GlobalHotkey", FlakyGlobalHotkey
    )
    service = HotkeyService(combo="Ctrl+Shift+Z")

    with pytest.raises(RuntimeError, match="shortcut busy"):
        service.set_hotkey("Ctrl+Shift+Z", ensure_running=True)
    service.set_hotkey("Ctrl+Shift+Z", ensure_running=True)

    assert attempts == ["Ctrl+Shift+Z", "Ctrl+Shift+Z"]


def test_hotkey_service_recovers_same_combo_after_message_thread_exits(monkeypatch):
    stopped = []
    started = []

    class DeadGlobalHotkey:
        is_running = False

        def stop(self):
            stopped.append("dead")

    class FreshGlobalHotkey:
        def __init__(self, combo, _callback):
            self.combo = combo
            self.is_running = False

        def start(self):
            started.append(self.combo)
            self.is_running = True

        def stop(self):
            self.is_running = False

    monkeypatch.setattr(
        "onetalk.platform_win.hotkey_service.GlobalHotkey", FreshGlobalHotkey
    )
    service = HotkeyService(combo="Ctrl+Shift+Z")
    service._global = DeadGlobalHotkey()

    service.set_hotkey("ctrl+shift+z", ensure_running=True)

    assert stopped == ["dead"]
    assert started == ["Ctrl+Shift+Z"]
    assert service.is_registered is True


def test_smart_paste_trigger_consumes_target(monkeypatch):
    paste = SmartPaste()
    target = object()
    paste._target = target
    captured = []
    monkeypatch.setattr("onetalk.platform_win.paste.pyperclip.paste", lambda: "hello")
    monkeypatch.setattr(
        SmartPaste,
        "_paste_to_target",
        staticmethod(
            lambda got, focus, text, delay: captured.append(
                (got, focus, text, delay)
            )
            or "ok"
        ),
    )

    assert paste.trigger() == "ok"
    assert paste.target is None
    assert captured == [(target, None, "hello", 0.08)]


def test_smart_paste_trigger_uses_expected_text_not_stale_clipboard(monkeypatch):
    paste = SmartPaste()
    target = object()
    paste._target = target
    captured = []
    monkeypatch.setattr("onetalk.platform_win.paste.pyperclip.paste", lambda: "stale")
    monkeypatch.setattr(
        SmartPaste,
        "_paste_to_target",
        staticmethod(
            lambda got, focus, text, delay: captured.append(
                (got, focus, text, delay)
            )
            or "ok"
        ),
    )

    assert paste.trigger("current result") == "ok"
    assert captured == [(target, None, "current result", 0.08)]


def test_clipboard_write_failure_never_sends_ctrl_v(monkeypatch):
    target = SimpleNamespace(hwnd=123, process_id=456)
    sent = []
    monkeypatch.setattr("onetalk.platform_win.paste.win32gui.IsWindow", lambda _hwnd: True)
    monkeypatch.setattr(
        "onetalk.platform_win.paste.win32process.GetWindowThreadProcessId",
        lambda _hwnd: (1, 456),
    )
    monkeypatch.setattr(
        "onetalk.platform_win.paste.pyperclip.copy",
        lambda _text: (_ for _ in ()).throw(RuntimeError("clipboard busy")),
    )
    monkeypatch.setattr("onetalk.platform_win.paste.send_ctrl_v", lambda: sent.append(True))

    with pytest.raises(RuntimeError, match="clipboard busy"):
        SmartPaste._paste_to_target(target, None, "current result", 0)

    assert sent == []


def test_smart_paste_rejects_reused_target_handle(monkeypatch):
    target = SimpleNamespace(hwnd=123, process_id=456)
    copied = []
    monkeypatch.setattr("onetalk.platform_win.paste.win32gui.IsWindow", lambda _hwnd: True)
    monkeypatch.setattr(
        "onetalk.platform_win.paste.win32process.GetWindowThreadProcessId",
        lambda _hwnd: (1, 999),
    )
    monkeypatch.setattr(
        "onetalk.platform_win.paste.pyperclip.copy", lambda text: copied.append(text)
    )

    result = SmartPaste._paste_to_target(target, None, "private text", 0)

    assert result.activated is False
    assert result.pasted is False
    assert copied == []


def test_smart_paste_does_not_send_after_foreground_is_stolen(monkeypatch):
    target = SimpleNamespace(hwnd=123, process_id=456)
    sent = []
    copied = []
    monkeypatch.setattr("onetalk.platform_win.paste.win32gui.IsWindow", lambda _hwnd: True)
    monkeypatch.setattr(
        "onetalk.platform_win.paste.win32process.GetWindowThreadProcessId",
        lambda _hwnd: (1, 456),
    )
    monkeypatch.setattr(
        "onetalk.platform_win.paste.activate_window", lambda *_args, **_kwargs: True
    )
    monkeypatch.setattr(
        "onetalk.platform_win.paste.win32gui.GetForegroundWindow", lambda: 789
    )
    monkeypatch.setattr("onetalk.platform_win.paste.time.sleep", lambda _delay: None)
    monkeypatch.setattr(
        "onetalk.platform_win.paste.pyperclip.copy", lambda text: copied.append(text)
    )
    monkeypatch.setattr("onetalk.platform_win.paste.send_ctrl_v", lambda: sent.append(True))

    result = SmartPaste._paste_to_target(target, None, "private text", 0.08)

    assert result.activated is True
    assert result.pasted is False
    assert copied == ["private text"]
    assert sent == []


def test_single_instance_mutex_rejects_second_owner():
    name = f"Local\\OneTalk.Test.{id(object())}"
    first = SingleInstance(name)
    second = SingleInstance(name)
    try:
        assert first.is_primary is True
        assert second.is_primary is False
    finally:
        second.close()
        first.close()


def test_single_instance_activation_is_handled_by_primary():
    name = f"Local\\OneTalk.Test.Activate.{id(object())}"
    first = SingleInstance(name)
    second = SingleInstance(name)
    activated = threading.Event()
    try:
        first.start_activation_listener(activated.set)
        assert second.activate_existing() is True
        assert activated.wait(1)
    finally:
        second.close()
        first.close()


def test_single_instance_shutdown_is_handled_by_primary():
    name = f"Local\\OneTalk.Test.Shutdown.{id(object())}"
    first = SingleInstance(name)
    second = SingleInstance(name)
    activated = threading.Event()
    shutdown = threading.Event()
    try:
        first.start_activation_listener(activated.set, shutdown.set)
        assert second.request_existing_shutdown() is True
        assert shutdown.wait(1)
        assert activated.is_set() is False
    finally:
        second.close()
        first.close()


def _peer_executable(tmp_path):
    peer_exe = tmp_path / "onetalk-peer.exe"
    shutil.copyfile(Path(os.environ["SystemRoot"]) / "System32" / "PING.EXE", peer_exe)
    return peer_exe


def test_wait_for_peer_processes_exit_waits_for_same_executable(tmp_path):
    peer_exe = _peer_executable(tmp_path)
    peer = subprocess.Popen(
        [str(peer_exe), "-n", "3", "127.0.0.1"], stdout=subprocess.DEVNULL
    )
    try:
        time.sleep(0.3)
        assert wait_for_peer_processes_exit(str(peer_exe), timeout=15) is True
        assert peer.poll() is not None
    finally:
        peer.kill()
        peer.wait()


def test_wait_for_peer_processes_exit_times_out_while_peer_runs(tmp_path):
    peer_exe = _peer_executable(tmp_path)
    peer = subprocess.Popen(
        [str(peer_exe), "-n", "30", "127.0.0.1"], stdout=subprocess.DEVNULL
    )
    try:
        time.sleep(0.3)
        assert wait_for_peer_processes_exit(str(peer_exe), timeout=0.2) is False
        assert peer.poll() is None
    finally:
        peer.kill()
        peer.wait()


def test_power_monitor_dispatches_suspend_and_resume(monkeypatch):
    calls = []
    monitor = PowerMonitor(
        on_suspend=lambda: calls.append("suspend"),
        on_resume=lambda: calls.append("resume"),
    )
    monkeypatch.setattr(monitor, "_dispatch", lambda callback: callback())

    assert monitor._wndproc(1, WM_POWERBROADCAST, PBT_APMSUSPEND, 0) == 1
    assert monitor._wndproc(1, WM_POWERBROADCAST, PBT_APMRESUMEAUTOMATIC, 0) == 1
    assert monitor._wndproc(1, WM_POWERBROADCAST, PBT_APMRESUMEAUTOMATIC, 0) == 1
    assert calls == ["suspend", "resume"]


def test_power_monitor_start_surfaces_message_window_failure(monkeypatch):
    monitor = PowerMonitor()

    def fail_startup():
        monitor._startup_error = OSError("window creation failed")
        monitor._ready.set()

    monkeypatch.setattr(monitor, "_run", fail_startup)

    with pytest.raises(RuntimeError, match="startup failed"):
        monitor.start()
