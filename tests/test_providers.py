# -*- coding: utf-8 -*-
"""TC-U 组：抽象层单测（离线，不联网不耗 Key）。

覆盖：
- SocketIOEventBridge 全事件映射（TC-U06，防漏接 hook 的结构性验证 F4）
- _AliyunOmniSession 的 pending buffer / stop 排空 / 错误解锁 / 建连期 stop
  （TC-U01/02/03/05 —— 用注入的假 OmniRealtimeConversation 驱动真实平移代码）
- 注册表 + FakeProvider
"""
import threading
import time
import types
import sys

import pytest

_REAL_SLEEP = time.sleep   # _fast_connect_sleep 夹具会全局缩短 time.sleep，
                           # 测试线程的真实延迟用这个别名

from onetalk.core.asr_providers import ASRSessionConfig, get_provider
from onetalk.core.asr_providers.base import redact_error_text
from onetalk.core.asr_providers.aliyun import (
    _AliyunOmniSession,
    _RecognitionCallbackAdapter,
)
from fake_provider import RecordingSink


# ───────────────── SocketIOEventBridge（TC-U06）─────────────────

@pytest.fixture
def bridge_env(monkeypatch):
    """Import backend offline and capture bridge side effects."""
    from onetalk.web import backend as app_mod

    emitted = []
    monkeypatch.setattr(app_mod.socketio, "emit",
                        lambda ev, payload=None, to=None, **kw: emitted.append((ev, payload, to)))
    overlay_calls = []
    hotkey_calls = []
    app_mod._text_overlay_hook[0] = lambda text, is_final: overlay_calls.append((text, is_final))
    text_hook = lambda text, is_final, is_sec: hotkey_calls.append((text, is_final, is_sec))
    yield app_mod, emitted, overlay_calls, hotkey_calls, text_hook
    app_mod._text_overlay_hook[0] = None


def test_bridge_primary_mapping(bridge_env):
    app_mod, emitted, overlay, hotkey, text_hook = bridge_env
    b = app_mod.SocketIOEventBridge("sid1", "primary", text_hook=text_hook)
    b.on_open()
    b.on_partial("你")
    b.on_final("你好。")
    b.on_completed()
    b.on_error("boom")
    b.on_closed()
    assert emitted == [
        ("asr_status", {"status": "listening"}, "sid1"),
        ("asr_result", {"text": "你", "is_final": False}, "sid1"),
        ("asr_result", {"text": "你好。", "is_final": True}, "sid1"),
        ("asr_status", {"status": "completed"}, "sid1"),
        ("asr_error", {"error": "boom"}, "sid1"),
        # on_closed：主通道无 emit（平移保真）
    ]
    assert overlay == []                       # 浮层只挂副通道
    assert hotkey == [("你", False, False), ("你好。", True, False)]


def test_bridge_secondary_mapping(bridge_env):
    app_mod, emitted, overlay, hotkey, text_hook = bridge_env
    b = app_mod.SocketIOEventBridge("sid2", "secondary", text_hook=text_hook)
    b.on_open()
    b.on_partial("测")
    b.on_final("测试。")
    b.on_completed()                            # 副通道忽略 completed（平移保真）
    b.on_error("err")
    b.on_closed()
    assert emitted == [
        ("secondary_status", {"status": "connected"}, "sid2"),
        ("asr_result_secondary", {"text": "测", "is_final": False}, "sid2"),
        ("asr_result_secondary", {"text": "测试。", "is_final": True}, "sid2"),
        ("secondary_status", {"status": "error", "msg": "err"}, "sid2"),
        ("secondary_status", {"status": "closed"}, "sid2"),
    ]
    assert overlay == [("测", False), ("测试。", True)]
    assert hotkey == [("测", False, True), ("测试。", True, True)]


def test_bridge_empty_text_emits_but_skips_hooks(bridge_env):
    """空文本照常 emit（前端契约），但 hook 跳过（原代码 if text 门控）。"""
    app_mod, emitted, overlay, hotkey, text_hook = bridge_env
    b = app_mod.SocketIOEventBridge("sid3", "secondary", text_hook=text_hook)
    b.on_partial("")
    assert emitted == [("asr_result_secondary", {"text": "", "is_final": False}, "sid3")]
    assert overlay == [] and hotkey == []


def test_bridge_instance_hook_isolated_from_stale_session(bridge_env):
    app_mod, emitted, overlay, global_hotkey, _ = bridge_env
    active = [True]
    local = []
    bridge = app_mod.SocketIOEventBridge(
        "sid-token",
        "primary",
        text_hook=lambda text, is_final, is_secondary: local.append(
            (text, is_final, is_secondary)
        ),
        active_predicate=lambda: active[0],
    )

    bridge.on_final("first")
    active[0] = False
    bridge.on_final("stale")
    bridge.on_error("stale error")

    assert emitted == [
        ("asr_result", {"text": "first", "is_final": True}, "sid-token")
    ]
    assert local == [("first", True, False)]
    assert global_hotkey == []
    assert overlay == []


