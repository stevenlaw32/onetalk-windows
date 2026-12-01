"""Bind a clean Git revision, release artifacts, and acceptance reports."""

from __future__ import annotations

import argparse
import hashlib
import json
import platform
import subprocess
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_EXE = ROOT / "dist" / "OneTalk" / "OneTalk.exe"
DEFAULT_INSTALLER = (
    ROOT / "dist" / "installer" / "OneTalk-Windows-Setup-1.0.0.exe"
)


def _git(*args: str) -> str:
    return subprocess.check_output(
        ["git", "-C", str(ROOT), *args],
        text=True,
        encoding="utf-8",
        errors="replace",
    ).strip()


def _file_record(path: Path, *, parse_status: bool = False) -> dict:
    resolved = path.resolve()
    if not resolved.is_file():
        raise FileNotFoundError(resolved)
    with resolved.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    record = {
        "path": str(resolved.relative_to(ROOT)),
        "size": resolved.stat().st_size,
        "sha256": digest,
    }
    if parse_status:
        payload = json.loads(resolved.read_text(encoding="utf-8-sig"))
        record["status"] = payload.get("status")
        record["passed"] = payload.get("passed")
        provenance = payload.get("provenance") or {}
        record["git_sha"] = payload.get("git_sha") or provenance.get("git_sha")
        has_status = payload.get("status") is not None
        has_passed = payload.get("passed") is not None
        if not has_status and not has_passed:
            raise ValueError(f"Acceptance report has no pass marker: {resolved}")
        if has_status and record["status"] != "passed":
            raise ValueError(f"Acceptance report is not passing: {resolved}")
        if has_passed and record["passed"] is not True:
            raise ValueError(f"Acceptance report is not passing: {resolved}")
        artifacts = provenance.get("artifacts") or {}
        hashes = {
            "exe": {
                str(value).casefold()
                for value in (
                    payload.get("exe_sha256"),
                    payload.get("installed_exe_sha256"),
                    (artifacts.get("exe") or {}).get("sha256"),
                )
                if value
            },
            "installer": {
                str(value).casefold()
                for value in (
                    payload.get("installer_sha256"),
                    (artifacts.get("installer") or {}).get("sha256"),
                )
                if value
            },
        }
        record["artifact_sha256"] = {
            kind: sorted(values) for kind, values in hashes.items() if values
        }
    return record


def build_manifest(
    exe: Path,
    installer: Path,
    reports: list[Path],
    *,
    source_sha: str | None = None,
) -> dict:
    dirty = bool(_git("status", "--porcelain"))
    if dirty:
        raise RuntimeError("Release manifest requires a clean worktree")
    generator_sha = _git("rev-parse", "HEAD")
    artifact_source_sha = source_sha or generator_sha
    if source_sha:
        subprocess.check_call(
            [
                "git",
                "-C",
                str(ROOT),
                "merge-base",
                "--is-ancestor",
                artifact_source_sha,
                generator_sha,
            ]
        )
    artifact_records = {
        "exe": _file_record(exe),
        "installer": _file_record(installer),
    }
    report_records = [_file_record(path, parse_status=True) for path in reports]
    mismatches = [
        record["path"]
        for record in report_records
        if record.get("git_sha") and record["git_sha"] != artifact_source_sha
    ]
    if mismatches:
        raise ValueError(f"Report Git SHA does not match artifact source: {mismatches}")
    if not any(record.get("git_sha") for record in report_records):
        raise ValueError("No report is bound to the artifact source Git SHA")
    unbound = []
    for record in report_records:
        git_bound = record.get("git_sha") == artifact_source_sha
        artifact_bound = any(
            artifact["sha256"]
            in record.get("artifact_sha256", {}).get(kind, [])
            for kind, artifact in artifact_records.items()
        )
        if not git_bound and not artifact_bound:
            unbound.append(record["path"])
    if unbound:
        raise ValueError(f"Acceptance report is not bound to source or artifacts: {unbound}")
    for kind, artifact in artifact_records.items():
        observed = {
            digest
            for record in report_records
            for digest in record.get("artifact_sha256", {}).get(kind, [])
        }
        if not observed:
            raise ValueError(f"No report is bound to the {kind} artifact")
        if observed != {artifact["sha256"]}:
            raise ValueError(f"Report {kind} hash does not match the release artifact")
    return {
        "schema_version": 1,
        "generated_at": datetime.now().astimezone().isoformat(),
        "source": {
            "git_sha": artifact_source_sha,
            "branch": _git("branch", "--show-current"),
            "clean": True,
        },
        "manifest_generator_git_sha": generator_sha,
        "environment": {
            "windows": platform.platform(),
            "python": platform.python_version(),
        },
        "artifacts": artifact_records,
        "reports": report_records,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--exe", type=Path, default=DEFAULT_EXE)
    parser.add_argument("--installer", type=Path, default=DEFAULT_INSTALLER)
    parser.add_argument("--report", type=Path, action="append", required=True)
    parser.add_argument(
        "--source-sha",
        help="Artifact source revision when evidence tooling was committed afterward.",
    )
    args = parser.parse_args()

    manifest = build_manifest(
        args.exe,
        args.installer,
        args.report,
        source_sha=args.source_sha,
    )
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
