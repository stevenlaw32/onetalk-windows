import json

from scripts import scan_release


def test_release_scan_detects_local_secret_without_reporting_value(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    source = root / "src"
    source.mkdir(parents=True)
    appdata = tmp_path / "appdata"
    home = appdata / "OneTalk"
    home.mkdir(parents=True)
    secret = "real-local-secret-value"
    (home / "config.json").write_text(
        json.dumps({"api_key": secret}), encoding="utf-8"
    )
    (source / "module.py").write_text(
        f"VALUE = {secret!r}\n", encoding="utf-8"
    )
    monkeypatch.setattr(scan_release, "ROOT", root)
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.delenv("ONETALK_HOME", raising=False)

    result = scan_release.scan()
    serialized = json.dumps(result)

    assert result["passed"] is False
    assert any(item["type"] == "local_credential_value" for item in result["findings"])
    assert secret not in serialized


def test_release_scan_does_not_treat_hotkey_as_a_credential(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    source = root / "src"
    source.mkdir(parents=True)
    appdata = tmp_path / "appdata"
    home = appdata / "OneTalk"
    home.mkdir(parents=True)
    hotkey = "Ctrl+Shift+Z"
    (home / "config.json").write_text(
        json.dumps({"hotkey": hotkey}), encoding="utf-8"
    )
    (source / "module.py").write_text(
        f"DEFAULT_HOTKEY = {hotkey!r}\n", encoding="utf-8"
    )
    monkeypatch.setattr(scan_release, "ROOT", root)
    monkeypatch.setenv("APPDATA", str(appdata))
    monkeypatch.delenv("ONETALK_HOME", raising=False)

    result = scan_release.scan()

    assert result["passed"] is True
    assert result["local_secret_count"] == 0


def test_release_scan_rejects_user_data_in_frozen_directory(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    frozen = root / "dist" / "OneTalk"
    frozen.mkdir(parents=True)
    (frozen / "history.json").write_text("[]", encoding="utf-8")
    monkeypatch.setattr(scan_release, "ROOT", root)
    monkeypatch.setenv("ONETALK_HOME", str(tmp_path / "empty-home"))

    result = scan_release.scan()

    assert any(item["type"] == "user_data_file" for item in result["findings"])


def test_release_scan_covers_installer_and_records_provenance(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    installer_dir = root / "dist" / "installer"
    installer_dir.mkdir(parents=True)
    (installer_dir / "OneTalk-Windows-Setup-1.0.0.exe").write_bytes(b"setup")
    monkeypatch.setattr(scan_release, "ROOT", root)
    monkeypatch.setenv("ONETALK_HOME", str(tmp_path / "empty-home"))

    result = scan_release.scan()

    assert "dist\\installer" in result["roots"]
    assert result["provenance"]["artifacts"]["installer"]["present"] is True
    assert len(result["provenance"]["artifacts"]["installer"]["sha256"]) == 64
    assert len(result["provenance"]["scanned_tree_sha256"]) == 64


def test_release_scan_detects_quoted_json_style_literal(tmp_path, monkeypatch):
    root = tmp_path / "repo"
    source = root / "src"
    source.mkdir(parents=True)
    (source / "settings.json").write_text(
        '{"api_key": "hardcoded-secret-value"}', encoding="utf-8"
    )
    monkeypatch.setattr(scan_release, "ROOT", root)
    monkeypatch.setenv("ONETALK_HOME", str(tmp_path / "empty-home"))

    result = scan_release.scan()

    assert any(
        item["type"] == "literal_credential_pattern" for item in result["findings"]
    )


def test_release_build_requires_clean_worktree():
    script = (scan_release.ROOT / "scripts" / "build_app.ps1").read_text(encoding="utf-8")
    assert "git -C $ProjectRoot status --porcelain" in script
    assert "Refusing release build from a dirty worktree" in script
    assert script.count("scan_release.py") == 2
