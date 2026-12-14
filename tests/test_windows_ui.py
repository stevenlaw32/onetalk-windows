import ctypes
from pathlib import Path
import re
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).parents[1]
TEMPLATES = ROOT / "src" / "onetalk" / "web" / "templates"


def test_lite_ui_uses_windows_hotkey_label():
    template = (TEMPLATES / "index_lite.html").read_text(encoding="utf-8")

    assert 'id="hotkeyInput" value="Ctrl+Shift+Z"' in template
    assert " 按一下开始/结束" in template
    assert "⌘⇧Z" not in template


def test_lite_settings_are_inline_without_recording_surface():
    source = (TEMPLATES / "index_lite.html").read_text(encoding="utf-8")

    for token in ('id="credInlineBody"', 'id="llmApiKey"', 'class="tabbar"',
                  "switchTab('hotwords')", 'id="boostModal"'):
        assert token in source
    assert "if (e.key !== 'Escape') return" in source
    for gone in ('id="startBtn"', 'id="holdTalkBtn"', 'id="llmText"',
                 'id="apiKeyModal"', 'id="gearMenu"', "function startRecording",
                 "openDebugUI", "quitOneTalk"):
        assert gone not in source


def test_text_overlay_paste_failure_keeps_panel_and_reports_status():
    from onetalk.desktop import _deliver_text_overlay

    class Overlay:
        def __init__(self):
            self.status = ""
            self.hidden = False

        def set_status(self, text):
            self.status = text

        def hide(self):
            self.hidden = True

    class FailedPaste:
        def set_target(self, _hwnd):
            pass

        def paste(self, _text):
            return SimpleNamespace(activated=False, pasted=False)

    overlay = Overlay()
    result = _deliver_text_overlay(
        "result",
        True,
        123,
        overlay,
        copy_func=lambda _text: True,
        paste_factory=FailedPaste,
    )

    assert result is False
    assert overlay.hidden is False
    assert overlay.status == "自动粘贴失败，文本已在剪贴板"


def test_text_overlay_paste_success_hides_panel():
    from onetalk.desktop import _deliver_text_overlay

    class Overlay:
        status = ""
        hidden = False

        def set_status(self, text):
            self.status = text

        def hide(self):
            self.hidden = True

    class SuccessfulPaste:
        def set_target(self, _hwnd):
            pass

        def paste(self, _text):
            return SimpleNamespace(activated=True, pasted=True)

    overlay = Overlay()
    result = _deliver_text_overlay(
        "result",
        True,
        123,
        overlay,
        copy_func=lambda _text: True,
        paste_factory=SuccessfulPaste,
    )

    assert result is True
    assert overlay.hidden is True


def test_socketio_client_is_vendored_and_templates_are_offline_safe():
    client = ROOT / "src" / "onetalk" / "web" / "static" / "socket.io.min.js"
    license_file = client.with_name("socket.io-client.LICENSE")
    assert client.stat().st_size > 10_000
    assert "MIT License" in license_file.read_text(encoding="utf-8")
    for template in TEMPLATES.glob("*.html"):
        source = template.read_text(encoding="utf-8")
        assert "cdn.socket.io" not in source
        if "io()" in source:
            assert '/static/socket.io.min.js' in source


def test_mini_ball_uses_unified_click_toggle_pipeline():
    source = (TEMPLATES / "mini_float.html").read_text(encoding="utf-8")
    assert "mini_toggle_recording" in source
    assert "mini_drag_begin" in source
    assert "mini_drag_move" in source
    assert "mini_drag_end" in source
    assert "socket.emit('start_asr'" not in source
    assert "/api/process_text" not in source
    assert "startMiniRecording" not in source
    assert "effect-2" in source and "effect-3" in source and "effect-4" in source


def test_desktop_asr_protocol_events_do_not_enter_browser_finalization():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    session_factory = source[source.index("def _create_asr_sessions") : source.index("# 如果是唤醒后首次录音")]

    assert "event_hook=_emit_native" not in session_factory
    assert "use_itn=_use_itn" in session_factory
    assert "catch-up audio fed" not in source


def test_installer_requests_controlled_exit_before_cover_install():
    installer = (ROOT / "packaging" / "onetalk.iss").read_text(encoding="utf-8")
    desktop = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    acceptance = (ROOT / "scripts" / "accept_installer.ps1").read_text(encoding="utf-8")

    assert "--shutdown-for-update" in installer
    assert "CheckForMutexes('Local\\OneTalk.Windows.Desktop')" in installer
    assert '"--shutdown-for-update" in sys.argv' in desktop
    assert "wait_for_peer_processes_exit(sys.executable" in desktop
    assert "Start-Process -FilePath $InstalledExe" in acceptance
    assert "$CoverProcess.WaitForExit(15000)" in acceptance