def test_bridge_without_hook_never_collects_desktop_text(bridge_env):
    app_mod, emitted, _overlay, desktop_calls, _ = bridge_env
    browser_bridge = app_mod.SocketIOEventBridge("browser-sid", "primary")

    browser_bridge.on_final("browser transcript")

    assert emitted == [
        ("asr_result", {"text": "browser transcript", "is_final": True}, "browser-sid")
    ]
    assert desktop_calls == []


def test_bridge_event_hook_fans_out_live_desktop_events(bridge_env):
    app_mod, emitted, _overlay, _desktop_calls, _ = bridge_env
    forwarded = []
    bridge = app_mod.SocketIOEventBridge(
        "desktop-1",
        "primary",
        event_hook=lambda event, payload: forwarded.append((event, payload)),
    )

    bridge.on_open()
    bridge.on_partial("live")
    bridge.on_error("network")

    assert forwarded == [
        ("asr_status", {"status": "listening"}),
        ("asr_result", {"text": "live", "is_final": False}),
        ("asr_error", {"error": "network"}),
    ]
    assert emitted == [
        ("asr_status", {"status": "listening"}, "desktop-1"),
        ("asr_result", {"text": "live", "is_final": False}, "desktop-1"),
        ("asr_error", {"error": "network"}, "desktop-1"),
    ]


def test_bridge_does_not_fan_out_stale_events(bridge_env):
    app_mod, emitted, _overlay, _desktop_calls, _ = bridge_env
    forwarded = []
    bridge = app_mod.SocketIOEventBridge(
        "desktop-stale",
        "primary",
        active_predicate=lambda: False,
        event_hook=lambda event, payload: forwarded.append((event, payload)),
    )

    bridge.on_open()
    bridge.on_final("late")
    bridge.on_error("late error")

    assert emitted == []
    assert forwarded == []


def test_aliyun_recognition_error_survives_broken_sdk_stringification():
    class BrokenRecognitionResult:
        code = "InvalidParameter"
        message = "request rejected"
        request_id = "req-123"
        status_code = 400

        def __str__(self):
            raise AttributeError("RecognitionResult has no headers")

    sink = RecordingSink()
    adapter = _RecognitionCallbackAdapter(sink, "primary", "sid-error")

    adapter.on_error(BrokenRecognitionResult())

    errors = [call[2] for call in sink.calls if call[1] == "error"]
    assert errors == [
        "DashScope recognition error "
        "(code=InvalidParameter, message=request rejected, "
        "request_id=req-123, status_code=400)"
    ]


def test_provider_error_redaction_removes_credentials_and_signed_query_values():
    raw = (
        "wss://example.invalid/ws?api_key=sk-secret-value&signature=signed-value "
        "Authorization: Bearer token-value secretKey=top-secret"
    )

    redacted = redact_error_text(raw)

    assert "sk-secret-value" not in redacted
    assert "signed-value" not in redacted
    assert "token-value" not in redacted
    assert "top-secret" not in redacted
    assert redacted.count("[REDACTED]") >= 4


def test_aliyun_connection_probe_requires_open_event(monkeypatch):
    import onetalk.core.asr_providers.aliyun as aliyun_mod

    class FakeEvent:
        def __init__(self):
            self._set = False

        def set(self):
            self._set = True

        def is_set(self):
            return self._set

        def wait(self, _timeout=None, timeout=None):
            return self._set

    class Callback:
        pass

    class Recognition:
        def __init__(self, **kwargs):
            self.callback = kwargs["callback"]

        def start(self):
            pass

        def send_audio_frame(self, _pcm):
            pass

        def stop(self):
            pass

    fake_asr = types.ModuleType("dashscope.audio.asr")
    fake_asr.Recognition = Recognition
    fake_asr.RecognitionCallback = Callback
    monkeypatch.setitem(sys.modules, "dashscope.audio.asr", fake_asr)
    monkeypatch.setattr(aliyun_mod.threading, "Event", FakeEvent)
    monkeypatch.setattr(aliyun_mod.time, "sleep", lambda _seconds: None)

    ok, message = aliyun_mod.AliyunProvider("sk-test").test_connection()

    assert ok is False
    assert "未收到服务端就绪事件" in message


# ───────────────── _AliyunOmniSession（真实平移代码 + 假 conv）─────────────────

