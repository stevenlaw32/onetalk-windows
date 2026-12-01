# -*- coding: utf-8 -*-
"""多服务商 ASR 抽象层·接口定义。

设计依据：docs/设计方案/多服务商ASR抽象层设计方案.md §2.2
吞字时序红线（审计报告 R1-R9）全部体现在 ASRStreamSession 的实现方义务①-⑤中；
会话编排（积压区 audio_backlog / 立即 pop 延迟 stop / 2.5s final 等待窗 / 代次门闩）
**留在 app.py / main.py 编排层，不进 Provider**。

Python 3.9 兼容（项目运行解释器 /usr/bin/python3）。
"""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
import re
from typing import Optional, Tuple


_SENSITIVE_ERROR_PATTERNS = (
    re.compile(r"(?i)(api[_-]?key|token|signature|secret(?:id|key)?)=([^&\s]+)"),
    re.compile(r"(?i)\bBearer\s+[^\s,;]+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
)


def redact_error_text(value, *, limit: int = 500) -> str:
    text = str(value or "")
    for pattern in _SENSITIVE_ERROR_PATTERNS:
        if "Bearer" in pattern.pattern:
            text = pattern.sub("Bearer [REDACTED]", text)
        elif pattern.groups >= 2:
            text = pattern.sub(lambda match: f"{match.group(1)}=[REDACTED]", text)
        else:
            text = pattern.sub("[REDACTED]", text)
    return text[:limit]


@dataclass
class ASRCapabilities:
    """能力声明：上层据此决定是否传热词/ITN/双语参数，前端据此渲染选项。"""
    supports_hotwords: bool = False        # aliyun Recognition: True（word:weight 拼接串）
    hotword_style: str = "none"            # "dashscope_inline" / "tencent_id" / "none"
    supports_itn: bool = False
    supports_language_hints: bool = False
    sample_rates: tuple = (16000,)
    needs_commit_on_stop: bool = False     # qwen3 commit / 腾讯 {"type":"end"} 语义
    emits_completed: bool = True           # 是否会发 completed（红线⑦：不发则前端只能等超时）
    audio_chunk_hint_ms: int = 200         # 建议分片时长（腾讯建议 40~200ms）
    async_start: bool = False              # True: start() 立即返回、后台建连（qwen3_pending 模式）。
                                           # 编排层须先登记 session 再调 start()（pending 占位红线②），
                                           # 建连失败由 extras["on_connect_failed"] 回调自摘登记；
                                           # False: start() 阻塞至就绪，编排层先 start() 再登记
                                           # （与原 rec.start() 后才写 sessions_dict 的时序一致）。


@dataclass
class ASRSessionConfig:
    """一次录音会话的配置。

    channel/extras 说明：
    - channel: "primary" | "secondary"。协议行为不得依赖它；仅用于
      ① 日志前缀（[ASR] vs [ASR-2nd] 等——正式包日志是基线对拍的解析对象）
      ② 平移期保真的历史通道差异（如 qwen3 主通道 on_event 的 try/except 包裹）。
    - extras["sid"]: 日志用（历史日志格式带 sid）。
    - extras["on_connect_failed"]: 可选 callable(msg)。async_start 型 session 后台建连
      失败时调用，编排层用它保持历史行为（发 secondary_status error + 从登记表自摘）。
    """
    model: str
    sample_rate: int = 16000
    bilingual: bool = False
    use_itn: bool = False
    hotword_payload: Optional[str] = None  # 由上层按 hotword_style 生成后传入
    channel: str = "primary"
    extras: dict = field(default_factory=dict)


class ASREventSink:
    """Provider → 上层的中立事件协议（对应改造前 4 个回调类各自做的 emit/hook）。

    实现方：app.py 的 SocketIOEventBridge（唯一实现，收拢 emit + 浮层/快捷键 hook）。
    Provider 内部**不得**直接接触 SocketIO 或任何 hook（结构性消除漏接 hook，风险 F4）。
    """
    def on_open(self):            # → asr_status:listening / secondary_status:connected
        raise NotImplementedError
    def on_partial(self, text):   # → asr_result {is_final:false} + hooks
        raise NotImplementedError
    def on_final(self, text):     # → asr_result {is_final:true} + hooks
        raise NotImplementedError
    def on_completed(self):       # → asr_status:completed（仅主通道 emit，红线⑦）
        raise NotImplementedError
    def on_error(self, message):  # → asr_error / secondary_status:error
        raise NotImplementedError
    def on_closed(self):          # → secondary_status:closed（主通道无 emit）
        raise NotImplementedError


class ASRStreamSession(ABC):
    """一次录音会话。实现方义务（吞字红线，违反任何一条都会复发 R1/R6/R8/R9）：

    ① start() 返回后 send_audio 立即可用——建连未完成时必须内部缓冲，
       不得丢帧、不得阻塞（对应 qwen3_pending buffer 模式）
    ② 缓冲 flush 必须保序，且严格在服务端 ready 之后
    ③ stop() 是"排空语义"：先把结束信号发给服务端（commit / end-frame / stop），
       等 final 落地（带超时，超时由实现方定且 ≤timeout），再关连接；
       结束前收到的 final/partial 必须已推给 sink。
       注意 fun-asr Recognition.stop() 为 SDK 阻塞式（2-pass 可达 30s），
       同步等待还是火后不管由**上层**线程策略决定（风险 F5），实现方不得内置线程
    ④ abort() 是"丢弃语义"：立即断开，不等 final（disconnect 清理用）
    ⑤ 任何服务端错误必须解除 stop() 的等待（对应 final_event 在 on_error 置位，R7）
    """

    @abstractmethod
    def start(self):
        ...

    @abstractmethod
    def send_audio(self, pcm):
        ...

    @abstractmethod
    def stop(self, timeout: float = 5.0):
        ...

    @abstractmethod
    def abort(self):
        ...


class ASRProvider(ABC):
    name: str = ""
    display_name: str = ""

    @abstractmethod
    def capabilities(self, model: str) -> ASRCapabilities:
        ...

    @abstractmethod
    def list_models(self) -> list:
        """[{id, name, roles: ["primary","secondary"], price_per_sec}]（catalog 数据源）"""
        ...

    @abstractmethod
    def create_session(self, config: ASRSessionConfig, sink: ASREventSink) -> ASRStreamSession:
        ...

    # ── catalog 元数据（/api/asr/catalog 数据源，前端方案 §4.2）──

    def credential_fields(self) -> list:
        """凭证字段 schema：[{key,label,type,placeholder?,help_url?}]。
        has_credentials 的判定基准 = 这里声明的全部字段均非空。"""
        return []

    def settings_fields(self) -> list:
        """provider 级非凭证设置 schema（如腾讯 hotword_id），非脱敏读写。"""
        return []

    def build_hotword_payload(self, model: Optional[str] = None,
                              inline_builder=None, settings: Optional[dict] = None):
        """热词载荷生成（ASRSessionConfig.hotword_payload 的唯一来源，M5 抽象上移）。

        - inline_builder: 上层的 inline 拼接串构造器（app.py 的
          build_asr_hotword_string——Provider 不得 import app.py，经参数注入）。
        - settings: 该 provider 在 config.json asr.providers.<id> 下的非凭证设置
          （腾讯 hotword_id 的来源）。
        默认实现返回 None。
        """
        return None

    def ui_capabilities(self) -> dict:
        """catalog 的 provider 级能力位（字段名与 ASRCapabilities 一致，避免两头翻译）。
        per-model 差异（如 qwen3 无热词）留在后端 capabilities(model) 内部消化。"""
        return {"supports_itn": False, "supports_language_hints": False,
                "supports_hotwords": False, "hotword_style": "none"}

    def catalog_entry(self) -> dict:
        return {
            "id": self.name,
            "name": self.display_name or self.name,
            "credential_fields": self.credential_fields(),
            "settings_fields": self.settings_fields(),
            "capabilities": self.ui_capabilities(),
            "models": self.list_models(),
        }

    # ── 运维辅助 ──

    def test_connection(self, model: str = None) -> Tuple[bool, str]:
        """/api/asr/test_connection 的分发目标。model 缺省由实现方取默认；
        返回 (ok, message)，message 含耗时或错误描述。**不得写盘**。"""
        raise NotImplementedError

    def health_host(self) -> Tuple[str, int]:
        """等网检测/唤醒诊断用（替换 main.py 的域名硬编码）。"""
        raise NotImplementedError

    def recognize_file(self, path: str, model: str) -> str:
        """预留：文件识别。当前无调用方。"""
        raise NotImplementedError
