# -*- coding: utf-8 -*-
"""本地模拟腾讯云实时语音识别 WebSocket 服务器（TC-T04~T10 离线测试用）。

按官方协议应答（docs/设计方案/腾讯云ASR对接总结.md §3.3）：
  建连 → {"code":0} 握手 → 收 binary PCM 帧，周期吐 slice_type 0/1/2 结果
  → 收 {"type":"end"} → 吐剩余 final + {"final":1} → **服务端主动断连**

场景注入（URL query 追加 ?scenario=xxx；scenario 为本假服务器私有参数，
真实腾讯 URL 无此参数，客户端代码不感知）：
  normal          默认完整流程
  handshake_fail  握手直接回错误码 4002（鉴权失败）
  err4008         收到音频后模拟"静音超时"：silence_ms 内无新音频帧即回 4008 断连
                  （加速模拟真实 15s 红线，默认 2000ms，可用 ?silence_ms= 调）
  err6001         握手成功后第一帧音频即回 6001（境外调用）
  drop_mid        吐过一条 partial 后无预警断连（不发 final）
  multi_segment   吐 3 段 index=0/1/2 的 slice_type=2（多段防重测试 TC-T07）
  slow_handshake  握手前 sleep 1.5s（建连期缓冲测试 TC-T06）

其余私有 query 参数（同样不参与签名）：
  silence_ms      err4008 的静音判定窗（默认 2000ms）
  final_delay_ms  收到 end 后吐 final 前的排空延迟（默认 200ms，TC-T10 调大）

签名校验：FakeTencentServer(verify_secret="...") 时按官方算法核验 signature
（字典序排序 → HmacSha1 → Base64 → urlencode），供客户端签名实现做端到端验证。

用法：
    srv = FakeTencentServer(verify_secret=TEST_SECRET_KEY)
    srv.start()                      # 后台线程，srv.port 为实际端口
    url = "ws://127.0.0.1:%d/asr/v2/1259999999?..." % srv.port
    ...
    srv.stop()
"""
import base64
import hashlib
import hmac
import json
import threading
import time
import urllib.parse
from typing import Optional

import simple_websocket
from werkzeug.serving import make_server

# 离线测试统一使用的假凭证（TC-T01 签名已知向量也用它）
TEST_APP_ID = "1259999999"
TEST_SECRET_ID = "AKIDFAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE"
TEST_SECRET_KEY = "FakeSecretKeyForOfflineTest0000"