def test_native_correction_event_targets_registered_lite_client():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    edit = source[
        source.index("def _save_text_overlay_edit") :
        source.index("def _add_text_overlay_corrections")
    ]

    assert 'socketio.emit(' in edit
    assert '"show_correction_bar", {"pairs": pairs}, to=lite_sid' in edit


def test_text_overlay_status_classification_covers_busy_and_terminal_states():
    from onetalk.ui.overlays import NativeTextOverlay

    assert NativeTextOverlay._status_is_busy("识别中")
    assert NativeTextOverlay._status_is_busy("整理中")
    assert not NativeTextOverlay._status_is_busy("整理失败")
    assert NativeTextOverlay._status_is_terminal("未检测到语音")
    assert NativeTextOverlay._status_is_terminal("语音服务连接失败")
    assert NativeTextOverlay._status_is_terminal("整理失败")
    assert NativeTextOverlay._status_is_terminal("整理失败，已保留原文")


def test_desktop_llm_failure_delivers_asr_fallback_instead_of_dropping_it():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    handler = source[source.index("except Exception as e:\n", source.index("def _recording_finalize")) :]

    assert "fallback_text = raw_text.strip()" in handler
    assert '"llmFallback": True' in handler
    assert '"native_recording_result"' in handler
    assert "_copy_to_clipboard(fallback_text)" in handler


def test_lite_ui_exposes_hotkey_and_microphone_settings():
    source = (TEMPLATES / "index_lite.html").read_text(encoding="utf-8")

    assert 'id="hotkeyInput"' in source
    assert "api.set_hotkey" in source
    assert 'id="audioDeviceSelect"' in source
    assert "api.get_audio_devices" in source
    assert "api.select_audio_device" in source
    assert "hotkeyState.registered === false" in source
    assert "当前不可用，请更换" in source


def test_desktop_stop_tone_can_be_disabled_without_double_playback():
    desktop = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")

    assert "if _stop_tone == 'off'" in desktop


def test_desktop_blocks_restart_while_previous_run_is_finalizing():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    start = source[source.index("previous = api._recording_run") :]
    guard = start[: start.index("_recording_generation += 1")]

    assert "previous.cancel()" not in guard
    assert "previous.blocks_restart()" in guard
    assert "上一段语音仍在识别和整理，请稍候" in guard


def test_desktop_provider_failure_leaves_error_as_final_status():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    handler = source[
        source.index("def _on_primary_connect_failed") :
        source.index("def _create_asr_sessions")
    ]

    assert "_cancel_failed_run(run, error)" in handler


def test_cancel_finalize_does_not_clear_provider_error_status():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    drain = source[source.index("def _drain_and_stop") :]
    cancelled = drain[drain.index("if cancelled:") : drain.index("def stop_primary")]

    assert "if not api._last_recording_error:" in cancelled
    assert cancelled.index("if not api._last_recording_error:") < cancelled.index(
        '_set_vp_status("")'
    )


def test_sync_asr_start_failure_shows_native_error_overlay():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    sync_start = source[
        source.index("if not _create_asr_sessions(sid):", source.index("else:")) :
        source.index("print(f\"[DBG-HK] ASR sessions created", source.index("if not _create_asr_sessions(sid):", source.index("else:")))
    ]

    assert '_cancel_failed_run(run, "语音服务连接失败")' in sync_start


def test_wake_recovery_failures_use_unified_recording_cleanup():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    handler = source[
        source.index("def _bg_asr_create") : source.index(
            "threading.Thread(target=_bg_asr_create", source.index("def _bg_asr_create")
        )
    ]

    assert handler.count("_cancel_failed_run(run,") == 2
    assert "run.cancel()" not in handler


def test_failed_run_cleanup_is_generation_guarded_and_compare_and_stop():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    helper = source[
        source.index("def _cancel_failed_run") : source.index(
            "api._recording_start =", source.index("def _cancel_failed_run")
        )
    ]

    assert "with _recording_lock:" in helper
    assert "_recording_run_matches(" in helper
    assert "expected_run=run" in helper
    assert helper.index("_recording_stop(") < helper.index("_show_recording_error(")


def test_recording_run_guard_rejects_stale_failure_after_new_run_starts():
    from types import SimpleNamespace

    from onetalk.desktop import _recording_run_matches

    old_run = SimpleNamespace(generation=1)
    new_run = SimpleNamespace(generation=2)

    assert _recording_run_matches(old_run, old_run, 1)
    assert _recording_run_matches(None, old_run, 1, allow_finished=True)
    assert not _recording_run_matches(new_run, old_run, 2)
    assert not _recording_run_matches(None, old_run, 2, allow_finished=True)


def test_desktop_cleanup_continues_after_step_failure():
    from onetalk.desktop import _run_cleanup_steps

    calls = []

    def fail():
        calls.append("fail")
        raise TimeoutError("sensitive detail must not be retained")

    errors = _run_cleanup_steps(
        (("hotkey", fail), ("audio", lambda: calls.append("audio")))
    )

    assert calls == ["fail", "audio"]
    assert errors == [{"step": "hotkey", "type": "TimeoutError"}]