class _FakeConv:
    """模拟 OmniRealtimeConversation：记录调用序，可注入建连延迟/失败。"""

    def __init__(self, adapter, connect_delay=0.0, connect_fail=None):
        self.adapter = adapter
        self.connect_delay = connect_delay
        self.connect_fail = connect_fail
        self.appended = []
        self.committed = False
        self.closed = False
        self.commit_count = 0
        self.close_count = 0

    def connect(self):
        if self.connect_delay:
            time.sleep(self.connect_delay)
        if self.connect_fail:
            raise RuntimeError(self.connect_fail)

    def update_session(self, *a, **kw):
        pass

    def append_audio(self, b64):
        self.appended.append(b64)

    def commit(self):
        self.committed = True
        self.commit_count += 1

    def close(self):
        self.closed = True
        self.close_count += 1


def _make_omni(monkeypatch=None, channel="primary", **fake_kw):
    """构造带假 conv 的 _AliyunOmniSession；缩短建连 sleep(1) 加速测试。"""
    holder = {}

    def factory(model, adapter):
        conv = _FakeConv(adapter, **fake_kw)
        holder["conv"] = conv
        holder["adapter"] = adapter
        return conv

    failures = []
    cfg = ASRSessionConfig(
        model="qwen3-asr-flash-realtime", channel=channel,
        extras={"sid": "tsid", "_omni_conv_factory": factory,
                "on_connect_failed": lambda msg: failures.append(msg)},
    )
    sink = RecordingSink()
    s = _AliyunOmniSession(cfg, sink)
    holder["failures"] = failures
    return s, sink, holder


@pytest.fixture(autouse=True)
def _fast_connect_sleep(monkeypatch):
    """把 _connect 里逐行平移的 time.sleep(1) 缩到 0.05s（仅测试提速，不动生产代码）。"""
    import onetalk.core.asr_providers.aliyun as aliyun_mod
    real_sleep = time.sleep
    monkeypatch.setattr(aliyun_mod.time, "sleep",
                        lambda s: real_sleep(min(s, 0.05)))


def test_omni_pending_buffer_no_loss_and_ordered():
    """TC-U01/U02：建连期帧全部进缓冲，ready 后保序 flush，后续帧直发。"""
    s, sink, h = _make_omni(connect_delay=0.2)
    s.start()
    frames = [b"%03d" % i for i in range(30)]
    for f in frames:
        s.send_audio(f)            # 建连未完成：全部进 pending
    deadline = time.monotonic() + 3
    while "conv" not in h or not h["conv"].appended:
        assert time.monotonic() < deadline, "flush 未发生"
        time.sleep(0.02)
    time.sleep(0.1)
    s.send_audio(b"tail")
    import base64
    expect = [base64.b64encode(f).decode() for f in frames] + [base64.b64encode(b"tail").decode()]
    assert h["conv"].appended == expect, "零丢帧且保序"


def test_omni_new_audio_cannot_overtake_pending_flush():
    entered = threading.Event()
    release = threading.Event()
    holder = {}

    class BlockingConv(_FakeConv):
        def append_audio(self, b64):
            if not self.appended:
                entered.set()
                assert release.wait(2)
            self.appended.append(b64)

    def factory(model, adapter):
        conv = BlockingConv(adapter)
        holder["conv"] = conv
        return conv

    cfg = ASRSessionConfig(
        model="qwen3-asr-flash-realtime",
        channel="primary",
        extras={"sid": "race", "_omni_conv_factory": factory},
    )
    sink = RecordingSink()
    session = _AliyunOmniSession(cfg, sink)
    session.start()
    session.send_audio(b"old")
    assert entered.wait(2)
    session.send_audio(b"new")
    release.set()
    _wait_ready(session)

    import base64
    assert holder["conv"].appended == [
        base64.b64encode(b"old").decode(),
        base64.b64encode(b"new").decode(),
    ]
    session.abort()


def test_omni_stop_waits_final_then_close():
    """TC-U03 排空语义：commit 后等 final_event，final 到达即返回并 close。"""
    s, sink, h = _make_omni()
    s.start()
    _wait_ready(s)
    adapter = h["adapter"]

    def _late_final():
        _REAL_SLEEP(0.3)
        adapter.on_event({"type": "conversation.item.input_audio_transcription.completed",
                          "transcript": "最终稿。"})
    threading.Thread(target=_late_final, daemon=True).start()
    t0 = time.monotonic()
    s.stop(timeout=5)
    took = time.monotonic() - t0
    assert 0.25 <= took < 2, f"应等到 final 即返回，took={took:.2f}s"
    assert h["conv"].committed and h["conv"].closed
    assert ("final", "最终稿。") in [(c[1], c[2]) for c in sink.calls if c[1] == "final"]
    assert "completed" in sink.names()


