import argparse
import hashlib
import json
import time

import psutil
import win32con
import win32gui

from scripts import accept_desktop_frozen as acceptance


def test_acceptance_config_enables_target_paste_without_losing_settings(tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text(
        json.dumps({"overlay_mode": "text", "custom": 7}), encoding="utf-8"
    )

    acceptance._prepare_acceptance_config(tmp_path)

    config = json.loads(config_path.read_text(encoding="utf-8"))
    assert config == {"overlay_mode": "text", "custom": 7, "smart_paste": True}


def test_notepad_text_reads_cross_process_edit_control():
    notepad = psutil.Popen(["notepad.exe"])
    try:
        window = acceptance.wait_until(
            lambda: acceptance._notepad_window(notepad.pid),
            10,
            "Notepad edit control did not initialize",
        )
        _top, edit = window
        assert win32gui.SendMessage(
            edit, win32con.WM_SETTEXT, 0, "OneTalk cross-process probe"
        )
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if acceptance._notepad_text(edit) == "OneTalk cross-process probe":
                break
            time.sleep(0.05)
        assert acceptance._notepad_text(edit) == "OneTalk cross-process probe"
    finally:
        notepad.terminate()
        try:
            notepad.wait(timeout=5)
        except psutil.TimeoutExpired:
            notepad.kill()


def test_clipboard_preflight_round_trips_and_restores(monkeypatch):
    clipboard = ["original"]
    writes = []

    monkeypatch.setattr(acceptance.pyperclip, "paste", lambda: clipboard[0])

    def copy(value):
        writes.append(value)
        clipboard[0] = value

    monkeypatch.setattr(acceptance.pyperclip, "copy", copy)

    result = acceptance.clipboard_preflight(
        attempts=1, delay=0, format_reader=lambda: []
    )

    assert result["ok"] is True
    assert result["attempts"] == 1
    assert clipboard == ["original"]
    assert writes[-1] == "original"
    assert result["error_code"] == ""
    assert result["error_type"] == ""


def test_clipboard_preflight_reports_lock_without_clipboard_contents(monkeypatch):
    monkeypatch.setattr(
        acceptance.pyperclip,
        "paste",
        lambda: (_ for _ in ()).throw(OSError("OpenClipboard denied")),
    )
    monkeypatch.setattr(acceptance.time, "sleep", lambda _delay: None)

    result = acceptance.clipboard_preflight(
        attempts=3, delay=0, format_reader=lambda: []
    )

    assert result["ok"] is False
    assert result["attempts"] == 3
    assert result["error_code"] == "clipboard_access_failed"
    assert result["error_type"] == "OSError"
    assert set(result) == {
        "ok",
        "attempts",
        "owner_hwnd",
        "error_code",
        "error_type",
        "restored",
        "restore_error_code",
        "restore_error_type",
    }


def test_clipboard_preflight_never_promotes_probe_to_original(monkeypatch):
    clipboard = ["original"]
    restore_attempts = 0

    monkeypatch.setattr(acceptance.pyperclip, "paste", lambda: clipboard[0])
    monkeypatch.setattr(acceptance.time, "sleep", lambda _delay: None)

    def copy(value):
        nonlocal restore_attempts
        if value == "original":
            restore_attempts += 1
            if restore_attempts < 3:
                raise OSError("restore busy")
        clipboard[0] = value

    monkeypatch.setattr(acceptance.pyperclip, "copy", copy)

    result = acceptance.clipboard_preflight(
        attempts=3, delay=0, format_reader=lambda: []
    )

    assert result["ok"] is True
    assert result["restored"] is True
    assert clipboard == ["original"]
    assert restore_attempts == 3


def test_clipboard_preflight_fails_when_original_cannot_be_restored(monkeypatch):
    clipboard = ["original"]

    monkeypatch.setattr(acceptance.pyperclip, "paste", lambda: clipboard[0])
    monkeypatch.setattr(acceptance.time, "sleep", lambda _delay: None)

    def copy(value):
        if value == "original":
            raise OSError("restore denied")
        clipboard[0] = value

    monkeypatch.setattr(acceptance.pyperclip, "copy", copy)

    result = acceptance.clipboard_preflight(
        attempts=2, delay=0, format_reader=lambda: []
    )

    assert result["ok"] is False
    assert result["restored"] is False
    assert result["restore_error_code"] == "clipboard_access_failed"
    assert result["restore_error_type"] == "OSError"
    assert clipboard[0] != "original"


def test_clipboard_preflight_refuses_non_text_formats_without_writing(monkeypatch):
    writes = []
    monkeypatch.setattr(
        acceptance.pyperclip, "copy", lambda value: writes.append(value)
    )

    result = acceptance.clipboard_preflight(
        attempts=1, delay=0, format_reader=lambda: [win32con.CF_BITMAP]
    )

    assert result["ok"] is False
    assert result["error_code"] == "clipboard_non_text_formats"
    assert result["restored"] is True
    assert writes == []


def test_restore_clipboard_retries_and_redacts_exception_message(monkeypatch):
    secret = "SECRET_CLIPBOARD_BODY"
    attempts = 0
    clipboard = ["changed"]

    def copy(value):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError(f"cannot copy {value}")
        clipboard[0] = value

    monkeypatch.setattr(acceptance.pyperclip, "copy", copy)
    monkeypatch.setattr(acceptance.pyperclip, "paste", lambda: clipboard[0])
    monkeypatch.setattr(acceptance.time, "sleep", lambda _delay: None)

    result = acceptance.restore_clipboard(secret, attempts=2, delay=0)

    assert result["ok"] is True
    assert result["attempts"] == 2
    assert secret not in json.dumps(result)
    assert clipboard == [secret]


def test_main_preflight_failure_writes_hashed_report_without_launch(
    monkeypatch, tmp_path
):
    exe = tmp_path / "OneTalk.exe"
    exe.write_bytes(b"frozen-candidate")
    home = tmp_path / "home"
    report_path = tmp_path / "preflight.json"
    args = argparse.Namespace(exe=exe, home=home, report_path=report_path)
    monkeypatch.setattr(acceptance, "parse_args", lambda: args)
    monkeypatch.setattr(
        acceptance,
        "clipboard_preflight",
        lambda: {
            "ok": False,
            "attempts": 5,
            "owner_hwnd": 0,
            "error_code": "clipboard_access_failed",
            "error_type": "OSError",
            "restored": False,
            "restore_error_code": "clipboard_not_read",
            "restore_error_type": "",
        },
    )
    monkeypatch.setattr(
        acceptance.psutil,
        "Popen",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("Popen must not be called")
        ),
    )

    assert acceptance.main() == 2

    report = json.loads(report_path.read_text(encoding="utf-8"))
    assert report["status"] == "failed"
    assert report["failure_phase"] == "clipboard_preflight"
    assert report["exe_sha256"] == hashlib.sha256(exe.read_bytes()).hexdigest()
    assert report["cleanup"]["processes"]["tracked_pids"] == []


