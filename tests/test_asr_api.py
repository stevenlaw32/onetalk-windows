# -*- coding: utf-8 -*-
"""TC-A 组：ASR 设置接口测试（M2.2，Flask test client 全离线）。

覆盖 /api/asr/catalog、/api/asr/config GET/POST、/api/asr/test_connection。
真实云端连通性（阿里 test_connection）不在此测——用注册的 FakeProvider 验证
分发/凭证传递逻辑；真连通性归 M4 人工/半自动验收。
"""
import json

import pytest
import threading
from types import SimpleNamespace


OLD_CFG = {
    "provider": "aliyun",
    "api_key": "sk-test-key-1234567890",
    "dual_pass": True,
    "asr_model_primary": "fun-asr-realtime-2026-02-28",
    "asr_model_secondary": "qwen3-asr-flash-realtime",
}


@pytest.fixture
def client(temp_onetalk_home, monkeypatch):
    """隔离 HOME + 预置旧配置 + Flask test client。"""
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    (temp_onetalk_home / "config.json").write_text(
        json.dumps(OLD_CFG, ensure_ascii=False), encoding="utf-8")
    from onetalk.web import backend as app_mod
    app_mod.app.config["TESTING"] = True
    app_mod._load_app_config()   # 先触发一次迁移写回，让磁盘进入稳态（避免污染各用例的前后对比）
    yield app_mod.app.test_client(), app_mod, temp_onetalk_home


def _cfg_on_disk(home):
    return json.loads((home / "config.json").read_text(encoding="utf-8"))


# ───────── TC-A01 catalog ─────────

def test_a01_catalog_schema(client):
    c, app_mod, home = client
    data = c.get("/api/asr/catalog").get_json()
    providers = {p["id"]: p for p in data["providers"]}
    assert set(providers) == {"aliyun", "tencent"}

    tencent = providers["tencent"]
    assert [f["key"] for f in tencent["credential_fields"]] == \
        ["app_id", "secret_id", "secret_key"]
    assert tencent["settings_fields"][0]["key"] == "hotword_id"
    assert tencent["capabilities"]["hotword_style"] == "tencent_id"
    assert [m["id"] for m in tencent["models"]] == ["16k_zh", "16k_zh_en"]
    for m in tencent["models"]:
        assert m["roles"] == ["secondary"], "灰度期腾讯只开放副通道"
    assert tencent["models"][0]["price_per_sec"] == 0.00089
    assert tencent["models"][1]["price_per_sec"] == 0.00133

    aliyun = providers["aliyun"]
    assert aliyun["name"] == "阿里云百炼"
    assert aliyun["credential_fields"][0]["key"] == "api_key"
    assert aliyun["credential_fields"][0]["type"] == "password"
    assert set(aliyun["capabilities"]) == {"supports_itn", "supports_language_hints",
                                           "supports_hotwords", "hotword_style"}
    assert aliyun["capabilities"]["hotword_style"] == "dashscope_inline"
    assert len(aliyun["models"]) == 3
    for m in aliyun["models"]:
        assert set(m["roles"]) == {"primary", "secondary"}
        assert m["price_per_sec"] > 0

# ───────── TC-A02 GET 脱敏 ─────────

def test_a02_get_config_masked(client):
    c, app_mod, home = client
    resp = c.get("/api/asr/config")
    raw = resp.get_data(as_text=True)
    assert "sk-test-key-1234567890" not in raw, "响应任意位置不得含明文 Key"
    data = resp.get_json()
    assert data["provider_primary"] == "aliyun"
    assert data["model_primary"] == "fun-asr-realtime-2026-02-28"
    assert data["dual_pass"] is True
    aliyun = data["providers"]["aliyun"]
    assert aliyun["has_credentials"] is True
    assert aliyun["credentials_masked"]["api_key"].startswith("sk-tes")
    assert "••••" in aliyun["credentials_masked"]["api_key"]
    assert set(data["providers"]) == {"aliyun", "tencent"}
    app_view = c.get("/api/app_config/get").get_json()
    assert not any(key.startswith("rpa_") or key == "has_rpa_key" for key in app_view)


