# -*- coding: utf-8 -*-
"""AliyunProvider：收编 app.py 原有的 Recognition（fun-asr/paraformer）与
OmniRealtime（qwen3）两种协议。

M1 阶段为**逐行等价平移**（多服务商ASR抽象层设计方案 §三阶段1）：
参数构造、pending buffer、sleep(1)、commit→final_event.wait→close、
on_error 置位 final_event、日志文本（含前缀与措辞）均与 e0f45d8 的
app.py:89-305 / 2085-2143 保持一致——正式包日志是 b04 基线对拍的解析对象，
日志格式属于对外行为。刻意保留的历史怪癖以 [平移保真] 注释标出。
"""
import base64
import threading
import time

from .base import ASRCapabilities, ASRProvider, ASRStreamSession, redact_error_text

QWEN3_MODELS = {"qwen3-asr-flash-realtime"}

# 计价（元/秒）：原 main.py:_ASR_PRICING / index.html:ASR_PRICING 双份数据的
# 统一事实来源（M2 catalog 接口下发后消灭双份维护，风险 F8）
_MODELS = [
    {"id": "paraformer-realtime-v2", "name": "Paraformer 实时", "tag": "推荐",
     "roles": ["primary", "secondary"], "price_per_sec": 0.00024},
    {"id": "fun-asr-realtime-2026-02-28", "name": "Fun-ASR 实时", "tag": "新",
     "roles": ["primary", "secondary"], "price_per_sec": 0.00033},
    {"id": "qwen3-asr-flash-realtime", "name": "Qwen3-ASR-Flash", "tag": "实验",
     "roles": ["primary", "secondary"], "price_per_sec": 0.00022},
]


class AliyunProvider(ASRProvider):
    name = "aliyun"
    display_name = "阿里云百炼"

    def __init__(self, api_key=""):
        self._api_key = api_key

    def credential_fields(self):
        return [{"key": "api_key", "label": "API Key", "type": "password",
                 "placeholder": "sk-...",
                 "help_url": "https://bailian.console.aliyun.com/?apiKey=1"}]

    def ui_capabilities(self):
        return {"supports_itn": True, "supports_language_hints": True,
                "supports_hotwords": True, "hotword_style": "dashscope_inline"}

    def capabilities(self, model):
        if model in QWEN3_MODELS:
            return ASRCapabilities(
                supports_hotwords=False, hotword_style="none",
                supports_itn=False, supports_language_hints=False,
                needs_commit_on_stop=True, emits_completed=True,
                async_start=True,
            )
        return ASRCapabilities(
            supports_hotwords=True, hotword_style="dashscope_inline",
            supports_itn=model.startswith("fun-asr"),
            supports_language_hints=True,
            sample_rates=(16000, 8000),
            needs_commit_on_stop=False, emits_completed=True,
            async_start=False,
        )

    def list_models(self):
        return [dict(m) for m in _MODELS]

    def build_hotword_payload(self, model=None, inline_builder=None, settings=None):
        """与原调用点 `build_asr_hotword_string() if caps.supports_hotwords else None`
        逐字节等价：支持热词的模型返回 inline 拼接串（inline_builder 即
        app.py 的 build_asr_hotword_string，经参数注入），qwen3 等返回 None。"""
        if model is not None and not self.capabilities(model).supports_hotwords:
            return None
        return inline_builder() if inline_builder is not None else None

    def create_session(self, config, sink):
        import dashscope
        if self._api_key:
            # F1 阶段1缓解：全局 key 只在此单点设置（原先散落 6 处赋值）；
            # M6 改为 per-instance key 后移除
            dashscope.api_key = self._api_key
        if config.model in QWEN3_MODELS:
            return _AliyunOmniSession(config, sink)
        return _AliyunRecognitionSession(config, sink)

    def test_connection(self, model=None):
        """验证 Key 有效性。旧实现只做 start/stop——dashscope 惰性鉴权导致
        无效 Key 也"成功"（历史弱点）。现改为：喂一帧静音促发服务端校验，
        等 on_open 后无错误事件才算通过。调用方负责"录音中拒测"的 409 门控（F1）。"""
        import dashscope
        from dashscope.audio.asr import Recognition, RecognitionCallback
        if not self._api_key:
            return False, "API Key 不能为空"
        dashscope.api_key = self._api_key
        t0 = time.monotonic()
        done = threading.Event()
        opened = threading.Event()
        errors = []

        class _ProbeCB(RecognitionCallback):
            def on_open(self):
                opened.set()
                done.set()

            def on_error(self, result):
                errors.append(_safe_recognition_error(result))
                done.set()

        try:
            rec = Recognition(model=model or "paraformer-realtime-v2", format="pcm",
                              sample_rate=16000, callback=_ProbeCB())
            rec.start()
            rec.send_audio_frame(b"\x00" * 6400)   # 一帧静音促发服务端鉴权
            if not done.wait(timeout=5):
                try:
                    rec.stop()
                except Exception:
                    pass
                return False, "连接超时（未收到服务端就绪事件）"
            time.sleep(0.5)                        # 给异步错误事件一个落地窗口
            try:
                rec.stop()
            except Exception as stop_err:
                if not errors:
                    errors.append(redact_error_text(stop_err))
            if errors:
                return False, errors[0]
            if not opened.is_set():
                return False, "连接失败（未收到服务端就绪事件）"
            return True, f"连接成功（{int((time.monotonic() - t0) * 1000)}ms）"
        except Exception as e:
            return False, redact_error_text(e)

    def health_host(self):
        return ("dashscope.aliyuncs.com", 443)


