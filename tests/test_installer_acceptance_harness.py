import hashlib
import json
import os
import subprocess
import sys
import uuid
import winreg
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "accept_installer.ps1"


def run_harness(
    tmp_path: Path,
    *,
    installer: Path,
    fault: str = "",
    simulate_success: bool = False,
    blocked_report: bool = False,
):
    if blocked_report:
        blocked_parent = tmp_path / "blocked-report-parent"
        blocked_parent.write_text("not a directory", encoding="utf-8")
        report_path = blocked_parent / "installer.json"
    else:
        report_path = tmp_path / "reports" / "installer.json"
    desktop = tmp_path / "shortcuts" / "desktop" / "OneTalk.lnk"
    start_menu = tmp_path / "shortcuts" / "start-menu" / "OneTalk.lnk"
    install_dir = tmp_path / "install"
    uninstall_key = (
        "HKCU:\\Software\\OneTalkAcceptanceTests\\"
        + uuid.uuid4().hex
    )
    command = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(SCRIPT),
        "-Installer",
        str(installer),
        "-InstallDir",
        str(install_dir),
        "-Python",
        sys.executable,
        "-ReportPath",
        str(report_path),
        "-DesktopShortcut",
        str(desktop),
        "-StartMenuShortcut",
        str(start_menu),
        "-UninstallKey",
        uninstall_key,
        "-HarnessTestRoot",
        str(tmp_path),
    ]
    if fault:
        command.extend(["-FaultInjection", fault])
    if simulate_success:
        command.append("-HarnessSimulateSuccess")
    env = os.environ.copy()
    env["ONETALK_ACCEPTANCE_ALLOW_FAULT_INJECTION"] = "1"
    fallback_dir = tmp_path / "fallback"
    fallback_dir.mkdir(exist_ok=True)
    env["TEMP"] = str(fallback_dir)
    env["TMP"] = str(fallback_dir)
    result = subprocess.run(
        command,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    expected_code = 0 if simulate_success else 1
    assert result.returncode == expected_code, result.stdout + result.stderr
    if blocked_report:
        fallback_reports = list(
            fallback_dir.glob("onetalk-installer-acceptance-*.json")
        )
        assert len(fallback_reports) == 1, result.stdout + result.stderr
        actual_report_path = fallback_reports[0]
    else:
        actual_report_path = report_path
    assert actual_report_path.is_file(), result.stdout + result.stderr
    report = json.loads(actual_report_path.read_text(encoding="utf-8-sig"))
    return result, report, desktop, start_menu


def test_installer_harness_early_failure_still_writes_json(tmp_path):
    missing_installer = tmp_path / "missing-installer.exe"

    _result, report, _desktop, _start_menu = run_harness(
        tmp_path, installer=missing_installer
    )

    assert report["status"] == "failed"
    assert report["primary_failure"]["type"] == "RuntimeException"
    assert "Installer not found" in report["primary_failure"]["message"]
    assert report["cleanup"]["ok"] is True
    assert report["cleanup"]["errors"] == []


def test_installer_harness_restores_desktop_after_partial_backup_failure(tmp_path):
    installer = tmp_path / "placeholder-installer.exe"
    installer.write_bytes(b"not executed")
    desktop_body = b"original desktop shortcut"
    start_menu_body = b"original start menu shortcut"
    desktop = tmp_path / "shortcuts" / "desktop" / "OneTalk.lnk"
    start_menu = tmp_path / "shortcuts" / "start-menu" / "OneTalk.lnk"
    desktop.parent.mkdir(parents=True)
    start_menu.parent.mkdir(parents=True)
    desktop.write_bytes(desktop_body)
    start_menu.write_bytes(start_menu_body)

    _result, report, desktop, start_menu = run_harness(
        tmp_path, installer=installer, fault="after_desktop_backup"
    )

    assert desktop.read_bytes() == desktop_body
    assert start_menu.read_bytes() == start_menu_body
    assert not Path(str(desktop) + ".onetalk-acceptance-backup").exists()
    assert not Path(str(start_menu) + ".onetalk-acceptance-backup").exists()
    assert report["shortcuts"]["desktop"]["state_restored"] is True
    assert report["shortcuts"]["start_menu"]["state_restored"] is True
    assert report["shortcuts"]["desktop"]["final_sha256"] == hashlib.sha256(
        desktop_body
    ).hexdigest().upper()
    assert report["cleanup"]["shortcut_state_restored"] is True
    assert report["cleanup"]["ok"] is True


def test_installer_cleanup_failure_does_not_stop_other_shortcut_restore(tmp_path):
    installer = tmp_path / "placeholder-installer.exe"
    installer.write_bytes(b"not executed")
    desktop = tmp_path / "shortcuts" / "desktop" / "OneTalk.lnk"
    start_menu = tmp_path / "shortcuts" / "start-menu" / "OneTalk.lnk"
    desktop.parent.mkdir(parents=True)
    start_menu.parent.mkdir(parents=True)
    desktop.write_bytes(b"desktop original")
    start_menu.write_bytes(b"start original")

    _result, report, desktop, start_menu = run_harness(
        tmp_path,
        installer=installer,
        fault="after_shortcut_backups,cleanup.desktop_restore",
    )

    assert not desktop.exists()
    assert Path(str(desktop) + ".onetalk-acceptance-backup").is_file()
    assert start_menu.read_bytes() == b"start original"
    assert report["status"] == "failed"
    assert report["shortcuts"]["desktop"]["state_restored"] is False
    assert report["shortcuts"]["start_menu"]["state_restored"] is True
    assert report["shortcuts"]["state_restored"] is False
    assert report["cleanup"]["ok"] is False
    assert any(
        error["step"] == "restore_original_shortcut"
        and error["resource"] == "desktop_shortcut"
        for error in report["cleanup"]["errors"]
    )


def test_installer_harness_removes_owned_partial_install_directory(tmp_path):
    installer = tmp_path / "placeholder-installer.exe"
    installer.write_bytes(b"not executed")

    _result, report, _desktop, _start_menu = run_harness(
        tmp_path, installer=installer, fault="after_partial_install"
    )

    assert not (tmp_path / "install").exists()
    assert report["status"] == "failed"
    assert report["cleanup"]["install_dir_state_restored"] is True
    assert report["cleanup"]["uninstall_registry_state_restored"] is True
    assert report["cleanup"]["ok"] is True


def test_installer_harness_success_report_is_written_after_shortcut_restore(tmp_path):
    installer = tmp_path / "placeholder-installer.exe"
    installer.write_bytes(b"not executed")
    desktop = tmp_path / "shortcuts" / "desktop" / "OneTalk.lnk"
    start_menu = tmp_path / "shortcuts" / "start-menu" / "OneTalk.lnk"
    desktop.parent.mkdir(parents=True)
    start_menu.parent.mkdir(parents=True)
    desktop.write_bytes(b"desktop original")
    start_menu.write_bytes(b"start original")

    _result, report, desktop, start_menu = run_harness(
        tmp_path, installer=installer, simulate_success=True
    )

    assert report["status"] == "passed"
    assert report["harness_simulation"] is True
    assert report["checks"]["desktop_fallback_path_adopted"] is True
    assert report["desktop_acceptance_status"] == "passed"
    assert "simulated-desktop-fallback-" in report["desktop_acceptance_report"]
    assert report["cleanup"]["ok"] is True
    assert report["shortcuts"]["state_restored"] is True
    assert desktop.read_bytes() == b"desktop original"
    assert start_menu.read_bytes() == b"start original"


def test_installer_harness_uses_temp_report_fallback_on_early_failure(tmp_path):
    missing_installer = tmp_path / "missing-installer.exe"

    result, report, _desktop, _start_menu = run_harness(
        tmp_path, installer=missing_installer, blocked_report=True
    )

    assert report["status"] == "failed"
    assert report["primary_failure"]["type"] in {
        "IOException",
        "RuntimeException",
    }
    assert "onetalk-installer-acceptance-" in result.stdout


def test_installer_harness_never_executes_foreign_registered_uninstaller(tmp_path):
    installer = tmp_path / "placeholder-installer.exe"
    installer.write_bytes(b"not executed")
    report = None
    try:
        _result, report, _desktop, _start_menu = run_harness(
            tmp_path,
            installer=installer,
            fault="after_foreign_uninstall_key",
        )

        assert not (tmp_path / "foreign-uninstaller-executed.marker").exists()
        assert report["status"] == "failed"
        assert report["cleanup"]["uninstall_registry_state_restored"] is False
        assert any(
            error["step"] == "discover_uninstaller"
            and "different install directory" in error["message"]
            for error in report["cleanup"]["errors"]
        )
    finally:
        if report and report.get("uninstall_key"):
            registry_path = report["uninstall_key"].removeprefix("HKCU:\\")
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, registry_path)
            except FileNotFoundError:
                pass
            try:
                winreg.DeleteKey(
                    winreg.HKEY_CURRENT_USER, "Software\\OneTalkAcceptanceTests"
                )
            except OSError:
                pass
