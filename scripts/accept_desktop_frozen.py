from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import time
import uuid
from ctypes import wintypes
import winreg
from pathlib import Path

import psutil
import pyperclip
import requests
import win32api
import win32clipboard
import win32con
import win32gui
import win32process


ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "test-results"
DEFAULT_EXE = ROOT / "dist" / "OneTalk" / "OneTalk.exe"
sys.path.insert(0, str(ROOT / "src"))

from onetalk.platform_win.keyboard import (  # noqa: E402
    VK_CONTROL,
    VK_SHIFT,
    send_chord,
)

VK_Z = 0x5A
EXPECTED_WINDOWS = {
    "OneTalk",
    "OneTalk Mini",
    "OneTalk Voice Prompt",
    "OneTalk Text Overlay",
    "OneTalk Marquee",
}
LOG_FAILURE_MARKERS = (
    "Traceback (most recent call last)",
    "Fatal Python error",
    "Windows UI initialization failed",
    "WebView2 initialization failed",
    "0x8001010d",
    "E_ABORT",
    "access violation",
)


class AcceptanceFailure(RuntimeError):
    """A controlled failure whose message never contains user data."""


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Exercise the frozen OneTalk desktop lifecycle."
    )
    parser.add_argument(
        "--exe",
        type=Path,
        default=DEFAULT_EXE,
        help="Frozen OneTalk executable to test.",
    )
    parser.add_argument(
        "--home",
        type=Path,
        help="Isolated ONETALK_HOME to use instead of creating one.",
    )
    parser.add_argument(
        "--report-path",
        type=Path,
        help="Write the JSON report to this path instead of the default results name.",
    )
    return parser.parse_args()


def wait_until(predicate, timeout: float, message: str):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    raise TimeoutError(message)


def _clipboard_error(exc: Exception, fallback: str) -> dict[str, str]:
    code = fallback
    if isinstance(exc, (OSError, pyperclip.PyperclipException)):
        code = "clipboard_access_failed"
    elif isinstance(exc, RuntimeError) and "round-trip" in str(exc):
        code = "clipboard_round_trip_mismatch"
    elif isinstance(exc, RuntimeError) and "restore" in str(exc):
        code = "clipboard_restore_mismatch"
    return {"code": code, "type": type(exc).__name__}


def restore_clipboard(original, *, attempts: int = 5, delay: float = 0.1) -> dict:
    attempts = max(1, int(attempts))
    last_error = {"code": "", "type": ""}
    for attempt in range(1, attempts + 1):
        try:
            pyperclip.copy(original)
            if pyperclip.paste() != original:
                raise RuntimeError("clipboard restore verification mismatch")
            return {
                "ok": True,
                "attempts": attempt,
                "error_code": "",
                "error_type": "",
            }
        except Exception as exc:
            last_error = _clipboard_error(exc, "clipboard_restore_failed")
            if attempt < attempts:
                time.sleep(delay)
    return {
        "ok": False,
        "attempts": attempts,
        "error_code": last_error["code"],
        "error_type": last_error["type"],
    }


def _clipboard_non_text_formats() -> list[int]:
    allowed = {
        win32con.CF_TEXT,
        win32con.CF_OEMTEXT,
        win32con.CF_UNICODETEXT,
        win32con.CF_LOCALE,
    }
    formats: list[int] = []
    win32clipboard.OpenClipboard()
    try:
        current = 0
        while True:
            current = win32clipboard.EnumClipboardFormats(current)
            if not current:
                break
            if current not in allowed:
                formats.append(int(current))
    finally:
        win32clipboard.CloseClipboard()
    return formats