def test_desktop_cleanup_marks_completion_only_after_all_steps_succeed():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    cleanup = source[source.index("def _do_full_cleanup") : source.index("def _on_closing")]

    assert "api._cleanup_done = not errors" in cleanup
    assert cleanup.index("errors = _run_cleanup_steps(steps)") < cleanup.index(
        "api._cleanup_done = not errors"
    )


def test_busy_default_hotkey_does_not_abort_desktop_startup():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(encoding="utf-8")
    hotkey_setup = source[source.index("hotkey = HotkeyService(") : source.index("from onetalk.platform_win.power_monitor")]

    assert "continuing without global hotkey" in hotkey_setup
    assert "if hotkey.combo.casefold() == \"ctrl+shift+z\":\n            raise" not in hotkey_setup


def test_tone_settings_use_global_config_as_source_of_truth():
    source = (TEMPLATES / "index_lite.html").read_text(encoding="utf-8")

    assert "promptTone = cfg.prompt_tone" in source
    assert "stopTone = cfg.stop_tone" in source
    assert "let stopTone = localStorage.getItem" not in source


def test_desktop_start_returns_structured_microphone_error():
    from onetalk.desktop import Api

    api = Api()

    def fail(_source):
        raise RuntimeError("microphone unavailable")

    api._recording_start = fail
    result = api.desktop_start_recording("lite")

    assert result["ok"] is False
    assert "microphone unavailable" in result["error"]


def test_audio_device_selection_rejects_stale_numeric_index():
    from onetalk.desktop import Api

    class Audio:
        is_recording = False
        selected_device = None

        @staticmethod
        def list_devices():
            return [{"id": 1, "name": "Available", "is_default": True}]

        def select_device(self, _device):
            raise AssertionError("invalid device must not be selected")

    api = Api()
    api._audio_capture = Audio()

    result = api.select_audio_device(99)

    assert result["ok"] is False
    assert "已不可用" in result["error"]


def test_acceptance_quit_hook_is_disabled_in_customer_runs(monkeypatch):
    from onetalk.web.backend import app

    monkeypatch.delenv("ONETALK_ACCEPTANCE", raising=False)
    response = app.test_client().post("/api/acceptance/quit")
    assert response.status_code == 404


def test_generic_clipboard_copy_does_not_consume_recording_paste_target(monkeypatch):
    from onetalk.web import backend

    class DesktopApi:
        def trigger_smart_paste(self):
            raise AssertionError("generic clipboard copy must not trigger SmartPaste")

    monkeypatch.setattr(backend, "_copy_to_clipboard", lambda text: True)
    monkeypatch.setattr(backend, "_desktop_api", [DesktopApi()])

    response = backend.app.test_client().post(
        "/api/clipboard/copy", json={"text": "manual copy"}
    )

    assert response.status_code == 200
    assert response.get_json() == {"success": True}


def test_clipboard_copy_retries_transient_windows_contention(monkeypatch):
    from onetalk.web import backend

    attempts = []

    def flaky_copy(text):
        attempts.append(text)
        if len(attempts) < 3:
            raise OSError("clipboard busy")

    monkeypatch.setattr(backend.pyperclip, "copy", flaky_copy)
    monkeypatch.setattr(backend.time, "sleep", lambda _delay: None)

    assert backend._copy_to_clipboard("retry me") is True
    assert attempts == ["retry me", "retry me", "retry me"]


def test_default_logs_do_not_embed_transcripts_or_prompts():
    source_root = ROOT / "src" / "onetalk"
    combined = "\n".join(
        path.read_text(encoding="utf-8") for path in source_root.rglob("*.py")
    )
    assert "[LLM-PROMPT]" not in combined
    assert "text='{text}'" not in combined
    assert "FINAL text='{text}'" not in combined
    assert "messages sent to LLM" not in combined


def test_native_overlays_reset_cross_recording_state():
    from onetalk.ui.overlays import (
        NativeMarqueeOverlay,
        NativeTextOverlay,
        NativeVoicePrompt,
    )

    voice = NativeVoicePrompt.__new__(NativeVoicePrompt)
    voice._status = "整理中"
    voice._level = 0.8
    voice._hwnd_value = 0
    voice.reset()
    assert voice._status == "" and voice._level == 0.0

    marquee = NativeMarqueeOverlay.__new__(NativeMarqueeOverlay)
    marquee._status = "识别中"
    marquee._text = "上一轮"
    marquee._hwnd_value = 0
    marquee.reset()
    assert marquee._status == "" and marquee._text == ""

    text = NativeTextOverlay.__new__(NativeTextOverlay)
    text._status = "整理中"
    text._finals = ["上一轮"]
    text._partial = "残留"
    text._original_text = "上一轮"
    text._edit_hwnd = 0
    text._buttons = {}
    text._hwnd_value = 0
    text.reset()
    assert text._status == ""
    assert text._finals == [] and text._partial == ""
    assert text._original_text == ""


