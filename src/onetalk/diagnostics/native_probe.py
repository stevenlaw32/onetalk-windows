from __future__ import annotations

import json
import ctypes
import os
import subprocess
import threading
import time
from pathlib import Path

import pyperclip
import webview
import win32gui
from PIL import ImageGrab

from onetalk.platform_win.audio_probe import probe_default_input
from onetalk.platform_win.hotkey import GlobalHotkey
from onetalk.platform_win.keyboard import VK_CONTROL, VK_F10, VK_SHIFT, send_chord
from onetalk.platform_win.paste import SmartPaste
from onetalk.platform_win.windowing import (
    activate_window,
    apply_overlay_style,
    hwnd_from_pywebview,
    monitor_inventory,
    overlay_style_state,
    set_process_dpi_awareness,
    show_window_no_activate,
)


MAIN_HTML = """
<!doctype html><html><body style="margin:0;background:#f7f7f8;font:14px Segoe UI;color:#18181b">
<main style="padding:28px"><h1 style="font-size:22px">OneTalk Windows native probe</h1>
<p>WebView2, hotkey, audio, paste, DPI and no-activate overlay are being verified.</p>
<div style="height:8px;background:#18181b;border-radius:4px;width:70%"></div></main></body></html>
"""

OVERLAY_HTML = """
<!doctype html><html><body style="margin:0;background:transparent;overflow:hidden">
<div style="box-sizing:border-box;height:100vh;border:1px solid #d4d4d8;border-radius:8px;background:#fff;
box-shadow:0 10px 28px rgba(0,0,0,.18);font:14px Segoe UI;color:#18181b;display:flex;align-items:center;padding:0 18px">
<span style="width:9px;height:9px;border-radius:50%;background:#dc2626;margin-right:10px"></span>正在聆听...</div>
</body></html>
"""


def _cross_process_text(hwnd: int) -> str:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    send_message = user32.SendMessageW
    send_message.restype = ctypes.c_ssize_t
    length = int(send_message(hwnd, 0x000E, 0, 0))  # WM_GETTEXTLENGTH
    if length <= 0:
        return ""
    buffer = ctypes.create_unicode_buffer(length + 1)
    send_message(hwnd, 0x000D, len(buffer), ctypes.byref(buffer))  # WM_GETTEXT
    return buffer.value


def _wait_native(window: webview.Window, timeout: float = 15.0) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if window.native is not None:
            return hwnd_from_pywebview(window)
        time.sleep(0.05)
    raise TimeoutError(f"Window did not create native handle: {window.title}")


def _probe_hotkey() -> dict[str, object]:
    fired = threading.Event()
    with GlobalHotkey("ctrl+shift+f10", fired.set):
        send_chord(VK_CONTROL, VK_SHIFT, VK_F10)
        triggered = fired.wait(2.0)
    return {"registered": True, "synthetic_trigger_received": triggered}


def _read_notepad(hwnd: int) -> tuple[str, list[dict[str, object]]]:
    children: list[int] = []
    win32gui.EnumChildWindows(hwnd, lambda child, _: children.append(child), None)
    inventory = [
        {
            "hwnd": child,
            "class": win32gui.GetClassName(child),
            "text": _cross_process_text(child),
        }
        for child in children
    ]
    edit = next(
        (child for child in children if "EDIT" in win32gui.GetClassName(child).upper()),
        None,
    )
    return (_cross_process_text(edit) if edit else "", inventory)


def _probe_notepad_paste() -> dict[str, object]:
    marker = "OneTalk-Windows-paste-probe"
    original_clipboard = pyperclip.paste()
    process = subprocess.Popen(["notepad.exe"])
    try:
        from onetalk.platform_win.windowing import find_top_window_for_pid

        hwnd = find_top_window_for_pid(process.pid, timeout=8.0)
        if not hwnd:
            return {"window_found": False, "pasted": False}
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            _content, children = _read_notepad(hwnd)
            if any(item["class"] == "Edit" for item in children):
                break
            time.sleep(0.05)
        activate_window(hwnd)
        time.sleep(0.5)
        paste = SmartPaste()
        paste.set_target(hwnd)
        result = paste.paste(marker)
        time.sleep(0.25)
        content, children = _read_notepad(hwnd)
        return {
            "window_found": True,
            "activated": result.activated,
            "pasted": marker in content,
            "target_title": win32gui.GetWindowText(hwnd),
            "child_windows": children,
        }
    finally:
        pyperclip.copy(original_clipboard)
        process.terminate()
        try:
            process.wait(timeout=3)
        except subprocess.TimeoutExpired:
            process.kill()


def run_probe(main: webview.Window, overlay: webview.Window, output_dir: Path) -> None:
    results: dict[str, object] = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    try:
        main_hwnd = _wait_native(main)
        overlay_hwnd = _wait_native(overlay)
        results["renderer"] = webview.renderer
        results["main_hwnd"] = main_hwnd
        results["overlay_hwnd"] = overlay_hwnd
        results["monitors"] = monitor_inventory()
        results["hotkey"] = _probe_hotkey()
        results["audio"] = probe_default_input().to_dict()
        results["paste"] = _probe_notepad_paste()

        activate_window(main_hwnd)
        time.sleep(0.2)
        before = win32gui.GetForegroundWindow()
        style = apply_overlay_style(overlay_hwnd)
        show_window_no_activate(overlay_hwnd, x=80, y=80, width=360, height=72)
        time.sleep(1.0)
        after = win32gui.GetForegroundWindow()
        results["overlay"] = {
            **overlay_style_state(overlay_hwnd),
            "applied_style": style,
            "foreground_before": before,
            "foreground_after": after,
            "focus_preserved": before == after and after != overlay_hwnd,
        }

        output_dir.mkdir(parents=True, exist_ok=True)
        screenshot = output_dir / "p1-native-probe.png"
        ImageGrab.grab(all_screens=True).save(screenshot)
        results["screenshot"] = str(screenshot)
    except BaseException as exc:
        results["fatal_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        output_dir.mkdir(parents=True, exist_ok=True)
        result_path = output_dir / "p1-native-probe.json"
        result_path.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        time.sleep(0.3)
        overlay.destroy()
        main.destroy()


def main() -> int:
    set_process_dpi_awareness()
    output_dir = Path(os.environ.get("ONETALK_TEST_RESULTS", Path.cwd() / "test-results"))
    main_window = webview.create_window(
        "OneTalk Native Probe",
        html=MAIN_HTML,
        width=560,
        height=300,
        resizable=False,
    )
    overlay_window = webview.create_window(
        "OneTalk Recording Overlay",
        html=OVERLAY_HTML,
        width=360,
        height=72,
        hidden=True,
        frameless=True,
        easy_drag=False,
        shadow=True,
        focus=False,
        on_top=True,
        transparent=True,
    )
    webview.start(
        run_probe,
        args=(main_window, overlay_window, output_dir),
        gui="edgechromium",
        debug=False,
        private_mode=True,
    )
    result_path = output_dir / "p1-native-probe.json"
    if not result_path.exists():
        return 1
    result = json.loads(result_path.read_text(encoding="utf-8"))
    required = [
        result.get("renderer") == "edgechromium",
        result.get("hotkey", {}).get("synthetic_trigger_received") is True,
        result.get("audio", {}).get("stream_started") is True,
        result.get("paste", {}).get("pasted") is True,
        result.get("overlay", {}).get("focus_preserved") is True,
        result.get("overlay", {}).get("no_activate") is True,
    ]
    return 0 if all(required) and "fatal_error" not in result else 2


if __name__ == "__main__":
    raise SystemExit(main())