def clipboard_preflight(
    *,
    attempts: int = 5,
    delay: float = 0.1,
    format_reader=_clipboard_non_text_formats,
) -> dict:
    try:
        if format_reader():
            return {
                "ok": False,
                "attempts": 0,
                "owner_hwnd": 0,
                "error_code": "clipboard_non_text_formats",
                "error_type": "UnsupportedClipboardFormats",
                "restored": True,
                "restore_error_code": "",
                "restore_error_type": "",
            }
    except Exception as exc:
        error = _clipboard_error(exc, "clipboard_access_failed")
        return {
            "ok": False,
            "attempts": 0,
            "owner_hwnd": 0,
            "error_code": error["code"],
            "error_type": error["type"],
            "restored": True,
            "restore_error_code": "",
            "restore_error_type": "",
        }
    last_error = {"code": "", "type": ""}
    restore_result = {
        "ok": False,
        "attempts": 0,
        "error_code": "clipboard_not_read",
        "error_type": "",
    }
    attempts = max(1, int(attempts))
    original = None
    original_read = False
    for attempt in range(1, attempts + 1):
        try:
            if not original_read:
                original = pyperclip.paste()
                original_read = True
            probe = f"OneTalk clipboard preflight {uuid.uuid4().hex}"
            pyperclip.copy(probe)
            if pyperclip.paste() != probe:
                raise RuntimeError("clipboard round-trip mismatch")
            restore_result = restore_clipboard(original, attempts=1, delay=delay)
            if not restore_result["ok"]:
                raise AcceptanceFailure("Clipboard restore failed during preflight")
            return {
                "ok": True,
                "attempts": attempt,
                "owner_hwnd": 0,
                "error_code": "",
                "error_type": "",
                "restored": True,
                "restore_error_code": "",
                "restore_error_type": "",
            }
        except Exception as exc:
            last_error = _clipboard_error(exc, "clipboard_preflight_failed")
            if original_read:
                restore_result = restore_clipboard(original, attempts=1, delay=delay)
            if attempt < attempts:
                time.sleep(delay)
    try:
        owner_hwnd = int(ctypes.windll.user32.GetOpenClipboardWindow() or 0)
    except Exception:
        owner_hwnd = 0
    return {
        "ok": False,
        "attempts": attempts,
        "owner_hwnd": owner_hwnd,
        "error_code": last_error["code"],
        "error_type": last_error["type"],
        "restored": bool(original_read and restore_result["ok"]),
        "restore_error_code": restore_result["error_code"],
        "restore_error_type": restore_result["error_type"],
    }


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def git_sha() -> str:
    return subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
    ).strip()


def git_diff_sha256() -> str:
    diff = subprocess.check_output(
        ["git", "diff", "--binary"], cwd=ROOT, stderr=subprocess.DEVNULL
    )
    return hashlib.sha256(diff).hexdigest()


def git_worktree_sha256() -> str:
    output = subprocess.check_output(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=ROOT,
    )
    paths = sorted(path for path in output.split(b"\0") if path)
    digest = hashlib.sha256()
    for raw_path in paths:
        relative = raw_path.decode("utf-8", errors="surrogateescape")
        path = ROOT / relative
        if not path.is_file():
            continue
        digest.update(raw_path)
        digest.update(b"\0")
        with path.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        digest.update(b"\0")
    return digest.hexdigest()


def webview2_version() -> str | None:
    client = r"Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
    locations = (
        (winreg.HKEY_CURRENT_USER, client),
        (winreg.HKEY_LOCAL_MACHINE, client),
        (winreg.HKEY_LOCAL_MACHINE, rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}}"),
    )
    for hive, key_path in locations:
        try:
            with winreg.OpenKey(hive, key_path) as key:
                return str(winreg.QueryValueEx(key, "pv")[0])
        except OSError:
            continue
    return None


def environment_report() -> dict[str, object]:
    user32 = ctypes.windll.user32
    get_dpi = getattr(user32, "GetDpiForSystem", None)
    return {
        "os": platform.platform(),
        "python": sys.version,
        "webview2": webview2_version(),
        "monitor_count": user32.GetSystemMetrics(80),
        "virtual_screen": {
            "x": user32.GetSystemMetrics(76),
            "y": user32.GetSystemMetrics(77),
            "width": user32.GetSystemMetrics(78),
            "height": user32.GetSystemMetrics(79),
        },
        "system_dpi": get_dpi() if get_dpi else None,
    }


def windows_for_pids(pids: set[int]) -> list[dict[str, object]]:
    windows: list[dict[str, object]] = []

    def callback(hwnd, _extra):
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid in pids:
            windows.append(
                {
                    "hwnd": hwnd,
                    "pid": pid,
                    "title": win32gui.GetWindowText(hwnd),
                    "visible": bool(win32gui.IsWindowVisible(hwnd)),
                    "rect": tuple(win32gui.GetWindowRect(hwnd)),
                }
            )
        return True

    win32gui.EnumWindows(callback, None)
    return windows


