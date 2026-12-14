# -*- coding: utf-8 -*-
"""TC-S 组：start_asr 权威化 + 分通道 override（M2.3，全离线）。

用注册的 FakeProvider 承接会话创建（不触网），flask-socketio test client
驱动真实 handler，断言 active_sessions 里实际创建的会话 config。
"""
import json
import time
from pathlib import Path

import pytest


FAKE_CFG = {
    "dual_pass": True,
    "asr": {
        "provider_primary": "fake", "model_primary": "fake-rt",
        "provider_secondary": "fake", "model_secondary": "fake-rt",
        "providers": {
            "fake": {"credentials": {"token": "cred-A"}},
            "aliyun": {"credentials": {"api_key": "sk-unused"}},
        },
    },
}


@pytest.fixture
def sio_env(temp_onetalk_home, monkeypatch, fake_asr_provider):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    (temp_onetalk_home / "config.json").write_text(
        json.dumps(FAKE_CFG, ensure_ascii=False), encoding="utf-8")
    from onetalk.web import backend as app_mod
    app_mod.app.config["TESTING"] = True
    client = app_mod.socketio.test_client(app_mod.app)
    assert client.is_connected()
    yield app_mod, client
    try:
        client.disconnect()
    except Exception:
        pass
    app_mod.active_sessions.clear()
    app_mod.active_sessions_secondary.clear()
    app_mod._browser_runs_primary.clear()
    app_mod._browser_runs_secondary.clear()
    app_mod._browser_audio_accepting_primary.clear()
    app_mod._browser_audio_accepting_secondary.clear()
    app_mod._browser_audio_state_primary.clear()
    app_mod._browser_audio_state_secondary.clear()
    app_mod._browser_audio_draining.clear()
    app_mod._browser_operation_owner.clear()
    app_mod.audio_backlog.clear()
    app_mod.audio_backlog_secondary.clear()


def _the_session(sessions_dict):
    assert len(sessions_dict) == 1, f"应恰有一个会话，实际 {list(sessions_dict)}"
    return list(sessions_dict.values())[0]


def test_s01_no_override_uses_config(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {})
    s = _the_session(app_mod.active_sessions)
    assert s.config.model == "fake-rt"
    assert s.provider_credentials == {"token": "cred-A"}
    assert s.config.channel == "primary"


def test_s02_valid_pair_override(sio_env):
    app_mod, client = sio_env
    from onetalk.core import asr_providers
    from fake_provider import FakeProvider

    class _Fake2(FakeProvider):
        name = "fake2"
    asr_providers.register_provider("fake2", lambda cred: _Fake2(cred))
    try:
        client.emit("start_asr", {"override": {"provider": "fake2", "model": "fake-rt"}})
        s = _the_session(app_mod.active_sessions)
        assert s.provider_credentials == {}, "fake2 无已存凭证 → 空凭证，证明走了 override 的 provider"
    finally:
        asr_providers.unregister_provider("fake2")


def test_s03_partial_override_ignored(sio_env):
    """override 只带 model 不带 provider → 整体忽略回落 config。"""
    app_mod, client = sio_env
    client.emit("start_asr", {"override": {"model": "whatever"}})
    s = _the_session(app_mod.active_sessions)
    assert s.config.model == "fake-rt", "回落 config，不猜厂商"


def test_s04_invalid_override_falls_back(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"override": {"provider": "fake", "model": "nonexistent"}})
    s = _the_session(app_mod.active_sessions)
    assert s.config.model == "fake-rt"


def test_s05_legacy_payload_adapts(sio_env, monkeypatch):
    """旧载荷 {model, provider} 适配（M3 前旧前端仍在用）。
    合法阿里模型名 → 等价 override；此处把 aliyun 也桩成 fake 保持离线。"""
    app_mod, client = sio_env
    from onetalk.core import asr_providers
    from fake_provider import FakeProvider

    class _StubAliyun(FakeProvider):
        name = "aliyun"
        def list_models(self):
            return [{"id": "paraformer-realtime-v2", "name": "P",
                     "roles": ["primary", "secondary"], "price_per_sec": 0}]
    asr_providers.register_provider("aliyun", lambda cred: _StubAliyun(cred))
    try:
        client.emit("start_asr", {"model": "paraformer-realtime-v2", "provider": "aliyun",
                                  "bilingual": True})
        s = _the_session(app_mod.active_sessions)
        assert s.config.model == "paraformer-realtime-v2"
        assert s.config.bilingual is True
        assert s.provider_credentials == {"api_key": "sk-unused"}, "用 aliyun 已存凭证"
    finally:
        asr_providers.unregister_provider("aliyun")