# ───────────────── Recognition（fun-asr / paraformer）─────────────────

class _RecognitionCallbackAdapter:
    """私有适配器：把 DashScope RecognitionCallback 翻译成 ASREventSink。
    日志按通道保持原 RealtimeCallback / RealtimeCallbackSecondary 的精确格式
    （含 [ASR]/[ASR-2nd] 前缀、哪些回调打日志的差异）。
    """

    def __init__(self, sink, channel, sid):
        self._sink = sink
        self._primary = (channel == "primary")
        self._sid = sid
        self._lock = threading.Lock()
        self._terminal = None
        self._closed = False

    def _accept_result(self):
        with self._lock:
            return self._terminal is None

    def abort(self):
        with self._lock:
            if self._terminal is None:
                self._terminal = "cancelled"

    def on_open(self):
        if not self._accept_result():
            return
        if self._primary:
            print(f"[ASR] session opened for {self._sid}")
        # [平移保真] 原副通道 on_open 不打日志，只 emit connected
        self._sink.on_open()

    def on_event(self, result):
        if not self._accept_result():
            return
        sentence = result.get_sentence()
        if sentence is None:
            return
        text = sentence.get("text", "")
        end_time = sentence.get("end_time")
        is_final = end_time is not None and end_time >= 0
        tag = "[ASR]" if self._primary else "[ASR-2nd]"
        print(f"{tag} text_chars={len(text)} is_final={is_final}")
        if is_final:
            self._sink.on_final(text)
        else:
            self._sink.on_partial(text)

    def on_complete(self):
        with self._lock:
            if self._terminal is not None:
                return
            self._terminal = "completed"
        tag = "[ASR]" if self._primary else "[ASR-2nd]"
        print(f"{tag} session completed for {self._sid}")
        self._sink.on_completed()

    def on_error(self, result):
        msg = _safe_recognition_error(result)
        with self._lock:
            if self._terminal is not None:
                return
            self._terminal = "error"
        tag = "[ASR]" if self._primary else "[ASR-2nd]"
        print(f"{tag} error for {self._sid}: {msg}")
        self._sink.on_error(msg)

    def on_close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
        if self._primary:
            print(f"[ASR] session closed for {self._sid}")
        # [平移保真] 原副通道 on_close 不打日志，只 emit closed
        self._sink.on_closed()


def _safe_recognition_error(result) -> str:
    """Format DashScope errors without trusting its broken __str__ path."""
    fields = {}
    for name in ("code", "message", "request_id", "status_code"):
        try:
            value = getattr(result, name, None)
        except Exception:
            value = None
        if value not in (None, ""):
            fields[name] = redact_error_text(value)
    if fields:
        details = ", ".join(f"{name}={value}" for name, value in fields.items())
        return f"DashScope recognition error ({details})"
    if isinstance(result, str):
        return f"DashScope recognition error ({redact_error_text(result)})"
    return f"DashScope recognition error ({type(result).__name__})"