def test_native_marquee_accumulates_final_segments_and_replaces_llm_result():
    from onetalk.ui.overlays import NativeMarqueeOverlay

    marquee = NativeMarqueeOverlay.__new__(NativeMarqueeOverlay)
    marquee._hwnd_value = 0
    marquee._text = ""
    marquee._final_text = ""
    marquee._partial_text = ""

    marquee.set_text("第一段", True)
    marquee.set_text("第二", False)
    assert marquee._text == "第一段第二"
    marquee.set_text("第二段", True)
    assert marquee._text == "第一段第二段"
    marquee.set_final_text("最终润色")
    assert marquee._text == "最终润色"


def test_native_text_overlay_tracks_audio_level_and_correction_contract():
    from onetalk.ui.overlays import NativeTextOverlay

    overlay = NativeTextOverlay.__new__(NativeTextOverlay)
    overlay._hwnd_value = 0
    overlay._level = 0.0
    overlay._correction_pairs = []
    overlay.set_level(0.25)
    overlay.show_corrections([{"from": "经记", "to": "经济", "recommended": True}])

    assert overlay._level == 0.25
    assert overlay._correction_pairs == [
        {"from": "经记", "to": "经济", "recommended": True}
    ]


def test_native_text_overlay_keeps_all_corrections_and_paginates_them():
    from onetalk.ui.overlays import NativeTextOverlay

    overlay = NativeTextOverlay.__new__(NativeTextOverlay)
    overlay._hwnd_value = 0
    overlay._correction_pairs = []
    overlay._correction_selected = []
    overlay._correction_page = 0
    overlay._correction_pair_controls = []
    pairs = [
        {"from": f"错词{index}", "to": f"正词{index}", "recommended": True}
        for index in range(6)
    ]

    overlay.show_corrections(pairs)

    assert overlay._correction_pairs == pairs
    assert overlay._correction_selected == [True] * 6
    assert overlay._correction_page_count() == 2
    assert [index for index, _pair in overlay._visible_correction_pairs()] == [0, 1, 2, 3]
    overlay._correction_page = 1
    assert [index for index, _pair in overlay._visible_correction_pairs()] == [4, 5]


def test_native_text_overlay_preserves_checks_across_pages(monkeypatch):
    from onetalk.ui import overlays
    from onetalk.ui.overlays import NativeTextOverlay

    overlay = NativeTextOverlay.__new__(NativeTextOverlay)
    overlay._correction_pairs = [{"from": str(index), "to": str(index)} for index in range(6)]
    overlay._correction_selected = [True] * 6
    overlay._correction_page = 0
    overlay._correction_pair_controls = [100, 101, 102, 103]
    checks = {100: 1, 101: 0, 102: 1, 103: 0, 200: 0, 201: 1}
    monkeypatch.setattr(
        overlays.win32gui,
        "SendMessage",
        lambda handle, _message, _wparam, _lparam: checks[handle],
    )

    overlay._save_visible_correction_checks()
    overlay._correction_page = 1
    overlay._correction_pair_controls = [200, 201]
    overlay._save_visible_correction_checks()

    assert overlay._correction_selected == [True, False, True, False, False, True]


def test_native_mini_ball_tracks_hover_and_prioritizes_recording_style():
    from onetalk.ui.mini_ball import NativeMiniBall

    ball = NativeMiniBall.__new__(NativeMiniBall)
    ball._recording = False
    ball._processing = False
    ball._processing_style = 2
    ball._phase = 0
    ball._hovered = False
    idle = ball._ring_color()
    ball._hovered = True
    hover = ball._ring_color()
    ball._recording = True
    recording = ball._ring_color()

    # Ring colours are now RGB tuples for the PIL renderer, not COLORREF ints.
    assert hover == (0, 113, 227)
    assert hover != idle
    assert recording == (255, 59, 48)

    source = (ROOT / "src" / "onetalk" / "ui" / "mini_ball.py").read_text(
        encoding="utf-8"
    )
    assert "TrackMouseEvent" in source
    assert "WM_MOUSELEAVE" in source