def test_s05b_legacy_invalid_model_falls_back(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"model": "not-a-model", "provider": "aliyun"})
    s = _the_session(app_mod.active_sessions)
    assert s.config.model == "fake-rt", "旧载荷模型非法 → 回落 config（原 ALLOWED_MODELS 语义）"


def test_s05c_removed_rpa_payload_falls_back_to_config(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"model": "rpa-funasr", "provider": "rpa"})
    session = _the_session(app_mod.active_sessions)
    assert session.config.model == "fake-rt"
    assert session.provider_credentials == {"token": "cred-A"}


def test_s05d_removed_rpa_override_falls_back_to_config(sio_env):
    app_mod, client = sio_env
    client.emit(
        "start_asr",
        {"override": {"provider": "rpa", "model": "rpa-funasr"}},
    )
    session = _the_session(app_mod.active_sessions)
    assert session.config.model == "fake-rt"
    assert session.provider_credentials == {"token": "cred-A"}


def test_s05e_removed_rpa_secondary_payload_falls_back_to_config(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "same-run"})
    client.emit(
        "start_asr_secondary",
        {
            "run_id": "same-run",
            "primary_run_id": "same-run",
            "model": "rpa-funasr",
            "provider": "rpa",
        },
    )
    session = _the_session(app_mod.active_sessions_secondary)
    assert session.config.model == "fake-rt"
    assert session.provider_credentials == {"token": "cred-A"}


def test_s06_dual_channel_cross_provider(sio_env):
    """跨厂商双通道：主 fake + 副 fake2 并发，各用各的凭证。"""
    app_mod, client = sio_env
    from onetalk.core import asr_providers
    from fake_provider import FakeProvider

    class _Fake2(FakeProvider):
        name = "fake2"
    asr_providers.register_provider("fake2", lambda cred: _Fake2(cred))
    try:
        # 把副通道配置成 fake2（带独立凭证）
        cfg = json.loads((app_mod.APP_CONFIG_FILE).read_text(encoding="utf-8"))
        cfg["asr"]["provider_secondary"] = "fake2"
        cfg["asr"]["providers"]["fake2"] = {"credentials": {"token": "cred-B"}}
        app_mod.APP_CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        client.emit("start_asr", {})
        client.emit("start_asr_secondary", {})
        s1 = _the_session(app_mod.active_sessions)
        s2 = _the_session(app_mod.active_sessions_secondary)
        assert s1.provider_credentials == {"token": "cred-A"}
        assert s2.provider_credentials == {"token": "cred-B"}, "两家凭证各自独立并用"
        assert s2.config.channel == "secondary"
    finally:
        asr_providers.unregister_provider("fake2")


def test_s07_global_key_untouched(sio_env):
    """start handler 不再改 dashscope 全局 key（凭证随 session 传递）。"""
    app_mod, client = sio_env
    import dashscope
    sentinel = "sentinel-key-before-start"
    dashscope.api_key = sentinel
    client.emit("start_asr", {})
    assert dashscope.api_key == sentinel


def test_s08_process_text_backend_authority(sio_env, monkeypatch):
    """/api/process_text 后端自解析：忽略前端上送的模型字段，从 cfg.asr 取。"""
    app_mod, client = sio_env
    captured = {}

    def _capture(cfg, data):
        captured.update(data)
        raise RuntimeError("stop-before-llm")
    monkeypatch.setattr(app_mod, "build_prompt_messages", _capture)
    monkeypatch.setattr(
        app_mod,
        "load_llm_config",
        lambda: {"api_key": "test", "base_url": "https://example.invalid/v1", "model_name": "test"},
    )

    http = app_mod.app.test_client()
    resp = http.post("/api/process_text",
                     json={"text": "你好", "dual_pass": True, "secondary_text": "你好",
                           "provider": "SPOOF", "primary_model": "SPOOF-A",
                           "secondary_model": "SPOOF-B"})
    assert captured, "应已进入 prompt 构建"
    assert captured["primary_model"] == "fake-rt", "以 cfg.asr 为准，前端上送被忽略"
    assert captured["secondary_model"] == "fake-rt"


