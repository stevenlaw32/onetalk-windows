import json

import pytest

from scripts import create_release_manifest as manifest


def test_file_record_hashes_passing_report(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"status": "passed"}), encoding="utf-8")

    record = manifest._file_record(report, parse_status=True)

    assert record["path"] == "report.json"
    assert record["size"] == report.stat().st_size
    assert len(record["sha256"]) == 64
    assert record["status"] == "passed"


def test_file_record_rejects_failed_report(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    report = tmp_path / "report.json"
    report.write_text(json.dumps({"status": "failed"}), encoding="utf-8")

    with pytest.raises(ValueError, match="not passing"):
        manifest._file_record(report, parse_status=True)


def test_file_record_accepts_powershell_utf8_bom(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps({"status": "passed", "git_sha": "abc"}),
        encoding="utf-8-sig",
    )

    record = manifest._file_record(report, parse_status=True)

    assert record["status"] == "passed"
    assert record["git_sha"] == "abc"


def test_file_record_rejects_contradictory_pass_markers(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps({"status": "failed", "passed": True}), encoding="utf-8"
    )

    with pytest.raises(ValueError, match="not passing"):
        manifest._file_record(report, parse_status=True)


def test_build_manifest_rejects_report_artifact_hash_mismatch(tmp_path, monkeypatch):
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    monkeypatch.setattr(manifest, "_git", lambda *args: "source-sha" if args[0] == "rev-parse" else "")
    exe = tmp_path / "app.exe"
    installer = tmp_path / "setup.exe"
    exe.write_bytes(b"exe")
    installer.write_bytes(b"installer")
    report = tmp_path / "report.json"
    report.write_text(
        json.dumps(
            {
                "status": "passed",
                "git_sha": "source-sha",
                "exe_sha256": "0" * 64,
                "installer_sha256": "1" * 64,
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="exe hash"):
        manifest.build_manifest(exe, installer, [report])


def test_build_manifest_rejects_individually_unbound_passing_report(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(manifest, "ROOT", tmp_path)
    monkeypatch.setattr(
        manifest,
        "_git",
        lambda *args: "source-sha" if args[0] == "rev-parse" else "",
    )
    exe = tmp_path / "app.exe"
    installer = tmp_path / "setup.exe"
    exe.write_bytes(b"exe")
    installer.write_bytes(b"installer")
    bound = tmp_path / "bound.json"
    bound.write_text(
        json.dumps(
            {
                "status": "passed",
                "git_sha": "source-sha",
                "exe_sha256": manifest._file_record(exe)["sha256"],
                "installer_sha256": manifest._file_record(installer)["sha256"],
            }
        ),
        encoding="utf-8",
    )
    unbound = tmp_path / "unbound.json"
    unbound.write_text(json.dumps({"passed": True}), encoding="utf-8")

    with pytest.raises(ValueError, match="not bound to source or artifacts"):
        manifest.build_manifest(exe, installer, [bound, unbound])