def test_native_mini_ball_matches_reference_geometry_and_argb_silhouette():
    from onetalk.ui.mini_ball import NativeMiniBall

    # The ball is a per-pixel-alpha layered window: the rounded silhouette comes
    # from the anti-aliased ARGB frame, not a 1-bit SetWindowRgn region. The
    # body is inset inside the 64-box to leave room for the drop shadow.
    assert NativeMiniBall.BTN_SIZE == 64
    assert NativeMiniBall.BODY_RECT == (8, 7, 56, 55)
    assert NativeMiniBall.ICON_RECT == (16, 15, 48, 47)
    assert NativeMiniBall.RESTORE_RECT == (42, 3, 60, 21)
    assert NativeMiniBall.RECORDING_DOT_RECT == (46, 45, 57, 56)
    assert NativeMiniBall.EFFECT_RECT == (5, 4, 59, 58)
    assert NativeMiniBall.EFFECT_LAP_TICKS == {2: 20, 3: 23, 4: 28}

    # Body and effect boxes are squares sharing the same centre (32, 31), so
    # both the silhouette and the comet track are true concentric circles.
    for rect in (NativeMiniBall.BODY_RECT, NativeMiniBall.EFFECT_RECT):
        left, top, right, bottom = rect
        assert right - left == bottom - top
        assert (left + right, top + bottom) == (64, 62)

    source = (ROOT / "src" / "onetalk" / "ui" / "mini_ball.py").read_text(
        encoding="utf-8"
    )
    # ARGB path: no colour key, no window region — alpha carries the silhouette.
    assert "LayeredWindowSurface" in source
    assert "SetWindowRgn" not in source
    assert "LWA_COLORKEY" not in source


def test_native_mini_ball_effects_keep_distinct_flow_semantics(monkeypatch):
    from onetalk.ui.mini_ball import NativeMiniBall

    ball = NativeMiniBall.__new__(NativeMiniBall)
    ball._dpi = 96
    ball._phase = 17
    comets = []
    lines = []

    # The effect now draws onto a PIL ImageDraw at SS scale. Capture comet calls
    # and count palette polylines drawn directly on the draw object.
    monkeypatch.setattr(
        ball,
        "_draw_comet",
        lambda _draw, points, head, length, color, width: comets.append(
            (len(points), head, length, color, width)
        ),
    )

    class FakeDraw:
        def line(self, *_args, **_kwargs):
            lines.append(1)

        def ellipse(self, *_args, **_kwargs):
            pass

    draw = FakeDraw()

    ball._processing_style = 2
    ball._draw_processing_effect(draw, 1.0)
    assert [item[2] for item in comets] == [0.55, 0.11]
    assert comets[0][1] == comets[1][1]

    comets.clear()
    ball._processing_style = 3
    ball._draw_processing_effect(draw, 1.0)
    assert [item[2] for item in comets] == [0.32, 0.32]
    assert (comets[1][1] - comets[0][1]) % comets[0][0] == comets[0][0] // 2

    comets.clear()
    lines.clear()
    ball._processing_style = 4
    ball._draw_processing_effect(draw, 1.0)
    assert len(lines) == 30
    assert comets[0][2] == 0.10


def test_native_mini_ball_composites_transparent_icon_over_body(monkeypatch):
    from PIL import Image

    from onetalk.ui.mini_ball import NativeMiniBall

    # The icon keeps its own alpha and is composited over the anti-aliased body
    # at render time, so a transparent source stays transparent (no precomposed
    # opaque background DIB per state anymore).
    ball = NativeMiniBall.__new__(NativeMiniBall)
    ball._dpi = 96
    ball._recording = False
    ball._hovered = False
    ball._processing = False
    ball._processing_style = 2
    ball._phase = 0
    ball._size = 64
    ball._icon_source = Image.new("RGBA", (8, 8), (10, 20, 30, 255))

    icon = ball._icon_for(36)
    assert icon.size == (36, 36)
    assert icon.mode == "RGBA"
    # Recording state only flips the flag; there is no separate DIB object now.
    ball.set_recording_state = NativeMiniBall.set_recording_state.__get__(ball)
    monkeypatch.setattr(ball, "_request_repaint", lambda: None)
    ball.set_recording_state(True)
    assert ball._recording is True


def test_native_mini_ball_animation_is_wall_clock_driven():
    from PIL import Image

    from onetalk.ui import mini_ball
    from onetalk.ui.mini_ball import NativeMiniBall

    # ~30 fps timer for smooth strokes; lap speeds stay defined in 80 ms
    # logical ticks and _phase advances by elapsed wall-clock time, so
    # coalesced or late WM_TIMER messages cannot stall the motion.
    assert mini_ball.TIMER_INTERVAL_MS == 33
    assert mini_ball.TICK_SECONDS == 0.08

    source = (ROOT / "src" / "onetalk" / "ui" / "mini_ball.py").read_text(
        encoding="utf-8"
    )
    assert "time.monotonic()" in source
    assert "TIMER_INTERVAL_MS, None" in source

    # The static base (shadow + body + icon) is cached across frames; a render
    # with a fractional phase reuses it and only redraws the animated strokes.
    ball = NativeMiniBall.__new__(NativeMiniBall)
    ball._dpi = 96
    ball._size = 64
    ball._recording = False
    ball._hovered = False
    ball._processing = True
    ball._processing_style = 2
    ball._phase = 3.5
    ball._icon_source = Image.new("RGBA", (8, 8), (10, 20, 30, 128))
    ball._base_cache = None
    ball._render()
    cached = ball._base_cache[1]
    ball._phase = 4.25
    ball._render()
    assert ball._base_cache[1] is cached