def test_s09_stop_cleans_and_drains(sio_env):
    """stop_asr：立即 pop + 延迟 stop 编排未被权威化改动破坏。"""
    app_mod, client = sio_env
    client.emit("start_asr", {})
    sid = list(app_mod.active_sessions.keys())[0]
    session = app_mod.active_sessions[sid]
    client.emit("stop_asr")
    assert sid not in app_mod.active_sessions, "立即 pop"
    time.sleep(0.8)   # drain 线程 500ms 后调 stop
    assert session._stopped, "延迟 stop 已执行"


def test_s10_overlapping_browser_run_is_rejected(sio_env):
    app_mod, client = sio_env
    first = client.emit("start_asr", {"run_id": "run-one"}, callback=True)
    second = client.emit("start_asr", {"run_id": "run-two"}, callback=True)

    assert first["ok"] is True
    assert second["ok"] is False
    assert app_mod._browser_runs_primary == {next(iter(app_mod.active_sessions)): "run-one"}
    assert len(app_mod.active_sessions) == 1


def test_s11_cancelled_run_callbacks_cannot_delete_or_pollute_next_run(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "old"})
    sid = next(iter(app_mod.active_sessions))
    old_session = app_mod.active_sessions[sid]
    old_failure = old_session.config.extras["on_connect_failed"]
    client.emit("stop_asr", {"run_id": "old", "cancel": True})
    client.get_received()

    client.emit("start_asr", {"run_id": "new"})
    new_session = app_mod.active_sessions[sid]
    old_session.sink.on_final("stale text")
    old_failure("late old failure")

    assert app_mod.active_sessions[sid] is new_session
    assert app_mod._browser_runs_primary[sid] == "new"
    assert not any(
        item["name"] == "asr_result" and item["args"][0].get("text") == "stale text"
        for item in client.get_received()
    )


def test_s12_feed_or_backlog_transition_does_not_leave_stranded_frame(sio_env):
    app_mod, _client = sio_env

    class Session:
        def __init__(self):
            self.frames = []

        def send_audio(self, frame):
            self.frames.append(frame)

    sessions = {}
    backlog = {}
    session = Session()
    app_mod._feed_or_backlog(sessions, backlog, "sid", b"first")
    with app_mod._sessions_lock:
        sessions["sid"] = session
        app_mod._backlog_draining.add((id(backlog), "sid"))
    app_mod._drain_backlog(backlog, "sid", session)
    app_mod._feed_or_backlog(sessions, backlog, "sid", b"second")

    assert session.frames == [b"first", b"second"]
    assert backlog == {}


def test_s13_cross_origin_socket_handshake_is_rejected(sio_env):
    app_mod, _client = sio_env
    response = app_mod.app.test_client().get(
        "/socket.io/?EIO=4&transport=polling",
        headers={"Origin": "https://attacker.example"},
    )
    assert response.status_code == 400


def test_s14_suspend_or_quit_aborts_browser_sessions_and_notifies_page(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "shutdown-run"})
    session = next(iter(app_mod.active_sessions.values()))
    client.get_received()

    app_mod._abort_browser_sessions("quit", event_name="desktop_shutdown")

    assert session._aborted is True
    assert app_mod.active_sessions == {}
    assert app_mod._browser_runs_primary == {}
    assert any(item["name"] == "desktop_shutdown" for item in client.get_received())


