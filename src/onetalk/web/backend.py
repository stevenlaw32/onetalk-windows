"""
OneTalk Demo - 阿里云百炼 Fun-ASR 实时语音识别
基于 DashScope SDK 的流式 ASR + Flask-SocketIO 实时推送
"""
import os
import json
import time
import threading
import difflib
import re
import copy
import tempfile
import uuid
import secrets
from collections import Counter
import dashscope  # 仅剩 _apply_api_key/save 的全局 key 同步（M6 per-instance key 后移除）
from pathlib import Path
from flask import Flask, render_template, request, jsonify, session, redirect, url_for
from flask_socketio import SocketIO, emit
from dotenv import load_dotenv
from openai import OpenAI
import httpx
import pyperclip

from onetalk.core.asr_providers import get_provider, register_provider, ASRSessionConfig
from onetalk.core.config_migration import (
    DEFAULT_MODEL,
    DEFAULT_SECONDARY_MODEL,
    migrate_config,
    sync_asr_into_legacy_fields,
    sync_legacy_fields_into_asr,
)
from onetalk.paths import ensure_app_dirs

load_dotenv()

if (
    os.environ.get("ONETALK_ACCEPTANCE") == "1"
    and os.environ.get("ONETALK_ACCEPTANCE_FAKE_SERVICES") == "1"
):
    from onetalk.diagnostics.acceptance_provider import AcceptanceAliyunProvider

    register_provider("aliyun", lambda credentials: AcceptanceAliyunProvider(credentials))

dashscope.api_key = os.getenv("DASHSCOPE_API_KEY", "")

# ── 用户数据目录（打包后也可读写）──
APP_CONFIG_DIR = ensure_app_dirs()["root"]

RESOURCE_DIR = Path(__file__).resolve().parents[1] / "resources"

app = Flask(__name__)
app.config["SECRET_KEY"] = secrets.token_hex(32)
# Keep the desktop service same-origin.  A wildcard here lets any webpage open
# paid ASR sessions against the predictable loopback port.
socketio = SocketIO(app, async_mode="threading")

# 每个 client sid 对应一个 ASR 实例（Recognition 或 OmniRealtimeConversation）
active_sessions: dict = {}
active_sessions_secondary: dict = {}  # 双重校验第二路
_sessions_lock = threading.RLock()
_asr_provider_lock = threading.RLock()

# session 未就绪时到达的音频帧积压区（sid → deque[bytes]），session 建好后按序 flush。
# 覆盖：快捷键路径 session 创建前的窗口、Lite 200ms 裸等待超时、Full UI 副通道无就绪门控。
from collections import deque as _deque
_AUDIO_BACKLOG_MAX = 100  # ~20s @200ms/帧，超出丢最旧
audio_backlog: dict = {}
audio_backlog_secondary: dict = {}
_backlog_draining: set[tuple[int, str]] = set()

# Browser tabs keep a stable Socket.IO sid across recordings.  A per-recording
# token prevents a late callback from an old recording mutating the new one.
_browser_runs_primary: dict[str, str] = {}
_browser_runs_secondary: dict[str, str] = {}
_browser_audio_accepting_primary: dict[str, str] = {}
_browser_audio_accepting_secondary: dict[str, str] = {}
_browser_audio_state_primary: dict[str, dict] = {}
_browser_audio_state_secondary: dict[str, dict] = {}
_browser_audio_draining: set[tuple[int, str]] = set()
# Exactly one browser-owned operation may span ASR, LLM, history, and delivery.
# Keeping this authority after the ASR sockets close prevents another page or a
# native recording from overtaking an in-flight LLM response.
_browser_operation_owner: dict[str, str] = {}


def _claim_browser_operation(sid: str, run_id: str) -> tuple[bool, bool]:
    """Return (accepted, already_owned) for the global browser operation."""
    with _sessions_lock:
        if _browser_operation_owner:
            already = (
                _browser_operation_owner.get("sid") == sid
                and _browser_operation_owner.get("run_id") == run_id
            )
            return already, already
        _browser_operation_owner.update(
            {"sid": sid, "run_id": run_id, "phase": "asr"}
        )
        return True, False


def _browser_operation_is_current(run_id: str, sid: str | None = None) -> bool:
    with _sessions_lock:
        if not _browser_operation_owner:
            return False
        return bool(
            _browser_operation_owner.get("run_id") == run_id
            and (sid is None or _browser_operation_owner.get("sid") == sid)
        )


def _browser_operation_is_busy() -> bool:
    with _sessions_lock:
        return bool(_browser_operation_owner)


def _recording_run_blocks_restart(run) -> bool:
    if run is None:
        return False
    predicate = getattr(run, "blocks_restart", None)
    if predicate is None:
        predicate = getattr(run, "is_active", None)
    return bool(predicate and predicate())


def _release_browser_operation(run_id: str, sid: str | None = None) -> bool:
    with _sessions_lock:
        if not _browser_operation_is_current(run_id, sid):
            return False
        _browser_operation_owner.clear()
        return True


def _authorize_browser_http_run(run_id: str) -> bool:
    """Legacy non-recording HTTP calls are allowed only when no run is owned."""
    with _sessions_lock:
        if not _browser_operation_owner:
            return not run_id
        return bool(run_id and _browser_operation_owner.get("run_id") == run_id)


def _audio_state_for_accepting(accepting: dict[str, str]) -> dict[str, dict]:
    return (
        _browser_audio_state_primary
        if accepting is _browser_audio_accepting_primary
        else _browser_audio_state_secondary
    )


def _clear_browser_audio_state(
    accepting: dict[str, str], sid: str, run_id: str | None = None
):
    states = _audio_state_for_accepting(accepting)
    state = states.get(sid)
    if state is not None and (run_id is None or state.get("run_id") == run_id):
        states.pop(sid, None)
    _browser_audio_draining.discard((id(states), sid))

def _backlog_push(backlog_dict, sid, pcm):
    with _sessions_lock:
        q = backlog_dict.get(sid)
        if q is None:
            q = _deque(maxlen=_AUDIO_BACKLOG_MAX)
            backlog_dict[sid] = q
        q.append(pcm)


def _feed_or_backlog(sessions_dict, backlog_dict, sid, pcm):
    """Atomically choose live delivery or backlog for one audio frame."""
    key = (id(backlog_dict), sid)
    with _sessions_lock:
        session = sessions_dict.get(sid)
        if session is None or key in _backlog_draining:
            q = backlog_dict.get(sid)
            if q is None:
                q = _deque(maxlen=_AUDIO_BACKLOG_MAX)
                backlog_dict[sid] = q
            q.append(pcm)
            return
    _feed_one(session, pcm)

def _feed_one(session, pcm):
    """喂一帧音频。session 已统一为 ASRStreamSession 对象，
    协议差异（base64/pending buffer/二进制帧）封装在 Provider 内部。"""
    with _sessions_lock:
        send_lock = getattr(session, "_onetalk_send_lock", None)
        if send_lock is None:
            send_lock = threading.Lock()
            setattr(session, "_onetalk_send_lock", send_lock)
    with send_lock:
        session.send_audio(pcm)

def _drain_backlog(backlog_dict, sid, session):
    """Drain queued frames while later frames continue queueing in order."""
    key = (id(backlog_dict), sid)
    with _sessions_lock:
        _backlog_draining.add(key)
    n = 0
    try:
        while True:
            with _sessions_lock:
                q = backlog_dict.get(sid)
                if not q:
                    backlog_dict.pop(sid, None)
                    _backlog_draining.discard(key)
                    break
                pcm = q.popleft()
            _feed_one(session, pcm)
            n += 1
    except Exception:
        with _sessions_lock:
            _backlog_draining.discard(key)
        raise
    if n:
        print(f"[ASR] backlog drained: {n} frames for {sid}")

# 文字浮层实时推送 hook（由 main.py 设置，text_overlay 模式下接收 ASR 流）
_text_overlay_hook = [None]   # _text_overlay_hook[0](text, is_final)

class SocketIOEventBridge:
    """ASREventSink 的唯一实现：SocketIO emit + 浮层/快捷键 hook 的唯一出口。

    取代原 4 个回调类（RealtimeCallback/RealtimeCallbackSecondary/
    Qwen3Callback/Qwen3CallbackSecondary）中重复的 emit/hook 逻辑；
    协议解析与日志留在 asr_providers 各 session 内部。
    通道差异（原代码逐条核对）：
    - completed 只有主通道 emit（副通道 Recognition 的 on_complete 原本就不 emit）
    - closed 只有副通道 emit（secondary_status:closed）
    - 浮层 hook 只挂副通道（secondary 出字快，驱动跑马灯/文字浮层）
    - 快捷键 hook 两通道都挂，带 is_secondary 参数；均以 text 非空为前提
    """

    def __init__(self, sid, channel, *, text_hook=None, active_predicate=None,
                 event_hook=None, run_id=None, error_hook=None):
        self.sid = sid
        self.channel = channel  # "primary" | "secondary"
        self._is_primary = (channel == "primary")
        self._text_hook = text_hook
        self._active_predicate = active_predicate
        self._event_hook = event_hook
        self._run_id = run_id
        self._error_hook = error_hook
        self._error_reported = threading.Event()

    def _is_active(self):
        if self._active_predicate is None:
            return True
        try:
            return bool(self._active_predicate())
        except Exception:
            return False

    def _emit(self, event, payload):
        if self._run_id is not None:
            payload = dict(payload)
            payload["run_id"] = self._run_id
        socketio.emit(event, payload, to=self.sid)
        if self._event_hook:
            try:
                self._event_hook(event, payload)
            except Exception:
                pass

    def on_open(self):
        if not self._is_active():
            return
        if self._is_primary:
            self._emit("asr_status", {"status": "listening"})
        else:
            self._emit("secondary_status", {"status": "connected"})

    def on_partial(self, text):
        self._result(text, False)

    def on_final(self, text):
        self._result(text, True)

    def _result(self, text, is_final):
        if not self._is_active():
            return
        ev = "asr_result" if self._is_primary else "asr_result_secondary"
        self._emit(ev, {"text": text, "is_final": is_final})
        if not self._is_primary and _text_overlay_hook[0] and text:
            try:
                _text_overlay_hook[0](text, is_final)
            except Exception:
                pass
        # Desktop sessions inject a run-scoped hook. Browser sessions have no
        # Python collector, so concurrent clients cannot leak text across SIDs.
        if self._text_hook and text:
            try:
                self._text_hook(text, is_final, not self._is_primary)
            except Exception:
                pass

    def on_completed(self):
        if not self._is_active():
            return
        if self._is_primary:
            self._emit("asr_status", {"status": "completed"})

    def on_error(self, message):
        if not self._is_active():
            return
        if self._error_reported.is_set():
            return
        self._error_reported.set()
        if self._is_primary:
            self._emit("asr_error", {"error": message})
        else:
            self._emit("secondary_status", {"status": "error", "msg": message})
        if self._error_hook:
            try:
                self._error_hook(message)
            except Exception:
                pass

    def on_closed(self):
        if not self._is_active():
            return
        if not self._is_primary:
            self._emit("secondary_status", {"status": "closed"})


# ───────────────── History Keywords (P1-2.1) ─────────────────

HISTORY_WINDOW_SIZE = 3  # 保留最近 N 次 LLM 输出的关键词
_history_keywords_window = []  # list of list[str], 每个元素是一次输出提取的关键词
_history_keywords_lock = __import__("threading").Lock()


STOPWORDS_FILE = RESOURCE_DIR / "stopwords.txt"

def _load_stopwords() -> set:
    """从 stopwords.txt 加载停用词（# 注释，空行忽略）"""
    words = set()
    if STOPWORDS_FILE.exists():
        for line in STOPWORDS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                words.add(line)
    return words

_STOPWORDS = _load_stopwords()

# jieba 词性过滤：保留名词(n*)、动词(v*)、英文(eng)、人名(nr)、地名(ns)、机构(nt)
_KEEP_POS = {'n', 'nr', 'ns', 'nt', 'nz', 'ng', 'v', 'vn', 'vd', 'vg', 'eng', 'an', 'i', 'l'}

# 用户画像专用词性过滤：仅名词类，过滤通用动词副词
_PROFILE_KEEP_POS = {'n', 'nr', 'ns', 'nt', 'nz', 'ng', 'vn', 'eng', 'an'}

# Slot 4 专用词性白名单：比通用版严格，不含副词/虚词/惯用语，保留名词类+动词+英文
_SLOT4_KEEP_POS = {'n', 'nr', 'ns', 'nt', 'nz', 'ng', 'v', 'vn', 'eng'}
_COMMON_EN_STOPS = {'the', 'and', 'for', 'not', 'but', 'you', 'all', 'can', 'had',
                    'her', 'was', 'one', 'our', 'out', 'are', 'has', 'have', 'this',
                    'that', 'with', 'from', 'will', 'been', 'they', 'some'}


def extract_keywords(text: str, top_n: int = 5) -> list:
    """从文本中提取关键词（jieba 分词 + 词性过滤）"""
    if not text:
        return []
    import jieba.posseg as pseg
    words = Counter()
    for word, flag in pseg.cut(text):
        word = word.strip()
        if len(word) < 2:
            continue
        if word in _STOPWORDS:
            continue
        if flag[:1] not in {p[:1] for p in _KEEP_POS} and flag not in _KEEP_POS:
            continue
        words[word] += 1
    # 英文补充：连续字母 ≥ 2
    for m in re.findall(r'[A-Za-z][A-Za-z0-9]{1,}', text):
        if m.lower() not in {'the', 'and', 'for', 'not', 'but', 'you', 'all', 'can', 'had', 'her', 'was', 'one', 'our', 'out'}:
            words[m] += 1
    return [w for w, _ in words.most_common(top_n)]


def extract_profile_keywords(text: str, top_n: int = 5) -> list:
    """专用于用户画像的关键词提取——仅保留名词性词汇，过滤通用动词/副词"""
    if not text:
        return []
    import jieba.posseg as pseg
    words = Counter()
    for word, flag in pseg.cut(text):
        word = word.strip()
        if len(word) < 2:
            continue
        if word in _STOPWORDS:
            continue
        if flag not in _PROFILE_KEEP_POS and flag[:1] not in {p[:1] for p in _PROFILE_KEEP_POS}:
            continue
        words[word] += 1
    # 英文补充
    for m in re.findall(r'[A-Za-z][A-Za-z0-9]{1,}', text):
        if m.lower() not in _COMMON_EN_STOPS:
            words[m] += 1
    return [w for w, _ in words.most_common(top_n)]


_KEYWORDS_TAG_RE = re.compile(r'\[Keywords:\s*(.+?)\]\s*$')


def _extract_llm_keywords(raw_response: str) -> tuple:
    """从 LLM 响应中解析 [Keywords: ...] 标记。
    返回 (clean_text, keywords_list)。
    如果未找到标记，keywords_list 为 None（由调用方决定 fallback）。
    """
    m = _KEYWORDS_TAG_RE.search(raw_response)
    if m:
        clean = raw_response[:m.start()].rstrip()
        clean_lower = clean.lower()
        kws = [w.strip() for w in m.group(1).split(",") if w.strip()]
        kws = [w for w in kws if w.lower() in clean_lower]
        return clean, kws if kws else None
    return raw_response, None


def update_history_keywords(refined_text: str, llm_keywords: list = None):
    """LLM 输出后调用，提取关键词加入滑动窗口。
    优先使用 llm_keywords（LLM 自提取），为 None 时 fallback 到 jieba。
    """
    kws = llm_keywords if llm_keywords is not None else extract_keywords(refined_text)
    if kws:
        with _history_keywords_lock:
            _history_keywords_window.append(kws)
            while len(_history_keywords_window) > HISTORY_WINDOW_SIZE:
                _history_keywords_window.pop(0)


