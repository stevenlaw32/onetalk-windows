# -*- coding: utf-8 -*-
"""M0 测试基建自检（不联网、不需 Key）。

覆盖：fixtures 格式、帧切分、ScriptedSession 义务①②④、
      假腾讯服务器全流程/签名校验/错误注入。
"""
import json
import time
import urllib.parse

import pytest

from helpers import FIXTURES_DIR, FRAME_BYTES, wav_frames, signature
from fake_provider import ScriptedSession, RecordingSink
from fake_tencent_server import (
    TEST_APP_ID, TEST_SECRET_KEY, tencent_signature,
)


# ───────── fixtures 与帧切分 ─────────

def test_fixtures_exist_and_valid():
    wavs = sorted(FIXTURES_DIR.glob("*.wav"))
    assert len(wavs) == 3, "应有 3 段 fixtures（短句/数字英文/长句）"
    for wav in wavs:
        frames = wav_frames(wav)   # 内部断言 16k/mono/Int16
        assert len(frames) >= 10, "%s 至少 2 秒" % wav.name
        assert all(len(f) == FRAME_BYTES for f in frames)


def test_signature_compresses_partials():
    events = [
        {"t": 0, "ev": "asr_status", "status": "listening"},
        {"t": 100, "ev": "asr_result", "text": "你", "is_final": False},
        {"t": 200, "ev": "asr_result", "text": "你好", "is_final": False},
        {"t": 300, "ev": "asr_result_secondary", "text": "你", "is_final": False},
        {"t": 400, "ev": "asr_result", "text": "你好。", "is_final": True},
        {"t": 500, "ev": "asr_status", "status": "completed"},
    ]
    assert signature(events) == [
        "pri:status:listening", "pri:partial+", "sec:partial+",
        "pri:final", "pri:status:completed",
    ]


# ───────── ScriptedSession（假 Provider 核心件）─────────

def test_scripted_session_buffers_during_connect():
    """义务①②：建连期不丢帧、保序 flush。"""
    sink = RecordingSink()
    s = ScriptedSession(sink, connect_delay_s=0.3)
    s.start()
    frames = [b"%03d" % i for i in range(50)]
    for f in frames:
        s.send_audio(f)          # 建连未完成，全部进缓冲
    assert not s.ready.is_set()
    assert s.ready.wait(2)
    s.send_audio(b"tail")
    assert s.received == frames + [b"tail"], "零丢帧且保序"


def test_scripted_session_stop_waits_final():
    sink = RecordingSink()
    s = ScriptedSession(sink, final_delay_s=0.3)
    s.start()
    assert s.ready.wait(1)
    t0 = time.monotonic()
    s.stop(timeout=5)
    assert time.monotonic() - t0 >= 0.25
    assert "final" in sink.names() and "completed" in sink.names()


def test_scripted_session_stop_timeout_not_hang():
    """义务③超时分支：final 永不到，stop 在 timeout 内返回。"""
    sink = RecordingSink()
    s = ScriptedSession(sink, never_final=True)
    s.start()
    assert s.ready.wait(1)
    t0 = time.monotonic()
    s.stop(timeout=0.5)
    assert time.monotonic() - t0 < 2
    assert "final" not in sink.names()
    assert "closed" in sink.names()


def test_scripted_session_abort_discards():
    """义务④：abort 后脚本事件不再推 sink。"""
    sink = RecordingSink()
    s = ScriptedSession(sink, script=[("wait", 0.3), ("partial", "迟到")])
    s.start()
    assert s.ready.wait(1)
    s.abort()
    time.sleep(0.5)
    assert "partial" not in sink.names()


# ───────── 假腾讯服务器 ─────────

def _ws_connect(srv, scenario=None, sign=True, silence_ms=None):
    """按官方协议构造带签名 URL 并建连，返回 ws 客户端。

    scenario/silence_ms 是假服务器私有参数（服务端校验签名前会剔除），
    必须在签名之后追加，不参与签名。
    """
    import websocket  # websocket-client
    import uuid
    params = {
        "secretid": "AKIDFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE",
        "timestamp": str(int(time.time())),
        "expired": str(int(time.time()) + 3600),
        "nonce": "12345",
        "engine_model_type": "16k_zh",
        "voice_id": str(uuid.uuid4()),
        "voice_format": "1",
        "needvad": "1",
    }
    path = "/asr/v2/%s" % TEST_APP_ID
    sig = tencent_signature("asr.cloud.tencent.com" + path, params, TEST_SECRET_KEY)
    qs = "&".join("%s=%s" % (k, v) for k, v in sorted(params.items()))
    if sign:
        qs += "&signature=" + urllib.parse.quote(sig, safe="")
    if scenario:
        qs += "&scenario=" + scenario
    if silence_ms is not None:
        qs += "&silence_ms=%s" % silence_ms
    url = "ws://127.0.0.1:%d%s?%s" % (srv.port, path, qs)
    return websocket.create_connection(url, timeout=10)


def _recv_json(ws):
    return json.loads(ws.recv())


def test_fake_tencent_normal_flow(fake_tencent):
    """TC-T04 雏形：握手→喂音频→partial→end→final:1→服务端断连。"""
    ws = _ws_connect(fake_tencent)
    assert _recv_json(ws)["code"] == 0            # 握手成功
    for _ in range(6):
        ws.send_binary(b"\x00" * FRAME_BYTES)
    msgs = [_recv_json(ws), _recv_json(ws)]       # slice_type 0 + 1
    slice_types = [m["result"]["slice_type"] for m in msgs if m.get("result")]
    assert 1 in slice_types                        # 至少一条 partial
    ws.send(json.dumps({"type": "end"}))
    got_final2, got_session_final = False, False
    while True:
        try:
            m = _recv_json(ws)
        except Exception:
            break                                  # 服务端主动断连，不算异常
        if m.get("result", {}).get("slice_type") == 2:
            got_final2 = True
        if m.get("final") == 1:
            got_session_final = True
            break
    assert got_final2 and got_session_final
    assert fake_tencent.received_frames == [FRAME_BYTES] * 6  # 帧保序无丢失
    ws.close()


def test_fake_tencent_rejects_bad_signature(fake_tencent):
    """签名校验路径：错误签名 → 4002。"""
    ws = _ws_connect(fake_tencent, sign=False)     # 不带 signature
    msg = _recv_json(ws)
    assert msg["code"] == 4002
    ws.close()


def test_fake_tencent_err4008(fake_tencent):
    """TC-T08 雏形：喂一帧后停喂 → silence_ms 内收到 4008。"""
    ws = _ws_connect(fake_tencent, scenario="err4008", silence_ms="500")
    assert _recv_json(ws)["code"] == 0
    ws.send_binary(b"\x00" * FRAME_BYTES)
    t0 = time.monotonic()
    while True:
        m = _recv_json(ws)
        if m["code"] == 4008:
            break
        assert time.monotonic() - t0 < 5
    ws.close()


def test_fake_tencent_multi_segment(fake_tencent):
    """TC-T07 雏形：3 段 slice_type=2 按 index 递增到达。"""
    ws = _ws_connect(fake_tencent, scenario="multi_segment")
    assert _recv_json(ws)["code"] == 0
    ws.send_binary(b"\x00" * FRAME_BYTES)
    ws.send(json.dumps({"type": "end"}))
    segs = []
    while True:
        try:
            m = _recv_json(ws)
        except Exception:
            break
        if m.get("result", {}).get("slice_type") == 2:
            segs.append((m["result"]["index"], m["result"]["voice_text_str"]))
        if m.get("final") == 1:
            break
    assert [i for i, _ in segs] == [0, 1, 2]
    ws.close()