def test_s15_async_connect_failure_invokes_desktop_cleanup_hook(sio_env):
    app_mod, _client = sio_env
    failures = []
    app_mod._start_asr_session(
        "desktop-failure",
        "fake",
        "fake-rt",
        app_mod.active_sessions,
        channel="primary",
        connect_failure_hook=failures.append,
    )
    session = app_mod.active_sessions["desktop-failure"]

    session.config.extras["on_connect_failed"]("network unavailable")

    assert failures == ["network unavailable"]
    assert "desktop-failure" not in app_mod.active_sessions


def test_s16_runtime_primary_error_invokes_cleanup_once(sio_env):
    app_mod, _client = sio_env
    failures = []
    app_mod._start_asr_session(
        "desktop-runtime-error",
        "fake",
        "fake-rt",
        app_mod.active_sessions,
        channel="primary",
        connect_failure_hook=failures.append,
    )
    session = app_mod.active_sessions["desktop-runtime-error"]

    session.sink.on_error("authentication rejected")
    session.config.extras["on_connect_failed"]("duplicate transport failure")

    assert failures == ["authentication rejected"]
    assert "desktop-runtime-error" not in app_mod.active_sessions


def test_s17_stop_rejects_late_audio_before_next_run(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "run-a"})
    client.emit("start_asr_secondary", {"run_id": "run-a"})

    client.emit("stop_asr", {"run_id": "run-a"})
    client.emit("stop_asr_secondary", {"run_id": "run-a"})
    client.emit("audio_data", {"run_id": "run-a", "audio": b"late-primary"})
    client.emit(
        "audio_data_secondary",
        {"run_id": "run-a", "audio": b"late-secondary"},
    )
    time.sleep(0.8)

    assert app_mod.audio_backlog == {}
    assert app_mod.audio_backlog_secondary == {}
    complete = app_mod.app.test_client().post(
        "/api/browser_run/complete", json={"run_id": "run-a"}
    )
    assert complete.status_code == 200
    client.emit("start_asr", {"run_id": "run-b"})
    client.emit("start_asr_secondary", {"run_id": "run-b"})
    primary = next(iter(app_mod.active_sessions.values()))
    secondary = next(iter(app_mod.active_sessions_secondary.values()))
    assert primary.ready.wait(1)
    assert secondary.ready.wait(1)
    assert primary.received == []
    assert secondary.received == []


def test_s18_browser_audio_sequence_reorders_concurrent_handlers(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "ordered-run"})
    session = next(iter(app_mod.active_sessions.values()))
    assert session.ready.wait(1)

    client.emit(
        "audio_data",
        {"run_id": "ordered-run", "sequence": 2, "audio": b"second"},
    )
    client.emit(
        "audio_data",
        {"run_id": "ordered-run", "sequence": 1, "audio": b"first"},
    )

    assert session.received == [b"first", b"second"]


def test_s19_reconnect_same_token_rejects_old_session_callbacks(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "reconnect-run"})
    sid = next(iter(app_mod.active_sessions))
    old_session = app_mod.active_sessions[sid]
    client.emit(
        "stop_asr", {"run_id": "reconnect-run", "cancel": True}, callback=True
    )
    client.emit("start_asr", {"run_id": "reconnect-run"})
    new_session = app_mod.active_sessions[sid]
    client.get_received()

    old_session.sink.on_final("stale reconnect text")
    old_session.sink.on_error("stale reconnect error")

    assert app_mod.active_sessions[sid] is new_session
    assert not any(
        item["name"] in {"asr_result", "asr_error"}
        for item in client.get_received()
    )


def test_s20_acceptance_provider_requires_pcm_before_final():
    from types import SimpleNamespace

    from onetalk.diagnostics.acceptance_provider import (
        AcceptanceSession,
        get_acceptance_metrics,
        reset_acceptance_metrics,
    )

    class Sink:
        def __init__(self):
            self.finals = []
            self.errors = []

        def on_open(self):
            pass

        def on_final(self, text):
            self.finals.append(text)

        def on_error(self, text):
            self.errors.append(text)

        def on_completed(self):
            pass

        def on_closed(self):
            pass

    reset_acceptance_metrics()
    empty_sink = Sink()
    empty = AcceptanceSession(SimpleNamespace(channel="primary"), empty_sink)
    empty.stop()
    assert empty_sink.finals == []
    assert empty_sink.errors
    assert get_acceptance_metrics()["primary"]["final_emitted"] is False

    reset_acceptance_metrics()
    audio_sink = Sink()
    with_audio = AcceptanceSession(SimpleNamespace(channel="primary"), audio_sink)
    with_audio.send_audio(b"pcm")
    with_audio.stop()
    assert audio_sink.finals == ["自动化验收语音"]
    assert get_acceptance_metrics()["primary"]["frames"] == 1