# ───────── TC-A03~A05 局部更新 / 深合并 / null 删除 ─────────

def test_a03_partial_update_dual_pass(client):
    c, app_mod, home = client
    before = _cfg_on_disk(home)
    r = c.post("/api/asr/config", json={"dual_pass": False})
    assert r.status_code == 200
    after = _cfg_on_disk(home)
    assert after["dual_pass"] is False
    assert after["asr"]["model_primary"] == before["asr"]["model_primary"], "其他字段不动"
    assert after["asr"]["providers"]["aliyun"]["credentials"]["api_key"] == \
        "sk-test-key-1234567890"


def test_a04_credentials_deep_merge(client):
    c, app_mod, home = client
    # 先塞两个凭证字段（模拟多字段服务商），再只更新其一
    cfg = _cfg_on_disk(home)
    cfg["asr"]["providers"]["aliyun"]["credentials"]["extra_token"] = "keep-me"
    (home / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    r = c.post("/api/asr/config",
               json={"providers": {"aliyun": {"credentials": {"api_key": "sk-updated-9876543210"}}}})
    assert r.status_code == 200
    creds = _cfg_on_disk(home)["asr"]["providers"]["aliyun"]["credentials"]
    assert creds["api_key"] == "sk-updated-9876543210"
    assert creds["extra_token"] == "keep-me", "未提交的凭证字段保留"


def test_a05_credentials_null_delete(client):
    c, app_mod, home = client
    r = c.post("/api/asr/config",
               json={"providers": {"aliyun": {"credentials": {"api_key": None}}}})
    assert r.status_code == 200
    creds = _cfg_on_disk(home)["asr"]["providers"]["aliyun"]["credentials"]
    assert "api_key" not in creds
    view = c.get("/api/asr/config").get_json()
    assert view["providers"]["aliyun"]["has_credentials"] is False


# ───────── TC-A06~A08 通道字段原子成对 ─────────

def test_a06_channel_pair_atomicity(client):
    c, app_mod, home = client
    before = _cfg_on_disk(home)
    r = c.post("/api/asr/config", json={"provider_secondary": "aliyun"})
    assert r.status_code == 400
    assert _cfg_on_disk(home) == before, "校验失败配置必须原样"


def test_a07_invalid_combo_rejected(client):
    c, app_mod, home = client
    before = _cfg_on_disk(home)
    # model 不属于该 provider
    r = c.post("/api/asr/config",
               json={"provider_primary": "aliyun", "model_primary": "16k_zh"})
    assert r.status_code == 400
    # roles 不符：腾讯灰度期不支持 primary
    r2 = c.post("/api/asr/config",
                json={"provider_primary": "tencent", "model_primary": "16k_zh"})
    assert r2.status_code == 400
    r2b = c.post("/api/asr/config",
                 json={"provider_secondary": "rpa", "model_secondary": "rpa-funasr"})
    assert r2b.status_code == 400
    # 未知 provider
    r3 = c.post("/api/asr/config",
                json={"provider_primary": "nonexist", "model_primary": "x"})
    assert r3.status_code == 400
    assert _cfg_on_disk(home) == before


def test_a08c_old_rpa_app_config_fields_are_discarded(client):
    c, app_mod, home = client
    response = c.post(
        "/api/app_config/save",
        json={
            "rpa_asr_url": "wss://removed",
            "rpa_llm_url": "https://removed",
            "rpa_llm_key": "removed-secret",
            "rpa_llm_key_masked": "removed-mask",
            "has_rpa_key": True,
            "overlay_mode": "marquee",
        },
    )
    assert response.status_code == 200
    disk = _cfg_on_disk(home)
    assert not any(key.startswith("rpa_") or key == "has_rpa_key" for key in disk)
    assert disk["overlay_mode"] == "marquee"


def test_a08_valid_pair_switch_and_legacy_dual_write(client):
    c, app_mod, home = client
    r = c.post("/api/asr/config", json={"provider_primary": "aliyun",
                                        "model_primary": "paraformer-realtime-v2"})
    assert r.status_code == 200
    on_disk = _cfg_on_disk(home)
    assert on_disk["asr"]["model_primary"] == "paraformer-realtime-v2"
    assert on_disk["asr_model_primary"] == "paraformer-realtime-v2", "旧字段双写（过渡期）"
    view = r.get_json()["config"]
    assert view["model_primary"] == "paraformer-realtime-v2"


def test_a08b_settings_field_whitelist(client):
    c, app_mod, home = client
    r = c.post("/api/asr/config",
               json={"providers": {"tencent": {"hotword_id": "hotword-42"}}})
    assert r.status_code == 200
    assert _cfg_on_disk(home)["asr"]["providers"]["tencent"]["hotword_id"] == "hotword-42"
    r2 = c.post("/api/asr/config",
                json={"providers": {"tencent": {"bogus_field": 1}}})
    assert r2.status_code == 400, "schema 外字段拒绝"
    before = _cfg_on_disk(home)
    r3 = c.post("/api/asr/config",
                json={"providers": {"rpa": {"credentials": {}}}})
    assert r3.status_code == 400
    assert _cfg_on_disk(home) == before


# ───────── TC-A10~A12 test_connection ─────────

def test_a10_test_connection_no_disk_write(client, fake_asr_provider):
    c, app_mod, home = client
    before = _cfg_on_disk(home)
    r = c.post("/api/asr/test_connection",
               json={"provider": "fake", "credentials": {"k": "temp-not-saved"}})
    assert r.status_code == 200
    body = r.get_json()
    assert body["success"] is True
    assert "temp-not-saved" in body["message"], "临时凭证应传给 provider"
    assert _cfg_on_disk(home) == before, "测试连接不写盘"


def test_a11_test_connection_stored_credentials(client, fake_asr_provider):
    c, app_mod, home = client
    cfg = _cfg_on_disk(home)
    cfg["asr"]["providers"]["fake"] = {"credentials": {"k": "stored-cred-42"}}
    (home / "config.json").write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")
    r = c.post("/api/asr/test_connection", json={"provider": "fake"})
    assert "stored-cred-42" in r.get_json()["message"], "缺省应使用已存凭证"


def test_a11b_test_connection_unknown_provider(client):
    c, app_mod, home = client
    r = c.post("/api/asr/test_connection", json={"provider": "nope"})
    assert r.status_code == 400


def test_a11d_test_connection_rejects_removed_rpa_without_disk_write(client):
    c, app_mod, home = client
    before = _cfg_on_disk(home)
    r = c.post("/api/asr/test_connection", json={"provider": "rpa"})
    assert r.status_code == 400
    assert _cfg_on_disk(home) == before


def test_a11c_test_connection_legacy_payload(client, fake_asr_provider, monkeypatch):
    """旧载荷 {api_key} → 视为 aliyun（asr_settings.html M3 改造前的兼容）。"""
    c, app_mod, home = client
    calls = []
    from onetalk.core import asr_providers

    class _StubAliyun:
        name = "aliyun"
        def test_connection(self, model=None):
            calls.append(model)
            return True, "ok"
    asr_providers.register_provider("aliyun", lambda cred: _StubAliyun())
    try:
        r = c.post("/api/asr/test_connection", json={"api_key": "sk-legacy"})
        assert r.status_code == 200 and r.get_json()["success"] is True
        assert calls == [None]
    finally:
        asr_providers.unregister_provider("aliyun")


def test_a12_test_connection_409_while_recording(client, fake_asr_provider):
    c, app_mod, home = client
    app_mod.active_sessions["fake-sid"] = object()
    try:
        r = c.post("/api/asr/test_connection", json={"provider": "fake"})
        assert r.status_code == 409
    finally:
        app_mod.active_sessions.clear()


# ───────── TC-A13 保存即生效 ─────────

def test_a13_save_takes_effect_immediately(client):
    c, app_mod, home = client
    c.post("/api/asr/config", json={"provider_secondary": "aliyun",
                                    "model_secondary": "paraformer-realtime-v2"})
    channels = app_mod.get_configured_asr_channels()
    assert channels[1] == ("aliyun", "paraformer-realtime-v2"), \
        "每次录音读配置，无需重启即生效"


# ───────── health_host ─────────

def test_health_host_follows_primary_provider(client):
    c, app_mod, home = client
    assert app_mod.get_asr_health_host() == ("dashscope.aliyuncs.com", 443)
    before = _cfg_on_disk(home)
    response = c.post("/api/asr/config", json={"provider_primary": "rpa",
                                               "model_primary": "rpa-funasr"})
    assert response.status_code == 400
    assert _cfg_on_disk(home) == before
    assert app_mod.get_asr_health_host() == ("dashscope.aliyuncs.com", 443)

# ───────── TC-A14 GET-all-POST-back 不得洗掉非阿里通道（2026-07-10 灰度事故回归）─────────

def test_a14_app_config_roundtrip_preserves_non_aliyun_secondary(client):
    """事故重放：副通道=tencent/16k_zh 时，Lite 浮层/智能粘贴开关的
    GET /api/app_config/get → 全量 POST /api/app_config/save 回写模式，
    不得把阿里语义 shim 算出的 asr_model_secondary 假值（paraformer 默认）
    镜像进 asr 节洗掉腾讯选择。"""
    c, app_mod, home = client
    # 进入灰度态：副通道切腾讯（凭证随便给，通道校验只看 catalog roles）
    r = c.post("/api/asr/config", json={
        "provider_secondary": "tencent", "model_secondary": "16k_zh",
        "providers": {"tencent": {"credentials": {
            "app_id": "1250000000", "secret_id": "AKIDtest", "secret_key": "sk"}}}})
    assert r.get_json()["success"], r.get_json()
    assert app_mod.get_configured_asr_channels()[1] == ("tencent", "16k_zh")

    # Lite 开关的真实行为：GET 全响应 → 改一个无关字段 → 整包 POST 回去
    got = c.get("/api/app_config/get").get_json()
    assert got["asr_model_secondary"] != "16k_zh", \
        "前提确认：GET 回显走阿里语义 shim，非阿里通道必然是假值"
    got["overlay_mode"] = "marquee"
    r = c.post("/api/app_config/save", json=got)
    assert r.get_json()["success"]

    # 断言：通道未被洗、无关字段正常生效、双写旧字段仍在磁盘（旧包兼容契约）
    assert app_mod.get_configured_asr_channels()[1] == ("tencent", "16k_zh"), \
        "GET-all-POST-back 洗掉了灰度配置（事故复现）"
    disk = _cfg_on_disk(home)
    assert disk["asr"]["provider_secondary"] == "tencent"
    assert disk["asr"]["model_secondary"] == "16k_zh"
    assert disk["overlay_mode"] == "marquee"
    assert disk.get("provider"), "双写的旧字段不得被从磁盘清除"
def test_browser_asr_start_is_rejected_while_desktop_recording_is_active():
    from onetalk.web import backend

    run = SimpleNamespace(is_active=lambda: True)
    desktop_api = SimpleNamespace(
        _recording_run=run,
        _recording_lock=threading.RLock(),
    )
    backend.bind_desktop_api(desktop_api)
    client = backend.socketio.test_client(backend.app)
    try:
        ack = client.emit("start_asr", {}, callback=True)
        packets = client.get_received()
        errors = [packet for packet in packets if packet["name"] == "asr_error"]
        assert errors
        assert "桌面录音正在进行" in errors[0]["args"][0]["error"]
        assert ack["ok"] is False
    finally:
        client.disconnect()
        backend.bind_desktop_api(None)
