# -*- coding: utf-8 -*-
"""TC-C 组：config.json 迁移测试（M2.1）。

纯函数矩阵（TC-C01~C08）直测 config_migration.migrate_config；
集成测试用 temp_onetalk_home 走 app._load_app_config 全链路。

注意：迁移为**非破坏性**（旧字段保留、asr_config.json 不动）——与设计稿
伪代码的偏差见 config_migration.py 模块注释；本测试按最终决策断言。
"""
import json

import pytest

from onetalk.core.config_migration import (
    migrate_config, sync_legacy_fields_into_asr,
    DEFAULT_MODEL, DEFAULT_SECONDARY_MODEL,
)


OLD_DEFAULT_CFG = {
    "overlay_mode": "marquee",
    "provider": "aliyun",
    "smart_paste": True,
    "api_key": "sk-test-key-1234567890",
    "dual_pass": True,
    "bilingual": True,
    "use_itn": True,
    "asr_model_secondary": "qwen3-asr-flash-realtime",
    "asr_model_primary": "fun-asr-realtime-2026-02-28",
}


def test_c01_old_default_config():
    """TC-C01：旧默认配置 → asr 节结构正确；旧字段保留（非破坏性）。"""
    cfg, changed = migrate_config(dict(OLD_DEFAULT_CFG))
    assert changed
    asr = cfg["asr"]
    assert asr["provider_primary"] == "aliyun"
    assert asr["provider_secondary"] == "aliyun"
    assert asr["model_primary"] == "fun-asr-realtime-2026-02-28"
    assert asr["model_secondary"] == "qwen3-asr-flash-realtime"
    assert asr["providers"]["aliyun"]["credentials"]["api_key"] == "sk-test-key-1234567890"
    assert set(asr["providers"]) == {"aliyun"}
    # 非破坏性：旧字段全部保留（旧版正式包共存需要）
    for k in ("provider", "api_key", "asr_model_primary", "asr_model_secondary"):
        assert k in cfg, f"旧字段 {k} 应保留"
    # 非 ASR 字段不动
    assert cfg["overlay_mode"] == "marquee" and cfg["dual_pass"] is True


def test_c02_provider_rpa():
    """TC-C02：旧 provider=rpa 安全回退阿里默认组合。"""
    old = dict(
        OLD_DEFAULT_CFG,
        provider="rpa",
        asr_model_primary="rpa-funasr",
        rpa_asr_url="wss://custom.rpa/ws/",
        rpa_llm_key="removed-secret",
    )
    cfg, _ = migrate_config(old)
    asr = cfg["asr"]
    assert asr["provider_primary"] == "aliyun"
    assert asr["model_primary"] == DEFAULT_MODEL
    assert asr["provider_secondary"] == "aliyun"
    assert asr["model_secondary"] == "qwen3-asr-flash-realtime"
    assert set(asr["providers"]) == {"aliyun"}
    assert cfg["provider"] == "aliyun"
    assert cfg["asr_model_primary"] == DEFAULT_MODEL
    assert not any(key.startswith("rpa_") for key in cfg)


def test_c03_asr_config_key_merged():
    """TC-C03：config.json 无 Key、asr_config.json 有 → 并入 credentials。"""
    old = {k: v for k, v in OLD_DEFAULT_CFG.items() if k != "api_key"}
    cfg, _ = migrate_config(old, asr_cfg={"api_key": "sk-from-asr-config"})
    assert cfg["asr"]["providers"]["aliyun"]["credentials"]["api_key"] == "sk-from-asr-config"


def test_c04_asr_config_priority():
    """TC-C04：两处都有且不一致 → asr_config.json 优先
    （与旧运行时 get_asr_api_key 的实际生效优先级一致）。"""
    cfg, _ = migrate_config(dict(OLD_DEFAULT_CFG), asr_cfg={"api_key": "sk-override"})
    assert cfg["asr"]["providers"]["aliyun"]["credentials"]["api_key"] == "sk-override"


def test_c05_env_fallback():
    """TC-C05：两处都无 Key，仅环境变量 → env Key 并入。"""
    old = {k: v for k, v in OLD_DEFAULT_CFG.items() if k != "api_key"}
    cfg, _ = migrate_config(old, env={"DASHSCOPE_API_KEY": "sk-from-env"})
    assert cfg["asr"]["providers"]["aliyun"]["credentials"]["api_key"] == "sk-from-env"


