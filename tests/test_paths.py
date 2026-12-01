from pathlib import Path

import pytest

from onetalk.paths import (
    app_data_dir,
    ensure_app_dirs,
    migrate_legacy_user_data,
    package_resource_path,
    resource_path,
)


def test_app_data_uses_override(monkeypatch, tmp_path):
    target = tmp_path / "isolated"
    monkeypatch.setenv("ONETALK_HOME", str(target))
    assert app_data_dir() == target.resolve()


def test_app_data_uses_windows_appdata(monkeypatch, tmp_path):
    monkeypatch.delenv("ONETALK_HOME", raising=False)
    monkeypatch.setenv("APPDATA", str(tmp_path))
    assert app_data_dir() == tmp_path / "OneTalk"


def test_app_data_requires_profile(monkeypatch):
    monkeypatch.delenv("ONETALK_HOME", raising=False)
    monkeypatch.delenv("APPDATA", raising=False)
    with pytest.raises(RuntimeError, match="APPDATA"):
        app_data_dir()


def test_ensure_app_dirs(monkeypatch, tmp_path):
    monkeypatch.setenv("ONETALK_HOME", str(tmp_path / "data"))
    paths = ensure_app_dirs()
    assert set(paths) == {"root", "logs", "cache"}
    assert all(path.is_dir() for path in paths.values())


def test_resource_path_in_development():
    assert resource_path("docs", "PRODUCT_SPEC.md").is_file()
    assert resource_path("docs", "PRODUCT_SPEC.md") == Path(resource_path("docs")) / "PRODUCT_SPEC.md"


def test_package_resource_path_in_development():
    assert package_resource_path("resources", "common_hotwords.json").is_file()


def test_legacy_user_data_migration_is_non_overwriting_and_idempotent(tmp_path):
    legacy = tmp_path / "legacy"
    destination = tmp_path / "new"
    legacy.mkdir()
    destination.mkdir()
    (legacy / "config.json").write_text('{"legacy":true}', encoding="utf-8")
    (legacy / "history.json").write_text("{broken json", encoding="utf-8")
    (destination / "config.json").write_text('{"new":true}', encoding="utf-8")

    first = migrate_legacy_user_data(destination, legacy)
    second = migrate_legacy_user_data(destination, legacy)

    assert first == {"config.json": "kept", "history.json": "migrated"}
    assert second == {"config.json": "kept", "history.json": "kept"}
    assert (destination / "config.json").read_text(encoding="utf-8") == '{"new":true}'
    assert (destination / "history.json").read_text(encoding="utf-8") == "{broken json"
    assert (legacy / "history.json").exists()