def tencent_signature(host_path, params, secret_key):
    """官方签名算法参考实现（客户端实现应与此一致——TC-T01 的比对基准）。

    host_path: 不含 wss:// 的 "host/path"，params: 不含 signature 的参数 dict。
    返回未 urlencode 的 Base64 签名（拼 URL 前须 urllib.parse.quote(sig, safe="")）。
    """
    qs = "&".join("%s=%s" % (k, params[k]) for k in sorted(params))
    raw = host_path + "?" + qs
    digest = hmac.new(secret_key.encode(), raw.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


class FakeTencentServer:
    def __init__(self, host="127.0.0.1", verify_secret: Optional[str] = None):
        self.host = host
        self.verify_secret = verify_secret
        self._srv = None
        self._thread = None
        self.port = None
        self.received_frames = []      # 每个连接收到的音频帧字节数序列（保序断言用）
        self.received_frame_times = [] # 各帧到达的 time.monotonic() 时间戳（节流断言用，
                                       # 与 received_frames 一一对应）
        self.last_params = None        # 最近一次连接的 query 参数（参数断言用）

    # ── WSGI 入口 ──
    def _wsgi(self, environ, start_response):
        try:
            ws = simple_websocket.Server(environ)
        except Exception:
            start_response("400 Bad Request", [("Content-Type", "text/plain")])
            return [b"websocket only"]
        try:
            self._handle(ws, environ)
        except simple_websocket.ConnectionClosed:
            pass
        try:
            start_response("200 OK", [])
        except Exception:
            pass
        return []

    def _reply(self, ws, voice_id, **kw):
        msg = {"code": 0, "message": "success", "voice_id": voice_id}
        msg.update(kw)
        ws.send(json.dumps(msg, ensure_ascii=False))

    def _reply_error(self, ws, voice_id, code, message):
        ws.send(json.dumps({"code": code, "message": message,
                            "voice_id": voice_id, "final": 1}, ensure_ascii=False))

    def _result(self, ws, voice_id, slice_type, index, text):
        self._reply(ws, voice_id, final=0, result={
            "slice_type": slice_type, "index": index,
            "start_time": 0, "end_time": index * 1000 + 500,
            "voice_text_str": text, "word_size": 0, "word_list": [],
        })

    def _handle(self, ws, environ):
        qs = urllib.parse.parse_qs(environ.get("QUERY_STRING", ""))
        params = {k: v[0] for k, v in qs.items()}
        self.last_params = params
        scenario = params.pop("scenario", "normal")
        silence_ms = int(params.pop("silence_ms", "2000"))
        final_delay_ms = int(params.pop("final_delay_ms", "200"))
        voice_id = params.get("voice_id", "")

        # ── 签名校验（可选）──
        if self.verify_secret is not None:
            client_sig = params.pop("signature", "")
            path = environ.get("PATH_INFO", "")
            host_path = "asr.cloud.tencent.com" + path  # 客户端按真实域名签名
            expect = tencent_signature(host_path, params, self.verify_secret)
            if client_sig != expect:
                self._reply_error(ws, voice_id, 4002,
                                  "signature mismatch (expect %s got %s)" % (expect, client_sig))
                ws.close()
                return

        if scenario == "handshake_fail":
            self._reply_error(ws, voice_id, 4002, "authentication failed")
            ws.close()
            return
        if scenario == "slow_handshake":
            time.sleep(1.5)

        self._reply(ws, voice_id)  # 握手成功 {"code":0}

        frames = []
        frame_times = []
        self.received_frames = frames
        self.received_frame_times = frame_times
        partial_sent = 0
        got_end = False
        while True:
            timeout = silence_ms / 1000.0 if (scenario == "err4008" and frames) else 30
            try:
                data = ws.receive(timeout=timeout)
            except simple_websocket.ConnectionClosed:
                return
            if data is None:  # 超时
                if scenario == "err4008" and frames:
                    self._reply_error(ws, voice_id, 4008, "idle timeout (no audio)")
                    ws.close()
                    return
                continue

            if isinstance(data, bytes):
                frames.append(len(data))
                frame_times.append(time.monotonic())
                if scenario == "err6001":
                    self._reply_error(ws, voice_id, 6001, "oversea access denied")
                    ws.close()
                    return
                # 每 3 帧吐一条 partial（首帧前先吐 slice_type=0 段开始）
                if len(frames) % 3 == 0:
                    if partial_sent == 0:
                        self._result(ws, voice_id, 0, 0, "")
                    partial_sent += 1
                    self._result(ws, voice_id, 1, 0, "模拟识别" + "结果" * partial_sent)
                    if scenario == "drop_mid" and partial_sent >= 1:
                        ws.close()  # 无预警断连，不发 final
                        return
            else:  # text 帧
                try:
                    msg = json.loads(data)
                except Exception:
                    continue
                if msg.get("type") == "end":
                    got_end = True
                    break

        if got_end:
            time.sleep(final_delay_ms / 1000.0)  # 模拟服务端排空延迟（TC-T10 可调大）
            if scenario == "multi_segment":
                for i, seg in enumerate(["第一段。", "第二段。", "第三段。"]):
                    self._result(ws, voice_id, 2, i, seg)
            else:
                self._result(ws, voice_id, 2, 0, "模拟识别最终结果。")
            self._reply(ws, voice_id, final=1)
            ws.close()  # 服务端主动断连（协议规定，客户端不得视为异常）

    # ── 生命周期 ──
    def start(self):
        self._srv = make_server(self.host, 0, self._wsgi, threaded=True)
        self.port = self._srv.server_port
        self._thread = threading.Thread(target=self._srv.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        if self._srv:
            self._srv.shutdown()
            self._thread.join(timeout=3)


if __name__ == "__main__":
    srv = FakeTencentServer().start()
    print("FakeTencentServer ws://%s:%d/asr/v2/%s  (Ctrl-C 退出)"
          % (srv.host, srv.port, TEST_APP_ID))
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        srv.stop()