def test_native_marquee_matches_reference_status_palette_and_text_rules():
    from onetalk.ui.overlays import NativeMarqueeOverlay

    marquee = NativeMarqueeOverlay.__new__(NativeMarqueeOverlay)
    marquee._text = "实时转写"
    # Dot colours are RGB tuples for the PIL/ARGB renderer, not COLORREF ints.
    marquee._status = "录音中"
    assert marquee._display_text() == "实时转写"
    assert marquee._dot_color() == (255, 59, 48)
    marquee._status = "识别中"
    assert marquee._display_text() == "实时转写"
    assert marquee._dot_color() == (255, 149, 0)
    marquee._status = "整理中"
    assert marquee._display_text() == "整理中..."
    assert marquee._dot_color() == (0, 122, 255)
    marquee._status = "已复制"
    assert marquee._dot_color() == (52, 199, 89)
    marquee._status = "未检测到语音"
    assert marquee._dot_color() == (174, 174, 178)


def test_native_marquee_side_anchor_flips_at_low_resolution_screen_edge(monkeypatch):
    from onetalk.ui import overlays
    from onetalk.ui.overlays import NativeMarqueeOverlay

    class Ball:
        ready = True
        display_size = 64
        BTN_SIZE = 64

        def __init__(self, x):
            self.x = x

        def position(self):
            return self.x, 400

    marquee = NativeMarqueeOverlay.__new__(NativeMarqueeOverlay)
    marquee._dpi = 96
    marquee.width = 216
    marquee.height = 42
    marquee._anchor = "side"
    ball = Ball(100)
    marquee._ball_getter = lambda: ball
    monkeypatch.setattr(overlays.win32api, "MonitorFromPoint", lambda *_args: 1)
    monkeypatch.setattr(
        overlays.win32api,
        "GetMonitorInfo",
        lambda _monitor: {"Work": (0, 0, 1920, 1040)},
    )

    assert marquee.position() == (168, 411)
    ball.x = 1856
    assert marquee.position() == (1636, 411)


def test_native_text_overlay_keeps_reference_card_insets_at_96_dpi():
    from onetalk.ui.overlays import NativeTextOverlay

    assert NativeTextOverlay.width == 416
    assert NativeTextOverlay.height == 236
    assert NativeTextOverlay.output_card_rect == (18, 56, 398, 188)
    assert NativeTextOverlay.edit_rect == (25, 85, 391, 182)
    assert NativeTextOverlay.correction_panel_rect == (18, 230, 398, 344)
    assert all(8 <= x and x + width <= 408 for _id, _label, x, _y, width in NativeTextOverlay.button_layout)


def test_native_text_overlay_uses_lite_style_native_controls():
    source = (ROOT / "src" / "onetalk" / "ui" / "overlays.py").read_text(
        encoding="utf-8"
    )

    assert "WS_EX_CLIENTEDGE" not in source
    assert "BS_OWNERDRAW" in source
    assert "WM_DRAWITEM" in source
    assert "WM_CTLCOLOREDIT" in source
    assert "EM_SETMARGINS" in source
    assert "EM_SETCUEBANNER" in source
    assert 'ctypes.create_unicode_buffer("正在聆听…")' in source


def test_native_text_overlay_button_roles_match_lite_semantics():
    from onetalk.ui.overlays import NativeTextOverlay

    assert NativeTextOverlay._button_kind(1104) == "primary"
    assert NativeTextOverlay._button_kind(1106) == "primary"
    assert NativeTextOverlay._button_kind(1110) == "primary"
    assert NativeTextOverlay._button_kind(1101) == "danger"
    assert NativeTextOverlay._button_kind(1102) == "secondary"


def test_native_overlays_scale_per_monitor_and_clip_real_rounded_regions():
    from onetalk.platform_win.windowing import scale_for_dpi

    assert scale_for_dpi(64, 96) == 64
    assert scale_for_dpi(64, 120) == 80
    assert scale_for_dpi(64, 144) == 96

    windowing = (ROOT / "src" / "onetalk" / "platform_win" / "windowing.py").read_text(
        encoding="utf-8"
    )
    overlays = (ROOT / "src" / "onetalk" / "ui" / "overlays.py").read_text(
        encoding="utf-8"
    )
    mini_ball = (ROOT / "src" / "onetalk" / "ui" / "mini_ball.py").read_text(
        encoding="utf-8"
    )

    # windowing still exposes the region helper (used by the text-overlay GDI
    # path) and now the per-pixel-alpha compositor.
    assert "SetWindowRgn" in windowing
    assert "LayeredWindowSurface" in windowing
    assert "UpdateLayeredWindow" in windowing
    assert "WM_DPICHANGED" in overlays
    assert "WM_DPICHANGED" in mini_ball
    # The text overlay keeps the region path (it hosts child controls); the ball
    # dropped it for ARGB alpha.
    assert "apply_rounded_window_region" in overlays
    assert "LayeredWindowSurface" in mini_ball
    assert "create_ui_font" in overlays
    assert "pump_messages(" in overlays
    assert "dialog_navigation=self._dialog_navigation()" in overlays
    assert "SetTimer(self._hwnd_value, 4, 100" in overlays