def _prepare_acceptance_config(home: Path) -> None:
    config_path = home / "config.json"
    config = {}
    if config_path.is_file():
        try:
            loaded = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                config = loaded
        except (OSError, ValueError):
            config = {}
    config["smart_paste"] = True
    config.setdefault("overlay_mode", "waveform")
    config_path.write_text(
        json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _notepad_window(process_id: int) -> tuple[int, int] | None:
    top_windows: list[int] = []

    def top_callback(hwnd, _extra):
        _, pid = win32process.GetWindowThreadProcessId(hwnd)
        if pid == process_id and win32gui.IsWindowVisible(hwnd):
            top_windows.append(hwnd)
        return True

    win32gui.EnumWindows(top_callback, None)
    for hwnd in top_windows:
        edits: list[int] = []

        def child_callback(child, _extra):
            if "edit" in win32gui.GetClassName(child).casefold():
                edits.append(child)
            return True

        win32gui.EnumChildWindows(hwnd, child_callback, None)
        if edits:
            return hwnd, edits[0]
    return None


def _focus_target_window(hwnd: int, edit_hwnd: int, timeout: float = 3.0) -> bool:
    user32 = ctypes.windll.user32
    current_thread = win32api.GetCurrentThreadId()
    target_thread, _ = win32process.GetWindowThreadProcessId(hwnd)
    foreground = win32gui.GetForegroundWindow()
    foreground_thread = 0
    attached: set[int] = set()
    try:
        if foreground:
            foreground_thread, _ = win32process.GetWindowThreadProcessId(foreground)
        user32.AllowSetForegroundWindow(-1)
        for thread_id in {target_thread, foreground_thread} - {0, current_thread}:
            if user32.AttachThreadInput(current_thread, thread_id, True):
                attached.add(thread_id)
        win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        win32gui.BringWindowToTop(hwnd)
        win32gui.SetForegroundWindow(hwnd)
        win32gui.SetFocus(edit_hwnd)
    except win32gui.error:
        return False
    finally:
        for thread_id in attached:
            user32.AttachThreadInput(current_thread, thread_id, False)

    try:
        return bool(
            wait_until(
                lambda: win32gui.GetForegroundWindow() == hwnd,
                timeout,
                "Notepad did not become foreground",
            )
        )
    except TimeoutError:
        return False


def _notepad_text(edit_hwnd: int) -> str:
    send_message = ctypes.windll.user32.SendMessageW
    send_message.argtypes = (
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    )
    send_message.restype = ctypes.c_ssize_t
    length = max(0, int(send_message(edit_hwnd, win32con.WM_GETTEXTLENGTH, 0, 0)))
    buffer = ctypes.create_unicode_buffer(length + 1)
    send_message(
        edit_hwnd,
        win32con.WM_GETTEXT,
        len(buffer),
        ctypes.cast(buffer, ctypes.c_void_p).value,
    )
    return buffer.value


def process_tree(root: psutil.Process) -> set[int]:
    pids = {root.pid}
    try:
        pids.update(child.pid for child in root.children(recursive=True))
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        pass
    return pids


def assert_hotkey_released() -> None:
    import ctypes

    user32 = ctypes.windll.user32
    hotkey_id = 0x4F54
    modifiers = 0x4000 | 0x0002 | 0x0004
    if not user32.RegisterHotKey(None, hotkey_id, modifiers, ord("Z")):
        raise AssertionError("Ctrl+Shift+Z remained registered after exit")
    user32.UnregisterHotKey(None, hotkey_id)


def _safe_report_value(operation) -> tuple[object | None, str | None]:
    try:
        return operation(), None
    except Exception as exc:
        return None, type(exc).__name__


def build_base_report(
    *, run_id: str, started_at: float, exe: Path, home: Path
) -> dict[str, object]:
    metadata_errors: dict[str, str] = {}

    def collect(name: str, operation):
        value, error_type = _safe_report_value(operation)
        if error_type:
            metadata_errors[name] = error_type
        return value

    return {
        "run_id": run_id,
        "started_at_epoch": started_at,
        "git_sha": collect("git_sha", git_sha),
        "git_diff_sha256": collect("git_diff_sha256", git_diff_sha256),
        "git_worktree_sha256": collect(
            "git_worktree_sha256", git_worktree_sha256
        ),
        "git_dirty": collect(
            "git_dirty",
            lambda: bool(
                subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT)
            ),
        ),
        "environment": collect("environment", environment_report),
        "exe": str(exe),
        "exe_sha256": collect("exe_sha256", lambda: sha256(exe)),
        "home": str(home),
        "metadata_errors": metadata_errors,
    }


