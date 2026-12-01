# -*- coding: utf-8 -*-
"""离线假 Provider（TC-U 组时序单测的核心设施）。

- ScriptedSession：脚本化事件播放器（M0 落地，duck-type ASRStreamSession）
- FakeProvider：M1 接入 asr_providers 注册表的适配层，
  用 conftest 的 fake_asr_provider 夹具注册/注销（仅测试环境）。
  create_session 的行为参数从 config.extras["fake"] 取
  （script/connect_delay_s/final_delay_s/never_final）。

脚本语法（script 为列表，按序执行）：
    ("wait", 秒)               播放暂停
    ("partial", 文本)          吐 partial
    ("final", 文本)            吐 final
    ("completed",)             吐 completed
    ("error", 消息)            吐错误
    ("no_completed",)          标记：final 后故意不发 completed（TC-U07 F3 场景）

可注入行为：
    connect_delay_s   模拟建连耗时——期间 send_audio 必须内部缓冲（义务①，TC-U01/U02）
    final_delay_s     收到 stop 信号后 final 延迟到达（TC-U03/R5 场景）
    never_final       stop 后永不发 final（TC-U03 超时分支）
"""
import threading
import time


class ScriptedSession:
    """与 Provider 接口解耦的事件播放器。M1 的 FakeSession 组合它实现 ASRStreamSession。

    sink 约定（duck-typing，与未来 ASREventSink 同形）：
        on_open() / on_partial(t) / on_final(t) / on_completed() /
        on_error(msg) / on_closed()
    """

    def __init__(self, sink, script=None, connect_delay_s=0.0,
                 final_delay_s=0.0, never_final=False):
        self.sink = sink
        self.script = list(script or [])
        self.connect_delay_s = connect_delay_s
        self.final_delay_s = final_delay_s
        self.never_final = never_final

        self.ready = threading.Event()       # 建连完成
        self.received = []                   # 就绪后按序收到的音频帧
        self._pending = []                   # 建连期缓冲（义务①）
        self._lock = threading.Lock()
        self._stopped = False
        self._aborted = False

    # ── 生命周期（同形于 ASRStreamSession 义务①-⑤）──
    def start(self):
        """同步返回；后台线程模拟建连，期间 send_audio 进缓冲。"""
        threading.Thread(target=self._connect, daemon=True).start()

    def _connect(self):
        if self.connect_delay_s:
            time.sleep(self.connect_delay_s)
        with self._lock:
            if self._aborted:
                return
            # 义务②：缓冲保序 flush，严格在 ready 之后
            self.received.extend(self._pending)
            self._pending = []
            self.ready.set()
        self.sink.on_open()
        threading.Thread(target=self._play_script, daemon=True).start()

    def send_audio(self, pcm):
        with self._lock:
            if self._aborted or self._stopped:
                return
            if not self.ready.is_set():
                self._pending.append(pcm)   # 不丢帧、不阻塞
            else:
                self.received.append(pcm)

    def stop(self, timeout=5.0):
        """排空语义：等 final 落地（或超时）再关闭。"""
        self._stopped = True
        if self._aborted:
            return
        deadline = time.monotonic() + timeout
        if not self.never_final:
            if self.final_delay_s:
                time.sleep(min(self.final_delay_s, max(0, deadline - time.monotonic())))
            if time.monotonic() < deadline:
                self.sink.on_final("stop触发的final")
                self.sink.on_completed()
        self.sink.on_closed()

    def abort(self):
        """丢弃语义：立即断开，此后事件不再推 sink（义务④）。"""
        self._aborted = True
        self.sink.on_closed()

    # ── 脚本播放 ──
    def _play_script(self):
        suppress_completed = ("no_completed",) in self.script
        for step in self.script:
            if self._aborted:
                return
            op = step[0]
            if op == "wait":
                time.sleep(step[1])
            elif op == "partial":
                self.sink.on_partial(step[1])
            elif op == "final":
                self.sink.on_final(step[1])
                if not suppress_completed:
                    self.sink.on_completed()
            elif op == "completed":
                self.sink.on_completed()
            elif op == "error":
                self.sink.on_error(step[1])


class FakeProvider:
    """duck-type ASRProvider（测试注册表用）。"""
    name = "fake"

    def __init__(self, credentials=None):
        self.credentials = credentials or {}

    def capabilities(self, model):
        from onetalk.core.asr_providers import ASRCapabilities
        return ASRCapabilities(emits_completed=True, async_start=True)

    def list_models(self):
        return [{"id": "fake-rt", "name": "Fake 实时", "roles": ["primary", "secondary"],
                 "price_per_sec": 0}]

    def build_hotword_payload(self, model=None, inline_builder=None, settings=None):
        return None   # 与 ASRProvider 基类默认实现同形（M5 热词抽象）

    def create_session(self, config, sink):
        params = config.extras.get("fake", {})
        session = ScriptedSession(sink, **params)
        # 供 TC-S 断言：实际创建会话所用的 config 与凭证
        session.config = config
        session.provider_credentials = dict(self.credentials)
        return session

    def test_connection(self, model=None):
        # 凭证回显进消息，供 TC-A10/A11 断言"临时凭证传递/缺省用已存凭证"
        import json as _json
        return True, "fake ok %s %s" % (model or "-", _json.dumps(self.credentials, sort_keys=True))

    def health_host(self):
        return ("localhost", 1)


class RecordingSink:
    """测试断言用 sink：记录全部回调及时间戳。"""

    def __init__(self):
        self.calls = []
        self._t0 = time.monotonic()
        self.got_final = threading.Event()
        self.got_error = threading.Event()

    def _rec(self, name, *args):
        self.calls.append((round(time.monotonic() - self._t0, 3), name) + args)

    def on_open(self):
        self._rec("open")

    def on_partial(self, text):
        self._rec("partial", text)

    def on_final(self, text):
        self._rec("final", text)
        self.got_final.set()

    def on_completed(self):
        self._rec("completed")

    def on_error(self, message):
        self._rec("error", message)
        self.got_error.set()

    def on_closed(self):
        self._rec("closed")

    def names(self):
        return [c[1] for c in self.calls]
