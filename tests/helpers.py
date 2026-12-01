# -*- coding: utf-8 -*-
"""多服务商 ASR 改造·测试公共设施

- wav_frames():        wav 文件 → 200ms/6400 字节 PCM 帧序列（与生产采集格式一致）
- EventRecorder:       双通道 SocketIO 客户端，录制全部 ASR 事件为带时间戳序列
- run_capture():       对一个 wav 完整走一遍 start→feed→stop→等待收尾，返回事件记录
- signature()/compare: 基线对拍的序列签名与容差比较（对拍标准见测试用例清单文档头部）

运行解释器：/usr/bin/python3（3.9，项目实际运行环境），语法保持 3.9 兼容。
"""
import json
import time
import wave
import difflib
import threading
from pathlib import Path
from typing import Optional, List, Dict, Any

import socketio

FRAME_BYTES = 6400          # 200ms @ 16kHz mono Int16
FRAME_MS = 200
SILENCE_FRAME = b"\x00" * FRAME_BYTES

FIXTURES_DIR = Path(__file__).parent / "fixtures"
BASELINES_DIR = Path(__file__).parent / "baselines"


def wav_frames(path):
    """读 wav（须为 16k/mono/Int16），按 6400 字节切帧，末帧补零对齐。"""
    w = wave.open(str(path), "rb")
    assert w.getframerate() == 16000 and w.getnchannels() == 1 and w.getsampwidth() == 2, \
        "fixture 必须是 16kHz/mono/Int16: %s" % path
    pcm = w.readframes(w.getnframes())
    w.close()
    frames = []
    for i in range(0, len(pcm), FRAME_BYTES):
        chunk = pcm[i:i + FRAME_BYTES]
        if len(chunk) < FRAME_BYTES:
            chunk = chunk + b"\x00" * (FRAME_BYTES - len(chunk))
        frames.append(chunk)
    return frames


class EventRecorder:
    """双通道事件录制器。所有事件带相对 t0 的毫秒时间戳落入 self.events。"""

    WATCHED = ("asr_status", "asr_result", "asr_result_secondary",
               "secondary_status", "asr_error")

    def __init__(self, server_url):
        self.server_url = server_url
        self.sio = socketio.Client()
        self.events: List[Dict[str, Any]] = []
        self._t0 = None
        self._lock = threading.Lock()
        self.primary_completed = threading.Event()
        self.secondary_final = threading.Event()
        for name in self.WATCHED:
            self.sio.on(name, self._make_handler(name))

    def _make_handler(self, name):
        def handler(data=None):
            rec = {"t": self._now_ms(), "ev": name}
            if isinstance(data, dict):
                rec.update({k: v for k, v in data.items()
                            if k in ("text", "is_final", "status", "error")})
            with self._lock:
                self.events.append(rec)
            if name == "asr_status" and isinstance(data, dict) and data.get("status") == "completed":
                self.primary_completed.set()
            if name == "asr_result_secondary" and isinstance(data, dict) and data.get("is_final"):
                self.secondary_final.set()
            if name == "secondary_status" and isinstance(data, dict) \
                    and data.get("status") in ("closed", "error"):
                self.secondary_final.set()
        return handler

    def _now_ms(self):
        if self._t0 is None:
            return 0
        return int((time.monotonic() - self._t0) * 1000)

    def connect(self):
        self.sio.connect(self.server_url, wait_timeout=8)
        self._t0 = time.monotonic()

    def emit(self, event, data=None):
        if data is None:
            self.sio.emit(event)
        else:
            self.sio.emit(event, data)

    def disconnect(self):
        try:
            self.sio.disconnect()
        except Exception:
            pass


def run_capture(server_url, wav_path, primary_model,
                secondary_model=None, provider="aliyun",
                bilingual=False, use_itn=False, tail_timeout=15.0):
    """对一个 wav 完整跑一次会话（模拟 Full UI 路径：SocketIO 直连双通道）。

    返回 {"events": [...], "t_stop": ms, "milestones": {...},
          "final_text_primary": str, "final_text_secondary": str}
    """
    rec = EventRecorder(server_url)
    rec.connect()
    try:
        rec.emit("start_asr", {"model": primary_model, "provider": provider,
                               "bilingual": bilingual, "use_itn": use_itn})
        if secondary_model:
            rec.emit("start_asr_secondary", {"model": secondary_model,
                                             "bilingual": bilingual})
        # 立即开喂（不等就绪——积压区/pending 机制正是要对拍的行为之一）
        for frame in wav_frames(wav_path):
            rec.emit("audio_data", frame)
            if secondary_model:
                rec.emit("audio_data_secondary", frame)
            time.sleep(FRAME_MS / 1000.0)
        # 1s 静音促成 VAD 断句（与 test_asr.py 旧做法一致）
        for _ in range(5):
            rec.emit("audio_data", SILENCE_FRAME)
            if secondary_model:
                rec.emit("audio_data_secondary", SILENCE_FRAME)
            time.sleep(FRAME_MS / 1000.0)

        t_stop = rec._now_ms()
        rec.emit("stop_asr")
        if secondary_model:
            rec.emit("stop_asr_secondary")

        rec.primary_completed.wait(tail_timeout)
        if secondary_model:
            rec.secondary_final.wait(max(0.1, tail_timeout / 2))
        time.sleep(1.0)  # 收尾宽限，捕获迟到事件
    finally:
        rec.disconnect()

    return {
        "events": rec.events,
        "t_stop": t_stop,
        "milestones": _milestones(rec.events, t_stop),
        "final_text_primary": _last_final_text(rec.events, "asr_result"),
        "final_text_secondary": _last_final_text(rec.events, "asr_result_secondary"),
    }


