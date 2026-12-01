# -*- coding: utf-8 -*-
"""TC-T 组：腾讯 Provider 测试（全离线，fake_tencent_server 驱动真实协议代码）。

覆盖任务清单 5.1 验收栏 TC-T01~T10 + TC-T15（发包节流）：
- 签名已知向量对拍 fake_tencent_server.tencent_signature（TC-T01）
- voice_id/nonce/expired 每连接新生成（TC-T02）
- URL 必填参数与"其余不传"（TC-T03）
- 假服务器全流程 / completed 必达 / 服务端主动断连非异常（TC-T04/T05）
- 慢握手建连期缓冲保序（TC-T06）
- 多段 index 防重（TC-T07）
- 4008/6001/签名错误/握手拒绝上报且解锁 stop（TC-T08/T09）
- stop 排空：final 延迟 2s 到，推完 sink 才返回（TC-T10）
- 发包节流：积压追发 ≤3 秒音频每秒（TC-T15，帧到达时间戳断言）

真实凭证用例 TC-T11~T14 需用户提供三元组后另行执行。
"""
import time
import urllib.parse
import uuid

import pytest

from onetalk.core.asr_providers import ASRSessionConfig, get_provider
from onetalk.core.asr_providers.tencent import (
    SIGN_HOST, TencentProvider, _TencentWSSession, _translate_error, build_ws_url,
)
from fake_provider import RecordingSink
from fake_tencent_server import (
    TEST_APP_ID, TEST_SECRET_ID, TEST_SECRET_KEY, tencent_signature,
)

FRAME = b"\x00" * 6400          # 200ms @16k/16bit（官方建议帧）
FRAME_1S = b"\x00" * 32000      # 1s 音频（节流测试用）


def _provider(srv, secret=TEST_SECRET_KEY):
    return TencentProvider(app_id=TEST_APP_ID, secret_id=TEST_SECRET_ID,
                           secret_key=secret,
                           endpoint="ws://127.0.0.1:%d" % srv.port)


def _session(srv, extra_query="", channel="secondary", secret=TEST_SECRET_KEY,
             model="16k_zh", use_itn=False, hotword=None, extras=None):
    cfg_extras = {"sid": "tsid"}
    if extra_query:
        cfg_extras["_tencent_extra_query"] = extra_query
    if extras:
        cfg_extras.update(extras)
    cfg = ASRSessionConfig(model=model, channel=channel, use_itn=use_itn,
                           hotword_payload=hotword, extras=cfg_extras)
    sink = RecordingSink()
    return _provider(srv, secret).create_session(cfg, sink), sink


def _wait(cond, timeout=5.0, msg="condition"):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "timeout waiting %s" % msg
        time.sleep(0.02)


# ───────────────── TC-T01 签名已知向量 ─────────────────

def test_t01_signature_known_vector():
    """固定输入的已知向量（签名含 + / = 三种特殊字符，验证 urlencode 覆盖）。"""
    params = {"engine_model_type": "16k_zh", "voice_format": "1", "needvad": "1"}
    url = build_ws_url(TEST_APP_ID, TEST_SECRET_ID, TEST_SECRET_KEY, params,
                       timestamp=1673408372, nonce=8,
                       voice_id="c64385ee-3e5c-4fc5-bbfd-7c71addb35b0")
    assert url.startswith("wss://asr.cloud.tencent.com/asr/v2/%s?" % TEST_APP_ID)
    # 已知向量：/usr/bin/python3 预计算，Base64 原文 DWix4A+j1/pm8iybjjolS7qMfQw=
    assert url.endswith("&signature=DWix4A%2Bj1%2Fpm8iybjjolS7qMfQw%3D"), \
        "仅 signature urlencode 且必须编码 +/=（否则偶发鉴权失败）"

    pairs = [kv.split("=", 1) for kv in url.split("?", 1)[1].split("&")]
    d = {k: urllib.parse.unquote(v) for k, v in pairs}
    sig = d.pop("signature")
    assert sig == "DWix4A+j1/pm8iybjjolS7qMfQw="
    # 与假服务器参考实现对拍（TC-T01 比对基准）
    assert sig == tencent_signature(SIGN_HOST + "/asr/v2/" + TEST_APP_ID,
                                    d, TEST_SECRET_KEY)
    # 除 signature 外全部参数按字典序（signature 拼在最后不参与排序）
    keys = [k for k, _ in pairs]
    assert keys[-1] == "signature" and keys[:-1] == sorted(keys[:-1])
    assert d["expired"] == str(1673408372 + 3600)   # +1h（>timestamp 且 <90 天）