def test_native_unicode_window_text_round_trip():
    import win32api
    import win32con
    import win32gui

    from onetalk.platform_win.windowing import get_window_text_w, set_window_text_w

    hwnd = win32gui.CreateWindowEx(
        0,
        "STATIC",
        "",
        win32con.WS_POPUP,
        0,
        0,
        1,
        1,
        0,
        0,
        win32api.GetModuleHandle(None),
        None,
    )
    try:
        assert set_window_text_w(hwnd, "正在聆听，复制并粘贴")
        assert get_window_text_w(hwnd) == "正在聆听，复制并粘贴"
    finally:
        win32gui.DestroyWindow(hwnd)


def test_default_gui_font_is_available_without_optional_win32con_symbol():
    import win32con
    import win32gui

    from onetalk.platform_win.windowing import DEFAULT_GUI_FONT

    assert DEFAULT_GUI_FONT == 17
    assert win32gui.GetStockObject(DEFAULT_GUI_FONT)
    assert not hasattr(win32con, "DEFAULT_GUI_FONT")


def test_ui_font_normalizes_high_bit_native_handle(monkeypatch):
    from onetalk.platform_win import windowing

    raw_handle = ctypes.c_void_p(-42).value
    monkeypatch.setattr(windowing.gdi32, "CreateFontW", lambda *_args: raw_handle)

    assert windowing.create_ui_font(96) == -42


def test_overlay_surface_font_is_not_scaled_twice_for_high_dpi(monkeypatch):
    from onetalk.ui import overlays
    from onetalk.ui.overlays import NativePopup

    popup = NativePopup.__new__(NativePopup)
    popup._dpi = 144
    popup._font = 0
    calls = []
    monkeypatch.setattr(
        overlays,
        "create_ui_font",
        lambda dpi, point_size=9: calls.append((dpi, point_size)) or 123,
    )

    popup._replace_font(point_size=8)

    assert calls == [(96, 8)]
    assert popup._font == 123


def test_native_overlays_initialize_with_unicode_controls():
    import win32con
    import win32gui

    from onetalk.platform_win.windowing import get_window_text_w
    from onetalk.ui.overlays import (
        NativeMarqueeOverlay,
        NativeTextOverlay,
        NativeVoicePrompt,
    )

    overlays = [NativeVoicePrompt(), NativeTextOverlay(), NativeMarqueeOverlay()]
    try:
        assert all(overlay.ready for overlay in overlays)
        labels = [
            get_window_text_w(handle)
            for handle in overlays[1]._buttons.values()
            if win32gui.IsWindow(handle)
        ]
        assert labels == ["清空", "人工校对", "复制", "复制并粘贴", "取消", "完成", "关闭"]
        assert overlays[1]._control_font
        assert overlays[1]._edit_font
        assert overlays[1]._edit_font != overlays[1]._control_font
        assert not (
            win32gui.GetWindowLong(overlays[1]._edit_hwnd, win32con.GWL_EXSTYLE)
            & win32con.WS_EX_CLIENTEDGE
        )
        assert all(
            win32gui.GetWindowLong(handle, win32con.GWL_STYLE)
            & win32con.BS_OWNERDRAW
            for handle in overlays[1]._buttons.values()
        )
        assert all(
            win32gui.SendMessage(handle, win32con.WM_GETFONT, 0, 0)
            == overlays[1]._control_font
            for handle in overlays[1]._buttons.values()
        )
    finally:
        for overlay in reversed(overlays):
            overlay.destroy()
    assert overlays[1]._control_font == 0
    assert overlays[1]._edit_font == 0
    assert overlays[1]._surface_brush == 0
    assert overlays[1]._edit_brush == 0
    assert overlays[1]._correction_brush == 0


def test_native_overlay_drawing_uses_unicode_win32_api():
    overlays = (ROOT / "src" / "onetalk" / "ui" / "overlays.py").read_text(
        encoding="utf-8"
    )

    assert "draw_text_w(" in overlays
    assert "win32gui.DrawText(" not in overlays
    assert "set_window_text_w(handle, label)" in overlays
    assert "apply_ui_font(handle, self._control_font)" in overlays


def test_mini_ball_has_independent_native_feedback_strip():
    source = (ROOT / "src" / "onetalk" / "desktop.py").read_text(
        encoding="utf-8"
    )

    assert "Compatibility no-op for the old WebView mini text bar" not in source
    assert 'if api._is_mini and mode != "marquee"' in source
    assert 'if api._is_mini and _mode != "marquee"' in source
    assert 'marquee.show(anchor="side") if show else marquee.hide()' in source
    assert 'nmo.show(anchor="below")' in source
    assert '已复制并粘贴' in source