class _AliyunRecognitionSession(ASRStreamSession):
    """收编原 app.py:2122-2139 的参数构造。

    start() = rec.start()，SDK 阻塞至连接就绪且内部无界队列保证不丢帧（义务①天然满足）。
    stop() = rec.stop()，SDK 阻塞至 final 落地（fun-asr 2-pass 可达 30s）——
    timeout 参数对此协议不可执行，同步/火后不管由上层线程策略决定（风险 F5）。
    """

    def __init__(self, config, sink):
        self._config = config
        self._sink = sink
        self._rec = None
        self._adapter = None
        self._lifecycle_lock = threading.Lock()
        self._stopped = False

    def start(self):
        from dashscope.audio.asr import Recognition, RecognitionCallback

        cfg = self._config
        adapter = _RecognitionCallbackAdapter(self._sink, cfg.channel,
                                              cfg.extras.get("sid", ""))
        self._adapter = adapter

        # SDK 要求 callback 是 RecognitionCallback 子类实例：动态桥接
        class _CB(RecognitionCallback):
            def on_open(self):
                adapter.on_open()

            def on_event(self, result):
                adapter.on_event(result)

            def on_complete(self):
                adapter.on_complete()

            def on_error(self, result):
                adapter.on_error(result)

            def on_close(self):
                adapter.on_close()

        sr = 8000 if "8k" in cfg.model else 16000
        rec_kwargs = dict(
            model=cfg.model, format="pcm", sample_rate=sr,
            semantic_punctuation_enabled=False,
            disfluency_removal_enabled=True, callback=_CB(),
        )
        if cfg.bilingual:
            rec_kwargs["language_hints"] = ["zh", "en"]
        if cfg.use_itn and cfg.model.startswith("fun-asr"):
            rec_kwargs["inverse_text_normalization_enabled"] = True
        if cfg.hotword_payload:
            rec_kwargs["hotword"] = cfg.hotword_payload
        self._rec = Recognition(**rec_kwargs)
        self._rec.start()

    def send_audio(self, pcm):
        with self._lifecycle_lock:
            rec = self._rec
            stopped = self._stopped
        if rec is not None and not stopped:
            rec.send_audio_frame(pcm)

    def stop(self, timeout=5.0):
        with self._lifecycle_lock:
            if self._stopped:
                return
            self._stopped = True
            rec = self._rec
        if rec is not None:
            rec.stop()

    def abort(self):
        if self._adapter is not None:
            self._adapter.abort()
        self.stop()


# ───────────────── OmniRealtime（qwen3）─────────────────

