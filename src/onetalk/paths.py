from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


APP_NAME = "OneTalk"
LEGACY_DATA_FILES = (
    "config.json",
    "history.json",
    "llm_config.json",
    "user_hotwords.json",
    "user_profile.json",
    "asr_config.json",
)


def app_data_dir() -> Path:
    """Return the writable per-user data directory."""
    override = os.environ.get("ONETALK_HOME")
    if override:
        return Path(override).expanduser().resolve()

    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise RuntimeError("APPDATA is not available; OneTalk requires a Windows user profile")
    return Path(appdata) / APP_NAME


def ensure_app_dirs() -> dict[str, Path]:
    root = app_data_dir()
    if not os.environ.get("ONETALK_HOME"):
        migrate_legacy_user_data(root)
    paths = {
        "root": root,
        "logs": root / "logs",
        "cache": root / "cache",
    }
    for path in paths.values():
        path.mkdir(parents=True, exist_ok=True)
    return paths


def migrate_legacy_user_data(
    destination: Path | None = None,
    legacy: Path | None = None,
) -> dict[str, str]:
    """Copy legacy ~/.onetalk files once without overwriting newer data."""
    destination = Path(destination) if destination is not None else app_data_dir()
    legacy = Path(legacy) if legacy is not None else Path.home() / ".onetalk"
    result = {}
    try:
        if legacy.resolve() == destination.resolve() or not legacy.is_dir():
            return result
    except OSError:
        return result
    destination.mkdir(parents=True, exist_ok=True)
    for name in LEGACY_DATA_FILES:
        source = legacy / name
        target = destination / name
        if not source.is_file():
            continue
        if target.exists():
            result[name] = "kept"
            continue
        temporary = target.with_name(f".{target.name}.migrating")
        try:
            shutil.copy2(source, temporary)
            try:
                os.link(temporary, target)
                result[name] = "migrated"
            except FileExistsError:
                result[name] = "kept"
            except OSError:
                if target.exists():
                    result[name] = "kept"
                else:
                    os.replace(temporary, target)
                    result[name] = "migrated"
        except OSError:
            result[name] = "failed"
        finally:
            temporary.unlink(missing_ok=True)
    return result


def resource_path(*parts: str) -> Path:
    """Resolve a bundled resource in development or a PyInstaller build."""
    bundle_root = getattr(sys, "_MEIPASS", None)
    base = Path(bundle_root) if bundle_root else Path(__file__).resolve().parents[2]
    return base.joinpath(*parts)


def package_resource_path(*parts: str) -> Path:
    """Resolve a file stored under the onetalk package in dev or frozen mode."""
    bundle_root = getattr(sys, "_MEIPASS", None)
    base = Path(bundle_root) / "onetalk" if bundle_root else Path(__file__).resolve().parent
    return base.joinpath(*parts)