def test_native_voice_prompt_uses_dark_capsule_and_bounded_action_hits():
    from onetalk.ui.overlays import NativeVoicePrompt

    source = (ROOT / "src" / "onetalk" / "ui" / "overlays.py").read_text(
        encoding="utf-8"
    )

    # Dark capsule is now an anti-aliased ARGB fill (with alpha) instead of a
    # GDI COLORREF, and the prompt renders via UpdateLayeredWindow.
    assert "_rgba(28, 28, 32, 250)" in source
    assert "corner_radius = 28" in source
    assert "def _use_layered_argb(self) -> bool:" in source
    assert NativeVoicePrompt.wave_bar_count == 18
    assert NativeVoicePrompt.wave_step == 5
    assert NativeVoicePrompt.status_rect == (168, 18, 242, 62)
    assert "24 <= logical_y <= 56" in source
    assert "20 <= logical_x < 54" in source


def test_native_voice_prompt_action_hits_scale_from_150_percent_physical_pixels():
    import threading
    import win32con

    from onetalk.ui.overlays import NativeVoicePrompt

    cancelled = threading.Event()
    confirmed = threading.Event()
    voice = NativeVoicePrompt.__new__(NativeVoicePrompt)
    voice._logical_width = 296
    voice._logical_height = 72
    voice.width = 444
    voice.height = 108
    voice._on_cancel = cancelled.set
    voice._on_confirm = confirmed.set

    cancel_lparam = round(37 * 1.5) | (round(40 * 1.5) << 16)
    confirm_lparam = round(259 * 1.5) | (round(40 * 1.5) << 16)

    assert voice._wndproc(1, win32con.WM_LBUTTONUP, 0, cancel_lparam) == 0
    assert cancelled.wait(1)
    assert not confirmed.is_set()
    assert voice._wndproc(1, win32con.WM_LBUTTONUP, 0, confirm_lparam) == 0
    assert confirmed.wait(1)


def test_native_mini_ball_hit_routes_scale_from_150_percent_physical_pixels(
    monkeypatch,
):
    import threading
    import win32con

    from onetalk.ui import mini_ball
    from onetalk.ui.mini_ball import NativeMiniBall

    restored = threading.Event()
    toggled = threading.Event()
    ball = NativeMiniBall.__new__(NativeMiniBall)
    ball._size = 96
    ball._cursor_origin = None
    ball._drag_origin = None
    ball._is_being_dragged = False
    ball._on_restore = restored.set
    ball._on_toggle = toggled.set
    monkeypatch.setattr(mini_ball.win32gui, "ReleaseCapture", lambda: None)

    restore_lparam = round(50 * 1.5) | (round(10 * 1.5) << 16)
    body_lparam = round(28 * 1.5) | (round(32 * 1.5) << 16)

    assert ball._wndproc(1, win32con.WM_LBUTTONUP, 0, restore_lparam) == 0
    assert restored.wait(1)
    assert not toggled.is_set()
    assert ball._wndproc(1, win32con.WM_LBUTTONUP, 0, body_lparam) == 0
    assert toggled.wait(1)


def test_native_mini_ball_render_produces_full_size_rgba_frame():
    from PIL import Image

    from onetalk.ui.mini_ball import NativeMiniBall

    # The ball now renders a self-contained RGBA frame with PIL (which manages
    # its own buffers) instead of leasing GDI pen/brush handles per paint, so the
    # relevant robustness contract is that every state renders a correct frame.
    ball = NativeMiniBall.__new__(NativeMiniBall)
    ball._recording = False
    ball._processing = False
    ball._processing_style = 2
    ball._phase = 5
    ball._hovered = False
    ball._size = 64
    ball._icon_source = Image.new("RGBA", (8, 8), (10, 20, 30, 255))

    for recording, processing, hovered in (
        (False, False, False),
        (True, False, False),
        (False, True, False),
        (False, False, True),
    ):
        ball._recording = recording
        ball._processing = processing
        ball._hovered = hovered
        frame = ball._render()
        assert frame.size == (64, 64)
        assert frame.mode == "RGBA"
        # Corners are transparent (silhouette carried by alpha, no region clip).
        assert frame.getpixel((0, 0))[3] == 0


def test_hotkey_status_reports_conflict_instead_of_claiming_availability():
    from onetalk.desktop import Api

    class UnregisteredHotkey:
        is_registered = False
        is_active = False
        combo = "Ctrl+Shift+Z"

    api = Api()
    api._hotkey = UnregisteredHotkey()

    status = api.get_hotkey_status()

    assert status["ok"] is True
    assert status["registered"] is False
    assert "占用" in status["error"]