def test_s20b_acceptance_canary_flows_through_asr_and_llm(monkeypatch):
    from types import SimpleNamespace

    from onetalk.diagnostics.acceptance_provider import AcceptanceSession
    from onetalk.web import backend

    canary = "ONETALK-CANARY-test-value"
    monkeypatch.setenv("ONETALK_ACCEPTANCE", "1")
    monkeypatch.setenv("ONETALK_ACCEPTANCE_FAKE_SERVICES", "1")
    monkeypatch.setenv("ONETALK_ACCEPTANCE_CANARY", canary)

    class Sink:
        def __init__(self):
            self.finals = []

        def on_final(self, text):
            self.finals.append(text)

        def on_completed(self):
            pass

        def on_closed(self):
            pass

    sink = Sink()
    session = AcceptanceSession(SimpleNamespace(channel="primary"), sink)
    session.send_audio(b"pcm")
    session.stop()
    llm_text, _usage = backend._call_configured_llm({}, [])

    assert sink.finals == [f"自动化验收语音 {canary}"]
    assert llm_text == f"自动化验收润色结果 {canary}"


def test_s21_same_token_reconnect_reorders_first_audio_frames(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "same-token"})
    client.emit("stop_asr", {"run_id": "same-token", "cancel": True})
    client.emit("start_asr", {"run_id": "same-token"})
    session = next(iter(app_mod.active_sessions.values()))
    assert session.ready.wait(1)

    client.emit(
        "audio_data",
        {"run_id": "same-token", "sequence": 2, "audio": b"second"},
    )
    client.emit(
        "audio_data",
        {"run_id": "same-token", "sequence": 1, "audio": b"first"},
    )

    assert session.received == [b"first", b"second"]


def test_s22_new_generation_rejects_queued_old_audio(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "primary-old"})
    client.emit("stop_asr", {"run_id": "primary-old", "cancel": True})
    client.emit("start_asr", {"run_id": "primary-new"})
    session = next(iter(app_mod.active_sessions.values()))
    assert session.ready.wait(1)

    client.emit(
        "audio_data",
        {"run_id": "primary-old", "sequence": 3, "audio": b"old-third"},
    )
    for sequence in (1, 2, 3):
        client.emit(
            "audio_data",
            {
                "run_id": "primary-new",
                "sequence": sequence,
                "audio": f"new-{sequence}".encode(),
            },
        )

    assert session.received == [b"new-1", b"new-2", b"new-3"]


def test_s23_secondary_generation_binds_to_current_primary(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "primary-generation"})
    result = client.emit(
        "start_asr_secondary",
        {
            "run_id": "secondary-generation",
            "primary_run_id": "primary-generation",
        },
        callback=True,
    )

    assert result["ok"] is True
    sid = next(iter(app_mod.active_sessions_secondary))
    assert app_mod._browser_runs_primary[sid] == "primary-generation"
    assert app_mod._browser_runs_secondary[sid] == "secondary-generation"


def test_s23b_secondary_receives_itn_setting(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "itn-primary"})
    result = client.emit(
        "start_asr_secondary",
        {
            "run_id": "itn-secondary",
            "primary_run_id": "itn-primary",
            "use_itn": True,
        },
        callback=True,
    )

    assert result["ok"] is True
    assert next(iter(app_mod.active_sessions_secondary.values())).config.use_itn is True


