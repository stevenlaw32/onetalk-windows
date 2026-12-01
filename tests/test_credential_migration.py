import json

from scripts.migrate_local_credentials import migrate


def test_migrates_credentials_without_putting_them_in_project(monkeypatch, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("DASHSCOPE_API_KEY=asr-secret\n", encoding="utf-8")
    (source / "llm_config.json").write_text(
        json.dumps({"api_key": "llm-secret", "base_url": "https://example.invalid/v1"}),
        encoding="utf-8",
    )
    destination = tmp_path / "destination"
    monkeypatch.setenv("ONETALK_HOME", str(destination))

    assert migrate(source) == {"aliyun_asr": "migrated", "llm": "migrated"}
    app_config = json.loads((destination / "config.json").read_text(encoding="utf-8"))
    llm_config = json.loads((destination / "llm_config.json").read_text(encoding="utf-8"))
    assert app_config["asr"]["providers"]["aliyun"]["credentials"]["api_key"] == "asr-secret"
    assert llm_config["api_key"] == "llm-secret"


def test_does_not_overwrite_existing_credentials(monkeypatch, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("DASHSCOPE_API_KEY=new-asr\n", encoding="utf-8")
    (source / "llm_config.json").write_text(json.dumps({"api_key": "new-llm"}), encoding="utf-8")
    destination = tmp_path / "destination"
    destination.mkdir()
    (destination / "config.json").write_text(
        json.dumps(
            {
                "asr": {
                    "providers": {"aliyun": {"credentials": {"api_key": "existing-asr"}}}
                }
            }
        ),
        encoding="utf-8",
    )
    (destination / "llm_config.json").write_text(
        json.dumps({"api_key": "existing-llm"}), encoding="utf-8"
    )
    monkeypatch.setenv("ONETALK_HOME", str(destination))

    assert migrate(source) == {"aliyun_asr": "kept", "llm": "kept"}
    assert "existing-asr" in (destination / "config.json").read_text(encoding="utf-8")
    assert "existing-llm" in (destination / "llm_config.json").read_text(encoding="utf-8")


def test_persists_removed_provider_cleanup_without_new_credentials(
    monkeypatch, tmp_path
):
    source = tmp_path / "source"
    source.mkdir()
    (source / ".env").write_text("", encoding="utf-8")
    destination = tmp_path / "destination"
    destination.mkdir()
    (destination / "config.json").write_text(
        json.dumps(
            {
                "provider": "rpa",
                "rpa_llm_key": "removed-secret",
                "asr": {
                    "provider_primary": "rpa",
                    "model_primary": "rpa-funasr",
                    "provider_secondary": "aliyun",
                    "model_secondary": "paraformer-realtime-v2",
                    "providers": {
                        "aliyun": {"credentials": {"api_key": "existing-asr"}},
                        "rpa": {"credentials": {}, "asr_url": "wss://removed"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("ONETALK_HOME", str(destination))

    result = migrate(source)

    assert result["aliyun_asr"] == "kept"
    config = json.loads((destination / "config.json").read_text(encoding="utf-8"))
    assert config["provider"] == "aliyun"
    assert config["asr"]["provider_primary"] == "aliyun"
    assert "rpa" not in config["asr"]["providers"]
    assert "rpa_llm_key" not in config