def test_t01b_sign_host_fixed_when_endpoint_overridden():
    """host 参数化：连接地址变（假服务器），签名仍按真实域名原文计算。"""
    params = {"engine_model_type": "16k_zh"}
    url_fake = build_ws_url(TEST_APP_ID, TEST_SECRET_ID, TEST_SECRET_KEY, params,
                            1673408372, 8, "vid-1", host="127.0.0.1:9999", scheme="ws")
    url_real = build_ws_url(TEST_APP_ID, TEST_SECRET_ID, TEST_SECRET_KEY, params,
                            1673408372, 8, "vid-1")
    assert url_fake.startswith("ws://127.0.0.1:9999/asr/v2/")
    assert url_fake.split("signature=")[1] == url_real.split("signature=")[1]


# ───────────────── TC-T02 每连接新生成 voice_id/nonce/expired ─────────────────

def test_t02_fresh_identity_per_connection(fake_tencent):
    voice_ids = []
    for _ in range(2):
        sess, sink = _session(fake_tencent)
        sess.start()
        _wait(lambda: "open" in sink.names(), msg="handshake")
        p = dict(fake_tencent.last_params)
        uuid.UUID(p["voice_id"])                      # UUID 可解析（≤128 位约束天然满足）
        voice_ids.append(p["voice_id"])
        ts, exp = int(p["timestamp"]), int(p["expired"])
        assert exp > ts and exp - ts < 90 * 86400, "expired>timestamp 且差值 <90 天"
        assert int(p["nonce"]) > 0 and len(p["nonce"]) <= 10, "nonce ≤10 位随机正整数"
        sess.abort()
    assert voice_ids[0] != voice_ids[1], "重连必须换新 voice_id（断连即作废）"


# ───────────────── TC-T03 请求参数 ─────────────────

def test_t03_request_params(fake_tencent):
    sess, sink = _session(fake_tencent, use_itn=True, hotword="hw123",
                          extras={"filter_modal": 1})
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    p = dict(fake_tencent.last_params)
    assert p["voice_format"] == "1", "必须显式 pcm（官方默认 4=speex，漏传报 4007）"
    assert p["engine_model_type"] == "16k_zh", "直接取 config.model 不做映射"
    assert p["needvad"] == "1"
    assert p["convert_num_mode"] == "1", "use_itn=True → 1"
    assert p["filter_modal"] == "1", "filter_modal 走 extras"
    # hotword_id 作为普通参数参与签名字典序——能通过假服务器签名校验即为证明
    assert p["hotword_id"] == "hw123"
    for k in ("filter_punc", "filter_empty_result", "max_speak_time",
              "vad_silence_time", "word_info", "hotword_list", "filter_dirty",
              "noise_threshold", "customization_id"):
        assert k not in p, "其余参数一律不传、走官方默认：" + k
    sess.abort()


def test_t03b_defaults_omit_optional_params(fake_tencent):
    sess, sink = _session(fake_tencent)   # use_itn=False、无热词、无 filter_modal
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    p = dict(fake_tencent.last_params)
    assert p["convert_num_mode"] == "0", "use_itn=False → 0"
    assert "hotword_id" not in p, "未配置热词表则不传参（服务端自动生效默认热词表）"
    assert "filter_modal" not in p
    sess.abort()


# ───────────────── TC-T04/T05 假服务器全流程 ─────────────────

def test_t04_t05_full_flow_completed(fake_tencent):
    sess, sink = _session(fake_tencent, channel="primary")
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    for _ in range(6):
        sess.send_audio(FRAME)          # 假服务器每 3 帧吐一条 partial
    _wait(lambda: "partial" in sink.names(), msg="partial")
    sess.stop(timeout=5)

    names = sink.names()
    finals = [c[2] for c in sink.calls if c[1] == "final"]
    assert finals == ["模拟识别最终结果。"], "slice_type=2 → on_final(该段文本)"
    assert "completed" in names, "顶层 final:1 必达 on_completed（F3）"
    assert names.index("completed") > names.index("final")
    assert names.index("final") > names.index("partial") > names.index("open")
    assert "error" not in names, "final:1 后服务端主动断连不算异常"
    _wait(lambda: "closed" in sink.names(), msg="closed")


