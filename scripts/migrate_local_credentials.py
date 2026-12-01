from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path

from dotenv import dotenv_values

from onetalk.core.config_migration import migrate_config, sync_asr_into_legacy_fields
from onetalk.paths import app_data_dir


def _load_json(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _atomic_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def migrate(source_demo: Path, *, force: bool = False) -> dict[str, str]:
    destination = app_data_dir()
    destination.mkdir(parents=True, exist_ok=True)
    result: dict[str, str] = {}

    env_values = dotenv_values(source_demo / ".env")
    dashscope_key = str(env_values.get("DASHSCOPE_API_KEY") or "").strip()
    config_path = destination / "config.json"
    config = _load_json(config_path)
    existing_asr_key = (
        config.get("asr", {})
        .get("providers", {})
        .get("aliyun", {})
        .get("credentials", {})
        .get("api_key")
    )
    config, config_changed = migrate_config(
        config, env={"DASHSCOPE_API_KEY": dashscope_key}
    )
    credentials = (
        config.setdefault("asr", {})
        .setdefault("providers", {})
        .setdefault("aliyun", {})
        .setdefault("credentials", {})
    )
    if dashscope_key and (force or not existing_asr_key):
        credentials["api_key"] = dashscope_key
        sync_asr_into_legacy_fields(config)
        config_changed = True
        result["aliyun_asr"] = "migrated"
    else:
        result["aliyun_asr"] = "kept" if credentials.get("api_key") else "missing"
    if config_changed:
        _atomic_json(config_path, config)

    source_llm = _load_json(source_demo / "llm_config.json")
    llm_path = destination / "llm_config.json"
    current_llm = _load_json(llm_path)
    if source_llm.get("api_key") and (force or not current_llm.get("api_key")):
        _atomic_json(llm_path, source_llm)
        result["llm"] = "migrated"
    else:
        result["llm"] = "kept" if current_llm.get("api_key") else "missing"

    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="Migrate local OneTalk credentials without printing secrets")
    parser.add_argument("source_demo", type=Path)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    result = migrate(args.source_demo.resolve(), force=args.force)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0 if all(value != "missing" for value in result.values()) else 2


if __name__ == "__main__":
    raise SystemExit(main())