def get_history_keywords() -> list:
    """获取去重后的历史关键词列表"""
    seen = set()
    result = []
    with _history_keywords_lock:
        window_snapshot = list(_history_keywords_window)
    # 从最近到最远
    for kws in reversed(window_snapshot):
        for kw in kws:
            if kw not in seen:
                seen.add(kw)
                result.append(kw)
    return result


def reset_history_keywords():
    with _history_keywords_lock:
        _history_keywords_window.clear()


# ───────────────── Industry Terms (P1-2.3) ─────────────────

INDUSTRY_TERMS_FILE = RESOURCE_DIR / "industry_terms.json"
_industry_data = None  # lazy load cache
_term_to_tags = None   # term → set of (industry, sub_tag) 的反向索引

# ── 运行时权重校正 ──
# 泛词（跨行业通用，降权 0.3）
_WEAK_TERMS = frozenset([
    "文档", "版本", "项目", "排期", "交付", "设计", "合规", "审计", "方案",
    "平台", "跟进", "对齐", "同步", "推进", "会议", "需求", "模板", "协作",
    "流程", "验收", "优化", "上线", "复盘", "迭代", "资源", "权限", "导出",
    "归档", "报表", "测试", "部署", "接口", "集成", "配置",
])
# 强证据词（高区分度，升权 3.0）
_STRONG_TERMS = frozenset([
    # IT/互联网 — 版本控制
    "Git", "git", "commit", "push", "pull", "merge", "rebase", "branch",
    "Docker", "Kubernetes", "K8s", "CI/CD", "Jenkins", "GitHub", "GitLab",
    # 编程语言与框架
    "React", "Vue", "Angular", "Node.js", "Django", "Flask", "FastAPI",
    "Spring Boot", "Flutter", "SwiftUI", "Electron",
    "Python", "Java", "JavaScript", "TypeScript", "Go", "Rust", "Swift", "Kotlin",
    # 数据库
    "MySQL", "PostgreSQL", "MongoDB", "Redis", "Elasticsearch", "Kafka",
    "GraphQL", "gRPC", "RESTful", "WebSocket", "OAuth", "JWT",
    # 前端工具链
    "Webpack", "Vite", "Tailwind", "npm", "yarn", "pnpm",
    # AI 术语
    "RAG", "LLM", "GPT", "BERT", "Transformer", "LangChain", "LangGraph",
    "LlamaIndex", "LoRA", "QLoRA", "RLHF", "DPO", "GRPO", "SFT",
    "MCP", "A2A", "agentic", "AI Agent", "function calling", "tool calling",
    "vLLM", "Ollama", "llama.cpp", "Dify", "Coze", "FastGPT",
    "Stable Diffusion", "Midjourney", "DALL-E", "ComfyUI", "ControlNet",
    "Vibe Coding", "vibe coding",
    # AI 公司与产品
    "OpenAI", "Anthropic", "xAI", "Mistral", "Cohere", "Perplexity",
    "ChatGPT", "GPT-4", "GPT-4o", "Claude", "Claude Sonnet", "Claude Opus",
    "Gemini", "Grok", "Llama", "Mixtral", "Command R",
    "DeepSeek", "DeepSeek V3", "DeepSeek R1", "Qwen", "Qwen3",
    "Kimi", "ChatGLM", "GLM", "Doubao", "豆包",
    "文心一言", "ERNIE", "通义千问", "讯飞星火",
    "Sora", "Kling", "可灵", "Runway", "Pika", "HeyGen", "ElevenLabs",
    "Udio", "Suno", "OpenClaw", "Manus",
    # 开发工具与 AI 编程
    "Cursor", "Windsurf", "Copilot", "GitHub Copilot", "Codeium", "Tabnine",
    "Amazon Q", "Cline", "Aider", "Continue", "Supermaven", "Trae", "通义灵码",
    "Typeless",
    # 开发者平台
    "Vercel", "Netlify", "Supabase", "Firebase", "PlanetScale", "Neon",
    "Cloudflare", "Cloudflare Workers", "Replit", "v0", "Bolt", "Lovable",
    "HuggingFace", "Hugging Face", "Kaggle", "Colab",
    "Harness", "ArgoCD", "Datadog", "Grafana", "Sentry",
    "VS Code", "IntelliJ", "Xcode",
    "AWS", "Azure", "GCP", "Terraform", "Nginx", "Lambda",
    "Figma", "Sketch", "Axure", "Jira", "Notion", "Linear",
    # 金融
    "核保", "再保险", "精算", "市盈率", "市净率", "北向资金",
    "资本充足率", "存款准备金", "赔付率",
    # 医学
    "辨证施治", "药代动力学", "鉴别诊断", "配伍禁忌",
    # 法律
    "诉讼时效", "缔约过失", "善意取得", "无效宣告",
    # 电商
    "GMV", "SKU", "SPU", "ARPU", "LTV", "Shopify", "SEO", "SEM",
    # 媒体/营销
    "CPM", "CPC", "CPA", "CTR", "CVR", "DSP", "DMP", "KOL", "KOC",
    "ROAS", "RTB",
])

_WEIGHT_DEFAULT = 1.0
_WEIGHT_WEAK = 0.3
_WEIGHT_STRONG = 3.0


def _get_term_weight(term: str) -> float:
    """根据泛词/强证据词表返回权重"""
    if term in _STRONG_TERMS:
        return _WEIGHT_STRONG
    if term in _WEAK_TERMS:
        return _WEIGHT_WEAK
    return _WEIGHT_DEFAULT


def _load_industry_data():
    global _industry_data, _term_to_tags
    if _industry_data is not None:
        return
    _industry_data = []
    _term_to_tags = {}
    if INDUSTRY_TERMS_FILE.exists():
        with open(INDUSTRY_TERMS_FILE, "r", encoding="utf-8") as f:
            _industry_data = json.load(f)
    for pack in _industry_data:
        industry = pack["industry"]
        for tag, terms in pack.get("sub_tags", {}).items():
            for term in terms:
                _term_to_tags.setdefault(term, set()).add((industry, tag))


def match_industry_terms(keywords: list, max_terms: int = 30) -> list:
    """根据关键词匹配行业子标签，返回命中标签下的术语（去重，上限 max_terms）。
    使用加权命中排序，泛词降权、强证据词升权。"""
    _load_industry_data()
    if not keywords or not _term_to_tags:
        return []
    # 加权统计每个子标签的得分
    tag_scores = Counter()
    for kw in keywords:
        if kw in _term_to_tags:
            w = _get_term_weight(kw)
            for key in _term_to_tags[kw]:
                tag_scores[key] += w
    if not tag_scores:
        return []
    # 按加权得分排序，取 top 标签直到词数达到上限
    result = []
    seen = set()
    for (industry, tag), _score in tag_scores.most_common():
        for pack in _industry_data:
            if pack["industry"] == industry:
                for term in pack["sub_tags"].get(tag, []):
                    if term not in seen:
                        seen.add(term)
                        result.append(term)
        if len(result) >= max_terms:
            break
    return result[:max_terms]


# ───────────────── User Profile (P1-2.4) ─────────────────

_profile_lock = threading.Lock()

_OLD_PROFILE_FILE = RESOURCE_DIR / "user_profile.json"  # 仅兼容早期开发数据
USER_PROFILE_FILE = APP_CONFIG_DIR / "user_profile.json"
# 自动迁移：旧路径有数据而新路径没有时，拷贝过来
if _OLD_PROFILE_FILE.exists() and not USER_PROFILE_FILE.exists():
    import shutil
    shutil.copy2(_OLD_PROFILE_FILE, USER_PROFILE_FILE)
    print(f"[Profile] migrated {_OLD_PROFILE_FILE} → {USER_PROFILE_FILE}", flush=True)
PROFILE_MAX_FREQUENT_WORDS = 200   # freq_map 最大容量
PROFILE_DECAY_FACTOR = 0.95        # 每日衰减系数
PROFILE_MIN_COUNT = 3              # 至少出现 N 次才进入 prompt
PROFILE_TOP_N = 10                 # prompt 中最多注入 N 个核心术语


_DEFAULT_PROFILE = {
    "industry_scores": {},
    "frequent_words": [],          # 旧版 LRU list（保留做兼容/备份）
    "frequent_words_map": {},      # 新版频率统计 {word: count}
    "correction_patterns": {},
    "language_style": {"total_chars": 0, "total_sentences": 0, "oral_words": 0, "total_words": 0, "samples": 0},
    "topic_tags": {},
    "asr_error_chars": {},
    "last_decay_date": None,
}

# 口语化语气词/填充词
_ORAL_MARKERS = {"嗯", "啊", "呢", "吧", "哦", "哈", "呀", "嘛", "哎", "诶", "唉",
                 "那个", "就是", "然后", "反正", "其实", "对吧", "怎么说", "你知道"}

# 话题关键词 → 标签映射（从 topic_keywords.json 加载）
TOPIC_KEYWORDS_FILE = RESOURCE_DIR / "topic_keywords.json"