class _AliyunOmniSession(ASRStreamSession):
    """收编原 app.py:2088-2121 的 pending buffer + 后台建连，
    与 app.py:2034-2051 的 commit→final_event.wait→close。

    原 dict 双态（qwen3_pending → qwen3）收敛为对象内部 _ready 标志；
    原“stop 时 dict 被 pop → 建连线程发现后自行 close”收敛为 _dead 标志。
    """

    _OMNI_URL = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"

    def __init__(self, config, sink):
        self._config = config
        self._sink = sink
        self._sid = config.extras.get("sid", "")
        self._primary = (config.channel == "primary")
        self._conv = None
        self._pending = []       # base64 音频块（对应原 qwen3_pending 的 buffer）
        self._ready = False
        self._dead = False
        self._local_close = False
        self._lock = threading.RLock()
        self._send_lock = threading.Lock()
        self._stop_lock = threading.Lock()
        self._ready_event = threading.Event()
        self.final_event = threading.Event()
        self._terminal = None
        self._closed_notified = False
        self._final_ids = set()
        self._started = False

    # ── 生命周期 ──

    def start(self):
        with self._lock:
            if self._started:
                return
            self._started = True
        threading.Thread(target=self._connect, daemon=True).start()

    def _connect(self):
        conv = None
        try:
            factory = self._config.extras.get("_omni_conv_factory") or self._real_conv_factory
            conv = factory(self._config.model, _OmniCallbackAdapter(self))
            conv.connect()
            time.sleep(1)
            self._update_session(conv)
            with self._lock:
                if self._dead:
                    self._safe_close(conv)
                    self._ready_event.set()
                    return
                self._conv = conv
            flushed = 0
            while True:
                with self._lock:
                    if self._dead:
                        self._safe_close(conv)
                        self._ready_event.set()
                        return
                    if not self._pending:
                        self._ready = True
                        self._ready_event.set()
                        break
                    buf = self._pending
                    self._pending = []
                for chunk in buf:
                    with self._send_lock:
                        conv.append_audio(chunk)
                    flushed += 1
            # [平移保真] 原共享 helper 的日志固定写 "(secondary)"，主通道建连也这么打
            print(f"[WS] Qwen3-ASR(secondary) ready, flushed {flushed} chunks")
        except Exception as e:
            print(f"[WS] Qwen3-ASR connect FAILED: type={type(e).__name__}")
            with self._lock:
                self._dead = True
                self._pending = []
            self._ready_event.set()
            self.final_event.set()
            safe_error = redact_error_text(e)
            self._emit_error_once(f"Qwen3-ASR 连接失败: {safe_error}")
            self._safe_close(conv)
            # [平移保真] 原失败路径固定 emit secondary_status error（无论通道）并
            # 从登记表 pop——编排语义留在 app.py，经回调传入
            cb = self._config.extras.get("on_connect_failed")
            if cb:
                try:
                    cb(safe_error)
                except Exception:
                    pass

    def _real_conv_factory(self, model, callback_adapter):
        from dashscope.audio.qwen_omni import OmniRealtimeConversation, OmniRealtimeCallback

        class _CB(OmniRealtimeCallback):
            def on_open(self):
                callback_adapter.on_open()

            def on_close(self, close_status_code, close_msg):
                callback_adapter.on_close(close_status_code, close_msg)

            def on_event(self, response):
                callback_adapter.on_event(response)

            def on_error(self, response):
                callback_adapter.on_error(response)

        return OmniRealtimeConversation(model=model, url=self._OMNI_URL, callback=_CB())

    def _update_session(self, conv):
        if self._config.extras.get("_omni_conv_factory"):
            conv.update_session()   # 测试注入的假 conv 不需要真实参数
            return
        from dashscope.audio.qwen_omni.omni_realtime import TranscriptionParams, MultiModality
        tp = TranscriptionParams(language="zh", sample_rate=16000)
        conv.update_session(
            output_modalities=[MultiModality.TEXT],
            enable_input_audio_transcription=True,
            transcription_params=tp,
        )

    # ── 数据面 ──

    def send_audio(self, pcm):
        b64 = base64.b64encode(pcm).decode("ascii")
        with self._lock:
            if self._dead or self._terminal is not None:
                return
            if not self._ready:
                self._pending.append(b64)   # 义务①：建连期缓冲，不丢帧不阻塞
                return
            conv = self._conv
        try:
            with self._send_lock:
                conv.append_audio(b64)
        except Exception as e:
            self._emit_error_once(f"Qwen3-ASR 音频发送失败: {redact_error_text(e)}")
            self._safe_close(conv)

    # ── 结束 ──

    def stop(self, timeout=5.0):
        with self._stop_lock:
            if not self._ready_event.wait(timeout=max(timeout, 0.0)):
                self._emit_error_once("Qwen3-ASR 连接超时，未能排空音频")
                with self._lock:
                    self._dead = True
                return
            with self._lock:
                if self._terminal in ("completed", "error", "cancelled"):
                    return
                conv = self._conv
                ready = self._ready and conv is not None and not self._dead
            if not ready:
                return
            try:
                with self._send_lock:
                    conv.commit()
                got = self.final_event.wait(timeout=timeout)
                print(f"[Qwen3-ASR] commit→final wait: {'ok' if got else 'TIMEOUT'}")
                if not got:
                    self._emit_error_once("Qwen3-ASR 最终结果等待超时")
            except Exception as e:
                self._emit_error_once(f"Qwen3-ASR 提交失败: {redact_error_text(e)}")
            finally:
                self._local_close = True
                self._safe_close(conv)

    def abort(self):
        with self._lock:
            if self._terminal is not None:
                return
            self._terminal = "cancelled"
            self._dead = True
            self._pending = []
            conv = self._conv
        self._local_close = True
        self._ready_event.set()
        self.final_event.set()
        self._safe_close(conv)

    def _emit_error_once(self, message):
        with self._lock:
            if self._terminal is not None:
                return False
            self._terminal = "error"
            self._dead = True
            conv = self._conv
        self.final_event.set()
        self._ready_event.set()
        self._sink.on_error(message)
        self._safe_close(conv)
        return True

    def _emit_completed_once(self, text, event_id=None):
        with self._lock:
            if self._terminal is not None:
                return False
            if event_id and event_id in self._final_ids:
                return False
            if event_id:
                self._final_ids.add(event_id)
            self._terminal = "completed"
        self._sink.on_final(text)
        self._sink.on_completed()
        self.final_event.set()
        return True

    def _accept_result(self):
        with self._lock:
            return self._terminal is None

    def _handle_close(self, code, msg):
        with self._lock:
            unexpected = self._terminal is None and not self._local_close
            if unexpected:
                self._dead = True
        if unexpected:
            self._emit_error_once(f"Qwen3-ASR 连接意外断开 (code={code})")
        self._ready_event.set()
        self.final_event.set()
        with self._lock:
            if self._closed_notified:
                return
            self._closed_notified = True
        self._sink.on_closed()

    @staticmethod
    def _safe_close(conv):
        if conv is not None:
            try:
                conv.close()
            except Exception:
                pass


