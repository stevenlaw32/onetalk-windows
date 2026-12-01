"""Release credential and user-data scan without printing secret values."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
TEXT_SUFFIXES = {".py", ".html", ".js", ".json", ".toml", ".ps1", ".iss", ".spec", ".md", ".txt"}
USER_DATA_NAMES = {
    "config.json",
    "history.json",
    "llm_config.json",
    "user_hotwords.json",
    "user_profile.json",
    "onetalk.log",
}
LITERAL_PATTERN = re.compile(
    r"(?i)['\"]?(api[_-]?key|secret[_-]?key|access[_-]?key|token|password)['\"]?"
    r"\s*[=:]\s*['\"]([^'\"\s]{16,})['\"]"
)
SECRET_FIELD_PARTS = {"key", "secret", "token", "password"}
SECRET_FIELD_COMPOUNDS = {
    "apikey",
    "accesskey",
    "secretkey",
    "clientsecret",
    "secretid",
    "accesstoken",
    "authtoken",
}


def _is_secret_field(key_name: str) -> bool:
    name = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", "_", str(key_name))
    name = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).casefold()
    parts = re.findall(r"[a-z0-9]+", name)
    return bool(SECRET_FIELD_PARTS.intersection(parts)) or "".join(parts) in SECRET_FIELD_COMPOUNDS


def _collect_secret_values(value, output: set[bytes], key_name: str = "") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            _collect_secret_values(item, output, str(key))
    elif isinstance(value, list):
        for item in value:
            _collect_secret_values(item, output, key_name)
    elif isinstance(value, str):
        if _is_secret_field(key_name) and len(value) >= 8:
            output.add(value.encode("utf-8"))


def _load_local_secrets() -> set[bytes]:
    home = Path(os.environ.get("ONETALK_HOME") or Path(os.environ.get("APPDATA", "")) / "OneTalk")
    secrets_found: set[bytes] = set()
    for name in ("config.json", "llm_config.json"):
        path = home / name
        if not path.is_file():
            continue
        try:
            _collect_secret_values(json.loads(path.read_text(encoding="utf-8")), secrets_found)
        except Exception:
            continue
    return secrets_found


def _contains_any_secret(path: Path, secret_values: set[bytes]) -> bool:
    if not secret_values:
        return False
    overlap = max(len(value) for value in secret_values) - 1
    tail = b""
    with path.open("rb") as handle:
        while chunk := handle.read(1024 * 1024):
            data = tail + chunk
            if any(value in data for value in secret_values):
                return True
            tail = data[-overlap:] if overlap > 0 else b""
    return False


def _sha256_file(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def _scan_provenance(files: list[Path]) -> dict:
    tree = hashlib.sha256()
    for path in sorted(files):
        relative = str(path.relative_to(ROOT)).replace("\\", "/")
        tree.update(relative.encode("utf-8"))
        tree.update(b"\0")
        tree.update(bytes.fromhex(_sha256_file(path)))
    try:
        git_sha = subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            text=True,
            encoding="utf-8",
            errors="replace",
        ).strip()
        dirty = bool(
            subprocess.check_output(
                ["git", "-C", str(ROOT), "status", "--porcelain"],
                text=True,
                encoding="utf-8",
                errors="replace",
            ).strip()
        )
    except (OSError, subprocess.CalledProcessError):
        git_sha = None
        dirty = None
    artifacts = {}
    for name, path in (
        ("exe", ROOT / "dist" / "OneTalk" / "OneTalk.exe"),
        (
            "installer",
            ROOT / "dist" / "installer" / "OneTalk-Windows-Setup-1.0.0.exe",
        ),
    ):
        artifacts[name] = {
            "present": path.is_file(),
            "sha256": _sha256_file(path) if path.is_file() else None,
        }
    return {
        "git_sha": git_sha,
        "git_dirty": dirty,
        "scanned_tree_sha256": tree.hexdigest(),
        "artifacts": artifacts,
    }


def scan() -> dict:
    findings = []
    secret_values = _load_local_secrets()
    roots = [
        ROOT / "src",
        ROOT / "packaging",
        ROOT / "scripts",
        ROOT / "dist" / "OneTalk",
        ROOT / "dist" / "installer",
    ]
    files = [path for base in roots if base.exists() for path in base.rglob("*") if path.is_file()]

    for path in files:
        relative = str(path.relative_to(ROOT))
        if path.name.casefold() in USER_DATA_NAMES:
            findings.append({"type": "user_data_file", "path": relative})
        if _contains_any_secret(path, secret_values):
            findings.append({"type": "local_credential_value", "path": relative})
        if path.suffix.casefold() in TEXT_SUFFIXES:
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            for line_number, line in enumerate(text.splitlines(), 1):
                if LITERAL_PATTERN.search(line):
                    findings.append({
                        "type": "literal_credential_pattern",
                        "path": relative,
                        "line": line_number,
                    })

    return {
        "generated_at": datetime.now().astimezone().isoformat(),
        "roots": [str(path.relative_to(ROOT)) for path in roots],
        "local_secret_count": len(secret_values),
        "files_scanned": len(files),
        "provenance": _scan_provenance(files),
        "findings": findings,
        "passed": not findings,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    result = scan()
    report = args.report or ROOT / "test-results" / (
        "release-security-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".json"
    )
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(report)
    if not result["passed"]:
        print(f"release scan failed: {len(result['findings'])} finding(s)", file=sys.stderr)
        return 1
    print(f"release scan passed: {result['files_scanned']} files")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
