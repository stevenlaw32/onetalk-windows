# -*- coding: utf-8 -*-
"""TencentProvider：腾讯云实时语音识别（WebSocket 裸协议，M5.1）。

协议依据：docs/设计方案/官方文档-腾讯云实时语音识别（WebSocket）.md；
踩坑背景：docs/设计方案/腾讯云ASR对接总结.md §3.3/§五。

设计要点（任务清单 5.1）：
- 零新增依赖：WS 客户端使用 websocket-client 的 create_connection + 接收线程
  模式，签名全部标准库实现；不引官方 SDK。
- 签名：纯函数 build_ws_url()——签名原文不含 wss:// 前缀；除 signature 外
  全参数字典序；Base64(HmacSha1)；仅 signature urlencode 且必须能编码 +/=。
  host 参数化：连假服务器（127.0.0.1）时仍按真实域名 SIGN_HOST 签名。
- 会话：照 _AliyunOmniSession 的 pending buffer 模式（start 同步返回、
  后台线程建连、握手 code:0 后保序 flush、_dead 标志、final_event）。
- 发包节流：官方红线"1 秒内发送的音频总时长 ≤3 秒"（超出报 4000 断连），
  pending flush / 积压追发经 _send_frame 滑动窗限速；正常 200ms 帧率
  （1:1 实时率）天然合规、零等待。
- 五义务之外不做任何时序策略（backlog/延迟 stop/等待窗/门闩全在编排层）。

Python 3.9 兼容（项目运行解释器 /usr/bin/python3）。
"""
import base64
import hashlib
import hmac
import json
import random
import socket
import threading
import time
import urllib.parse
import uuid
from collections import deque

import websocket

from .base import ASRCapabilities, ASRProvider, ASRStreamSession, redact_error_text

# 签名恒按真实域名计算（官方规定签名原文含 host；连本地假服务器时
# fake_tencent_server 也按此域名校验，客户端无需感知测试环境）
SIGN_HOST = "asr.cloud.tencent.com"
_DEFAULT_ENDPOINT = "wss://asr.cloud.tencent.com"

# 官方红线：1 秒（观察窗）内发送的音频总时长 ≤3 秒，超出报 4000 断连
_SEND_WINDOW_S = 1.0
_SEND_BUDGET_S = 3.0

# 计价（元/秒）：按后付费首档 3.2/4.8 元每小时折算（以控制台计费页为准）
_MODELS = [
    {"id": "16k_zh", "name": "中文通用（常规版）", "tag": "月免5小时",
     "roles": ["secondary"], "price_per_sec": 0.00089},
    {"id": "16k_zh_en", "name": "普方英（大模型版）", "tag": "大模型",
     "roles": ["secondary"], "price_per_sec": 0.00133},
]

# 错误码翻译（官方文档错误码表；4004=资源包耗尽非欠费、4005=欠费停服）
_ERROR_HINTS = {
    4000: "音频发送超速（1 秒内最多发送 3 秒时长的音频数据）",
    4001: "参数不合法",
    4002: "鉴权失败，请核对 SecretId/SecretKey 是否正确、系统时间是否准确",
    4003: "AppID 服务未开通，请在腾讯云控制台开通语音识别服务",
    4004: "免费额度或资源包已耗尽（非欠费），请购买资源包或开通后付费",
    4005: "账户欠费停止服务，请及时充值",
    4006: "账号当前调用并发超限",
    4007: "音频解码失败，请检查音频格式与调用参数是否一致",
    4008: "客户端超过 15 秒未发送音频数据",
    4009: "客户端连接断开",
    4010: "客户端上传了未知文本消息",
    5000: "服务端偶发负载/网络错误，请重新发起识别",
    5001: "服务端偶发负载/网络错误，请重新发起识别",
    5002: "服务端偶发负载/网络错误，请重新发起识别",
    6001: "境外调用被拒：国内站用户请检查并关闭境外代理（境外使用需开通腾讯云国际站）",
}


def _translate_error(code, message=""):
    hint = _ERROR_HINTS.get(code, "未知错误")
    text = "腾讯云 ASR 错误 %s: %s" % (code, hint)
    if message:
        text += "（服务端: %s）" % message
    return text