def test_omni_stop_timeout_not_hang():
    """TC-U03 超时分支：final 永不到，stop 在 timeout 内返回并 close。"""
    s, sink, h = _make_omni()
    s.start()
    _wait_ready(s)
    t0 = time.monotonic()
    s.stop(timeout=0.4)
    assert time.monotonic() - t0 < 2
    assert h["conv"].closed
    assert sink.names().count("error") == 1


def test_omni_error_unlocks_stop():
    """服务端异步 error 既解锁 stop，也必须向上层报告。"""
    s, sink, h = _make_omni()
    s.start()
    _wait_ready(s)
    adapter = h["adapter"]

    def _err():
        _REAL_SLEEP(0.2)
        adapter.on_event({"type": "error", "error": {"message": "commit empty"}})
    threading.Thread(target=_err, daemon=True).start()
    t0 = time.monotonic()
    s.stop(timeout=5)
    assert time.monotonic() - t0 < 2, "error 应解除 stop 等待"
    assert sink.names().count("error") == 1
    assert "commit empty" in [c[2] for c in sink.calls if c[1] == "error"][0]


def test_omni_stop_during_pending_lets_connect_thread_cleanup():
    """建连期间 stop：等待 ready、保序 flush，再 commit 排空。"""
    s, sink, h = _make_omni(connect_delay=0.3)
    s.start()
    s.send_audio(b"x")
    def complete_after_commit():
        deadline = time.monotonic() + 3
        while "conv" not in h or not h["conv"].committed:
            assert time.monotonic() < deadline
            _REAL_SLEEP(0.02)
        h["adapter"].on_event({
            "type": "conversation.item.input_audio_transcription.completed",
            "item_id": "pending-stop",
            "transcript": "done",
        })

    threading.Thread(target=complete_after_commit, daemon=True).start()
    t0 = time.monotonic()
    s.stop(timeout=3)
    took = time.monotonic() - t0
    assert 0.05 <= took < 2
    assert h["conv"].appended, "建连期缓冲必须先 flush"
    assert h["conv"].committed and h["conv"].closed


def test_omni_connect_failure_invokes_callback():
    """建连失败 → on_connect_failed 回调（编排层自摘登记 + secondary_status 的入口）。"""
    s, sink, h = _make_omni(connect_fail="dns fail")
    s.start()
    deadline = time.monotonic() + 3
    while not h["failures"]:
        assert time.monotonic() < deadline, "失败回调未触发"
        time.sleep(0.02)
    assert "dns fail" in h["failures"][0]
    assert sink.names().count("error") == 1
    assert h["conv"].closed


def test_omni_terminal_callbacks_are_one_shot_and_exclusive():
    session, sink, holder = _make_omni()
    session.start()
    _wait_ready(session)
    adapter = holder["adapter"]
    final = {
        "type": "conversation.item.input_audio_transcription.completed",
        "item_id": "item-1",
        "transcript": "final",
    }

    adapter.on_event(final)
    adapter.on_event(final)
    adapter.on_event({"type": "error", "error": {"message": "late"}})
    adapter.on_close(1000, "done")
    adapter.on_close(1000, "duplicate")

    assert sink.names().count("final") == 1
    assert sink.names().count("completed") == 1
    assert sink.names().count("error") == 0
    assert sink.names().count("closed") == 1


def test_omni_unexpected_close_reports_one_error_then_closed():
    session, sink, holder = _make_omni()
    session.start()
    _wait_ready(session)

    holder["adapter"].on_close(1006, "network lost")
    holder["adapter"].on_close(1006, "duplicate")

    assert sink.names().count("error") == 1
    assert sink.names().count("closed") == 1
    assert "final" not in sink.names()


def test_omni_start_stop_abort_are_idempotent():
    session, sink, holder = _make_omni()
    session.start()
    session.start()
    _wait_ready(session)
    session.abort()
    session.abort()
    session.stop(timeout=0.1)

    assert holder["conv"].close_count == 1
    assert holder["conv"].commit_count == 0
    assert "error" not in sink.names()


def _wait_ready(s, timeout=3.0):
    deadline = time.monotonic() + timeout
    while not s._ready:
        assert time.monotonic() < deadline, "session 未就绪"
        time.sleep(0.02)


# ───────────────── 注册表 / FakeProvider ─────────────────

def test_registry_fake_provider(fake_asr_provider):
    p = get_provider("fake", {"k": "v"})
    assert p.name == "fake" and p.credentials == {"k": "v"}
    sink = RecordingSink()
    cfg = ASRSessionConfig(model="fake-rt", extras={"fake": {"script": [("partial", "hi")]}})
    sess = p.create_session(cfg, sink)
    sess.start()
    assert sess.ready.wait(1)
    time.sleep(0.2)
    assert "partial" in sink.names()


def test_registry_unknown_provider():
    with pytest.raises(ValueError):
        get_provider("nonexistent")