# ───────────────── TC-T06 慢握手建连期缓冲保序 ─────────────────

def test_t06_slow_handshake_buffering_ordered(fake_tencent):
    sess, sink = _session(fake_tencent, extra_query="scenario=slow_handshake")
    sess.start()
    frames = [b"\x00" * (i + 1) for i in range(30)]   # 30 个长度互异的帧（1..30 字节）
    for f in frames:
        sess.send_audio(f)              # 握手 1.5s 期间全部进 pending（义务①）
    _wait(lambda: "open" in sink.names(), msg="slow handshake")
    _wait(lambda: len(fake_tencent.received_frames) >= 30, msg="flush")
    assert fake_tencent.received_frames == list(range(1, 31)), "保序 flush 零丢帧（义务②）"
    sess.send_audio(b"\x00" * 31)       # ready 后直发仍排在 flush 之后
    _wait(lambda: len(fake_tencent.received_frames) >= 31, msg="tail frame")
    assert fake_tencent.received_frames == list(range(1, 32))
    sess.stop(timeout=5)


def test_stop_during_connect_drains_pending_audio(fake_tencent):
    """建连期 stop：等待握手、flush 缓冲帧，再发送 end 并接收 final。"""
    sess, sink = _session(fake_tencent, extra_query="scenario=slow_handshake")
    sess.start()
    sess.send_audio(FRAME)
    t0 = time.monotonic()
    sess.stop(timeout=5)
    took = time.monotonic() - t0
    assert 1.2 <= took < 4
    assert fake_tencent.received_frames == [len(FRAME)]
    assert "completed" in sink.names()


# ───────────────── TC-T07 多段 index 防重 ─────────────────

def test_t07_multi_segment_finals(fake_tencent):
    sess, sink = _session(fake_tencent, extra_query="scenario=multi_segment")
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    sess.send_audio(FRAME)
    sess.stop(timeout=5)
    finals = [c[2] for c in sink.calls if c[1] == "final"]
    assert finals == ["第一段。", "第二段。", "第三段。"], \
        "每段独立 on_final(该段文本)，session 内不拼接全文，不重不漏"
    assert sink.names().count("completed") == 1


def test_t07b_duplicate_index_dropped_and_final_tolerates_no_result():
    """白盒：重复 index 稳态结果丢弃（防重）；final:1 无 result 字段容错。"""
    cfg = ASRSessionConfig(model="16k_zh", channel="secondary", extras={"sid": "t"})
    sink = RecordingSink()
    sess = _TencentWSSession(cfg, sink, TEST_APP_ID, TEST_SECRET_ID, TEST_SECRET_KEY)

    def seg(i, text):
        return {"code": 0, "final": 0,
                "result": {"slice_type": 2, "index": i, "voice_text_str": text}}

    assert sess._handle_message(seg(0, "甲。"))
    assert sess._handle_message(seg(0, "甲。（重复稳态）"))   # 已处理过的 index：丢弃
    assert sess._handle_message(seg(1, "乙。"))
    assert not sess._handle_message({"code": 0, "final": 1})  # 无 result 字段：容错
    finals = [c[2] for c in sink.calls if c[1] == "final"]
    assert finals == ["甲。", "乙。"]
    assert "completed" in sink.names()
    assert sess.final_event.is_set()


def test_t07c_slice_sequences_tolerated():
    """容忍 0-1-2 / 0-2 / 2 三种序列：短语音可能无任何 partial 直达稳态。"""
    cfg = ASRSessionConfig(model="16k_zh", channel="secondary", extras={"sid": "t"})
    sink = RecordingSink()
    sess = _TencentWSSession(cfg, sink, TEST_APP_ID, TEST_SECRET_ID, TEST_SECRET_KEY)
    # 序列 "2"：直接稳态
    assert sess._handle_message({"code": 0, "final": 0,
                                 "result": {"slice_type": 2, "index": 0,
                                            "voice_text_str": "直达稳态。"}})
    assert not sess._handle_message({"code": 0, "final": 1})
    assert [c[2] for c in sink.calls if c[1] == "final"] == ["直达稳态。"]
    assert "partial" not in sink.names()

    # 序列 "0-2"：slice_type=0（空文本）走 on_partial 直传无副作用
    sink2 = RecordingSink()
    sess2 = _TencentWSSession(cfg, sink2, TEST_APP_ID, TEST_SECRET_ID, TEST_SECRET_KEY)
    assert sess2._handle_message({"code": 0, "final": 0,
                                  "result": {"slice_type": 0, "index": 0,
                                             "voice_text_str": ""}})
    assert sess2._handle_message({"code": 0, "final": 0,
                                  "result": {"slice_type": 2, "index": 0,
                                             "voice_text_str": "两步。"}})
    assert [c[1] for c in sink2.calls] == ["partial", "final"]