def build_ws_url(appid, secret_id, secret_key, params, timestamp, nonce, voice_id,
                 host=SIGN_HOST, scheme="wss"):
    """纯函数：按官方三步生成签名并拼出最终 WS URL（TC-T01 的被测对象）。

    - params: 业务参数 dict（engine_model_type / voice_format / needvad / ...），
      不含身份与时间参数（本函数补齐 secretid/timestamp/expired/nonce/voice_id）。
    - expired = timestamp + 3600（官方约束：>timestamp 且差值 <90 天）。
    - 签名原文 = 不含协议前缀的 "SIGN_HOST/asr/v2/<appid>?按字典序排序的参数串"
      ——host 参数只决定连接地址，签名恒按真实域名（连假服务器时亦然）。
    - 仅 signature 做 urlencode，quote(sig, safe="") 保证 +/= 都被编码
      （官方特别强调，否则偶发鉴权失败）。
    """
    all_params = dict(params)
    all_params["secretid"] = secret_id
    all_params["timestamp"] = str(int(timestamp))
    all_params["expired"] = str(int(timestamp) + 3600)
    all_params["nonce"] = str(nonce)
    all_params["voice_id"] = voice_id
    qs = "&".join("%s=%s" % (k, all_params[k]) for k in sorted(all_params))
    sign_raw = "%s/asr/v2/%s?%s" % (SIGN_HOST, appid, qs)
    digest = hmac.new(secret_key.encode("utf-8"), sign_raw.encode("utf-8"),
                      hashlib.sha1).digest()
    signature = base64.b64encode(digest).decode("ascii")
    sig_quoted = urllib.parse.quote(signature, safe="")
    return "%s://%s/asr/v2/%s?%s&signature=%s" % (scheme, host, appid, qs, sig_quoted)


class TencentProvider(ASRProvider):
    name = "tencent"
    display_name = "腾讯云"

    def __init__(self, app_id="", secret_id="", secret_key="", endpoint=None):
        """endpoint: 连接端点覆写（"ws://127.0.0.1:PORT"，测试连假服务器用）；
        生产恒为默认 wss 域名。签名始终按 SIGN_HOST 计算，与 endpoint 无关。"""
        self._app_id = str(app_id or "")
        self._secret_id = secret_id or ""
        self._secret_key = secret_key or ""
        self._endpoint = endpoint or _DEFAULT_ENDPOINT

    # ── catalog 元数据 ──

    def credential_fields(self):
        return [
            {"key": "app_id", "label": "AppID", "type": "text",
             "placeholder": "12500000000",
             "help_url": "https://console.cloud.tencent.com/cam/capi"},
            {"key": "secret_id", "label": "SecretID", "type": "password",
             "placeholder": "AKID..."},
            {"key": "secret_key", "label": "SecretKey", "type": "password"},
        ]

    def settings_fields(self):
        return [{"key": "hotword_id", "label": "热词表 ID（控制台预建，选填）",
                 "type": "text"}]

    def ui_capabilities(self):
        return {"supports_itn": True, "supports_language_hints": False,
                "supports_hotwords": True, "hotword_style": "tencent_id"}

    def capabilities(self, model):
        return ASRCapabilities(
            supports_hotwords=True, hotword_style="tencent_id",
            supports_itn=True,                 # convert_num_mode ← use_itn
            supports_language_hints=False,     # 双语是引擎级（16k_zh_en），无逐请求参数
            sample_rates=(16000,),
            needs_commit_on_stop=True,         # {"type":"end"} 结束语义
            emits_completed=True,              # 顶层 final:1 → on_completed
            audio_chunk_hint_ms=200,
            async_start=True,                  # start 同步返回、后台建连（pending buffer）
        )

    def list_models(self):
        return [dict(m) for m in _MODELS]

    def build_hotword_payload(self, model=None, inline_builder=None, settings=None):
        """腾讯走控制台预建热词表：返回配置的 hotword_id（session 作为普通参数
        参与签名字典序）；未配置返回 None → 不传该参数，服务端自动生效默认热词表。
        首版不做 hotword_list（与 hotword_id 同传时只有 hotword_list 生效等风险未验证）。"""
        return (settings or {}).get("hotword_id") or None

    def create_session(self, config, sink):
        return _TencentWSSession(config, sink, self._app_id, self._secret_id,
                                 self._secret_key, endpoint=self._endpoint)

    def test_connection(self, model=None):
        """建 WS 握手（收到 code:0）即断：不发音频、不产生识别时长。"""
        if not (self._app_id and self._secret_id and self._secret_key):
            return False, "AppID/SecretID/SecretKey 不能为空"
        t0 = time.monotonic()
        params = {
            "engine_model_type": model or "16k_zh",
            "voice_format": "1",
            "needvad": "1",
        }
        scheme, host = self._endpoint.split("://", 1)
        url = build_ws_url(self._app_id, self._secret_id, self._secret_key, params,
                           int(time.time()), random.randint(1, 9999999999),
                           str(uuid.uuid4()), host=host, scheme=scheme)
        ws = None
        try:
            ws = websocket.create_connection(url, timeout=8)
            msg = json.loads(ws.recv())
            code = msg.get("code", -1)
            if code == 0:
                return True, "连接成功（%dms）" % int((time.monotonic() - t0) * 1000)
            return False, _translate_error(code, msg.get("message", ""))
        except Exception as e:
            return False, str(e)
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass

    def health_host(self):
        return ("asr.cloud.tencent.com", 443)