def _load_topic_keywords() -> dict:
    if TOPIC_KEYWORDS_FILE.exists():
        with open(TOPIC_KEYWORDS_FILE, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return {tag: set(words) for tag, words in raw.items()}
    return {}

_TOPIC_KEYWORDS = _load_topic_keywords()


def load_user_profile() -> dict:
    if USER_PROFILE_FILE.exists():
        with open(USER_PROFILE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        # 兼容旧版画像，补齐新字段
        for k, v in _DEFAULT_PROFILE.items():
            if k not in data:
                data[k] = v if not isinstance(v, dict) else dict(v)
        return data
    return copy.deepcopy(_DEFAULT_PROFILE)


def save_user_profile(profile: dict):
    with open(USER_PROFILE_FILE, "w", encoding="utf-8") as f:
        json.dump(profile, f, ensure_ascii=False, indent=2)


def _apply_daily_decay(profile: dict):
    """每天首次调用时对所有画像维度做衰减（统一生命周期管理）"""
    today = time.strftime("%Y-%m-%d")
    if profile.get("last_decay_date") == today:
        return
    # 行业分数衰减
    scores = profile.get("industry_scores", {})
    if scores:
        for k in list(scores.keys()):
            scores[k] *= PROFILE_DECAY_FACTOR
            if scores[k] < 0.01:
                del scores[k]
        total = sum(scores.values())
        if total > 0:
            for k in scores:
                scores[k] = round(scores[k] / total, 4)
    # 词频衰减（新版 freq_map）
    freq_map = profile.get("frequent_words_map", {})
    if freq_map:
        for k in list(freq_map.keys()):
            freq_map[k] *= PROFILE_DECAY_FACTOR
            if freq_map[k] < 0.5:
                del freq_map[k]
    # topic_tags 衰减
    topic_tags = profile.get("topic_tags", {})
    if topic_tags:
        for k in list(topic_tags.keys()):
            topic_tags[k] *= PROFILE_DECAY_FACTOR
            if topic_tags[k] < 0.5:
                del topic_tags[k]
    # correction_patterns 衰减
    patterns = profile.get("correction_patterns", {})
    if patterns:
        for k in list(patterns.keys()):
            patterns[k] *= PROFILE_DECAY_FACTOR
            if patterns[k] < 0.5:
                del patterns[k]
    # asr_error_chars 衰减
    errors = profile.get("asr_error_chars", {})
    if errors:
        for k in list(errors.keys()):
            errors[k] *= PROFILE_DECAY_FACTOR
            if errors[k] < 0.5:
                del errors[k]
    profile["last_decay_date"] = today


def _analyze_language_style(text: str) -> dict:
    """分析文本的语言风格特征"""
    import jieba
    sentences = re.split(r'[。！？!?\n]+', text)
    sentences = [s.strip() for s in sentences if s.strip()]
    total_chars = sum(len(s) for s in sentences)
    total_sentences = len(sentences) if sentences else 1
    # 口语化程度
    words = list(jieba.cut(text))
    oral_count = sum(1 for w in words if w in _ORAL_MARKERS)
    return {
        "chars": total_chars,
        "sentences": total_sentences,
        "oral_words": oral_count,
        "total_words": len(words),
    }


def _detect_topics(keywords: list) -> list:
    """根据关键词检测话题标签"""
    hits = Counter()
    kw_lower = {kw.lower() for kw in keywords}
    for tag, tag_words in _TOPIC_KEYWORDS.items():
        for tw in tag_words:
            if tw.lower() in kw_lower or tw in kw_lower:
                hits[tag] += 1
    return [tag for tag, _ in hits.most_common(2)] if hits else []


def _migrate_lru_to_map(profile: dict):
    """将旧版 LRU list 迁移为频率 map（首次加载时自动执行）。
    策略：所有迁移词给予 PROFILE_MIN_COUNT - 1 的初始值（刚好不够门槛），
    只有再次出现的词才能进入 prompt。同时做名词 POS 过滤。"""
    if profile.get("frequent_words_map"):
        return  # 已迁移
    old_list = profile.get("frequent_words", [])
    if not old_list:
        return
    import jieba.posseg as pseg
    freq_map = {}
    init_count = max(1.0, PROFILE_MIN_COUNT - 1)  # 默认 2.0
    for w in old_list:
        # 做一次 POS 检查，只保留名词性词汇
        if len(w) < 2:
            continue
        # 英文直接保留
        if w.isascii() and w.isalpha():
            freq_map[w] = init_count
            continue
        # 中文做 POS 校验
        pairs = list(pseg.cut(w))
        if pairs and pairs[0].flag in _PROFILE_KEEP_POS:
            freq_map[w] = init_count
    profile["frequent_words_map"] = freq_map
    print(f"[Profile] migrated {len(old_list)} LRU words → {len(freq_map)} qualified in freq_map (init={init_count})", flush=True)


def update_user_profile(refined_text: str):
    """每次 LLM 处理后更新用户画像（全维度）"""
    # 先在锁外做计算密集的提取
    keywords = extract_keywords(refined_text, top_n=5)
    profile_kw = extract_profile_keywords(refined_text, top_n=5)
    if not keywords and not profile_kw:
        return
    style = _analyze_language_style(refined_text)

    with _profile_lock:
        profile = load_user_profile()
        _migrate_lru_to_map(profile)
        _apply_daily_decay(profile)

        # 1. 更新行业分数（加权：泛词 0.3x / 默认 1.0x / 强证据 3.0x）
        if keywords:
            _load_industry_data()
            if _term_to_tags:
                industry_hits = Counter()
                for kw in keywords:
                    if kw in _term_to_tags:
                        w = _get_term_weight(kw)
                        for (industry, _tag) in _term_to_tags[kw]:
                            industry_hits[industry] += w
                if industry_hits:
                    scores = profile.setdefault("industry_scores", {})
                    for ind, weighted in industry_hits.items():
                        scores[ind] = scores.get(ind, 0) + weighted * 0.1
                    total = sum(scores.values())
                    if total > 0:
                        for k in scores:
                            scores[k] = round(scores[k] / total, 4)

        # 2. 更新核心术语（频率累加，取代旧版 LRU）
        if profile_kw:
            freq_map = profile.setdefault("frequent_words_map", {})
            for kw in profile_kw:
                freq_map[kw] = freq_map.get(kw, 0) + 1
            # 限制字典大小（保留 top N）
            if len(freq_map) > PROFILE_MAX_FREQUENT_WORDS:
                top_items = sorted(freq_map.items(), key=lambda x: x[1], reverse=True)[:PROFILE_MAX_FREQUENT_WORDS]
                profile["frequent_words_map"] = dict(top_items)

        # 3. 语言风格（运行平均）
        ls = profile.setdefault("language_style", dict(_DEFAULT_PROFILE["language_style"]))
        ls["total_chars"] = ls.get("total_chars", 0) + style["chars"]
        ls["total_sentences"] = ls.get("total_sentences", 0) + style["sentences"]
        ls["oral_words"] = ls.get("oral_words", 0) + style["oral_words"]
        ls["total_words"] = ls.get("total_words", 0) + style["total_words"]
        ls["samples"] = ls.get("samples", 0) + 1

        # 4. 话题标签
        if keywords:
            topics = _detect_topics(keywords)
            tag_scores = profile.setdefault("topic_tags", {})
            for t in topics:
                tag_scores[t] = tag_scores.get(t, 0) + 1

        save_user_profile(profile)


def record_correction_pattern(from_word: str, to_word: str):
    """记录纠错模式 + ASR 易错字统计"""
    if not from_word or not to_word:
        return
    with _profile_lock:
        profile = load_user_profile()
        patterns = profile.setdefault("correction_patterns", {})
        key = f"{from_word}→{to_word}"
        patterns[key] = patterns.get(key, 0) + 1
        # 统计 ASR 易错字：from 中与 to 不同的字
        error_chars = profile.setdefault("asr_error_chars", {})
        for i, ch in enumerate(from_word):
            if i < len(to_word) and ch != to_word[i] and '\u4e00' <= ch <= '\u9fff':
                error_chars[ch] = error_chars.get(ch, 0) + 1
        save_user_profile(profile)


def get_profile_context() -> dict:
    """获取画像摘要，用于 Prompt 注入"""
    with _profile_lock:
        profile = load_user_profile()
        _migrate_lru_to_map(profile)
        _apply_daily_decay(profile)
        save_user_profile(profile)

    # 1. top-2 行业
    scores = profile.get("industry_scores", {})
    top_industries = sorted(scores.items(), key=lambda x: x[1], reverse=True)[:2]
    top_industries = [(ind, round(s, 2)) for ind, s in top_industries if s >= 0.05]

    # 2. 核心术语（从 freq_map 提取，≥ PROFILE_MIN_COUNT 门槛，过滤泛词）
    freq_map = profile.get("frequent_words_map", {})
    qualified = [(w, c) for w, c in freq_map.items() if c >= PROFILE_MIN_COUNT and w not in _WEAK_TERMS]
    qualified.sort(key=lambda x: x[1], reverse=True)
    top_words = [w for w, _ in qualified[:PROFILE_TOP_N]]

    # 3. 纠错模式（≥2 门槛，避免偶发噪音）
    patterns = profile.get("correction_patterns", {})
    frequent_corrections = sorted(patterns.items(), key=lambda x: x[1], reverse=True)[:5]
    frequent_corrections = [k for k, v in frequent_corrections if v >= 2]

    # 4. 语言风格摘要
    ls = profile.get("language_style", {})
    style_desc = None
    if ls.get("samples", 0) >= 2:
        avg_sent_len = ls["total_chars"] / max(ls["total_sentences"], 1)
        oral_ratio = ls["oral_words"] / max(ls["total_words"], 1)
        # 描述
        length_tag = "长句型" if avg_sent_len > 25 else ("短句型" if avg_sent_len < 12 else "中等句长")
        oral_tag = "口语化" if oral_ratio > 0.08 else ("书面化" if oral_ratio < 0.02 else "半口语")
        style_desc = f"{length_tag}，{oral_tag}（平均句长{avg_sent_len:.0f}字，语气词占比{oral_ratio*100:.0f}%）"

    # 5. 话题标签 top-3（≥2 门槛）
    topic_tags = profile.get("topic_tags", {})
    top_topics = sorted(topic_tags.items(), key=lambda x: x[1], reverse=True)[:3]
    top_topics = [t for t, c in top_topics if c >= 2]

    # 6. ASR 易错字 top-5（≥2 门槛）
    error_chars = profile.get("asr_error_chars", {})
    top_errors = sorted(error_chars.items(), key=lambda x: x[1], reverse=True)[:5]
    top_errors = [f"'{ch}'({cnt}次)" for ch, cnt in top_errors if cnt >= 2]

    return {
        "top_industries": top_industries,
        "top_words": top_words,
        "frequent_corrections": frequent_corrections,
        "style_desc": style_desc,
        "top_topics": top_topics,
        "top_errors": top_errors,
    }


# ───────────────── Hotwords Config ─────────────────

COMMON_HOTWORDS_FILE = RESOURCE_DIR / "common_hotwords.json"
_OLD_USER_HOTWORDS_FILE = RESOURCE_DIR / "user_hotwords.json"
USER_HOTWORDS_FILE = APP_CONFIG_DIR / "user_hotwords.json"
_hotwords_lock = threading.RLock()
# 自动迁移：旧路径有数据而新路径没有时，拷贝过来
if _OLD_USER_HOTWORDS_FILE.exists() and not USER_HOTWORDS_FILE.exists():
    import shutil
    shutil.copy2(_OLD_USER_HOTWORDS_FILE, USER_HOTWORDS_FILE)
    print(f"[Hotwords] migrated {_OLD_USER_HOTWORDS_FILE} → {USER_HOTWORDS_FILE}", flush=True)


def load_common_hotwords() -> list:
    if COMMON_HOTWORDS_FILE.exists():
        with open(COMMON_HOTWORDS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return []


def load_user_hotwords() -> dict:
    default = {"boost_terms": [], "corrections": []}
    with _hotwords_lock:
        if USER_HOTWORDS_FILE.exists():
            with open(USER_HOTWORDS_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                default.update(data)
    return default


def save_user_hotwords(data: dict):
    with _hotwords_lock:
        old_terms = load_user_hotwords().get("boost_terms", [])
        _atomic_write_json(USER_HOTWORDS_FILE, data)
        _sync_jieba_user_dict(data.get("boost_terms", []), old_terms)


def _sync_jieba_user_dict(new_terms: list, old_terms: list):
    """同步 boost_terms 到 jieba 内存词典（增量 add/del）"""
    import jieba
    new_set = set(new_terms)
    old_set = set(old_terms)
    for w in old_set - new_set:
        jieba.del_word(w)
    for w in new_set - old_set:
        if len(w) >= 2:
            jieba.add_word(w, freq=10000, tag='n')


def _get_industry_english_terms(max_terms: int = 500) -> list:
    """从用户画像 top 行业中提取英文术语，用于 ASR 热词增强。
    只提取纯英文/英文+数字的词（如 Git, Docker, K8s），中文术语不加。"""
    _load_industry_data()
    if not _industry_data:
        return []
    profile = load_user_profile()
    scores = profile.get("industry_scores", {})
    if not scores:
        return []
    # 取置信度 >= 0.05 的 top-2 行业
    top = sorted(scores.items(), key=lambda x: x[1], reverse=True)[:2]
    top_industries = [ind for ind, s in top if s >= 0.05]
    if not top_industries:
        return []
    eng_pat = re.compile(r'^[A-Za-z][A-Za-z0-9\.\-\+/ ]*[A-Za-z0-9]$')
    terms = []
    seen = set()
    for pack in _industry_data:
        if pack["industry"] in top_industries:
            for _tag, tag_terms in pack.get("sub_tags", {}).items():
                for t in tag_terms:
                    if eng_pat.match(t) and t.lower() not in seen:
                        seen.add(t.lower())
                        terms.append(t)
    return terms[:max_terms]


def build_asr_hotword_string() -> str:
    """Build hotword string for ASR: common + user boost + user correction targets + industry English terms.
    User terms get highest weight (10); industry English terms get high weight (8);
    system common words get moderate weight (5).
    """
    parts = []
    common = set(load_common_hotwords())
    user = load_user_hotwords()
    user_words = set(user.get("boost_terms", []))
    for c in user.get("corrections", []):
        if c.get("to"):
            user_words.add(c["to"])
    user_words.discard("")
    common.discard("")
    # User terms: highest weight (novel proper nouns need strongest boost)
    for w in user_words:
        parts.append(f"{w}:10")
    # Industry English terms: high weight (auto-inferred from profile)
    # 多词术语（如 "Vibe Coding"）拆成单词分别注入，避免热词空格解析问题
    industry_eng = _get_industry_english_terms()
    industry_set = set()
    for w in industry_eng:
        for sub in w.split():
            if len(sub) >= 2 and sub not in user_words and sub not in common and sub not in industry_set:
                industry_set.add(sub)
                parts.append(f"{sub}:8")
    # System terms: moderate weight (common disambiguation)
    for w in common - user_words - industry_set:
        parts.append(f"{w}:5")
    return " ".join(parts)


# ───────────────── ASR Config ─────────────────

_OLD_ASR_CONFIG_FILE = RESOURCE_DIR / "asr_config.json"
ASR_CONFIG_FILE = APP_CONFIG_DIR / "asr_config.json"
# 自动迁移
if _OLD_ASR_CONFIG_FILE.exists() and not ASR_CONFIG_FILE.exists():
    import shutil
    shutil.copy2(_OLD_ASR_CONFIG_FILE, ASR_CONFIG_FILE)
    print(f"[ASR] migrated {_OLD_ASR_CONFIG_FILE} → {ASR_CONFIG_FILE}", flush=True)

ASR_DEFAULT_CONFIG = {
    "api_key": os.getenv("DASHSCOPE_API_KEY", ""),
}


# ── 配置文件写入安全 ──────────────────────────────────────
# _CONFIG_IO_LOCK 串行化 config.json 的读-合并-写，防止并发保存互相丢字段。
# _atomic_write_json 用临时文件 + os.replace 落盘：write_text 会先截断再写，
# 并发读方若落在截断窗口内会把半截文件解析成空配置，进而被 _load_app_config
# 的迁移逻辑当成"未迁移"把默认值持久化，洗掉整个 config.json。
_CONFIG_IO_LOCK = threading.RLock()


def _atomic_write_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(obj, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())

        deadline = time.monotonic() + 2.0
        while True:
            try:
                os.replace(tmp, path)
                break
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
    finally:
        tmp.unlink(missing_ok=True)


def load_asr_config() -> dict:
    """【已废弃·M2.1】运行时不再读写 asr_config.json——其 api_key 已在配置迁移时
    并入 config.json asr 节；文件本身保留在磁盘（旧版正式包仍读它）。M6 整体删除。"""
    cfg = dict(ASR_DEFAULT_CONFIG)
    if ASR_CONFIG_FILE.exists():
        with open(ASR_CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def save_asr_config(cfg: dict):
    _atomic_write_json(ASR_CONFIG_FILE, cfg)


def get_asr_api_key() -> str:
    """【过渡 shim】获取阿里 ASR API Key。M2.1 起读取入口统一为
    config.json 的 asr 节（asr_config.json 的值已在迁移时并入，该文件不再读写）。"""
    return get_provider_credentials("aliyun").get("api_key", "")


# ───────────────── LLM Config ─────────────────

_OLD_LLM_CONFIG_FILE = RESOURCE_DIR / "llm_config.json"
LLM_CONFIG_FILE = APP_CONFIG_DIR / "llm_config.json"
# 自动迁移
if _OLD_LLM_CONFIG_FILE.exists() and not LLM_CONFIG_FILE.exists():
    import shutil
    shutil.copy2(_OLD_LLM_CONFIG_FILE, LLM_CONFIG_FILE)
    print(f"[LLM] migrated {_OLD_LLM_CONFIG_FILE} → {LLM_CONFIG_FILE}", flush=True)

LLM_DEFAULT_CONFIG = {
    "api_key": os.getenv("DASHSCOPE_API_KEY", ""),
    "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "model_provider": "qwen",
    "model_name": "deepseek-v3",
    "temperature": None,
    "top_p": 0.9,
    "max_tokens": None,
    "system_prompt": "",
    "low_volume_prompt": "注意：本段语音录入时音量较低，ASR 可能存在漏字或同音字错误，请优先根据上下文语义推断正确用词，而非逐字照搬。",
    "dual_pass_prompt": "你有两个 ASR 通道的转写结果。请通过交叉比对，输出一份最准确、最自然的最终文稿。\n- 通道 A ({{模型A}}): \"{{结果A}}\"\n- 通道 B ({{模型B}}): \"{{结果B}}\"\n取长补短，语义校对，仅输出 Merge 后的最终结果。",
    "bilingual_prompt": "中英混读修正：如果转写文本中出现读音接近英文但被错误转为中文的词汇（如“蓬普特”→“Prompt”、“爱屁爱”→“API”、“微车”→“WeChat”、“盖特”→“GET”），请根据上下文语义将其还原为正确的英文单词。保留用户原本就想说中文的部分。",
    "semantic_coherence_prompt": "",
}


def load_llm_config() -> dict:
    cfg = dict(LLM_DEFAULT_CONFIG)
    if LLM_CONFIG_FILE.exists():
        with open(LLM_CONFIG_FILE, "r", encoding="utf-8") as f:
            cfg.update(json.load(f))
    return cfg


def save_llm_config(cfg: dict):
    _atomic_write_json(LLM_CONFIG_FILE, cfg)


# ───────────────── Routes ─────────────────

@app.route("/")
def index_lite():
    return render_template("index_lite.html")


@app.route("/mini")
def mini_float():
    return render_template("mini_float.html")


@app.post("/api/acceptance/quit")
def acceptance_quit():
    """Test-only clean shutdown hook; unavailable in normal customer runs."""
    if os.environ.get("ONETALK_ACCEPTANCE") != "1":
        return jsonify({"error": "not found"}), 404
    api = _desktop_api[0]
    if api is None:
        return jsonify({"error": "desktop API unavailable"}), 503
    api.quit_app()
    return jsonify({"ok": True})


def _acceptance_enabled() -> bool:
    return (
        os.environ.get("ONETALK_ACCEPTANCE") == "1"
        and os.environ.get("ONETALK_ACCEPTANCE_FAKE_SERVICES") == "1"
    )


@app.post("/api/acceptance/recording/start")
def acceptance_recording_start():
    if not _acceptance_enabled():
        return jsonify({"error": "not found"}), 404
    api = _desktop_api[0]
    if api is None:
        return jsonify({"ok": False, "error": "desktop API unavailable"}), 503
    from onetalk.diagnostics.acceptance_provider import reset_acceptance_metrics

    reset_acceptance_metrics()
    return jsonify(api.desktop_start_recording("acceptance"))


@app.post("/api/acceptance/recording/stop")
def acceptance_recording_stop():
    if not _acceptance_enabled():
        return jsonify({"error": "not found"}), 404
    api = _desktop_api[0]
    if api is None:
        return jsonify({"ok": False, "error": "desktop API unavailable"}), 503
    return jsonify(api.desktop_stop_recording("acceptance"))


@app.get("/api/acceptance/recording/status")
def acceptance_recording_status():
    if not _acceptance_enabled():
        return jsonify({"error": "not found"}), 404
    from onetalk.diagnostics.acceptance_provider import acceptance_text

    expected_raw = acceptance_text("自动化验收语音")
    expected_llm = acceptance_text("自动化验收润色结果")
    with _history_lock:
        history = _load_history()
        raw_history_match = any(item.get("rawText") == expected_raw for item in history)
        llm_history_match = any(
            item.get("rawText") == expected_raw and item.get("llmText") == expected_llm
            for item in history
        )
    try:
        clipboard_match = pyperclip.paste() == expected_llm
    except Exception:
        clipboard_match = False
    from onetalk.diagnostics.acceptance_provider import get_acceptance_metrics

    metrics = get_acceptance_metrics()
    primary_metrics = metrics.get("primary", {})
    pcm_received = int(primary_metrics.get("frames", 0)) > 0
    asr_final_received = bool(primary_metrics.get("final_emitted"))
    api = _desktop_api[0]
    run = getattr(api, "_recording_run", None)
    return jsonify({
        "ok": all((pcm_received, asr_final_received, raw_history_match,
                   llm_history_match, clipboard_match, run is None)),
        "pcm_received": pcm_received,
        "asr_final_received": asr_final_received,
        "raw_history_match": raw_history_match,
        "history_match": llm_history_match,
        "clipboard_match": clipboard_match,
        "idle": run is None,
        "metrics": metrics,
    })


@app.route("/voice_prompt")
def voice_prompt():
    return render_template("voice_prompt.html")


@app.route("/text_overlay")
def text_overlay_page():
    return render_template("text_overlay.html")


@app.route("/marquee_overlay")
def marquee_overlay_page():
    return render_template("marquee_overlay.html")


@app.get("/api/audio/devices")
def api_audio_devices():
    desktop_api = _desktop_api[0]
    capture = getattr(desktop_api, "_audio_capture", None)
    if capture is None:
        return jsonify({"ok": False, "devices": [], "selected": None}), 503
    try:
        return jsonify({
            "ok": True,
            "devices": capture.list_devices(),
            "selected": capture.selected_device,
        })
    except Exception as exc:
        return jsonify({"ok": False, "devices": [], "selected": None, "error": str(exc)}), 500


# ───────────────── ASR API endpoints ─────────────────

@app.route("/api/asr/get_config", methods=["GET"])
def api_asr_get_config():
    """M2.1 起数据源为 config.json asr 节（响应形状不变，M2.2 换 /api/asr/config）。"""
    try:
        key = get_asr_api_key()
        return jsonify({
            "api_key": "",
            "has_api_key": bool(key),
            "api_key_masked": _mask_value(key),
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/asr/save_config", methods=["POST"])
def api_asr_save_config():
    """M2.1 起写 config.json asr 节；同时双写旧顶层 api_key 维持旧版正式包可用。"""
    try:
        data = request.json or {}
        if "api_key" in data:
            with _CONFIG_IO_LOCK:
                cfg = _load_app_config()
                cfg["asr"]["providers"].setdefault("aliyun", {}) \
                    .setdefault("credentials", {})["api_key"] = data["api_key"]
                cfg["api_key"] = data["api_key"]   # 双写旧字段（过渡期，M6 移除）
                _atomic_write_json(APP_CONFIG_FILE, cfg)
            # 同步更新 dashscope 全局 key
            dashscope.api_key = data["api_key"] or os.getenv("DASHSCOPE_API_KEY", "")
        return jsonify({"success": True, "message": "ASR 配置保存成功"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# catalog 中列出的服务商（腾讯 M5 接入）
CATALOG_PROVIDER_IDS = ("aliyun", "tencent")


@app.route("/api/asr/catalog", methods=["GET"])
def api_asr_catalog():
    """静态目录：服务商、模型（roles/价格）、凭证/设置字段 schema、能力位。
    数据源 = provider.catalog_entry()，前后端单一事实来源（消灭前端 MODELS 硬编码）。"""
    try:
        return jsonify({"providers": [get_provider(pid).catalog_entry()
                                      for pid in CATALOG_PROVIDER_IDS]})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _mask_value(v):
    if not isinstance(v, str) or not v:
        return ""
    return v[:6] + "••••" + v[-4:] if len(v) > 10 else "••••"


def _asr_config_view():
    """GET /api/asr/config 的响应体（只回脱敏值，永不含明文凭证）。"""
    cfg = _load_app_config()
    asr = cfg.get("asr", {})
    providers_view = {}
    for pid in CATALOG_PROVIDER_IDS:
        prov = get_provider(pid)
        stored = asr.get("providers", {}).get(pid, {})
        creds = stored.get("credentials", {}) or {}
        required = [f["key"] for f in prov.credential_fields()]
        view = {
            "has_credentials": all(creds.get(k) for k in required),
            "credentials_masked": {k: _mask_value(v) for k, v in creds.items() if v},
        }
        for f in prov.settings_fields():   # 非凭证设置原样回显
            view[f["key"]] = stored.get(f["key"], "")
        providers_view[pid] = view
    return {
        "provider_primary": asr.get("provider_primary", "aliyun"),
        "model_primary": asr.get("model_primary", DEFAULT_MODEL),
        "provider_secondary": asr.get("provider_secondary", "aliyun"),
        "model_secondary": asr.get("model_secondary", DEFAULT_SECONDARY_MODEL),
        "dual_pass": cfg.get("dual_pass", True),
        "providers": providers_view,
    }


def _validate_channel_pair(payload, role):
    """通道字段原子成对校验。返回 (provider, model) 或 (None, 错误信息)。
    role: "primary" | "secondary"。"""
    pk, mk = f"provider_{role}", f"model_{role}"
    if pk not in payload and mk not in payload:
        return None, None            # 本次未更新该通道
    if pk not in payload or mk not in payload:
        return None, f"{pk}/{mk} 必须成对提交（禁止 provider/model 不一致的中间态）"
    pid, mid = payload[pk], payload[mk]
    if not _model_valid(pid, mid, role):
        return None, f"服务商 {pid} 不存在、模型 {mid} 不属于它，或不支持{'主' if role == 'primary' else '副'}通道"
    return (pid, mid), None


@app.route("/api/asr/config", methods=["GET", "POST"])
def api_asr_config():
    """双通道 + 多服务商凭证的统一配置接口（前端方案 §4.3）。

    POST 规则：局部更新；通道字段原子成对；credentials 子树深合并
    （缺省=不动、null=删除、有值=覆盖）；settings 字段按 schema 白名单；
    写盘后反向双写旧顶层字段（过渡期，旧版正式包共存）。
    """
    if request.method == "GET":
        try:
            return jsonify(_asr_config_view())
        except Exception as e:
            return jsonify({"error": str(e)}), 500

    try:
        payload = dict(request.json or {})

        pri, err = _validate_channel_pair(payload, "primary")
        if err:
            return jsonify({"success": False, "error": err}), 400
        sec, err = _validate_channel_pair(payload, "secondary")
        if err:
            return jsonify({"success": False, "error": err}), 400

        prov_updates = payload.get("providers") or {}
        if not isinstance(prov_updates, dict):
            return jsonify({"success": False, "error": "providers 必须是对象"}), 400
        for pid, upd in prov_updates.items():
            try:
                prov = get_provider(pid)
            except ValueError:
                return jsonify({"success": False, "error": f"未知服务商: {pid}"}), 400
            if not isinstance(upd, dict):
                return jsonify({"success": False, "error": f"providers.{pid} 必须是对象"}), 400
            allowed_settings = {f["key"] for f in prov.settings_fields()}
            unknown = set(upd.keys()) - allowed_settings - {"credentials"}
            if unknown:
                return jsonify({"success": False,
                                "error": f"providers.{pid} 不接受字段: {sorted(unknown)}"}), 400

        # ── 校验全部通过，开始应用（持锁：读-合并-写不可分割）──
        with _CONFIG_IO_LOCK:
            cfg = _load_app_config()
            asr = cfg["asr"]
            if pri:
                asr["provider_primary"], asr["model_primary"] = pri
            if sec:
                asr["provider_secondary"], asr["model_secondary"] = sec
            if "dual_pass" in payload:
                cfg["dual_pass"] = bool(payload["dual_pass"])
            for pid, upd in prov_updates.items():
                stored = asr.setdefault("providers", {}).setdefault(pid, {})
                creds_upd = upd.get("credentials")
                if isinstance(creds_upd, dict):
                    creds = stored.setdefault("credentials", {})
                    for k, v in creds_upd.items():   # 深合并：null=删除、有值=覆盖
                        if v is None:
                            creds.pop(k, None)
                        else:
                            creds[k] = v
                for k, v in upd.items():
                    if k != "credentials":
                        stored[k] = v

            sync_asr_into_legacy_fields(cfg)   # 过渡期双写旧字段（M6 移除）
            _atomic_write_json(APP_CONFIG_FILE, cfg)
        return jsonify({"success": True, "config": _asr_config_view()})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/asr/test_connection", methods=["POST"])
def api_asr_test_connection():
    """测试服务商连通性。新契约 {provider, model?, credentials?}；
    credentials 缺省用已存凭证（可验证"已保存的 Key 是否还有效"）。**不写盘**。
    兼容旧载荷 {api_key}（asr_settings.html M3 改造前仍在用）→ 视为 aliyun。
    """
    try:
        data = request.json or {}
        if "provider" not in data and "api_key" in data:   # 旧载荷适配（M3 后删）
            data = {"provider": "aliyun", "credentials": {"api_key": data["api_key"]}}

        pid = data.get("provider", "")
        with _asr_provider_lock:
            desktop_api = _desktop_api[0]
            desktop_run = getattr(desktop_api, "_recording_run", None)
            with _sessions_lock:
                busy = bool(
                    active_sessions
                    or active_sessions_secondary
                    or _browser_runs_primary
                    or _browser_runs_secondary
                )
            if busy or (desktop_run is not None and desktop_run.is_active()):
                return jsonify({"success": False,
                                "error": "录音进行中，请结束录音后再测试连接"}), 409

            creds = data.get("credentials") or get_provider_credentials(pid)
            try:
                prov = get_provider(pid, creds)
            except ValueError:
                return jsonify({"success": False, "error": f"未知服务商: {pid}"}), 400

            ok, msg = prov.test_connection(model=data.get("model"))
        return jsonify({"success": ok, "message" if ok else "error": msg})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ───────────────── Hotwords API endpoints ─────────────────

@app.route("/api/hotwords/get", methods=["GET"])
def api_get_hotwords():
    try:
        common = load_common_hotwords()
        user = load_user_hotwords()
        return jsonify({"common_hotwords": common, "user_hotwords": user})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _validate_corrections(corrections: list) -> list:
    """校验纠错对：冲突检测 + 容量控制。返回错误列表（空列表=通过）。"""
    errors = []
    seen_from = {}  # from -> to（检测一词多义）
    seen_pairs = set()  # (from, to)（检测重复）
    forward = {}  # from -> to（检测循环）
    hard_count = 0
    soft_count = 0

    for i, c in enumerate(corrections):
        frm, to = c.get("from", "").strip(), c.get("to", "").strip()
        ctype = c.get("type", "hard")
        if not frm or not to:
            continue

        # 重复检测
        pair = (frm, to)
        if pair in seen_pairs:
            errors.append(f'重复规则："{frm}" → "{to}"')
            continue
        seen_pairs.add(pair)

        # 一词多义检测（同一个 from 映射到不同 to）
        if frm in seen_from and seen_from[frm] != to:
            errors.append(f'一词多义冲突："{frm}" 已有规则 → "{seen_from[frm]}"，不能同时 → "{to}"')
            continue
        seen_from[frm] = to

        # 循环检测（A→B 且 B→A）
        if to in forward and forward[to] == frm:
            errors.append(f'循环纠错："{frm}" → "{to}" 与 "{to}" → "{frm}" 形成循环')
            continue
        forward[frm] = to

        # 容量统计
        if ctype == "soft":
            soft_count += 1
        else:
            hard_count += 1

    if hard_count > 500:
        errors.append(f"确定性规则（hard）超出上限：当前 {hard_count} 条，上限 500 条")
    if soft_count > 20:
        errors.append(f"语义规则（soft）超出上限：当前 {soft_count} 条，上限 20 条")

    return errors


@app.route("/api/hotwords/save", methods=["POST"])
def api_save_hotwords():
    try:
        data = request.json or {}
        corrections = data.get("corrections", [])
        if corrections:
            validation_errors = _validate_corrections(corrections)
            if validation_errors:
                return jsonify({
                    "success": False,
                    "error": "纠错规则校验失败",
                    "validation_errors": validation_errors,
                }), 400
        save_user_hotwords(data)
        return jsonify({"success": True, "message": "热词库保存成功"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/hotwords/add_corrections", methods=["POST"])
def api_add_corrections():
    """批量追加纠错对到 user_hotwords.json"""
    try:
        pairs = request.json.get("corrections", [])
        if not pairs:
            return jsonify({"success": False, "error": "无纠错对"}), 400
        with _hotwords_lock:
            hw = load_user_hotwords()
            existing_list = hw.get("corrections", [])
            existing_set = {(c["from"], c["to"]) for c in existing_list}
            # 去重：只保留新增的 pair
            new_pairs = []
            for p in pairs:
                frm, to = p.get("from", "").strip(), p.get("to", "").strip()
                ctype = p.get("type", "hard")
                if ctype not in ("hard", "soft"):
                    ctype = "hard"
                if frm and to and (frm, to) not in existing_set:
                    new_pairs.append({"from": frm, "to": to, "type": ctype})
                    existing_set.add((frm, to))
            if not new_pairs:
                return jsonify({"success": True, "added": 0})
            # 将新增 pair 与已有规则合并后统一校验
            merged = existing_list + new_pairs
            validation_errors = _validate_corrections(merged)
            if validation_errors:
                return jsonify({
                    "success": False,
                    "error": "纠错规则校验失败",
                    "validation_errors": validation_errors,
                }), 400
            hw["corrections"] = merged
            added = len(new_pairs)
            save_user_hotwords(hw)
        # 记录到用户画像纠错模式
        for p in new_pairs:
            record_correction_pattern(p["from"], p["to"])
        return jsonify({"success": True, "added": added})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


def _pinyin_similarity(a: str, b: str) -> float:
    """比较两个中文字符串的拼音相似度 (0~1)"""
    try:
        from pypinyin import pinyin, Style
        py_a = "".join(p[0] for p in pinyin(a, style=Style.NORMAL))
        py_b = "".join(p[0] for p in pinyin(b, style=Style.NORMAL))
        return difflib.SequenceMatcher(None, py_a, py_b).ratio()
    except Exception:
        return 0.0


def _extract_replacements(before: str, after: str, max_len=20, min_pinyin_sim=0.4):
    """从 before/after 文本中提取替换对（字符级 diff），附带位置信息供前端交互式扩展"""
    sm = difflib.SequenceMatcher(None, before, after)
    pairs = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "replace":
            old_seg = before[i1:i2]
            new_seg = after[j1:j2]
            if (not old_seg.strip() or not new_seg.strip()
                    or len(old_seg) > max_len or len(new_seg) > max_len):
                continue
            sim = _pinyin_similarity(old_seg, new_seg)
            pairs.append({
                "from": old_seg,
                "to": new_seg,
                "from_start": i1,
                "from_end": i2,
                "pinyin_sim": round(sim, 2),
                "recommended": sim >= min_pinyin_sim,
            })
    return pairs


@app.route("/api/diff_corrections", methods=["POST"])
def api_diff_corrections():
    """对比校对前后文本，提取疑似纠错对。
    优先使用前端追踪的选区替换（tracked_replacements），其次用 diff 检测。"""
    try:
        data = request.json
        before = data.get("before", "").strip()
        after = data.get("after", "").strip()
        tracked = data.get("tracked_replacements", [])
        if not before or not after or before == after:
            return jsonify({"pairs": []})

        pairs = []
        tracked_froms = set()

        # ① 用户显式选区替换（最高置信度，附带位置供前端扩展）
        for t in tracked:
            fr = t.get("from", "").strip()
            to = t.get("to", "").strip()
            if fr and to and fr != to:
                sim = _pinyin_similarity(fr, to)
                idx = before.find(fr)
                pairs.append({
                    "from": fr, "to": to,
                    "from_start": idx if idx >= 0 else None,
                    "from_end": (idx + len(fr)) if idx >= 0 else None,
                    "pinyin_sim": round(sim, 2),
                    "recommended": True,
                })
                tracked_froms.add(fr)

        # ② diff 检测（补充未被追踪到的修改）
        diff_pairs = _extract_replacements(before, after)
        for dp in diff_pairs:
            if any(dp["from"] in tf or tf in dp["from"] for tf in tracked_froms):
                continue
            pairs.append(dp)

        # 去重 + 去掉已存在的纠错对
        seen = set()
        unique = []
        for p in pairs:
            key = (p["from"], p["to"])
            if key not in seen:
                seen.add(key)
                unique.append(p)
        hw = load_user_hotwords()
        existing = {(c["from"], c["to"]) for c in hw.get("corrections", [])}
        unique = [p for p in unique if (p["from"], p["to"]) not in existing]
        return jsonify({"pairs": unique})
    except Exception as e:
        return jsonify({"pairs": [], "error": str(e)}), 500


@app.route("/api/pinyin_sim", methods=["POST"])
def api_pinyin_sim():
    """轻量级拼音相似度计算（供前端扩展纠错对时动态更新）"""
    data = request.json or {}
    a = data.get("a", "")
    b = data.get("b", "")
    if not a or not b:
        return jsonify({"sim": 0})
    return jsonify({"sim": round(_pinyin_similarity(a, b), 2)})


# ───────────────── LLM API endpoints ─────────────────

@app.route("/api/get_config", methods=["GET"])
def api_get_config():
    try:
        cfg = dict(load_llm_config())
        key = str(cfg.pop("api_key", "") or "")
        cfg["api_key"] = ""
        cfg["has_api_key"] = bool(key)
        cfg["api_key_masked"] = _mask_value(key)
        return jsonify(cfg)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/save_config", methods=["POST"])
def api_save_config():
    try:
        data = request.json
        cfg = load_llm_config()
        for key in ("api_key", "base_url", "model_provider", "model_name",
                    "temperature", "top_p", "max_tokens", "system_prompt",
                    "low_volume_prompt", "dual_pass_prompt",
                    "bilingual_prompt", "semantic_coherence_prompt"):
            if key in data:
                if key == "api_key" and not str(data[key] or "").strip():
                    continue
                cfg[key] = data[key]
        save_llm_config(cfg)
        return jsonify({"success": True, "message": "配置保存成功"})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ───────────────── Prompt Slot Engine ─────────────────

_DEFAULT_DUAL_PASS_PROMPT = (
    "以下是同一段语音经两个不同 ASR 模型识别的结果，可能各有错漏。\n"
    "- 通道 A ({{模型A}}): \"{{结果A}}\"\n"
    "- 通道 B ({{模型B}}): \"{{结果B}}\"\n"
    "请综合两份结果，取长补短，输出最准确的版本。"
)


def _build_prompt_slots(cfg: dict, data: dict) -> list:
    """公共 slot 构建（Slot 1-7），返回 messages 列表。"""
    slots = [
        _slot_system_prompt(cfg),
        _slot_semantic_coherence(cfg),
        _slot_user_profile(cfg, data),
        _slot_context_bundle(cfg, data),
        _slot_corrections(),
        _slot_bilingual(cfg, data),
        _slot_low_volume(cfg, data),
    ]
    return [{"role": "system", "content": c} for c in slots if c]


def build_prompt_messages(cfg: dict, data: dict, preview_mode: bool = False) -> list:
    """模块化提示词组装引擎。
    按 Priority Gradient 排布（原则在上，场景在下）：
      1. 主提示词 (system_prompt)         — 原则
      2. 语义自洽性元指令 (semantic_coherence) — 原则
      3. 用户画像 (profile)               — 稳定背景
      4. Context Bundle (剪贴板+历史+行业词)  — 动态上下文
      5. 用户纠错 soft 规则 (corrections)  — 动态规则
      6. 中英混读纠偏 (bilingual)          — 场景条件
      7. 低音量补偿 (low_volume)           — 场景条件
      8. user message (原文 / 双通道占位符或实际文本)
    preview_mode=True 时双通道不填入实际识别文字，供前端预览。
    """
    messages = _build_prompt_slots(cfg, data)
    raw_text = data.get("text", "").strip()
    dual_pass = data.get("dual_pass", False)
    secondary_text = data.get("secondary_text", "").strip()
    if dual_pass and secondary_text:
        dp_prompt = cfg.get("dual_pass_prompt", "").strip() or _DEFAULT_DUAL_PASS_PROMPT
        if preview_mode:
            user_content = (dp_prompt
                .replace("{{模型A}}", data.get("primary_model", "模型A"))
                .replace("{{模型B}}", data.get("secondary_model", "模型B"))
            )
        else:
            user_content = _slot_user_message(cfg, data, raw_text)
    else:
        user_content = raw_text if preview_mode else _slot_user_message(cfg, data, raw_text)
    messages.append({"role": "user", "content": user_content})
    return messages


def build_prompt_preview(cfg: dict, data: dict) -> list:
    """封装 build_prompt_messages(preview_mode=True)，供前端预览使用。"""
    return build_prompt_messages(cfg, data, preview_mode=True)


_KEYWORDS_TAG_INSTRUCTION = (
    "\n\n在输出润色文本后，请在末尾另起一行，"
    "用以下格式附带本段话的核心关键词（仅专有名词、技术术语、英文词，不超过5个）：\n"
    "[Keywords: 词1, 词2, 词3]"
)


def _slot_system_prompt(cfg: dict):
    """Slot 1: 主提示词"""
    prompt = cfg.get("system_prompt", "").strip()
    if not prompt:
        prompt = (
            "你是一位语音输入净化专家。请将原始识别文本中的重复、结巴、语气词过滤掉，"
            "如果用户有中途改口，请以最后一次修正为准。修正同音错别字。"
            "数字一律使用阿拉伯数字表示（如：三百→300，一万五千→15000，两个→2个，第三→第3）。"
            "直接输出净化后的精炼文本，不要加任何解释。"
        )
    return prompt + _KEYWORDS_TAG_INSTRUCTION


def _slot_semantic_coherence(cfg: dict):
    """Slot 2: 语义自洽性元指令"""
    return cfg.get("semantic_coherence_prompt", "").strip() or None


_SLOT4_MIN_FREQ = 10  # jieba 词典最低词频阈值，低于此值视为切词伪造碎片
_MEASURE_WORDS = set("个篇条张封份把只块根支道座台架辆棵颗")  # 量词前缀拦截表


def _filter_for_slot4(words: list) -> list:
    """Slot 4 专用二次过滤：只保留名词类和英文词，过滤动词/副词/虚词/切词碎片。"""
    import jieba
    import jieba.posseg as pseg
    jieba.initialize()  # 确保 FREQ 已加载
    result = []
    for w in words:
        if len(w) < 2 or w in _STOPWORDS:
            continue
        # 纯英文词直接保留
        if re.match(r'^[A-Za-z][A-Za-z0-9]*$', w):
            result.append(w)
            continue
        # 词频校验：过滤 jieba 切词产生的伪词碎片
        if jieba.dt.FREQ.get(w, 0) < _SLOT4_MIN_FREQ:
            continue
        # 量词前缀拦截：量词开头的组合词通常是分词碎片
        if w[0] in _MEASURE_WORDS:
            continue
        # 中文词做词性判断
        flags = {flag for _, flag in pseg.cut(w)}
        if flags & _SLOT4_KEEP_POS:
            result.append(w)
    return result


def _slot_context_bundle(cfg: dict, data: dict):
    """Slot 4: 三层 Context Bundle（核心术语 + 即时语境 + 纠偏指令）"""

    # ── Layer 1: 用户热词（稳态核心）──
    boost_terms = load_user_hotwords().get("boost_terms", [])

    # ── Layer 2: 即时语境（动态，严格过滤）──
    raw_clipboard = data.get("clipboard_keywords", [])
    raw_history = data.get("history_keywords", [])
    raw_industry = data.get("industry_terms", [])

    dynamic_kw = _filter_for_slot4(raw_clipboard + raw_history + raw_industry)

    # 去重：Layer 2 不重复 Layer 1 已有的词，且保留首次出现顺序，限制 top-5
    boost_set = set(boost_terms)
    deduped_dynamic_kw = []
    seen_dynamic_kw = set()
    for w in dynamic_kw:
        if w in boost_set or w in seen_dynamic_kw:
            continue
        seen_dynamic_kw.add(w)
        deduped_dynamic_kw.append(w)
    dynamic_kw = deduped_dynamic_kw[:5]

    # 若两层都为空，跳过本 slot
    if not boost_terms and not dynamic_kw:
        return None

    # ── Layer 3: 纠偏词 = Layer 1 全部 + Layer 2 中的英文词 ──
    eng_pattern = re.compile(r'^[A-Za-z][A-Za-z0-9]*$')
    correction_targets = list(boost_terms) + [w for w in dynamic_kw if eng_pattern.match(w)]

    # ── 拼装输出 ──
    sections = []

    if boost_terms:
        sections.append(
            f"# 维度一：核心术语（用户定义，稳态保护）\n"
            f"{', '.join(boost_terms)}"
        )

    if dynamic_kw:
        sections.append(
            f"# 维度二：即时语境（本轮会话动态焦点）\n"
            f"{', '.join(dynamic_kw)}"
        )

    if correction_targets:
        targets_str = "、".join(correction_targets)
        sections.append(
            f"# 纠偏指令\n"
            f"以下为本场景专有词汇，若 ASR 存在同音/近音识别错误，必须校正为准确形式：\n"
            f"{targets_str}"
        )

    return "\n\n".join(sections)


def _apply_hard_corrections(text: str) -> str:
    """前置硬替换：对 type='hard' 的纠错对直接替换（大小写不敏感），零 Token 成本。"""
    user_hw = load_user_hotwords()
    corrections = user_hw.get("corrections", [])
    for c in corrections:
        if c.get("from") and c.get("to") and c.get("type", "hard") == "hard":
            # 大小写不敏感替换
            pattern = re.compile(re.escape(c["from"]), re.IGNORECASE)
            text = pattern.sub(c["to"], text)
    return text


def _slot_corrections():
    """Slot 5: 用户自定义纠错规则（仅注入 type='soft' 的语义模糊规则，上限 20 条）"""
    user_hw = load_user_hotwords()
    corrections = user_hw.get("corrections", [])
    soft_rules = [
        c for c in corrections
        if c.get("from") and c.get("to") and c.get("type") == "soft"
    ][:20]  # 上限 20 条
    if not soft_rules:
        return None
    rules = "\n".join(
        f'- "{c["from"]}" → "{c["to"]}"'
        for c in soft_rules
    )
    return f"# 用户自定义纠错规则（需结合上下文判断，严格执行）\n{rules}"


def _slot_user_profile(cfg: dict, data: dict):
    """Slot 3: 用户画像（多维度）"""
    ctx = get_profile_context()
    parts = []
    if ctx["top_industries"]:
        ind_str = ", ".join(f"{ind}({int(s*100)}%)" for ind, s in ctx["top_industries"])
        parts.append(f"- 用户可能所在行业：{ind_str}")
    if ctx.get("top_topics"):
        parts.append(f"- 常聊话题：{', '.join(ctx['top_topics'])}")
    if ctx.get("style_desc"):
        parts.append(f"- 语言风格：{ctx['style_desc']}")
    if ctx["top_words"]:
        parts.append(f"- 用户核心术语（跨会话积累）：{', '.join(ctx['top_words'])}")
    if ctx["frequent_corrections"]:
        parts.append(f"- 常见纠错模式：{', '.join(ctx['frequent_corrections'])}")
    if ctx.get("top_errors"):
        parts.append(f"- ASR 易错字：{', '.join(ctx['top_errors'])}——遇到这些字时需格外注意上下文")
    if not parts:
        return None
    return f"# 用户画像\n" + "\n".join(parts)


def _slot_bilingual(cfg: dict, data: dict):
    """Slot 6: 中英混读纠偏（动态生成，基于本轮英文术语候选）"""
    if not data.get("bilingual", False):
        return None

    # 从所有信号源收集英文术语
    eng_pat = re.compile(r'^[A-Za-z][A-Za-z0-9\-\.]*$')
    candidates = []
    seen = set()

    for src in (
        load_user_hotwords().get("boost_terms", []),
        data.get("clipboard_keywords", []),
        data.get("history_keywords", []),
        data.get("industry_terms", []),
    ):
        for w in src:
            wl = w.strip()
            if wl and eng_pat.match(wl) and wl.lower() not in seen:
                seen.add(wl.lower())
                candidates.append(wl)

    if not candidates:
        return None

    terms_str = ", ".join(candidates[:15])
    return (
        f"中英混读修正：如果转写文本中出现读音接近英文但被错误转为中文的词汇，"
        f"请根据上下文语义将其还原为正确的英文单词。保留用户原本就想说中文的部分。\n"
        f"本轮可能涉及的英文术语：{terms_str}"
    )


def _slot_low_volume(cfg: dict, data: dict):
    """Slot 7: 低音量补偿"""
    if not data.get("low_volume", False):
        return None
    return cfg.get("low_volume_prompt", "").strip() or None


def _slot_user_message(cfg: dict, data: dict, raw_text: str) -> str:
    """Slot 8: user message — 原文或双通道合并指令"""
    dual_pass = data.get("dual_pass", False)
    secondary_text = data.get("secondary_text", "").strip()
    if not (dual_pass and secondary_text):
        return raw_text

    dp_prompt = cfg.get("dual_pass_prompt", "").strip() or _DEFAULT_DUAL_PASS_PROMPT
    return (dp_prompt
        .replace("{{结果A}}", raw_text)
        .replace("{{结果B}}", secondary_text)
        .replace("{{模型A}}", data.get("primary_model", "模型A"))
        .replace("{{模型B}}", data.get("secondary_model", "模型B"))
    )


# ───────────────── Token Cost Estimation ─────────────────
# 价格表：元/百万token (input, output)
# 数据源：https://help.aliyun.com/zh/model-studio/model-pricing （中国内地，非思考模式）
MODEL_PRICING = {
    # DeepSeek
    "deepseek-v3.2":     (2.0, 3.0),
    "deepseek-v3.1":     (4.0, 12.0),
    "deepseek-v3":       (2.0, 8.0),
    "deepseek-r1":       (4.0, 16.0),
    # Qwen 商业版
    "qwen-turbo":        (0.3, 0.6),
    "qwen-plus":         (0.8, 2.0),
    "qwen-max":          (2.4, 9.6),
    "qwen3-max":         (2.5, 10.0),
    "qwen3.5-plus":      (0.8, 4.8),
    "qwen3.6-plus":      (2.0, 12.0),
    # Qwen3 开源版（非思考模式输出价）
    "qwen3-235b-a22b":   (2.0, 8.0),
    "qwen3-32b":         (2.0, 8.0),
    "qwen3-30b-a3b":     (0.75, 3.0),
    "qwen3-14b":         (1.0, 4.0),
    "qwen3-8b":          (0.5, 2.0),
    "qwen3-4b":          (0.3, 1.2),
    "qwen3-1.7b":        (0.3, 1.2),
    "qwen3-0.6b":        (0.3, 1.2),
}


def _estimate_cost(model_name: str, prompt_tokens: int, completion_tokens: int) -> float:
    """预估费用（单位：元），基于百万 token 定价"""
    # 模糊匹配：取最长前缀匹配
    pricing = None
    for key in sorted(MODEL_PRICING.keys(), key=len, reverse=True):
        if key in model_name.lower():
            pricing = MODEL_PRICING[key]
            break
    if not pricing:
        pricing = (2.0, 8.0)  # 默认定价
    input_cost = prompt_tokens / 1_000_000 * pricing[0]
    output_cost = completion_tokens / 1_000_000 * pricing[1]
    return round(input_cost + output_cost, 6)


def _usage_dict(prompt_tokens=0, completion_tokens=0) -> dict:
    prompt_tokens = int(prompt_tokens or 0)
    completion_tokens = int(completion_tokens or 0)
    return {
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": prompt_tokens + completion_tokens,
    }


def _call_configured_llm(cfg: dict, messages: list[dict]) -> tuple[str, dict]:
    """Call the protocol selected in LLM settings without exposing the key."""
    if (
        os.environ.get("ONETALK_ACCEPTANCE") == "1"
        and os.environ.get("ONETALK_ACCEPTANCE_FAKE_SERVICES") == "1"
    ):
        from onetalk.diagnostics.acceptance_provider import acceptance_text

        return acceptance_text("自动化验收润色结果"), _usage_dict(8, 4)
    provider = str(cfg.get("model_provider") or "openai").strip().lower()
    api_key = str(cfg.get("api_key") or "")
    base_url = str(cfg.get("base_url") or "").rstrip("/")
    model_name = str(cfg.get("model_name") or "")
    if not api_key or not base_url or not model_name:
        raise ValueError("请先在 LLM 模型配置页面设置 API")

    max_tokens = int(cfg.get("max_tokens") or 1024)
    temperature = cfg.get("temperature")
    top_p = cfg.get("top_p")

    if provider == "anthropic":
        system_text = "\n\n".join(
            item.get("content", "") for item in messages if item.get("role") == "system"
        )
        anthropic_messages = [
            {"role": item.get("role", "user"), "content": item.get("content", "")}
            for item in messages
            if item.get("role") != "system"
        ]
        body = {"model": model_name, "messages": anthropic_messages, "max_tokens": max_tokens}
        if system_text:
            body["system"] = system_text
        if temperature is not None:
            body["temperature"] = temperature
        if top_p is not None:
            body["top_p"] = top_p
        response = httpx.post(
            base_url + ("" if base_url.endswith("/v1/messages") else "/v1/messages"),
            headers={
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            },
            json=body,
            timeout=45.0,
        )
        response.raise_for_status()
        payload = response.json()
        text = "".join(
            block.get("text", "") for block in payload.get("content", [])
            if block.get("type") == "text"
        )
        usage = payload.get("usage", {}) or {}
        return text, _usage_dict(usage.get("input_tokens"), usage.get("output_tokens"))

    if provider == "azure":
        if "/chat/completions" in base_url:
            url = base_url
        elif "/openai/deployments/" in base_url:
            url = base_url + "/chat/completions"
        else:
            url = f"{base_url}/openai/deployments/{model_name}/chat/completions"
        separator = "&" if "?" in url else "?"
        if "api-version=" not in url:
            url += separator + "api-version=2024-02-15-preview"
        body = {"messages": messages, "max_tokens": max_tokens}
        if temperature is not None:
            body["temperature"] = temperature
        if top_p is not None:
            body["top_p"] = top_p
        response = httpx.post(
            url,
            headers={"api-key": api_key, "content-type": "application/json"},
            json=body,
            timeout=45.0,
        )
        response.raise_for_status()
        payload = response.json()
        usage = payload.get("usage", {}) or {}
        return payload["choices"][0]["message"]["content"], _usage_dict(
            usage.get("prompt_tokens"), usage.get("completion_tokens")
        )

    client = OpenAI(
        api_key=api_key,
        base_url=base_url,
        http_client=httpx.Client(headers={"Accept-Encoding": "identity"}),
    )
    if provider == "openai-completion":
        prompt = "\n\n".join(
            f"{item.get('role', 'user')}: {item.get('content', '')}" for item in messages
        )
        params = {"model": model_name, "prompt": prompt, "max_tokens": max_tokens}
        if temperature is not None:
            params["temperature"] = temperature
        if top_p is not None:
            params["top_p"] = top_p
        response = client.completions.create(**params)
        usage_obj = getattr(response, "usage", None)
        return response.choices[0].text, _usage_dict(
            getattr(usage_obj, "prompt_tokens", 0),
            getattr(usage_obj, "completion_tokens", 0),
        )

    params = {"model": model_name, "messages": messages}
    if cfg.get("max_tokens") is not None:
        params["max_tokens"] = max_tokens
    if temperature is not None:
        params["temperature"] = temperature
    if top_p is not None:
        params["top_p"] = top_p
    response = client.chat.completions.create(**params)
    usage_obj = getattr(response, "usage", None)
    return response.choices[0].message.content, _usage_dict(
        getattr(usage_obj, "prompt_tokens", 0),
        getattr(usage_obj, "completion_tokens", 0),
    )


@app.route("/api/process_text", methods=["POST"])
def api_process_text():
    """将 ASR 原始转写文本交给 LLM 润色"""
    try:
        data = request.json
        run_id = str(data.get("run_id") or "").strip()
        if not _authorize_browser_http_run(run_id):
            return jsonify({"success": False, "error": "录音任务已失效"}), 409
        raw_text = data.get("text", "").strip()
        if not raw_text:
            return jsonify({"success": False, "error": "文本为空"}), 400

        # ⑦a 前置硬替换：type="hard" 的纠错对直接 str.replace
        raw_text = _apply_hard_corrections(raw_text)
        data["text"] = raw_text  # 确保下游 build_prompt_messages 用替换后的文本

        cfg = load_llm_config()
        # ── M2.3 后端自解析：provider / 模型名不再信任前端上送（旧前端仍会送，忽略），
        # 统一从 cfg.asr 通道配置取——与 start_asr 权威化同源（前端方案 §4.5）。
        (_pp, _pm), (_sp, _sm) = get_configured_asr_channels()
        data["primary_model"] = _pm
        data["secondary_model"] = _sm if data.get("dual_pass") else ""

        model_name = cfg.get("model_name", "")

        # 注入服务端维护的历史会话关键词
        hist_kw = get_history_keywords()
        if hist_kw:
            data.setdefault("history_keywords", []).extend(hist_kw)

        # 行业词包匹配：用所有可用关键词 + 画像高频词作为匹配信号
        profile_ctx = get_profile_context()
        profile_words = profile_ctx.get("top_words", [])
        all_signal_kw = data.get("clipboard_keywords", []) + data.get("history_keywords", []) + profile_words
        if all_signal_kw:
            industry = match_industry_terms(all_signal_kw)
            if industry:
                data["industry_terms"] = industry

        messages = build_prompt_messages(cfg, data)

        # 构建预览版 prompt（在 LLM 调用前，确保反映实际发送状态）
        prompt_preview = build_prompt_preview(cfg, data)

        print(
            f"[LLM] model={model_name} messages={len(messages)} input_chars={len(raw_text)}",
            flush=True,
        )

        raw_llm_output, usage = _call_configured_llm(cfg, messages)

        # Cancellation/disconnect may happen while the HTTP call is in flight.
        # Reject the late result before profile/history/UI side effects begin.
        if not _authorize_browser_http_run(run_id):
            return jsonify({"success": False, "error": "录音任务已失效"}), 409

        # 解析 [Keywords: ...] 标记，分离润色文本和关键词
        refined, llm_kws = _extract_llm_keywords(raw_llm_output)
        if llm_kws is not None:
            print(f"[LLM-Keywords] extracted count={len(llm_kws)}", flush=True)
        else:
            print("[LLM-Keywords] tag not found, fallback to jieba", flush=True)

        # 提取 token 用量
        if usage:
            # 费用预估（元/百万 token）
            usage["cost"] = _estimate_cost(model_name, usage["prompt_tokens"], usage["completion_tokens"])

        # 更新历史关键词滑动窗口 + 用户画像
        update_history_keywords(refined, llm_keywords=llm_kws)
        update_user_profile(refined)

        return jsonify({"success": True, "refined_text": refined, "history_keywords": get_history_keywords(), "prompt_preview": prompt_preview, "usage": usage})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/history_keywords", methods=["GET"])
def api_get_history_keywords():
    return jsonify({"keywords": get_history_keywords()})


@app.route("/api/history_keywords/reset", methods=["POST"])
def api_reset_history_keywords():
    reset_history_keywords()
    return jsonify({"success": True})


@app.route("/api/user_profile", methods=["GET"])
def api_get_user_profile():
    return jsonify(get_profile_context())


@app.route("/api/user_profile/reset", methods=["POST"])
def api_reset_user_profile():
    with _profile_lock:
        save_user_profile(copy.deepcopy(_DEFAULT_PROFILE))
    return jsonify({"success": True})


@app.route("/api/test_connection", methods=["POST"])
def api_test_connection():
    try:
        data = request.json or {}
        cfg = load_llm_config()
        for key in ("api_key", "base_url", "model_name", "model_provider"):
            if data.get(key):
                cfg[key] = data[key]
        cfg["max_tokens"] = 10
        reply, _ = _call_configured_llm(
            cfg, [{"role": "user", "content": "Hello"}]
        )
        return jsonify({
            "success": True,
            "message": "连接测试成功",
            "response": reply,
        })
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


# ───────────────── SocketIO events ─────────────────

# DEFAULT_MODEL / DEFAULT_SECONDARY_MODEL 由 config_migration 统一定义（顶部 import）
# （原 ALLOWED_MODELS 全局白名单已废弃：校验统一走 _model_valid 的 catalog per-role 语义）


def _model_valid(pid, mid, role):
    """校验 model 属于 provider 且 roles 含该通道角色（catalog 驱动的唯一校验入口）。"""
    if not pid or not mid:
        return False
    try:
        models = get_provider(pid).list_models()
    except ValueError:
        return False
    return any(m["id"] == mid and role in m.get("roles", []) for m in models)


def _resolve_channel_request(data, role):
    """start_asr / start_asr_secondary 的通道解析（M2.3 后端权威化）。

    优先级：成对且合法的 override > config（cfg.asr）。
    - override 必须 {provider, model} 成对，缺一或非法整体忽略回落 config
      （只传 model 时跨厂商无法确定校验哪家白名单，靠猜不可靠——前端方案 §4.4）
    - 旧载荷 {model, provider} 平铺字段适配为 override 语义
      （index.html/index_lite.html M3 改造前仍在用，M6 删）；
    """
    channels = get_configured_asr_channels()
    default = channels[0] if role == "primary" else channels[1]
    if not data or not isinstance(data, dict):
        return default
    ov = data.get("override")
    if isinstance(ov, dict):
        pid, mid = ov.get("provider"), ov.get("model")
        if pid and mid and _model_valid(pid, mid, role):
            return (pid, mid)
        if pid or mid:
            print(f"[DBG-ASR] override 无效或不成对，回落 config: {ov}", flush=True)
        return default
    # ── 旧载荷适配（M6 删）──
    legacy_model = data.get("model", "")
    if legacy_model and _model_valid("aliyun", legacy_model, role):
        return ("aliyun", legacy_model)
    return default


def get_provider_credentials(provider_id: str) -> dict:
    """按服务商取凭证（读取入口唯一：asr 节）。双通道跨厂商并发时两家凭证同时在用，
    故为复数取值接口而非"当前服务商"单数取值（前端方案 §3.2）。
    aliyun 保留环境变量 DASHSCOPE_API_KEY 兜底（对齐旧 get_asr_api_key 行为）。"""
    cfg = _load_app_config()
    creds = dict(cfg.get("asr", {}).get("providers", {})
                 .get(provider_id, {}).get("credentials", {}) or {})
    if provider_id == "aliyun" and not creds.get("api_key"):
        env_key = os.getenv("DASHSCOPE_API_KEY", "")
        if env_key:
            creds["api_key"] = env_key
    return creds


def get_configured_asr_channels():
    """读取双通道配置 → [(provider, model), (provider, model)]。

    校验：provider 存在、model 属于该 provider 且 roles 含对应通道角色
    （catalog 数据源 = provider.list_models()，取代全局 ALLOWED_MODELS 白名单）；
    不合法回退阿里默认。主副完全同 provider+model 时沿用旧去重规则。
    """
    cfg = _load_app_config()
    asr = cfg.get("asr", {})
    pp, pm = asr.get("provider_primary", "aliyun"), asr.get("model_primary", "")
    if not _model_valid(pp, pm, "primary"):
        pp, pm = "aliyun", DEFAULT_MODEL
    sp, sm = asr.get("provider_secondary", "aliyun"), asr.get("model_secondary", "")
    if not _model_valid(sp, sm, "secondary"):
        sp, sm = "aliyun", DEFAULT_SECONDARY_MODEL
    if sp == pp and sm == pm and sp == "aliyun":
        # 主副同为阿里且同模型：沿用旧去重换默认副模型。
        # 仅限 aliyun——其他 provider 换成阿里模型名会产生非法组合（provider 盲区 bug）
        sm = DEFAULT_SECONDARY_MODEL if pm != DEFAULT_SECONDARY_MODEL else DEFAULT_MODEL
    return [(pp, pm), (sp, sm)]


def get_asr_health_host():
    """等网检测/唤醒诊断的目标主机 = 主通道 provider 的 health_host()
    （取代 main.py 的 dashscope.aliyuncs.com 硬编码）。"""
    try:
        pid = get_configured_asr_channels()[0][0]
        return get_provider(pid).health_host()
    except Exception:
        return ("dashscope.aliyuncs.com", 443)


def get_configured_asr_models():
    """【过渡 shim】返回 (primary_model, secondary_model)，**阿里语义**：
    通道 provider 非 aliyun 时回退阿里默认模型——调用方（快捷键路径的
    _start_asr_session 目前固定走 aliyun、/api/app_config/get 的旧字段回显）
    均假设返回值是阿里模型。M2.3 start_asr 权威化后调用方改用
    get_configured_asr_channels()，此 shim 随 M6 删除。
    """
    channels = get_configured_asr_channels()
    (pp, pm), (sp, sm) = channels
    pri = pm if pp == "aliyun" else DEFAULT_MODEL
    sec = sm if sp == "aliyun" else DEFAULT_SECONDARY_MODEL
    if sec == pri:
        sec = DEFAULT_SECONDARY_MODEL if pri != DEFAULT_SECONDARY_MODEL else DEFAULT_MODEL
    return pri, sec


class _SessionStartCancelled(RuntimeError):
    pass


def _payload_run_id(data, sid: str) -> str:
    if isinstance(data, dict):
        value = str(data.get("run_id") or "").strip()
        if value:
            return value[:128]
    return f"legacy:{sid}"


def _run_is_current(registry: dict[str, str], sid: str, run_id: str) -> bool:
    with _sessions_lock:
        return registry.get(sid) == run_id


def _claim_browser_run(
    registry: dict[str, str], accepting: dict[str, str], sessions: dict,
    sid: str, run_id: str,
) -> tuple[bool, bool]:
    """Return (claimed, already_started) without replacing another run."""
    with _sessions_lock:
        current = registry.get(sid)
        if current is not None:
            already = current == run_id and sid in sessions
            return already, already
        if sid in sessions:
            return False, False
        registry[sid] = run_id
        accepting[sid] = run_id
        states = _audio_state_for_accepting(accepting)
        states[sid] = {
            "run_id": run_id,
            "next_sequence": 1,
            "pending": {},
        }
        return True, False


def _release_browser_run(
    registry: dict[str, str], accepting: dict[str, str], sid: str, run_id: str
):
    with _sessions_lock:
        if registry.get(sid) == run_id:
            registry.pop(sid, None)
        if accepting.get(sid) == run_id:
            accepting.pop(sid, None)
        _clear_browser_audio_state(accepting, sid, run_id)


def _browser_accepts_audio(
    registry: dict[str, str], accepting: dict[str, str], sid: str, run_id: str
) -> bool:
    with _sessions_lock:
        current = registry.get(sid)
        return bool(
            current
            and accepting.get(sid) == current
            and (not run_id or run_id == current)
        )


def _decode_audio_payload(data):
    if isinstance(data, dict) and "audio" in data:
        sequence = data.get("sequence")
        try:
            sequence = int(sequence) if sequence is not None else None
        except (TypeError, ValueError):
            sequence = None
        return str(data.get("run_id") or ""), data.get("audio"), sequence
    return "", data, None


def _queue_browser_audio(
    registry, accepting, sessions, backlog, sid, run_id, pcm, sequence
):
    if not _browser_accepts_audio(registry, accepting, sid, run_id):
        return
    if sequence is None:
        _feed_or_backlog(sessions, backlog, sid, pcm)
        return

    states = _audio_state_for_accepting(accepting)
    drain_key = (id(states), sid)
    with _sessions_lock:
        state = states.get(sid)
        if state is None or state.get("run_id") != run_id:
            return
        next_sequence = state["next_sequence"]
        if sequence < next_sequence or sequence > next_sequence + _AUDIO_BACKLOG_MAX:
            return
        state["pending"].setdefault(sequence, pcm)
        if drain_key in _browser_audio_draining:
            return
        _browser_audio_draining.add(drain_key)

    while True:
        with _sessions_lock:
            state = states.get(sid)
            if (
                state is None
                or state.get("run_id") != run_id
                or accepting.get(sid) != run_id
            ):
                _browser_audio_draining.discard(drain_key)
                return
            next_sequence = state["next_sequence"]
            frame = state["pending"].pop(next_sequence, None)
            if frame is None:
                _browser_audio_draining.discard(drain_key)
                return
            state["next_sequence"] = next_sequence + 1
        try:
            _feed_or_backlog(sessions, backlog, sid, frame)
        except Exception:
            pass


@socketio.on("start_asr")
def handle_start_asr(data=None):
    """前端点击录音按钮后触发（M2.3 后端权威化）：
    无 override 时以 cfg.asr 为准（Lite/快捷键/悬浮球即此形态）；
    Full UI 可传成对 override {provider, model} 做调试覆写。"""
    sid = __import__("flask").request.sid
    run_id = _payload_run_id(data, sid)

    desktop_api = globals().get("_desktop_api", [None])[0]
    recording_guard = getattr(desktop_api, "_recording_lock", None)
    if recording_guard is not None:
        recording_guard.acquire()

    try:
        current_run = getattr(desktop_api, "_recording_run", None)
        if _recording_run_blocks_restart(current_run):
            error = "桌面录音正在进行，请先结束当前录音"
            emit("asr_error", {"error": error})
            return {"ok": False, "error": error}

        bilingual = use_itn = False
        if data and isinstance(data, dict):
            bilingual = data.get("bilingual", False)
            use_itn = data.get("use_itn", False)
        provider_id, model = _resolve_channel_request(data, "primary")

        # 快捷键/悬浮球触发时 Python 侧已直接创建 session，前端延迟到达时跳过
        # 浏览器延迟事件不能覆盖 Python 已建立的同轮会话。
        operation_claimed, operation_already = _claim_browser_operation(sid, run_id)
        if not operation_claimed:
            error = "另一窗口的录音或整理任务正在进行，请稍候"
            emit("asr_error", {"error": error, "run_id": run_id})
            return {"ok": False, "error": error, "run_id": run_id}
        claimed, already_started = _claim_browser_run(
            _browser_runs_primary,
            _browser_audio_accepting_primary,
            active_sessions,
            sid,
            run_id,
        )
        if already_started:
            print(f"[DBG-ASR] session already exists for sid={sid}, skipping", flush=True)
            return {"ok": True, "model": model, "run_id": run_id}
        if not claimed:
            if not operation_already:
                _release_browser_operation(run_id, sid)
            error = "上一轮语音识别仍在收尾，请稍候"
            emit("asr_error", {"error": error, "run_id": run_id})
            return {"ok": False, "error": error, "run_id": run_id}
        print(f"[DBG-ASR] Creating ASR session for sid={sid}, model={model}", flush=True)
        try:
            _start_asr_session(sid, provider_id, model, active_sessions, channel="primary",
                               bilingual=bilingual, use_itn=use_itn,
                               active_predicate=lambda: _run_is_current(
                                   _browser_runs_primary, sid, run_id
                               ),
                               run_id=run_id,
                               run_registry=_browser_runs_primary)
        except _SessionStartCancelled:
            _release_browser_operation(run_id, sid)
            return {"ok": False, "error": "语音识别启动已取消", "run_id": run_id}
        except Exception as exc:
            _release_browser_run(
                _browser_runs_primary, _browser_audio_accepting_primary, sid, run_id
            )
            _release_browser_operation(run_id, sid)
            error = f"语音服务连接失败: {exc}"
            emit("asr_error", {"error": error, "run_id": run_id})
            return {"ok": False, "error": error, "run_id": run_id}
        with _sessions_lock:
            session_keys = list(active_sessions)
        print(f"[DBG-ASR] ASR session CREATED for sid={sid}, model={model}, active_sessions keys={session_keys}", flush=True)
        return {"ok": True, "model": model, "run_id": run_id}
    finally:
        if recording_guard is not None:
            recording_guard.release()


audio_frame_count = {}

@socketio.on("audio_data")
def handle_audio_data(data):
    """前端实时发来的 PCM 音频帧（bytes）"""
    sid = __import__("flask").request.sid
    run_id, pcm, sequence = _decode_audio_payload(data)
    if pcm is None:
        return

    count = audio_frame_count.get(sid, 0) + 1
    audio_frame_count[sid] = count
    if count <= 3:
        print(f"[AUDIO] frame #{count} from {sid}: {len(pcm)} bytes")

    try:
        _queue_browser_audio(
            _browser_runs_primary,
            _browser_audio_accepting_primary,
            active_sessions,
            audio_backlog,
            sid,
            run_id,
            pcm,
            sequence,
        )
    except Exception:
        pass


def _stop_session(session):
    """Helper: 停止一个 ASR session（排空语义：commit/end 信号 → 等 final → 关连接）。
    协议差异（qwen3 commit→wait(5)→close / Recognition 阻塞式 stop / 腾讯 end 帧）
    封装在各 session.stop() 内部。"""
    try:
        session.stop(timeout=5.0)
    except Exception:
        pass


def _stop_browser_channel(
    sessions_dict, backlog_dict, registry, accepting, sid, data, *, label: str,
    hold_for_processing: bool = False,
):
    requested_run = ""
    cancel = False
    if isinstance(data, dict):
        requested_run = str(data.get("run_id") or "")
        cancel = bool(data.get("cancel"))
    with _sessions_lock:
        current_run = registry.get(sid)
        if requested_run and current_run != requested_run:
            return {"ok": False, "error": "stale recording"}
        run_id = requested_run or current_run
        if run_id and accepting.get(sid) == run_id:
            accepting.pop(sid, None)
        if not cancel:
            _clear_browser_audio_state(accepting, sid, run_id)
        session = sessions_dict.pop(sid, None)
        backlog_dict.pop(sid, None)
        _backlog_draining.discard((id(backlog_dict), sid))
        if cancel and run_id and registry.get(sid) == run_id:
            registry.pop(sid, None)
            if hold_for_processing:
                _release_browser_operation(run_id, sid)
    if session is None:
        return {"ok": True, "run_id": run_id}

    if cancel:
        try:
            session.abort()
        except Exception:
            pass
        return {"ok": True, "run_id": run_id}

    def _drain_and_stop():
        try:
            time.sleep(0.5)
            _stop_session(session)
            print(f"[WS] {label} ASR stopped for {sid} (after drain)")
        finally:
            if run_id and not hold_for_processing:
                _release_browser_run(registry, accepting, sid, run_id)
            elif run_id:
                with _sessions_lock:
                    if _browser_operation_is_current(run_id, sid):
                        _browser_operation_owner["phase"] = "processing"

    threading.Thread(target=_drain_and_stop, daemon=True).start()
    return {"ok": True, "run_id": run_id}


@socketio.on("stop_asr")
def handle_stop_asr(data=None):
    """前端点击确认/取消按钮后停止识别
    延迟 500ms 再调 stop()，确保管线中所有音频帧都已发给 ASR 并处理完毕。
    stop() 会发送 end-of-stream，ASR 处理完剩余音频后触发 on_complete 回调。
    """
    sid = __import__("flask").request.sid
    with _sessions_lock:
        audio_frame_count.pop(sid, None)
    return _stop_browser_channel(
        active_sessions,
        audio_backlog,
        _browser_runs_primary,
        _browser_audio_accepting_primary,
        sid,
        data,
        label="primary",
        hold_for_processing=True,
    )


# ─── 双重校验：第二路 ASR socket 事件 ───

def _start_asr_session(*args, **kwargs):
    with _asr_provider_lock:
        return _start_asr_session_impl(*args, **kwargs)


def _start_asr_session_impl(sid, provider_id, model, sessions_dict, channel,
                            bilingual=False, use_itn=False, text_hook=None,
                            active_predicate=None, event_hook=None, run_id=None,
                            run_registry=None, connect_failure_hook=None):
    """通用启动 ASR session 的 helper（四路径共用的唯一创建入口，M2.3 起按 provider 路由）。

    channel: "primary" | "secondary"。会话编排（登记时序/积压区 drain/失败自摘）
    留在本层；协议细节（参数构造/pending buffer/commit 语义）在 Provider 内。
    所有服务商都受 hotkey-skip 保护并 drain 积压区。
    """
    provider = get_provider(provider_id, get_provider_credentials(provider_id))
    caps = provider.capabilities(model)
    failure_reported = threading.Event()
    session_ref = [None]
    session_registered = [False]

    def _session_is_active():
        if run_registry is not None:
            with _sessions_lock:
                current = sessions_dict.get(sid)
                if current is not None and current is not session_ref[0]:
                    return False
                if current is None and session_registered[0]:
                    return False
        if active_predicate is None:
            return True
        return active_predicate()

    def _on_session_failed(msg):
        if failure_reported.is_set():
            return
        failure_reported.set()
        with _sessions_lock:
            if sessions_dict.get(sid) is session_ref[0]:
                sessions_dict.pop(sid, None)
                _bl = audio_backlog if sessions_dict is active_sessions else audio_backlog_secondary
                _bl.pop(sid, None)
                _backlog_draining.discard((id(_bl), sid))
                if run_registry is not None and run_registry.get(sid) == run_id:
                    run_registry.pop(sid, None)
                    accepting = (
                        _browser_audio_accepting_primary
                        if run_registry is _browser_runs_primary
                        else _browser_audio_accepting_secondary
                    )
                    if accepting.get(sid) == run_id:
                        accepting.pop(sid, None)
        if connect_failure_hook is not None:
            try:
                connect_failure_hook(msg)
            except Exception:
                pass

    bridge = SocketIOEventBridge(
        sid,
        channel,
        text_hook=text_hook,
        active_predicate=_session_is_active,
        event_hook=event_hook,
        run_id=run_id,
        error_hook=_on_session_failed,
    )

    def _on_connect_failed(msg):
        bridge.on_error(msg)

    extras = {"sid": sid, "on_connect_failed": _on_connect_failed}

    config = ASRSessionConfig(
        model=model, bilingual=bilingual, use_itn=use_itn,
        # M5 热词抽象上移：payload 由 provider 生成——aliyun 返回 inline 拼接串
        # （逐字节等价旧 `build_asr_hotword_string() if caps.supports_hotwords else None`），
        # tencent 返回 settings 里的 hotword_id
        hotword_payload=provider.build_hotword_payload(
            model, inline_builder=build_asr_hotword_string,
            settings=_load_app_config().get("asr", {}).get("providers", {}).get(provider_id) or {}),
        channel=channel,
        extras=extras,
    )
    session = provider.create_session(config, bridge)
    session_ref[0] = session
    _bl = audio_backlog if sessions_dict is active_sessions else audio_backlog_secondary
    try:
        if caps.async_start:
            # qwen3_pending 模式：先同步登记（红线②：占位必须在返回前写入），后台建连
            with _sessions_lock:
                if active_predicate is not None and not active_predicate():
                    raise _SessionStartCancelled()
                sessions_dict[sid] = session
                session_registered[0] = True
                _backlog_draining.add((id(_bl), sid))
            session.start()
        else:
            # Recognition 模式：start() 阻塞至 SDK 就绪后才登记（原 rec.start() 时序），
            # 期间到达的帧走积压区，下面统一 drain
            session.start()
            with _sessions_lock:
                if failure_reported.is_set():
                    raise RuntimeError("ASR session failed during startup")
                if active_predicate is not None and not active_predicate():
                    raise _SessionStartCancelled()
                sessions_dict[sid] = session
                session_registered[0] = True
                _backlog_draining.add((id(_bl), sid))
        # 建 session 期间积压的早到帧按序补喂。
        _drain_backlog(_bl, sid, session)
    except Exception:
        with _sessions_lock:
            if sessions_dict.get(sid) is session:
                sessions_dict.pop(sid, None)
            _bl.pop(sid, None)
            _backlog_draining.discard((id(_bl), sid))
            if run_registry is not None and run_registry.get(sid) == run_id:
                run_registry.pop(sid, None)
                accepting = (
                    _browser_audio_accepting_primary
                    if run_registry is _browser_runs_primary
                    else _browser_audio_accepting_secondary
                )
                if accepting.get(sid) == run_id:
                    accepting.pop(sid, None)
                _clear_browser_audio_state(accepting, sid, run_id)
        try:
            session.abort()
        except Exception:
            pass
        raise
    return model


@socketio.on("start_asr_secondary")
def handle_start_asr_secondary(data=None):
    sid = __import__("flask").request.sid
    run_id = _payload_run_id(data, sid)
    primary_run_id = run_id
    if isinstance(data, dict):
        primary_run_id = str(data.get("primary_run_id") or run_id)
    desktop_api = globals().get("_desktop_api", [None])[0]
    current_run = getattr(desktop_api, "_recording_run", None)
    if _recording_run_blocks_restart(current_run):
        error = "桌面录音正在进行"
        emit("secondary_status", {"status": "error", "msg": error})
        return {"ok": False, "error": error}
    with _sessions_lock:
        primary_exists = sid in active_sessions
        primary_run_matches = _browser_runs_primary.get(sid) == primary_run_id
        operation_matches = _browser_operation_is_current(primary_run_id, sid)
    if not primary_exists or not primary_run_matches or not operation_matches:
        error = "主通道未启动"
        emit("secondary_status", {"status": "error", "msg": error, "run_id": run_id})
        return {"ok": False, "error": error, "run_id": run_id}
    bilingual = use_itn = False
    if data and isinstance(data, dict):
        bilingual = data.get("bilingual", False)
        use_itn = data.get("use_itn", False)
    provider_id, model = _resolve_channel_request(data, "secondary")
    claimed, already_started = _claim_browser_run(
        _browser_runs_secondary,
        _browser_audio_accepting_secondary,
        active_sessions_secondary,
        sid,
        run_id,
    )
    if already_started:
        print(f"[DBG-ASR] secondary session already exists for sid={sid}, skipping", flush=True)
        return {"ok": True, "model": model, "run_id": run_id}
    if not claimed:
        error = "上一轮副通道仍在收尾，请稍候"
        emit("secondary_status", {"status": "error", "msg": error, "run_id": run_id})
        return {"ok": False, "error": error, "run_id": run_id}
    try:
        m = _start_asr_session(sid, provider_id, model, active_sessions_secondary,
                               channel="secondary", bilingual=bilingual,
                               use_itn=use_itn,
                               active_predicate=lambda: (
                                   _run_is_current(_browser_runs_primary, sid, primary_run_id)
                                   and _run_is_current(_browser_runs_secondary, sid, run_id)
                               ),
                               run_id=run_id,
                               run_registry=_browser_runs_secondary)
    except _SessionStartCancelled:
        return {"ok": False, "error": "副通道启动已取消", "run_id": run_id}
    except Exception as exc:
        _release_browser_run(
            _browser_runs_secondary, _browser_audio_accepting_secondary, sid, run_id
        )
        error = f"副通道连接失败: {exc}"
        emit("secondary_status", {"status": "error", "msg": error, "run_id": run_id})
        return {"ok": False, "error": error, "run_id": run_id}
    print(f"[WS] Secondary ASR started for {sid}, model={m}")
    return {"ok": True, "model": m, "run_id": run_id}


@socketio.on("audio_data_secondary")
def handle_audio_data_secondary(data):
    sid = __import__("flask").request.sid
    run_id, pcm, sequence = _decode_audio_payload(data)
    if pcm is None:
        return
    try:
        _queue_browser_audio(
            _browser_runs_secondary,
            _browser_audio_accepting_secondary,
            active_sessions_secondary,
            audio_backlog_secondary,
            sid,
            run_id,
            pcm,
            sequence,
        )
    except Exception:
        pass


@socketio.on("stop_asr_secondary")
def handle_stop_asr_secondary(data=None):
    sid = __import__("flask").request.sid
    return _stop_browser_channel(
        active_sessions_secondary,
        audio_backlog_secondary,
        _browser_runs_secondary,
        _browser_audio_accepting_secondary,
        sid,
        data,
        label="secondary",
    )


@socketio.on("connect")
def handle_connect():
    sid = __import__("flask").request.sid
    with _sessions_lock:
        session_keys = list(active_sessions)
    print(f"[WS-CONN] client connected: {sid}  active_sessions={session_keys}", flush=True)


def _abort_browser_sessions(reason: str, *, event_name: str | None = None):
    """Abort every browser-owned session and tell pages to release getUserMedia."""
    if event_name:
        socketio.emit(event_name, {"reason": reason})
    with _sessions_lock:
        sids = set(_browser_runs_primary) | set(_browser_runs_secondary)
        sessions = []
        for sid in sids:
            for sessions_dict in (active_sessions, active_sessions_secondary):
                session = sessions_dict.pop(sid, None)
                if session is not None:
                    sessions.append(session)
            audio_frame_count.pop(sid, None)
            audio_backlog.pop(sid, None)
            audio_backlog_secondary.pop(sid, None)
            _backlog_draining.discard((id(audio_backlog), sid))
            _backlog_draining.discard((id(audio_backlog_secondary), sid))
        _browser_runs_primary.clear()
        _browser_runs_secondary.clear()
        _browser_audio_accepting_primary.clear()
        _browser_audio_accepting_secondary.clear()
        _browser_audio_state_primary.clear()
        _browser_audio_state_secondary.clear()
        _browser_audio_draining.clear()
        _browser_operation_owner.clear()
    for session in sessions:
        try:
            session.abort()
        except Exception:
            pass


@socketio.on("disconnect")
def handle_disconnect():
    sid = __import__("flask").request.sid
    with _sessions_lock:
        session = active_sessions.pop(sid, None)
        session2 = active_sessions_secondary.pop(sid, None)
        audio_frame_count.pop(sid, None)
        audio_backlog.pop(sid, None)
        audio_backlog_secondary.pop(sid, None)
        _browser_runs_primary.pop(sid, None)
        _browser_runs_secondary.pop(sid, None)
        if _browser_operation_owner.get("sid") == sid:
            _browser_operation_owner.clear()
        _browser_audio_accepting_primary.pop(sid, None)
        _browser_audio_accepting_secondary.pop(sid, None)
        _clear_browser_audio_state(_browser_audio_accepting_primary, sid)
        _clear_browser_audio_state(_browser_audio_accepting_secondary, sid)
        _backlog_draining.discard((id(audio_backlog), sid))
        _backlog_draining.discard((id(audio_backlog_secondary), sid))
        session_keys = list(active_sessions)
    if session:
        try:
            session.abort()
        except Exception:
            pass
    if session2:
        try:
            session2.abort()
        except Exception:
            pass
    print(f"[WS-DISC] client disconnected: {sid}  remaining_sessions={session_keys}", flush=True)


# ───────────────── App Config API (lite 版设置) ─────────────────

APP_CONFIG_FILE = APP_CONFIG_DIR / "config.json"

def _load_app_config() -> dict:
    """读 config.json，并保证返回值带 asr 节（M2.1 一次性迁移）。

    迁移为**非破坏性**（旧字段保留、asr_config.json 不动）——旧版正式包
    与 dev 分支共享 ~/.onetalk，不能打断正式包。详见 config_migration.py 模块注释。
    """
    with _CONFIG_IO_LOCK:
        cfg = {}
        existed = APP_CONFIG_FILE.exists()
        parse_ok = True
        if existed:
            try:
                cfg = json.loads(APP_CONFIG_FILE.read_text(encoding="utf-8"))
            except Exception:
                # 读到损坏/半截内容时只在内存按空配置兜底，绝不落盘——
                # 否则迁移写回会把默认值覆盖掉磁盘上的真实配置
                cfg = {}
                parse_ok = False
                print("[CFG] config.json 解析失败，本次按空配置处理（不落盘）", flush=True)
        legacy_asr = None
        try:
            if "asr" not in cfg and ASR_CONFIG_FILE.exists():
                legacy_asr = json.loads(ASR_CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            legacy_asr = None
        cfg, changed = migrate_config(cfg, legacy_asr, os.environ)
        if changed and existed and parse_ok:
            try:
                _atomic_write_json(APP_CONFIG_FILE, cfg)
                print("[CFG] config.json 服务商配置已规范化", flush=True)
            except Exception as e:
                print(f"[CFG] 迁移写回失败（内存中仍可用）: {e}", flush=True)
        return cfg

def _apply_api_key():
    """从 config.json asr 节读取阿里 API Key 并应用到运行时（M2.1 起读新节）"""
    key = get_provider_credentials("aliyun").get("api_key", "")
    if key:
        dashscope.api_key = key
        os.environ["DASHSCOPE_API_KEY"] = key

@app.route("/api/app_config/get", methods=["GET"])
def api_app_config_get():
    cfg = _load_app_config()
    asr = cfg.get("asr", {})
    # ASR 相关字段（api_key/provider/asr_model_*）自 M2.1 起源于 asr 节，
    # 响应形状不变（旧前端兼容），M3 前端改造后收窄
    key = get_provider_credentials("aliyun").get("api_key", "")
    masked = key[:6] + "••••" + key[-4:] if len(key) > 10 else ""
    return jsonify({
        "api_key_masked": masked,
        "has_key": bool(key),
        "provider": asr.get("provider_primary", "aliyun"),
        "overlay_mode": cfg.get("overlay_mode", "waveform"),
        "smart_paste": cfg.get("smart_paste", False),
        "processing_effect": cfg.get("processing_effect", 2),
        "dual_pass": cfg.get("dual_pass", True),
        "bilingual": cfg.get("bilingual", True),
        "use_itn": cfg.get("use_itn", True),
        "hotkey": cfg.get("hotkey", "Ctrl+Shift+Z"),
        "audio_device_id": cfg.get("audio_device_id"),
        "audio_device_name": cfg.get("audio_device_name", ""),
        "prompt_tone": cfg.get("prompt_tone", "Tink"),
        "stop_tone": cfg.get("stop_tone", "Pop"),
        "asr_model_primary": get_configured_asr_models()[0],
        "asr_model_secondary": get_configured_asr_models()[1],
    })

@app.route("/api/app_config/save", methods=["POST"])
def api_app_config_save():
    try:
        data = dict(request.json or {})
        # 去掉 GET 响应中的计算字段，防止它们污染持久化文件
        _COMPUTED = ("api_key_masked", "has_key")
        # asr 派生回显字段只从入参剔除（磁盘上的同名旧字段是双写机制故意保留的）：
        # GET 响应里它们经 get_configured_asr_models 的阿里语义 shim 计算，非阿里
        # 通道会回退成阿里默认值——前端 GET-all-POST-back（Lite 浮层/智能粘贴开关）
        # 把假值镜像回 asr 节，会静默洗掉腾讯等非阿里通道选择。
        # M3 后已无前端按旧字段名写 ASR 设置，通道写入唯一入口是 /api/asr/config
        _ASR_ECHO = ("provider", "asr_model_primary", "asr_model_secondary")
        _REMOVED_RPA_FIELDS = (
            "rpa_asr_url",
            "rpa_llm_url",
            "rpa_llm_key",
            "rpa_llm_key_masked",
            "has_rpa_key",
        )
        for _k in _COMPUTED + _ASR_ECHO + _REMOVED_RPA_FIELDS:
            data.pop(_k, None)
        # 合并到现有配置（只更新发来的字段，不覆盖其他字段）；持锁保证读-合并-写不可分割
        with _CONFIG_IO_LOCK:
            existing = _load_app_config()
            for _k in _COMPUTED:          # 顺便清理历史遗留的计算字段
                existing.pop(_k, None)
            for _k in _REMOVED_RPA_FIELDS:
                existing.pop(_k, None)
            data.pop("asr", None)         # asr 节不接受旧接口整体覆盖（防 GET-all-POST-back 污染）
            existing.update(data)
            # 旧字段命名的 ASR 设置（api_key/provider/asr_model_*）镜像进 asr 节
            # ——过渡期双写：旧版正式包读旧字段，新代码读 asr 节（M6 收口）
            sync_legacy_fields_into_asr(existing, data)
            APP_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(APP_CONFIG_FILE, existing)
        key = existing.get("api_key", "")
        if key:
            dashscope.api_key = key
            os.environ["DASHSCOPE_API_KEY"] = key
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

def _initialize():
    """显式初始化：加载 API Key + 注册用户热词到 jieba。由 main.py 或 __main__ 显式调用。"""
    _apply_api_key()
    # 启动时将用户 boost_terms 注册到 jieba 内存词典
    boost = load_user_hotwords().get("boost_terms", [])
    if boost:
        _sync_jieba_user_dict(boost, [])


# ───────────────── History API (服务端持久化) ─────────────────

_history_lock = threading.RLock()

HISTORY_FILE = APP_CONFIG_DIR / "history.json"
HISTORY_MAX = 100  # 最多保留条数

def _load_history() -> list:
    if HISTORY_FILE.exists():
        try:
            return json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        except Exception:
            pass
    return []

def _save_history(items: list):
    _atomic_write_json(HISTORY_FILE, items[:HISTORY_MAX])


def _prepare_history_record(record: dict) -> dict:
    prepared = dict(record or {})
    prepared["recordId"] = str(prepared.get("recordId") or uuid.uuid4().hex)
    return prepared


def _prepend_history(record: dict) -> tuple[str, int]:
    prepared = _prepare_history_record(record)
    with _history_lock:
        items = _load_history()
        existing = next(
            (
                item for item in items
                if str(item.get("recordId", "")) == prepared["recordId"]
            ),
            None,
        )
        if existing is not None:
            return prepared["recordId"], min(len(items), HISTORY_MAX)
        items.insert(0, prepared)
        _save_history(items)
        return prepared["recordId"], min(len(items), HISTORY_MAX)


def _update_history(
    updates: dict,
    *,
    record_id: str | None = None,
    index: int | None = None,
) -> tuple[bool, bool]:
    with _history_lock:
        items = _load_history()
        target = None
        if record_id:
            target = next(
                (item for item in items if str(item.get("recordId", "")) == record_id),
                None,
            )
        elif index is not None and 0 <= index < len(items):
            target = items[index]
        if target is None:
            return False, False
        human_changed = bool(
            "humanText" in updates
            and str(target.get("humanText") or "")
            != str(updates.get("humanText") or "")
        )
        target.update(updates)
        _save_history(items)
        return True, human_changed

@app.route("/api/history/add", methods=["POST"])
def api_history_add():
    try:
        record = dict(request.json or {})
        run_id = str(record.pop("run_id", "") or "").strip()
        if run_id and not _authorize_browser_http_run(run_id):
            return jsonify({"success": False, "error": "录音任务已失效"}), 409
        record_id, total = _prepend_history(record)
        return jsonify({"success": True, "total": total, "record_id": record_id})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500

@app.route("/api/history/list", methods=["GET"])
def api_history_list():
    with _history_lock:
        items = _load_history()
        changed = False
        for item in items:
            if isinstance(item, dict) and not item.get("recordId"):
                item["recordId"] = uuid.uuid4().hex
                changed = True
        if changed:
            _save_history(items)
        return jsonify(items)

@app.route("/api/history/update", methods=["POST"])
def api_history_update():
    """更新第 index 条记录（如人工校对后更新 humanText）"""
    try:
        data = request.json
        record_id = str(data.get("record_id") or "") or None
        idx = data.get("index", 0 if not record_id else None)
        if idx is not None:
            idx = int(idx)
        updates = data.get("updates", {})
        found, human_changed = _update_history(
            updates, record_id=record_id, index=idx
        )
        if not found:
            return jsonify({"success": False, "error": "history record not found"}), 404

        # 人工校对回流：用校对后文本修正画像和历史关键词
        human_text = updates.get("humanText")
        if human_changed and human_text and human_text.strip():
            update_history_keywords(human_text.strip())
            update_user_profile(human_text.strip())

        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"success": False, "error": str(e)}), 500


@app.route("/api/browser_run/complete", methods=["POST"])
def api_browser_run_complete():
    run_id = str((request.json or {}).get("run_id") or "").strip()
    if not run_id:
        return jsonify({"success": False, "error": "run_id 不能为空"}), 400
    sessions_to_abort = []
    with _sessions_lock:
        sid = _browser_operation_owner.get("sid")
        if not sid or not _release_browser_operation(run_id, sid):
            return jsonify({"success": False, "error": "录音任务已失效"}), 409
        if _browser_runs_primary.get(sid) == run_id:
            _browser_runs_primary.pop(sid, None)
        _browser_audio_accepting_primary.pop(sid, None)
        _clear_browser_audio_state(_browser_audio_accepting_primary, sid, run_id)
        for sessions in (active_sessions, active_sessions_secondary):
            session = sessions.pop(sid, None)
            if session is not None:
                sessions_to_abort.append(session)
        _browser_runs_secondary.pop(sid, None)
        _browser_audio_accepting_secondary.pop(sid, None)
        _clear_browser_audio_state(_browser_audio_accepting_secondary, sid)
        audio_backlog.pop(sid, None)
        audio_backlog_secondary.pop(sid, None)
    for session in sessions_to_abort:
        try:
            session.abort()
        except Exception:
            pass
    return jsonify({"success": True})

@app.route("/api/history/clear", methods=["POST"])
def api_history_clear():
    with _history_lock:
        _save_history([])
    return jsonify({"success": True})


# ───────────────── Clipboard ─────────────────


_last_clipboard_snapshot = [""]  # 记录上次 OneTalk 写入剪贴板的内容，用于读取时排除自污染


def _copy_to_clipboard(text: str) -> bool:
    """Write Unicode text through the Windows clipboard API wrapper."""
    last_error = None
    for attempt in range(5):
        try:
            pyperclip.copy(text)
            _last_clipboard_snapshot[0] = text.strip()[:200]
            print(f"[OneTalk] clipboard ok, {len(text)} chars")
            return True
        except Exception as exc:
            last_error = exc
            if attempt < 4:
                time.sleep(0.05 * (2 ** attempt))
    print(f"[OneTalk] clipboard error after retries: {last_error}")
    return False


_desktop_api = [None]


def bind_desktop_api(api) -> None:
    """Bind the Windows desktop coordinator without importing the UI layer."""
    _desktop_api[0] = api


@app.route("/api/debug/effect/<int:style>", methods=["GET", "POST"])
def api_debug_effect(style):
    """调试：HTTP 触发悬浮球处理中特效预览，等价于齿轮菜单显示特效N（1-4）"""
    api = _desktop_api[0]
    if api is None:
        return jsonify({"ok": False, "error": "api not ready"}), 503
    return jsonify(api.test_processing_effect(style))


@app.route("/api/clipboard/copy", methods=["POST"])
def api_clipboard_copy():
    """服务端写剪贴板 — 绕开浏览器 Clipboard API 限制"""
    text = (request.json or {}).get("text", "")
    if not text:
        return jsonify({"success": False, "error": "empty text"}), 400
    ok = _copy_to_clipboard(text)
    if ok:
        return jsonify({"success": True})
    else:
        return jsonify({"success": False, "error": "clipboard write failed"}), 500




# ───────────────── Main ─────────────────

if __name__ == "__main__":
    _initialize()
    print("🎙  OneTalk Demo running at http://localhost:5050")
    print("   Lite UI: http://localhost:5050/")
    socketio.run(app, host="127.0.0.1", port=5050, debug=False, allow_unsafe_werkzeug=True)