def test_t07d_out_of_order_finals_are_emitted_in_index_order():
    cfg = ASRSessionConfig(model="16k_zh", channel="secondary", extras={"sid": "t"})
    sink = RecordingSink()
    sess = _TencentWSSession(cfg, sink, TEST_APP_ID, TEST_SECRET_ID, TEST_SECRET_KEY)

    def seg(index, text):
        return {"code": 0, "final": 0, "result": {
            "slice_type": 2, "index": index, "voice_text_str": text,
        }}

    assert sess._handle_message(seg(1, "second"))
    assert [c[2] for c in sink.calls if c[1] == "final"] == []
    assert sess._handle_message(seg(0, "first"))
    assert [c[2] for c in sink.calls if c[1] == "final"] == ["first", "second"]


def test_t07e_terminal_callbacks_are_one_shot_and_exclusive():
    cfg = ASRSessionConfig(model="16k_zh", channel="primary", extras={"sid": "t"})
    sink = RecordingSink()
    sess = _TencentWSSession(cfg, sink, TEST_APP_ID, TEST_SECRET_ID, TEST_SECRET_KEY)
    final = {"code": 0, "final": 1, "result": {
        "slice_type": 2, "index": 0, "voice_text_str": "once",
    }}

    assert not sess._handle_message(final)
    assert not sess._handle_message(final)
    assert not sess._handle_message({"code": 4001, "message": "late"})

    assert sink.names().count("final") == 1
    assert sink.names().count("completed") == 1
    assert sink.names().count("error") == 0


# ───────────────── TC-T08/T09 错误注入 ─────────────────

def test_t08_handshake_reject_4002(fake_tencent):
    sess, sink = _session(fake_tencent, extra_query="scenario=handshake_fail")
    sess.start()
    assert sink.got_error.wait(5), "握手 code≠0 必须 on_error 上报"
    err = [c[2] for c in sink.calls if c[1] == "error"][0]
    assert "4002" in err and "鉴权失败" in err, "可读的错误码翻译"
    t0 = time.monotonic()
    sess.stop(timeout=5)
    assert time.monotonic() - t0 < 1, "握手失败后 stop 不悬挂（义务⑤）"


def test_t08b_signature_error_reported(fake_tencent):
    """签名错误（错 SecretKey）：假服务器按官方算法校验并拒绝。"""
    sess, sink = _session(fake_tencent, secret="WrongSecretKey000000000000000")
    sess.start()
    assert sink.got_error.wait(5), "签名不匹配必须上报"
    err = [c[2] for c in sink.calls if c[1] == "error"][0]
    assert "4002" in err
    assert sess.final_event.is_set(), "错误置位 final_event"


def test_t08c_err6001_oversea(fake_tencent):
    sess, sink = _session(fake_tencent, extra_query="scenario=err6001")
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    sess.send_audio(FRAME)
    assert sink.got_error.wait(5)
    err = [c[2] for c in sink.calls if c[1] == "error"][0]
    assert "6001" in err and "代理" in err, "境外调用提示关代理"
    t0 = time.monotonic()
    sess.stop(timeout=5)
    assert time.monotonic() - t0 < 1, "错误已解锁 stop 等待"


def test_t08d_t09_err4008_idle_not_silent(fake_tencent):
    """TC-T08/T09（风险 F6）：4008 静音断连经 on_error 上报、置位 final_event，
    快捷键长按不说话场景不得静默无 final。（静音帧保活未实现——OneTalk 麦克风
    持续采集、静音也持续发帧，正常按住场景不会触发 4008，T09 按清单降级为
    验证上报路径。）"""
    sess, sink = _session(fake_tencent, extra_query="scenario=err4008&silence_ms=400")
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    sess.send_audio(FRAME)              # 一帧后静默，假服务器 400ms 即判静音超时
    assert sink.got_error.wait(5), "4008 必须上报，不得静默"
    err = [c[2] for c in sink.calls if c[1] == "error"][0]
    assert "4008" in err
    assert sess.final_event.is_set(), "义务⑤：4008 置位 final_event"
    t0 = time.monotonic()
    sess.stop(timeout=5)
    assert time.monotonic() - t0 < 1, "stop 不白等"


