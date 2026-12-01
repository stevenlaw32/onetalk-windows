# -*- coding: utf-8 -*-
"""config.json 写入竞态回归测试（2026-07-10 真机事故）。

事故链：/api/app_config/save 用 write_text 落盘（先截断再写），并发的
GET /api/asr/config 恰好在截断窗口读文件 → 解析失败被当成空配置 →
_load_app_config 判定"未迁移"→ 把 asr 节默认值持久化，洗掉整个 config.json
（用户丢失 secondary=qwen3 选择与全部偏好字段）。

修复三件套：_atomic_write_json（临时文件+os.replace）、_CONFIG_IO_LOCK
（串行化读-合并-写）、解析失败不落盘（parse_ok 门）。
"""
import json
import threading

import pytest


VALID_CFG = {
    "provider": "aliyun",
    "api_key": "sk-test-key",
    "asr_model_secondary": "qwen3-asr-flash-realtime",
    "overlay_mode": "marquee",          # 哨兵：迁移/保存都不该动它
    "asr": {
        "provider_primary": "aliyun",
        "provider_secondary": "aliyun",
        "model_primary": "fun-asr-realtime-2026-02-28",
        "model_secondary": "qwen3-asr-flash-realtime",
        "providers": {
            "aliyun": {"credentials": {"api_key": "sk-test-key"}},
        },
    },
}


def _write_raw(cfg_path, text):
    cfg_path.write_text(text, encoding="utf-8")


def test_corrupt_config_read_does_not_clobber_disk(temp_onetalk_home):
    """半截/损坏的 config.json：内存兜底可以，但磁盘文件必须原样保留。"""
    from onetalk.web import backend as app_mod

    cfg_path = temp_onetalk_home / "config.json"
    torn = json.dumps(VALID_CFG, ensure_ascii=False, indent=2)[:57]  # 模拟截断窗口
    _write_raw(cfg_path, torn)

    cfg = app_mod._load_app_config()
    assert "asr" in cfg, "内存中仍应给出可用配置（迁移兜底）"
    assert cfg_path.read_text(encoding="utf-8") == torn, \
        "解析失败绝不能触发落盘——事故根因就是默认值覆盖了真实配置"


def test_valid_config_untouched_by_load(temp_onetalk_home):
    """已迁移的正常配置：load 不应产生任何写入。"""
    from onetalk.web import backend as app_mod

    cfg_path = temp_onetalk_home / "config.json"
    raw = json.dumps(VALID_CFG, ensure_ascii=False, indent=2)
    _write_raw(cfg_path, raw)

    cfg = app_mod._load_app_config()
    assert cfg["asr"]["model_secondary"] == "qwen3-asr-flash-realtime"
    assert cfg_path.read_text(encoding="utf-8") == raw


def test_atomic_write_never_exposes_partial_file(temp_onetalk_home):
    """写入过程中任意时刻读文件，都必须是完整合法 JSON（旧 write_text 有截断窗口）。"""
    from onetalk.web import backend as app_mod

    cfg_path = temp_onetalk_home / "config.json"
    _write_raw(cfg_path, json.dumps(VALID_CFG, ensure_ascii=False, indent=2))

    stop = threading.Event()
    bad = []

    def reader():
        while not stop.is_set():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if "asr" not in data:
                    bad.append("missing asr")
            except PermissionError:
                # Windows replace can make the directory entry briefly unavailable;
                # this is not a partial read and callers retry under _CONFIG_IO_LOCK.
                continue
            except Exception as e:
                bad.append(repr(e))

    t = threading.Thread(target=reader, daemon=True)
    t.start()
    payload = dict(VALID_CFG)
    for i in range(300):
        payload["overlay_mode"] = f"marquee-{i}"   # 每轮内容不同，强制真实写盘
        app_mod._atomic_write_json(app_mod.APP_CONFIG_FILE, payload)
    stop.set()
    t.join(timeout=5)
    assert not bad, f"读到损坏内容 {len(bad)} 次，如 {bad[0]}"


def test_incident_replay_save_vs_asr_config_get(temp_onetalk_home):
    """事故重放：并发 POST /api/app_config/save × GET /api/asr/config，
    结束后 asr 节与哨兵字段必须完好（事故中 secondary 被重置成默认值）。"""
    from onetalk.web import backend as app_mod

    cfg_path = temp_onetalk_home / "config.json"
    _write_raw(cfg_path, json.dumps(VALID_CFG, ensure_ascii=False, indent=2))

    errors = []

    def hammer_save():
        client = app_mod.app.test_client()
        for i in range(40):
            r = client.post("/api/app_config/save",
                            json={"use_itn": bool(i % 2)})
            if r.status_code != 200:
                errors.append(f"save {r.status_code}")

    def hammer_get():
        client = app_mod.app.test_client()
        for _ in range(80):
            r = client.get("/api/asr/config")
            if r.status_code != 200:
                errors.append(f"get {r.status_code}")

    threads = [threading.Thread(target=hammer_save),
               threading.Thread(target=hammer_get),
               threading.Thread(target=hammer_get)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, errors
    final = json.loads(cfg_path.read_text(encoding="utf-8"))
    assert final["asr"]["model_secondary"] == "qwen3-asr-flash-realtime", \
        "副通道选择被洗掉（事故复现）"
    assert final.get("overlay_mode", "").startswith("marquee"), "偏好字段丢失"
    assert final["asr"]["providers"]["aliyun"]["credentials"]["api_key"] == "sk-test-key"