class _TencentWSSession(ASRStreamSession):
    """一次腾讯实时识别会话（pending buffer 骨架照 _AliyunOmniSession）。

    事件映射（Result 结构体语义）：
    - slice_type 0/1 → on_partial（默认 filter_empty_result=1 下 0 基本被过滤，
      空文本直传无副作用）
    - slice_type 2   → on_final(该段文本)。**不在 session 内按 index 拼接全文**
      （多段累加由编排层/前端既有 is_final 累加逻辑完成，拼接会导致下游重复计入）；
      index 仅用于防重（重复稳态结果丢弃）与保序观察。
      须容忍 0-1-2 / 0-2 / 2 三种序列（短语音可能无任何 partial 直达稳态）。
    - 顶层 final:1    → on_completed（可能不带 result 字段，解析容错），
      此后服务端主动断连**不算异常**。
    - 任何非 0 code → on_error 上报 + 置位 final_event（义务⑤：解锁 stop 等待），
      服务端随即主动断连。5000/5001/5002 偶发负载错误首版只上报不自动重连。
    - 4008（15s 静音）同样走 on_error + final_event（风险 F6：快捷键长按不说话
      不得静默无 final）。静音帧保活未实现（麦克风持续采集、静音也持续发帧）。

    stop = 发 text 帧 {"type":"end"}（严格此格式，其他文本帧触发 4010）
    → final_event.wait(≤timeout) → close。
    """

    def __init__(self, config, sink, app_id, secret_id, secret_key, endpoint=None):
        self._config = config
        self._sink = sink
        self._sid = config.extras.get("sid", "")
        self._tag = "[Tencent-ASR]" if config.channel == "primary" else "[Tencent-ASR-2nd]"
        self._app_id = str(app_id or "")
        self._secret_id = secret_id or ""
        self._secret_key = secret_key or ""
        self._endpoint = endpoint or _DEFAULT_ENDPOINT
        # 测试注入：追加在签名之后的假服务器私有 query（scenario 等），
        # 不参与签名、生产路径不存在，客户端核心逻辑不感知其语义
        self._extra_query = config.extras.get("_tencent_extra_query", "")

        self._ws = None
        self._pending = []            # 建连期缓冲（义务①：不丢帧、不阻塞）
        self._ready = False
        self._dead = False
        self._lock = threading.RLock()
        self.final_event = threading.Event()
        self._ready_event = threading.Event()
        self._stop_lock = threading.Lock()

        self._send_lock = threading.Lock()   # 串行化发送：保序（义务②）+ 节流窗口一致
        self._sent_log = deque()             # [(monotonic, 音频秒数)] 滑动窗
        self._voice_id = ""                  # 每次建连新生成（断连即作废）
        self._final_indexes = set()
        self._final_buffer = {}
        self._next_final_index = 0
        self._completed = False              # 已收顶层 final:1
        self._terminal = None
        self._error_reported = False
        self._local_close = False            # 本地主动 close（stop 超时/abort），非异常
        self._closed_notified = False
        self._started = False

    # ── 生命周期 ──

    def start(self):
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._connect, daemon=True).start()

    def _build_url(self):
        cfg = self._config
        params = {
            "engine_model_type": cfg.model,   # 直接取 config.model（16k_zh 等，不做映射）
            "voice_format": "1",              # 官方默认 4=speex，漏传则 PCM 按 speex 解码报 4007
            "needvad": "1",                   # 官方默认 0；>60s 分片需 vad 切分
            "convert_num_mode": "1" if cfg.use_itn else "0",
        }
        if "filter_modal" in cfg.extras:      # 0/1/2，官方默认 0
            params["filter_modal"] = str(cfg.extras["filter_modal"])
        if cfg.hotword_payload:               # 未配置则不传参（服务端自动生效默认热词表）
            params["hotword_id"] = cfg.hotword_payload
        # 其余参数一律不传、走官方默认（filter_punc=0 / filter_empty_result=1 /
        # max_speak_time=60000 / vad_silence_time=1000 官方明示勿随意调整）
        timestamp = int(time.time())
        nonce = random.randint(1, 9999999999)       # ≤10 位随机正整数
        self._voice_id = str(uuid.uuid4())          # 每连接新生成，重连必须换新
        scheme, host = self._endpoint.split("://", 1)
        url = build_ws_url(self._app_id, self._secret_id, self._secret_key, params,
                           timestamp, nonce, self._voice_id, host=host, scheme=scheme)
        if self._extra_query:
            url += "&" + self._extra_query
        return url

    def _connect(self):
        ws = None
        try:
            url = self._build_url()
            ws = websocket.create_connection(url, timeout=10)
            msg = json.loads(ws.recv())    # 握手消息（慢握手期间帧走 pending）
            code = msg.get("code", -1)
        except Exception as e:
            # 传输层建连失败：对齐 _AliyunOmniSession 失败路径——
            # 编排语义（secondary_status error + 登记表自摘）经回调传入
            print("%s connect FAILED for %s: type=%s" % (
                self._tag, self._sid, type(e).__name__
            ))
            safe_error = redact_error_text(e)
            self._emit_error_once(f"腾讯云 ASR 连接失败: {safe_error}")
            cb = self._config.extras.get("on_connect_failed")
            if cb:
                try:
                    cb(safe_error)
                except Exception:
                    pass
            self._safe_close_socket(ws)
            self._notify_closed()
            return
        if code != 0:
            # 握手被服务端拒绝（4002 鉴权失败等）：on_error 上报 + 解锁 stop（义务⑤）
            text = _translate_error(code, msg.get("message", ""))
            print("%s handshake rejected for %s: %s" % (self._tag, self._sid, text))
            with self._lock:
                self._dead = True
            self._emit_error_once(text)
            try:
                ws.close()
            except Exception:
                pass
            self._notify_closed()
            return

        with self._lock:
            if self._dead:      # 建连期已被 abort：自行清理
                try:
                    ws.close()
                except Exception:
                    pass
                self._ready_event.set()
                self._notify_closed()
                return
            self._ws = ws
        print("%s handshake ok for %s (voice_id=%s)" % (self._tag, self._sid, self._voice_id))
        self._sink.on_open()
        # 接收线程先起：flush 期间的识别结果/错误不能积压在 socket 里
        threading.Thread(target=self._recv_loop, args=(ws,), daemon=True).start()
        # 义务②：保序 flush——pending 清空前不置 _ready（新帧仍进 pending），
        # 杜绝"直发帧越过缓冲帧"的乱序窗口；flush 本身经 _send_frame 节流
        flushed = 0
        try:
            while True:
                aborted = False
                with self._lock:
                    if self._dead:
                        aborted = True   # flush 期间被 stop/abort
                    elif not self._pending:
                        self._ready = True
                        break
                    else:
                        buf = self._pending
                        self._pending = []
                if aborted:
                    # 立即收尾（不等 recv 超时）；锁外调用 _close_ws 防自死锁
                    self._local_close = True
                    self._close_ws()
                    self._ready_event.set()
                    self._notify_closed()
                    return
                for pcm in buf:
                    self._send_frame(ws, pcm)
                    flushed += 1
        except Exception as e:
            print("%s flush error for %s: type=%s" % (
                self._tag, self._sid, type(e).__name__
            ))
            self._emit_error_once(
                f"腾讯云 ASR 音频缓冲发送失败: {redact_error_text(e)}"
            )
            self._local_close = True
            self._close_ws()
            self._notify_closed()
            return
        self._ready_event.set()
        print("%s ready, flushed %d frames for %s" % (self._tag, flushed, self._sid))

    # ── 数据面 ──

    def send_audio(self, pcm):
        with self._lock:
            if self._dead or self._terminal is not None:
                return
            if not self._ready:
                self._pending.append(pcm)   # 义务①：建连期缓冲，不丢帧不阻塞
                return
            ws = self._ws
        try:
            self._send_frame(ws, pcm)
        except Exception as e:
            if not self._dead:
                print("%s send_audio error for %s: type=%s" % (
                    self._tag, self._sid, type(e).__name__
                ))
                self._emit_error_once(
                    f"腾讯云 ASR 音频发送失败: {redact_error_text(e)}"
                )
                self._local_close = True
                self._close_ws()

    def _send_frame(self, ws, pcm):
        """节流发送（官方红线：1 秒内音频总时长 ≤3 秒，超出报 4000 断连）。

        滑动窗按帧的音频时长记账；正常 200ms/帧 1:1 实时率远低于预算、零等待，
        仅 pending flush / 积压追发的密集灌入会触发限速。send_lock 同时保证
        多线程（flush 线程 vs 编排层 drain/实时帧）发送保序。"""
        duration = len(pcm) / float(self._config.sample_rate * 2)   # 16bit mono
        with self._send_lock:
            while True:
                now = time.monotonic()
                while self._sent_log and now - self._sent_log[0][0] >= _SEND_WINDOW_S:
                    self._sent_log.popleft()
                if self._dead:
                    return
                used = sum(d for _, d in self._sent_log)
                if not self._sent_log or used + duration <= _SEND_BUDGET_S:
                    break
                wait = self._sent_log[0][0] + _SEND_WINDOW_S - now
                time.sleep(min(max(wait, 0.0) + 0.001, 0.1))
            self._sent_log.append((time.monotonic(), duration))
            ws.send_binary(pcm)

    # ── 接收 ──

    def _recv_loop(self, ws):
        try:
            while True:
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    if self._dead:
                        break
                    continue
                except Exception:
                    break   # 连接关闭（final:1 后服务端主动断连 / 本地 close）
                if not raw or isinstance(raw, bytes):
                    continue   # 协议两阶段均只发 text message
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if not self._handle_message(msg):
                    break
        finally:
            with self._lock:
                completed = self._completed
                local = self._local_close
                self._dead = True
            if not completed and not local and not self._error_reported:
                # 未收 final:1 的无预警断连（drop_mid 场景）：不得静默
                text = "腾讯云 ASR 连接意外断开（未收到最终结果）"
                print("%s unexpected disconnect for %s" % (self._tag, self._sid))
                self._emit_error_once(text)
            self.final_event.set()   # 义务⑤兜底：任何退出路径都解锁 stop
            self._close_ws()
            self._notify_closed()

    def _handle_message(self, msg):
        """处理一条服务端 JSON，返回 False 表示会话终结（错误或 final:1）。"""
        code = msg.get("code", 0)
        if code != 0:
            # 任何非 0 code 服务端都会主动断连；5000-5002 首版只上报不自动重连
            text = redact_error_text(_translate_error(code, msg.get("message", "")))
            print("%s server error for %s: %s" % (self._tag, self._sid, text))
            self._emit_error_once(text)
            return False
        result = msg.get("result")
        if isinstance(result, dict):
            slice_type = result.get("slice_type")
            index = result.get("index", 0)
            text = result.get("voice_text_str", "") or ""
            if slice_type == 2:
                with self._lock:
                    if self._terminal is not None or index in self._final_indexes:
                        duplicate = True
                    else:
                        duplicate = False
                        self._final_indexes.add(index)
                        self._final_buffer[index] = text
                if duplicate:
                    print("%s duplicate final index=%s dropped" % (self._tag, index))
                else:
                    self._flush_ordered_finals()
            elif slice_type in (0, 1):
                if self._accept_result():
                    self._sink.on_partial(text)
        if msg.get("final") == 1:
            # 音频流全部识别结束（消息可能不带 result 字段）；
            # 此后服务端主动断连不算异常
            print("%s completed for %s" % (self._tag, self._sid))
            self._flush_ordered_finals(force=True)
            self._emit_completed_once()
            return False
        return True

    # ── 结束 ──

    def stop(self, timeout=5.0):
        """排空语义（义务③）：发 {"type":"end"} → 等 final:1 落地（≤timeout）→ 关连接。
        final_event 由 final:1 / 服务端错误 / 连接断开三者任一置位，stop 不会白等。"""
        with self._stop_lock:
            if not self._ready_event.wait(timeout=max(timeout, 0.0)):
                self._emit_error_once("腾讯云 ASR 连接超时，未能排空音频")
                self._local_close = True
                self._close_ws()
                return
            with self._lock:
                if self._terminal in ("completed", "error", "cancelled"):
                    return
                ws = self._ws
                ready = self._ready and ws is not None and not self._dead
            if not ready:
                return
            try:
                # 必须严格 {"type":"end"} 语义的 text 帧，其他文本帧触发 4010
                ws.send(json.dumps({"type": "end"}))
            except Exception as e:
                print("%s send end error for %s: %s" % (self._tag, self._sid, e))
                self._emit_error_once(f"腾讯云 ASR 结束帧发送失败: {e}")
            got = self.final_event.wait(timeout=timeout)
            print("%s end→final wait: %s for %s"
                  % (self._tag, "ok" if got else "TIMEOUT", self._sid))
            if not got:
                self._emit_error_once("腾讯云 ASR 最终结果等待超时")
            self._local_close = True
            self._close_ws()

    def abort(self):
        """丢弃语义（义务④）：立即断开，不等 final。"""
        with self._lock:
            if self._terminal is not None:
                return
            self._terminal = "cancelled"
            self._dead = True
            self._pending = []
        self._local_close = True
        self._ready_event.set()
        self.final_event.set()
        self._close_ws()

    def _accept_result(self):
        with self._lock:
            return self._terminal is None

    def _flush_ordered_finals(self, force=False):
        while True:
            with self._lock:
                if self._terminal is not None:
                    return
                if self._next_final_index in self._final_buffer:
                    index = self._next_final_index
                elif force and self._final_buffer:
                    index = min(self._final_buffer)
                else:
                    return
                text = self._final_buffer.pop(index)
                self._next_final_index = max(self._next_final_index, index + 1)
            print("%s final[%s] chars=%s" % (self._tag, index, len(text)))
            self._sink.on_final(text)

    def _emit_completed_once(self):
        with self._lock:
            if self._terminal is not None:
                return False
            self._terminal = "completed"
            self._completed = True
        self._sink.on_completed()
        self.final_event.set()
        self._ready_event.set()
        return True

    def _emit_error_once(self, text):
        with self._lock:
            if self._terminal is not None:
                return False
            self._terminal = "error"
            self._dead = True
            self._error_reported = True
        self._sink.on_error(text)
        self.final_event.set()
        self._ready_event.set()
        return True

    # ── 内部 ──

    def _close_ws(self):
        with self._lock:
            ws = self._ws
            self._ws = None
        if ws is not None:
            # 不走 ws.close()：它会等服务端 close-ack（默认 3s）且与接收线程并发
            # recv 同一 socket；会话终点在协议上服务端本就主动断连，无需优雅挥手。
            # 先 socket.shutdown(SHUT_RDWR) 给阻塞中的接收线程递 EOF（macOS 上
            # 单纯 close fd 不会唤醒别的线程的 recv），再关闭释放。
            try:
                if ws.sock is not None:
                    ws.sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                ws.shutdown()
            except Exception:
                pass

    @staticmethod
    def _safe_close_socket(ws):
        if ws is not None:
            try:
                ws.close()
            except Exception:
                pass

    def _notify_closed(self):
        with self._lock:
            if self._closed_notified:
                return
            self._closed_notified = True
        print("%s closed for %s" % (self._tag, self._sid))
        try:
            self._sink.on_closed()
        except Exception:
            pass