def test_t08e_unexpected_disconnect_reports_error(fake_tencent):
    """未收 final:1 的无预警断连（drop_mid）：上报错误并解锁 stop，不静默。"""
    sess, sink = _session(fake_tencent, extra_query="scenario=drop_mid")
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    for _ in range(3):
        sess.send_audio(FRAME)          # 第 3 帧触发 partial 后服务端断连
    assert sink.got_error.wait(5)
    assert "意外断开" in [c[2] for c in sink.calls if c[1] == "error"][0]
    t0 = time.monotonic()
    sess.stop(timeout=5)
    assert time.monotonic() - t0 < 1


def test_error_code_translation():
    """错误码翻译按修订后清单：4004=资源包耗尽非欠费、4005=欠费停服。"""
    assert "SecretId" in _translate_error(4002)
    assert "服务未开通" in _translate_error(4003)
    t4004 = _translate_error(4004)
    assert "资源包" in t4004 and "非欠费" in t4004
    assert "欠费停止服务" in _translate_error(4005)
    assert "并发" in _translate_error(4006)
    assert "代理" in _translate_error(6001)
    assert "server-msg" in _translate_error(4001, "server-msg")


# ───────────────── TC-T10 stop 排空 ─────────────────

def test_t10_stop_waits_delayed_final(fake_tencent):
    """end 帧后 final 延迟 2s 到：stop 等 final 完整推 sink 后才返回（义务③）。"""
    sess, sink = _session(fake_tencent, extra_query="final_delay_ms=2000")
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    sess.send_audio(FRAME)
    t0 = time.monotonic()
    sess.stop(timeout=5)
    took = time.monotonic() - t0
    assert 1.8 <= took < 4, "应等到延迟 final 即返回，took=%.2fs" % took
    # stop 返回时 final/completed 已推 sink
    assert [c[2] for c in sink.calls if c[1] == "final"] == ["模拟识别最终结果。"]
    assert "completed" in sink.names()


def test_stop_timeout_not_hang(fake_tencent):
    """final 迟于 timeout：stop 在 timeout 内返回、不悬挂。"""
    sess, sink = _session(fake_tencent, extra_query="final_delay_ms=3000")
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    sess.send_audio(FRAME)
    t0 = time.monotonic()
    sess.stop(timeout=0.5)
    assert time.monotonic() - t0 < 2
    assert sink.names().count("error") == 1


def test_abort_discards_immediately(fake_tencent):
    """义务④ 丢弃语义：立即断开、不等 final、本地断开不算异常。"""
    sess, sink = _session(fake_tencent)
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    sess.send_audio(FRAME)
    t0 = time.monotonic()
    sess.abort()
    assert time.monotonic() - t0 < 0.5
    _wait(lambda: "closed" in sink.names(), msg="closed")
    assert "error" not in sink.names(), "abort 本地断开不上报错误"


def test_start_and_abort_are_idempotent(fake_tencent):
    sess, sink = _session(fake_tencent)
    sess.start()
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    sess.abort()
    sess.abort()
    sess.stop(timeout=0.1)
    _wait(lambda: "closed" in sink.names(), msg="closed")

    assert sink.names().count("open") == 1
    assert sink.names().count("closed") == 1
    assert "error" not in sink.names()


# ───────────────── TC-T15 发包节流 ─────────────────