class _OmniCallbackAdapter:
    """把 OmniRealtime 事件翻译成 ASREventSink 调用。

    与原 Qwen3Callback / Qwen3CallbackSecondary 的通道差异逐条保真：
    - listening/connected 的触发时机：主通道在 session.created，副通道在 WS open
    - 主通道 on_event 有 try/except（异常 → asr_error），副通道没有
    - etype=="error" 的异步错误只置位 final_event 不 emit（解除 stop 白等，R7）
    - 副通道逐事件打 "event: {etype}" 日志，主通道只打特定事件
    """

    def __init__(self, session):
        self._s = session
        self._sink = session._sink
        self._sid = session._sid
        self._primary = session._primary

    def on_open(self):
        if not self._s._accept_result():
            return
        if self._primary:
            print(f"[Qwen3-ASR] connection opened for {self._sid}")
        else:
            print(f"[Qwen3-ASR-2nd] WS OPEN for {self._sid}")
            self._sink.on_open()   # 副通道 connected 在 WS open 即发

    def on_close(self, code, msg):
        tag = "[Qwen3-ASR]" if self._primary else "[Qwen3-ASR-2nd]"
        prefix = "connection closed" if self._primary else "WS CLOSED"
        print(
            f"{tag} {prefix} for {self._sid}: "
            f"code={code} msg={redact_error_text(msg)}"
        )
        self._s._handle_close(code, msg)

    def on_event(self, response):
        if self._primary:
            try:
                self._handle_event_primary(response)
            except Exception as e:
                safe_error = redact_error_text(e)
                print(f"[Qwen3-ASR] callback error: type={type(e).__name__}")
                self._s._emit_error_once(f"Qwen3-ASR 回调错误: {safe_error}")
        else:
            self._handle_event_secondary(response)

    def _handle_event_primary(self, response):
        etype = response.get("type", "")
        if etype == "error":
            print(f"[Qwen3-ASR] error event code={response.get('error', {}).get('code', '')}")
            err = response.get("error", {}) or {}
            message = redact_error_text(err.get("message") or err.get("code") or "服务端错误")
            self._s._emit_error_once(f"Qwen3-ASR 服务端错误: {message}")
        elif etype == "session.created":
            print(f"[Qwen3-ASR] session created for {self._sid}")
            if self._s._accept_result():
                self._sink.on_open()       # 主通道 listening 在 session.created 才发
        elif etype == "conversation.item.input_audio_transcription.text":
            text = response.get("text", "") + response.get("stash", "")
            if self._s._accept_result():
                self._sink.on_partial(text)
        elif etype == "conversation.item.input_audio_transcription.completed":
            text = response.get("transcript", "")
            print(f"[Qwen3-ASR] final text_chars={len(text)}")
            event_id = response.get("item_id") or response.get("event_id")
            self._s._emit_completed_once(text, event_id)

    def _handle_event_secondary(self, response):
        etype = response.get("type", "")
        if etype == "error":
            print(f"[Qwen3-ASR-2nd] error event code={response.get('error', {}).get('code', '')}")
            err = response.get("error", {}) or {}
            message = redact_error_text(err.get("message") or err.get("code") or "服务端错误")
            self._s._emit_error_once(f"Qwen3-ASR 服务端错误: {message}")
        else:
            print(f"[Qwen3-ASR-2nd] event: {etype}")
        if etype == "conversation.item.input_audio_transcription.text":
            text = response.get("text", "") + response.get("stash", "")
            if self._s._accept_result():
                self._sink.on_partial(text)
        elif etype == "conversation.item.input_audio_transcription.completed":
            text = response.get("transcript", "")
            event_id = response.get("item_id") or response.get("event_id")
            self._s._emit_completed_once(text, event_id)

    def on_error(self, response):
        code = getattr(response, "code", None)
        message = getattr(response, "message", None)
        msg = message or code or type(response).__name__
        print(f"[Qwen3-ASR] transport error for {self._sid}: type={type(response).__name__}")
        self._s._emit_error_once(f"Qwen3-ASR 传输错误: {msg}")