def test_main_runtime_failure_is_reported_cleaned_and_redacted(
    monkeypatch, tmp_path, capsys
):
    secret = "SECRET_CLIPBOARD_BODY"
    exe = tmp_path / "OneTalk.exe"
    exe.write_bytes(b"frozen-candidate")
    report_path = tmp_path / "runtime-failure.json"
    args = argparse.Namespace(exe=exe, home=tmp_path / "home", report_path=report_path)
    cleanup_calls = []

    monkeypatch.setattr(acceptance, "parse_args", lambda: args)

    def fail_after_launch(_args, context):
        context["phase"] = "recording_pipeline"
        context["clipboard_restore"] = {
            "ok": False,
            "attempts": 5,
            "error_code": "clipboard_access_failed",
            "error_type": "OSError",
        }
        raise OSError(f"backend echoed {secret}")

    monkeypatch.setattr(acceptance, "execute_acceptance", fail_after_launch)
    monkeypatch.setattr(
        acceptance,
        "terminate_processes",
        lambda roots: cleanup_calls.append(roots)
        or {
            "ok": True,
            "tracked_pids": [],
            "terminated_pids": [],
            "killed_pids": [],
            "residual_pids": [],
            "errors": [],
        },
    )

    assert acceptance.main() == 1

    output = capsys.readouterr()
    serialized = report_path.read_text(encoding="utf-8")
    report = json.loads(serialized)
    assert cleanup_calls == [[]]
    assert report["status"] == "failed"
    assert report["failure_phase"] == "recording_pipeline"
    assert report["failure"]["type"] == "OSError"
    assert report["cleanup"]["clipboard_restore"]["ok"] is False
    assert secret not in serialized
    assert secret not in output.out
    assert secret not in output.err


def test_terminate_processes_treats_already_exited_root_as_clean():
    class ExitedProcess:
        pid = 12345

        def children(self, recursive):
            assert recursive is True
            raise acceptance.psutil.NoSuchProcess(self.pid)

        def is_running(self):
            return False

    result = acceptance.terminate_processes([ExitedProcess()])

    assert result["ok"] is True
    assert result["residual_pids"] == []
    assert result["errors"] == []


def test_write_report_falls_back_when_requested_parent_is_not_a_directory(
    monkeypatch, tmp_path
):
    blocked_parent = tmp_path / "blocked"
    blocked_parent.write_text("file", encoding="utf-8")
    fallback_dir = tmp_path / "fallback"
    fallback_dir.mkdir()
    monkeypatch.setattr(acceptance.tempfile, "gettempdir", lambda: str(fallback_dir))
    report = {"run_id": "fallback-test", "status": "failed"}

    written = acceptance.write_report(blocked_parent / "report.json", report)

    assert written == fallback_dir / "onetalk-desktop-acceptance-fallback-test.json"
    assert json.loads(written.read_text(encoding="utf-8")) == report