def test_t15_throttle_backlog_feed(fake_tencent):
    """积压追发 6 帧×1s 音频紧循环灌入：客户端按 ≤3 秒音频/秒节流
    （官方 4000 红线），假服务器帧到达时间戳佐证。"""
    sess, sink = _session(fake_tencent)
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    for _ in range(6):
        sess.send_audio(FRAME_1S)       # 模拟编排层 drain 的紧循环追发
    _wait(lambda: len(fake_tencent.received_frames) >= 6, timeout=10, msg="6 frames")
    assert fake_tencent.received_frames == [32000] * 6, "节流不丢帧、保序"

    times = list(fake_tencent.received_frame_times)
    # 前 3 帧（3s 音频预算内）快速到达，第 4 帧需等最旧记录滑出 1s 窗
    assert times[2] - times[0] < 0.5, "预算内不限速（正常帧率零等待的前提）"
    assert times[3] - times[0] >= 0.8, "第 4 帧被节流（1 秒窗内已发满 3 秒音频）"
    # 滑动窗硬断言：任一帧起 0.85s 内到达的音频总时长 ≤3s（0.15s 网络抖动余量）
    for i in range(6):
        acc = sum(1.0 for t in times if times[i] <= t < times[i] + 0.85)
        assert acc <= 3.0 + 1e-6, \
            "1 秒内到达音频 %.1fs 超 3s 红线（4000）" % acc
    sess.stop(timeout=5)


def test_normal_rate_not_throttled(fake_tencent):
    """正常 200ms 帧一次性少量发送在预算内：零等待（不误伤常规路径）。"""
    sess, sink = _session(fake_tencent)
    sess.start()
    _wait(lambda: "open" in sink.names(), msg="handshake")
    t0 = time.monotonic()
    for _ in range(10):                 # 10×0.2s=2s 音频 < 3s 预算
        sess.send_audio(FRAME)
    assert time.monotonic() - t0 < 0.5, "预算内追发不应有节流等待"
    sess.stop(timeout=5)


# ───────────────── test_connection ─────────────────

def test_connection_ok_no_audio(fake_tencent):
    ok, msg = _provider(fake_tencent).test_connection()
    assert ok and "连接成功" in msg and "ms" in msg
    assert fake_tencent.received_frames == [], "握手 code:0 即断，不发音频"


def test_connection_bad_secret(fake_tencent):
    ok, msg = _provider(fake_tencent, secret="WrongSecret").test_connection("16k_zh")
    assert not ok and "4002" in msg and "鉴权失败" in msg


def test_connection_missing_credentials():
    ok, msg = TencentProvider().test_connection()
    assert not ok and "不能为空" in msg


# ───────────────── 注册表 / 能力位 / 热词抽象 ─────────────────

def test_registry_and_capabilities():
    p = get_provider("tencent", {"app_id": "125", "secret_id": "i", "secret_key": "k"})
    assert isinstance(p, TencentProvider) and p.name == "tencent"
    assert p.health_host() == ("asr.cloud.tencent.com", 443)
    caps = p.capabilities("16k_zh")
    assert caps.async_start, "pending buffer 模式：start 同步返回后台建连"
    assert caps.needs_commit_on_stop, '{"type":"end"} 结束语义'
    assert caps.emits_completed and caps.hotword_style == "tencent_id"
    assert caps.sample_rates == (16000,)


def test_hotword_payload_abstraction():
    from onetalk.core.asr_providers.aliyun import AliyunProvider
    marker = "OneTalk:10 测试:5"
    ali = AliyunProvider(api_key="sk-x")
    # 阿里与原调用点逐字节等价：supports_hotwords 模型 → inline 串；qwen3 → None
    assert ali.build_hotword_payload("paraformer-realtime-v2",
                                     inline_builder=lambda: marker) == marker
    assert ali.build_hotword_payload("fun-asr-realtime-2026-02-28",
                                     inline_builder=lambda: marker) == marker
    assert ali.build_hotword_payload("qwen3-asr-flash-realtime",
                                     inline_builder=lambda: marker) is None
    # 腾讯：settings.hotword_id；未配置 → None（不传参）
    t = TencentProvider()
    assert t.build_hotword_payload("16k_zh", settings={"hotword_id": "abc"}) == "abc"
    assert t.build_hotword_payload("16k_zh", settings={}) is None
    assert t.build_hotword_payload("16k_zh", settings={"hotword_id": ""}) is None
    assert t.build_hotword_payload("16k_zh") is None


def test_hotword_payload_aliyun_byte_identical_with_app():
    """阿里零变化证据：provider 方法输出与 app.build_asr_hotword_string() 逐字节相同。"""
    from onetalk.web import backend as app_mod
    from onetalk.core.asr_providers.aliyun import AliyunProvider
    expect = app_mod.build_asr_hotword_string()
    got = AliyunProvider(api_key="x").build_hotword_payload(
        "fun-asr-realtime-2026-02-28", inline_builder=app_mod.build_asr_hotword_string)
    assert got == expect