def test_c06_idempotent():
    """TC-C06：已有 asr 节 → 完全不变。"""
    once, _ = migrate_config(dict(OLD_DEFAULT_CFG))
    snapshot = json.dumps(once, sort_keys=True, ensure_ascii=False)
    twice, changed = migrate_config(once)
    assert not changed
    assert json.dumps(twice, sort_keys=True, ensure_ascii=False) == snapshot


def test_c07_missing_fields_tolerant():
    """TC-C07：只有 api_key 的极简旧配置 → 填默认值不抛异常。"""
    cfg, _ = migrate_config({"api_key": "sk-x"})
    asr = cfg["asr"]
    assert asr["model_primary"] == DEFAULT_MODEL
    assert asr["model_secondary"] == DEFAULT_SECONDARY_MODEL
    assert set(asr["providers"]) == {"aliyun"}


def test_c08_empty_config():
    """TC-C08：空配置 → 生成默认 asr 节。"""
    cfg, changed = migrate_config({})
    assert changed
    assert cfg["asr"]["provider_primary"] == "aliyun"
    assert cfg["asr"]["providers"]["aliyun"]["credentials"]["api_key"] == ""


@pytest.mark.parametrize("invalid_asr", [None, [], "invalid"])
def test_invalid_asr_shape_is_rebuilt_and_removed_provider_is_cleaned(invalid_asr):
    cfg, changed = migrate_config(
        {
            "provider": "rpa",
            "rpa_llm_key": "removed-secret",
            "asr": invalid_asr,
        }
    )
    assert changed is True
    assert cfg["provider"] == "aliyun"
    assert cfg["asr"]["provider_primary"] == "aliyun"
    assert cfg["asr"]["model_primary"] == DEFAULT_MODEL
    assert "rpa_llm_key" not in cfg


def test_sync_legacy_fields():
    """双写辅助：旧字段命名的部分更新镜像进 asr 节。"""
    cfg, _ = migrate_config(dict(OLD_DEFAULT_CFG))
    sync_legacy_fields_into_asr(cfg, {"api_key": "sk-new",
                                      "asr_model_primary": "paraformer-realtime-v2"})
    asr = cfg["asr"]
    assert asr["providers"]["aliyun"]["credentials"]["api_key"] == "sk-new"
    assert asr["model_primary"] == "paraformer-realtime-v2"
    # 未提交的字段不动
    assert asr["model_secondary"] == "qwen3-asr-flash-realtime"


def test_sync_legacy_rpa_payload_cannot_restore_removed_provider():
    cfg, _ = migrate_config(dict(OLD_DEFAULT_CFG))
    sync_legacy_fields_into_asr(
        cfg,
        {"provider": "rpa", "asr_model_primary": "rpa-funasr"},
    )
    assert cfg["asr"]["provider_primary"] == "aliyun"
    assert cfg["asr"]["model_primary"] == DEFAULT_MODEL


def test_existing_asr_rpa_selection_is_cleaned_idempotently():
    original = {
        "provider": "rpa",
        "rpa_llm_key": "removed-secret",
        "rpa_llm_key_masked": "removed-mask",
        "has_rpa_key": True,
        "overlay_mode": "marquee",
        "asr": {
            "provider_primary": "rpa",
            "model_primary": "rpa-funasr",
            "provider_secondary": "rpa",
            "model_secondary": "rpa-funasr",
            "providers": {
                "aliyun": {"credentials": {"api_key": "ali-key"}},
                "tencent": {"credentials": {"app_id": "1"}},
                "rpa": {"credentials": {}, "asr_url": "wss://removed"},
            },
        },
    }
    cleaned, changed = migrate_config(original)
    assert changed is True
    assert cleaned["asr"]["provider_primary"] == "aliyun"
    assert cleaned["asr"]["model_primary"] == DEFAULT_MODEL
    assert cleaned["asr"]["provider_secondary"] == "aliyun"
    assert cleaned["asr"]["model_secondary"] == DEFAULT_SECONDARY_MODEL
    assert set(cleaned["asr"]["providers"]) == {"aliyun", "tencent"}
    assert cleaned["provider"] == "aliyun"
    assert cleaned["asr_model_primary"] == DEFAULT_MODEL
    assert cleaned["asr_model_secondary"] == DEFAULT_SECONDARY_MODEL
    assert "rpa_llm_key" not in cleaned
    assert "rpa_llm_key_masked" not in cleaned
    assert "has_rpa_key" not in cleaned
    assert cleaned["overlay_mode"] == "marquee"
    again, changed_again = migrate_config(cleaned)
    assert changed_again is False
    assert again == cleaned