def _write_report_at(report_path: Path, report: dict[str, object]) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = report_path.with_name(f".{report_path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        temporary.replace(report_path)
    finally:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass


def write_report(report_path: Path, report: dict[str, object]) -> Path:
    try:
        _write_report_at(report_path, report)
        return report_path
    except OSError:
        fallback = (
            Path(tempfile.gettempdir())
            / f"onetalk-desktop-acceptance-{report['run_id']}.json"
        )
        _write_report_at(fallback, report)
        return fallback


def terminate_processes(roots: list[psutil.Process]) -> dict[str, object]:
    processes: dict[int, psutil.Process] = {}
    errors: list[dict[str, object]] = []
    terminated: list[int] = []
    killed: list[int] = []

    for root in roots:
        try:
            for process in root.children(recursive=True):
                processes[process.pid] = process
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            pass
        except Exception as exc:
            errors.append(
                {"step": "enumerate", "pid": root.pid, "type": type(exc).__name__}
            )
        processes[root.pid] = root

    candidates: list[psutil.Process] = []
    for process in processes.values():
        try:
            if process.is_running():
                process.terminate()
                terminated.append(process.pid)
                candidates.append(process)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            pass
        except Exception as exc:
            errors.append(
                {"step": "terminate", "pid": process.pid, "type": type(exc).__name__}
            )

    alive = candidates
    if candidates:
        try:
            _, alive = psutil.wait_procs(candidates, timeout=5)
        except Exception as exc:
            errors.append({"step": "wait", "pid": None, "type": type(exc).__name__})

    for process in alive:
        try:
            if process.is_running():
                process.kill()
                killed.append(process.pid)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            pass
        except Exception as exc:
            errors.append(
                {"step": "kill", "pid": process.pid, "type": type(exc).__name__}
            )

    if alive:
        try:
            psutil.wait_procs(alive, timeout=5)
        except Exception as exc:
            errors.append(
                {"step": "wait_after_kill", "pid": None, "type": type(exc).__name__}
            )

    residual: list[int] = []
    for pid, process in processes.items():
        try:
            if process.is_running():
                residual.append(pid)
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            pass
        except Exception as exc:
            errors.append(
                {"step": "verify", "pid": pid, "type": type(exc).__name__}
            )

    return {
        "ok": not residual and not errors,
        "tracked_pids": sorted(processes),
        "terminated_pids": sorted(terminated),
        "killed_pids": sorted(killed),
        "residual_pids": sorted(residual),
        "errors": errors,
    }


def attempt_graceful_quit(base_url: str | None) -> dict[str, object]:
    if not base_url:
        return {"attempted": False, "ok": False, "error_type": ""}
    try:
        response = requests.post(f"{base_url}/api/acceptance/quit", timeout=5)
        response.raise_for_status()
        return {"attempted": True, "ok": True, "error_type": ""}
    except Exception as exc:
        return {
            "attempted": True,
            "ok": False,
            "error_type": type(exc).__name__,
        }


def execute_acceptance(args: argparse.Namespace, context: dict[str, object]) -> int:
    exe = context["exe"]
    home = context["home"]
    report_path = context["report_path"]
    run_id = context["run_id"]
    started_at = context["started_at"]
    context["phase"] = "executable_validation"
    if not exe.is_file():
        raise FileNotFoundError("Frozen application not found")

    home.mkdir(parents=True, exist_ok=True)
    _prepare_acceptance_config(home)
    context["phase"] = "clipboard_preflight"
    clipboard_check = clipboard_preflight()
    context["clipboard_preflight"] = clipboard_check
    context["checks"]["clipboard_preflight"] = clipboard_check["ok"]
    if not clipboard_check["ok"]:
        report = dict(context["base_report"])
        report.update(
            {
                "status": "failed",
                "failure_phase": "clipboard_preflight",
                "failure": {
                    "code": clipboard_check["error_code"],
                    "type": clipboard_check["error_type"],
                },
                "duration_seconds": round(time.time() - started_at, 3),
                "clipboard_preflight": clipboard_check,
                "checks": dict(context["checks"]),
                "cleanup": {
                    "clipboard_restore": clipboard_check,
                    "graceful_quit": attempt_graceful_quit(None),
                    "processes": terminate_processes([]),
                },
            }
        )
        written_report = write_report(report_path, report)
        print(written_report)
        return 2
    canary = f"ONETALK-CANARY-{uuid.uuid4().hex}"
    env = os.environ.copy()
    env.update(
        {
            "ONETALK_HOME": str(home),
            "ONETALK_ACCEPTANCE": "1",
            "ONETALK_ACCEPTANCE_FAKE_SERVICES": "1",
            "ONETALK_ACCEPTANCE_CANARY": canary,
            "PYTHONUTF8": "1",
        }
    )

    context["phase"] = "application_start"
    proc = psutil.Popen(
        [str(exe)],
        cwd=exe.parent,
        env=env,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    context["processes"].append(proc)
    tracked_pids = {proc.pid}
    log_path = home / "logs" / "onetalk.log"

    def collect_tree():
        tracked_pids.update(process_tree(proc))
        return tracked_pids

    def loaded_windows():
        collect_tree()
        windows = windows_for_pids(tracked_pids)
        titles = {entry["title"] for entry in windows}
        return windows if EXPECTED_WINDOWS.issubset(titles) else None

    context["phase"] = "window_initialization"
    wait_until(
        lambda: log_path.read_text(encoding="utf-8", errors="replace")
        if log_path.exists()
        and "Windows overlays and mini ball ready" in log_path.read_text(encoding="utf-8", errors="replace")
        and "Main WebView ready" in log_path.read_text(encoding="utf-8", errors="replace")
        else None,
        60,
        "Desktop child windows did not finish loading",
    )
    initial_windows = wait_until(loaded_windows, 15, "Desktop windows did not initialize")
    main_window = next(item for item in initial_windows if item["title"] == "OneTalk")
    overlays = [
        item
        for item in initial_windows
        if item["title"] in EXPECTED_WINDOWS - {"OneTalk", "OneTalk Mini"}
    ]
    mini_window = next(item for item in initial_windows if item["title"] == "OneTalk Mini")
    if not main_window["visible"]:
        raise AssertionError("Main window was not visible after startup")
    if any(item["visible"] for item in overlays):
        raise AssertionError("Recording overlay was visible before use")
    if not mini_window["visible"] or mini_window["rect"][0] <= -9000:
        raise AssertionError("Mini ball was not visible on screen after startup")

    context["phase"] = "close_to_mini"
    win32gui.PostMessage(main_window["hwnd"], win32con.WM_CLOSE, 0, 0)

    def background_state():
        collect_tree()
        windows = windows_for_pids(tracked_pids)
        main = next((item for item in windows if item["title"] == "OneTalk"), None)
        mini = next((item for item in windows if item["title"] == "OneTalk Mini"), None)
        mini_on_screen = mini and mini["rect"][0] > -9000 and mini["rect"][1] > -9000
        return windows if main and not main["visible"] and mini and mini["visible"] and mini_on_screen else None

    background_windows = wait_until(
        background_state, 15, "Title-bar close did not hide main/show mini"
    )
    if not psutil.pid_exists(proc.pid):
        raise AssertionError("Process exited after title-bar close")

    context["phase"] = "second_instance"
    second = psutil.Popen(
        [str(exe)],
        cwd=exe.parent,
        env=env,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    context["processes"].append(second)
    second_exit_code = second.wait(timeout=15)
    if second_exit_code != 0:
        raise AssertionError(f"Second instance exited with code {second_exit_code}")

    def reactivated_state():
        collect_tree()
        windows = windows_for_pids(tracked_pids)
        main = next((item for item in windows if item["title"] == "OneTalk"), None)
        mini = next((item for item in windows if item["title"] == "OneTalk Mini"), None)
        return windows if main and main["visible"] and mini and not mini["visible"] else None

    context["phase"] = "reactivation"
    reactivated_windows = wait_until(
        reactivated_state,
        15,
        "Second launch did not restore the existing main window from mini mode",
    )

    log_text = wait_until(
        lambda: log_path.read_text(encoding="utf-8", errors="replace")
        if log_path.exists() and "Desktop running at" in log_path.read_text(encoding="utf-8", errors="replace")
        else None,
        15,
        "Desktop URL was not written to log",
    )
    url_match = re.search(r"Desktop running at (http://127\.0\.0\.1:\d+)", log_text)
    if not url_match:
        raise AssertionError("Could not parse desktop URL")
    base_url = url_match.group(1)
    context["base_url"] = base_url

    context["phase"] = "target_app_setup"
    notepad = psutil.Popen(["notepad.exe"])
    context["processes"].append(notepad)
    notepad_window = wait_until(
        lambda: _notepad_window(notepad.pid),
        10,
        "Notepad edit control did not initialize",
    )
    notepad_hwnd, notepad_edit = notepad_window
    target_activated = _focus_target_window(notepad_hwnd, notepad_edit)
    if not target_activated:
        raise AssertionError("Notepad could not be focused for SmartPaste acceptance")

    context["phase"] = "clipboard_capture"
    original_clipboard = pyperclip.paste()
    business_error: Exception | None = None
    business_status = None
    try:
        context["phase"] = "global_hotkey_start"
        send_chord(VK_CONTROL, VK_SHIFT, VK_Z)

        def hotkey_started():
            response = requests.get(
                f"{base_url}/api/acceptance/recording/status", timeout=5
            )
            if not response.ok:
                return None
            data = response.json()
            primary = data.get("metrics", {}).get("primary", {})
            return data if not data.get("idle", True) and primary.get("frames", 0) else None

        hotkey_start_status = wait_until(
            hotkey_started,
            15,
            "Frozen global hotkey did not start native recording",
        )
        context["phase"] = "global_hotkey_stop"
        send_chord(VK_CONTROL, VK_SHIFT, VK_Z)
        business_status = wait_until(
            lambda: (
                response.json()
                if (response := requests.get(
                    f"{base_url}/api/acceptance/recording/status", timeout=5
                )).ok
                and response.json().get("ok")
                else None
            ),
            20,
            "Frozen recording/ASR/LLM/history/clipboard pipeline did not finish",
        )
        context["phase"] = "target_app_paste"
        target_pasted = bool(
            wait_until(
                lambda: canary in _notepad_text(notepad_edit),
                10,
                "Frozen SmartPaste did not reach the target edit control",
            )
        )
    except Exception as exc:
        business_error = exc
    finally:
        context["clipboard_restore"] = restore_clipboard(original_clipboard)

    if business_error is not None:
        raise business_error
    if not context["clipboard_restore"]["ok"]:
        context["phase"] = "clipboard_restore"
        raise AcceptanceFailure("Clipboard restore failed")
    context["phase"] = "target_app_cleanup"
    target_cleanup = terminate_processes([notepad])
    if not target_cleanup["ok"]:
        raise AssertionError("Notepad target process did not exit cleanly")

    required_business_checks = {
        "pcm_received": business_status["pcm_received"],
        "asr_final_received": business_status["asr_final_received"],
        "raw_history_match": business_status["raw_history_match"],
        "history_match": business_status["history_match"],
        "clipboard_match": business_status["clipboard_match"],
        "target_pasted": target_pasted,
        "hotkey_started": bool(hotkey_start_status),
    }
    if not all(required_business_checks.values()):
        context["phase"] = "recording_pipeline_validation"
        raise AssertionError("One or more recording pipeline checks failed")

    context["phase"] = "graceful_quit"
    response = requests.post(f"{base_url}/api/acceptance/quit", timeout=5)
    response.raise_for_status()

    context["phase"] = "process_exit"
    exit_code = proc.wait(timeout=30)
    time.sleep(1.0)
    still_alive = [pid for pid in tracked_pids if psutil.pid_exists(pid)]
    if still_alive:
        raise AssertionError(f"Residual process tree after clean exit: {still_alive}")

    context["phase"] = "resource_release"
    _host, port_text = base_url.rsplit(":", 1)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(1)
        if probe.connect_ex(("127.0.0.1", int(port_text))) == 0:
            raise AssertionError("Local server port remained open after exit")
    assert_hotkey_released()

    context["phase"] = "log_validation"
    log_text = log_path.read_text(encoding="utf-8", errors="replace")
    failures = [marker for marker in LOG_FAILURE_MARKERS if marker.casefold() in log_text.casefold()]
    if failures:
        raise AssertionError(f"Failure markers in desktop log: {failures}")
    if canary in log_text:
        raise AssertionError("Sensitive canary leaked into desktop log")

    report = dict(context["base_report"])
    report.update({
        "status": "passed",
        "duration_seconds": round(time.time() - started_at, 3),
        "root_pid": proc.pid,
        "second_instance_pid": second.pid,
        "second_instance_exit_code": second_exit_code,
        "tracked_pids": sorted(tracked_pids),
        "initial_windows": initial_windows,
        "background_windows": background_windows,
        "reactivated_windows": reactivated_windows,
        "base_url": base_url,
        "exit_code": exit_code,
        "log_path": str(log_path),
        "clipboard_preflight": clipboard_check,
        "target_app": {
            "kind": "notepad_edit",
            "activated_before_recording": target_activated,
            "pasted": target_pasted,
            "cleanup": target_cleanup,
        },
        "checks": {
            "clipboard_preflight": True,
            "expected_windows": True,
            "overlays_initially_hidden": True,
            "mini_visible_after_startup": True,
            "close_keeps_background_service": True,
            "mini_visible_after_close": True,
            "second_instance_reactivates_main": True,
            "second_instance_exits_cleanly": True,
            "clean_exit": True,
            "no_residual_processes": True,
            "port_released": True,
            "hotkey_released": True,
            "log_clean": True,
            "canary_absent": True,
            "native_recording_pipeline": True,
            "global_hotkey_start": bool(hotkey_start_status),
            "global_hotkey_stop": business_status["idle"],
            "native_pcm_received": business_status["pcm_received"],
            "asr_final_received": business_status["asr_final_received"],
            "asr_raw_history_written": business_status["raw_history_match"],
            "llm_history_written": business_status["history_match"],
            "clipboard_written": business_status["clipboard_match"],
            "clipboard_delivery": business_status["clipboard_match"],
            "target_app_paste": target_pasted,
            "target_app_closed": target_cleanup["ok"],
            "clipboard_restored": context["clipboard_restore"]["ok"],
        },
        "clipboard_restore": context["clipboard_restore"],
    })
    if canary in json.dumps(report, ensure_ascii=False):
        raise AssertionError("Sensitive canary leaked into desktop acceptance report")
    written_report = write_report(report_path, report)
    print(written_report)
    return 0


def main() -> int:
    args = parse_args()
    exe = args.exe.resolve()
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:8]}"
    home = args.home.resolve() if args.home else RESULTS / f"acceptance-home-{run_id}"
    report_path = (
        args.report_path.resolve()
        if args.report_path
        else RESULTS / f"desktop-acceptance-{run_id}.json"
    )
    started_at = time.time()
    context: dict[str, object] = {
        "run_id": run_id,
        "started_at": started_at,
        "exe": exe,
        "home": home,
        "report_path": report_path,
        "phase": "initialization",
        "processes": [],
        "base_url": None,
        "clipboard_preflight": None,
        "clipboard_restore": None,
        "checks": {},
    }
    context["base_report"] = build_base_report(
        run_id=run_id, started_at=started_at, exe=exe, home=home
    )
    try:
        return execute_acceptance(args, context)
    except Exception as exc:
        cleanup = {
            "clipboard_restore": context["clipboard_restore"],
            "graceful_quit": attempt_graceful_quit(context["base_url"]),
            "processes": terminate_processes(context["processes"]),
        }
        report = dict(context["base_report"])
        report.update(
            {
                "status": "failed",
                "failure_phase": context["phase"],
                "failure": {
                    "code": "acceptance_phase_failed",
                    "type": type(exc).__name__,
                },
                "duration_seconds": round(time.time() - started_at, 3),
                "clipboard_preflight": context["clipboard_preflight"],
                "checks": dict(context["checks"]),
                "cleanup": cleanup,
            }
        )
        written_report = write_report(report_path, report)
        print(written_report)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