def _last_final_text(events, ev_name):
    texts = [e.get("text", "") for e in events
             if e["ev"] == ev_name and e.get("is_final")]
    return texts[-1] if texts else ""


def _milestones(events, t_stop):
    """关键时延里程碑（对拍容差判定用）。"""
    def first(pred):
        for e in events:
            if pred(e):
                return e["t"]
        return None

    def last(pred):
        ts = [e["t"] for e in events if pred(e)]
        return ts[-1] if ts else None

    first_partial = first(lambda e: e["ev"] == "asr_result"
                          and not e.get("is_final") and e.get("text"))
    first_partial_sec = first(lambda e: e["ev"] == "asr_result_secondary"
                              and not e.get("is_final") and e.get("text"))
    last_final = last(lambda e: e["ev"] == "asr_result" and e.get("is_final"))
    completed = first(lambda e: e["ev"] == "asr_status"
                      and e.get("status") == "completed")
    last_final_sec = last(lambda e: e["ev"] == "asr_result_secondary"
                          and e.get("is_final"))
    return {
        "first_partial_ms": first_partial,
        "first_partial_secondary_ms": first_partial_sec,
        "final_after_stop_ms": (last_final - t_stop) if last_final is not None else None,
        "completed_after_stop_ms": (completed - t_stop) if completed is not None else None,
        "secondary_final_after_stop_ms": (last_final_sec - t_stop) if last_final_sec is not None else None,
    }


# ───────────────── 基线对拍 ─────────────────

def signature(events):
    """事件序列 → 压缩签名。

    连续 partial 压缩为一个 "partial+"（ASR partial 条数存在运行间抖动，
    不作为对拍差异），final/status/error 逐条保留。
    压缩按通道独立进行——主副事件在全序列中交错到达，若只看全序列相邻项，
    压缩会被另一通道事件隔断而失效。
    """
    sig = []
    last_by_chan = {}
    for e in events:
        if e["ev"] in ("asr_result", "asr_result_secondary"):
            chan = "pri" if e["ev"] == "asr_result" else "sec"
            if e.get("is_final"):
                tok = "%s:final%s" % (chan, "" if e.get("text") else ":empty")
            else:
                tok = "%s:partial+" % chan
                if last_by_chan.get(chan) == tok:
                    continue
        elif e["ev"] in ("asr_status", "secondary_status"):
            chan = "pri" if e["ev"] == "asr_status" else "sec"
            tok = "%s:status:%s" % (chan, e.get("status"))
        else:
            chan = "err"
            tok = "error:%s" % str(e.get("error", ""))[:40]
        last_by_chan[chan] = tok
        sig.append(tok)
    return sig


def _channel_sig(sig, chan):
    return [t for t in sig if t.startswith(chan + ":")]


def compare_captures(base, cur, latency_tolerance=0.20, latency_floor_ms=300,
                     text_similarity_min=0.85):
    """基线 vs 当前采集的对拍。返回差异描述列表（空 = 通过）。

    - 签名按通道分别比较（主/副事件到达交错次序存在天然抖动，
      跨通道相对次序不作为差异；通道内次序必须一致）
    - 里程碑时延 ±20%，且放过 ±300ms 内的绝对小差
    - final 文本相似度 ≥85%（difflib ratio）
    """
    diffs = []
    bsig, csig = signature(base["events"]), signature(cur["events"])
    for chan in ("pri", "sec"):
        b, c = _channel_sig(bsig, chan), _channel_sig(csig, chan)
        if b != c:
            diffs.append("签名不一致[%s]:\n  基线: %s\n  当前: %s" % (chan, b, c))

    for key, bval in (base.get("milestones") or {}).items():
        cval = (cur.get("milestones") or {}).get(key)
        if bval is None and cval is None:
            continue
        if (bval is None) != (cval is None):
            diffs.append("里程碑 %s: 基线=%s 当前=%s（一方缺失）" % (key, bval, cval))
            continue
        delta = abs(cval - bval)
        if delta > latency_floor_ms and delta > abs(bval) * latency_tolerance:
            diffs.append("里程碑 %s: 基线=%sms 当前=%sms 超容差" % (key, bval, cval))

    for key in ("final_text_primary", "final_text_secondary"):
        bt, ct = base.get(key, ""), cur.get(key, "")
        if not bt and not ct:
            continue
        ratio = difflib.SequenceMatcher(None, bt, ct).ratio()
        if ratio < text_similarity_min:
            diffs.append("%s 相似度 %.2f < %.2f:\n  基线: %s\n  当前: %s"
                         % (key, ratio, text_similarity_min, bt, ct))
    return diffs


def load_baseline(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_baseline(path, data):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