def test_stale_legacy_rpa_mirrors_valid_structured_aliyun_selection():
    original = {
        "provider": "rpa",
        "asr_model_primary": "rpa-funasr",
        "asr": {
            "provider_primary": "aliyun",
            "model_primary": "paraformer-realtime-v2",
            "provider_secondary": "tencent",
            "model_secondary": "16k_zh",
            "providers": {
                "aliyun": {"credentials": {"api_key": "ali-key"}},
                "tencent": {"credentials": {"app_id": "1"}},
            },
        },
    }
    cleaned, changed = migrate_config(original)
    assert changed is True
    assert cleaned["provider"] == "aliyun"
    assert cleaned["asr_model_primary"] == "paraformer-realtime-v2"
    assert cleaned["asr"]["provider_secondary"] == "tencent"


# ───────────────── 集成：app._load_app_config 全链路 ─────────────────

def _write_cfg(home, data):
    (home / "config.json").write_text(
        json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


def test_integration_load_migrates_and_persists(temp_onetalk_home, monkeypatch):
    """迁移写回一次、二次加载幂等；asr_config.json 原样保留；新 accessor 正确。"""
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    _write_cfg(temp_onetalk_home, OLD_DEFAULT_CFG)
    (temp_onetalk_home / "asr_config.json").write_text(
        json.dumps({"api_key": "sk-legacy-file"}), encoding="utf-8")

    from onetalk.web import backend as app_mod
    cfg = app_mod._load_app_config()
    assert cfg["asr"]["providers"]["aliyun"]["credentials"]["api_key"] == "sk-legacy-file"

    on_disk = json.loads((temp_onetalk_home / "config.json").read_text(encoding="utf-8"))
    assert "asr" in on_disk, "迁移应已写回磁盘"
    assert on_disk["api_key"] == OLD_DEFAULT_CFG["api_key"], "旧字段保留"
    assert (temp_onetalk_home / "asr_config.json").exists(), "asr_config.json 不改名不删除"

    # 二次加载幂等（不再改写文件）
    mtime = (temp_onetalk_home / "config.json").stat().st_mtime_ns
    app_mod._load_app_config()
    assert (temp_onetalk_home / "config.json").stat().st_mtime_ns == mtime

    # 新 accessor
    assert app_mod.get_asr_api_key() == "sk-legacy-file"
    assert app_mod.get_provider_credentials("aliyun") == {"api_key": "sk-legacy-file"}
    channels = app_mod.get_configured_asr_channels()
    assert channels == [("aliyun", "fun-asr-realtime-2026-02-28"),
                        ("aliyun", "qwen3-asr-flash-realtime")]
    assert app_mod.get_configured_asr_models() == (
        "fun-asr-realtime-2026-02-28", "qwen3-asr-flash-realtime")


def test_integration_rpa_primary_is_persistently_cleaned(temp_onetalk_home, monkeypatch):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    stale = dict(OLD_DEFAULT_CFG, provider="rpa", asr_model_primary="rpa-funasr")
    stale["asr"] = {
        "provider_primary": "rpa",
        "model_primary": "rpa-funasr",
        "provider_secondary": "aliyun",
        "model_secondary": "qwen3-asr-flash-realtime",
        "providers": {
            "aliyun": {"credentials": {"api_key": stale["api_key"]}},
            "rpa": {"credentials": {}, "asr_url": "wss://removed"},
        },
    }
    _write_cfg(temp_onetalk_home, stale)

    from onetalk.web import backend as app_mod
    channels = app_mod.get_configured_asr_channels()
    assert channels[0] == ("aliyun", DEFAULT_MODEL)
    assert channels[1] == ("aliyun", "qwen3-asr-flash-realtime")
    on_disk = json.loads((temp_onetalk_home / "config.json").read_text(encoding="utf-8"))
    assert on_disk["provider"] == "aliyun"
    assert "rpa" not in on_disk["asr"]["providers"]


def test_integration_corrupt_config(temp_onetalk_home, monkeypatch):
    """损坏 JSON → 不崩溃，返回带默认 asr 节的配置。"""
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    (temp_onetalk_home / "config.json").write_text("{not json!", encoding="utf-8")
    from onetalk.web import backend as app_mod
    cfg = app_mod._load_app_config()
    assert cfg["asr"]["provider_primary"] == "aliyun"