def test_s24_desktop_stop_final_survives_session_table_pop(sio_env):
    from onetalk.desktop_state import RecordingRun

    app_mod, _client = sio_env
    run = RecordingRun(1, "desktop-final", "acceptance")
    app_mod._start_asr_session(
        run.sid,
        "fake",
        "fake-rt",
        app_mod.active_sessions,
        channel="primary",
        text_hook=run.collect,
        active_predicate=run.is_active,
    )
    with app_mod._sessions_lock:
        session = app_mod.active_sessions.pop(run.sid)

    app_mod._stop_session(session)

    assert run.finish_collection()[0] == "stop触发的final"


def test_s25_browser_operation_is_global_across_socket_clients(sio_env):
    app_mod, first = sio_env
    second = app_mod.socketio.test_client(app_mod.app)
    try:
        accepted = first.emit("start_asr", {"run_id": "first-run"}, callback=True)
        rejected = second.emit("start_asr", {"run_id": "second-run"}, callback=True)

        assert accepted["ok"] is True
        assert rejected["ok"] is False
        assert "另一窗口" in rejected["error"]
        assert app_mod._browser_operation_owner["run_id"] == "first-run"
    finally:
        second.disconnect()


def test_s26_normal_asr_stop_holds_operation_until_delivery_complete(sio_env):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "delivery-run"})
    client.emit("stop_asr", {"run_id": "delivery-run"})
    time.sleep(0.8)

    assert app_mod._browser_operation_is_current("delivery-run")
    response = app_mod.app.test_client().post(
        "/api/browser_run/complete", json={"run_id": "delivery-run"}
    )

    assert response.status_code == 200
    assert app_mod._browser_operation_owner == {}
    assert app_mod._browser_runs_primary == {}


def test_s27_stale_llm_result_has_no_profile_side_effects(sio_env, monkeypatch):
    app_mod, client = sio_env
    client.emit("start_asr", {"run_id": "stale-llm"})
    calls = []
    monkeypatch.setattr(
        app_mod,
        "load_llm_config",
        lambda: {
            "api_key": "test",
            "base_url": "https://example.invalid/v1",
            "model_name": "test",
        },
    )
    monkeypatch.setattr(app_mod, "build_prompt_messages", lambda cfg, data: [])
    monkeypatch.setattr(app_mod, "build_prompt_preview", lambda cfg, data: [])

    def cancel_during_llm(cfg, messages):
        app_mod._release_browser_operation("stale-llm")
        return "late result", {}

    monkeypatch.setattr(app_mod, "_call_configured_llm", cancel_during_llm)
    monkeypatch.setattr(
        app_mod, "update_history_keywords", lambda *args, **kwargs: calls.append("history")
    )
    monkeypatch.setattr(
        app_mod, "update_user_profile", lambda *args, **kwargs: calls.append("profile")
    )

    response = app_mod.app.test_client().post(
        "/api/process_text", json={"run_id": "stale-llm", "text": "test"}
    )

    assert response.status_code == 409
    assert calls == []


def test_recording_credential_gate_checks_every_required_provider_field_and_allows_retry(
    sio_env, monkeypatch
):
    from onetalk.desktop import _asr_credentials_ready

    app_mod, _client = sio_env
    credentials = {}
    monkeypatch.setattr(
        app_mod, "get_provider_credentials", lambda _provider_id: credentials
    )

    assert _asr_credentials_ready("aliyun") is False
    credentials["api_key"] = "configured"
    assert _asr_credentials_ready("aliyun") is True

    credentials.clear()
    assert _asr_credentials_ready("tencent") is False
    credentials.update(
        app_id="configured", secret_id="configured", secret_key="configured"
    )
    assert _asr_credentials_ready("tencent") is True


def test_recording_credential_gate_precedes_state_claim_and_microphone_open():
    source = (
        Path(__file__).parents[1] / "src" / "onetalk" / "desktop.py"
    ).read_text(encoding="utf-8")
    recording_start = source[
        source.index("    def _recording_start(source=\"hotkey\"):"):
        source.index("    def _recording_finalize(")
    ]

    gate = recording_start.index("and not _asr_credentials_ready(_pp):")
    assert gate < recording_start.index("_recording_generation += 1")
    assert gate < recording_start.index("api._audio_owner_generation = run.generation")
    assert gate < recording_start.index("audio_capture.begin_recording(")
