"""OneTalk Windows desktop coordinator."""

import json
import os
import socket as _socket
import sys
import threading
import time
import uuid

import pyperclip

from onetalk.desktop_state import RecordingRun
from onetalk.logging_setup import resume_native_fault_logging, setup_file_logging


_api_instance = None


def _run_cleanup_steps(steps) -> list[dict[str, str]]:
    """Run every shutdown step, retaining only non-sensitive failure metadata."""
    errors = []
    for name, operation in steps:
        try:
            operation()
        except Exception as exc:
            error = {"step": str(name), "type": type(exc).__name__}
            errors.append(error)
            print(
                f"[OneTalk] cleanup step failed: {error['step']} ({error['type']})",
                flush=True,
            )
    return errors


def _stop_audio_generation(
    api,
    audio_capture,
    recording_lock,
    generation: int,
    *,
    starter_done: bool,
) -> bool:
    """Stop and release a microphone only while its generation still owns it."""
    with recording_lock:
        if api._audio_owner_generation != generation:
            return False
        if not audio_capture.is_recording and not starter_done:
            return False
        if audio_capture.is_recording:
            audio_capture.stop_recording()
        api._audio_owner_generation = None
        return True


def _recording_run_matches(
    current_run,
    expected_run,
    current_generation: int,
    *,
    allow_finished: bool = False,
) -> bool:
    if expected_run.generation != current_generation:
        return False
    return current_run is expected_run or (allow_finished and current_run is None)


def _asr_credentials_ready(provider_id: str) -> bool:
    """Return whether the configured primary ASR provider has every required credential."""
    from onetalk.web.backend import get_provider_credentials
    from onetalk.core.asr_providers import get_provider

    provider = get_provider(provider_id)
    credentials = get_provider_credentials(provider_id)
    return all(
        credentials.get(field["key"])
        for field in provider.credential_fields()
    )


def _get_processing_effect() -> int:
    """读取配置中选定的悬浮球处理特效（2-4），缺失/非法值回退 2"""
    try:
        from onetalk.web.backend import _load_app_config
        v = int(_load_app_config().get("processing_effect", 2))
        return v if v in (2, 3, 4) else 2
    except Exception:
        return 2


def _deliver_text_overlay(
    text: str,
    paste_to_target: bool,
    target_hwnd: int | None,
    overlay,
    *,
    copy_func=None,
    paste_factory=None,
) -> bool:
    if copy_func is None:
        from onetalk.web.backend import _copy_to_clipboard

        copy_func = _copy_to_clipboard
    if not copy_func(text):
        overlay.set_status("复制失败，请保留面板后重试")
        return False
    if not paste_to_target:
        overlay.set_status("已复制到剪贴板")
        return True
    if not target_hwnd:
        overlay.set_status("未找到粘贴目标，文本已在剪贴板")
        return False
    if paste_factory is None:
        from onetalk.platform_win.paste import SmartPaste

        paste_factory = SmartPaste
    try:
        paste = paste_factory()
        paste.set_target(target_hwnd)
        result = paste.paste(text)
    except Exception as exc:
        print(f"[TextOverlay] paste error type={type(exc).__name__}", flush=True)
        overlay.set_status("自动粘贴失败，文本已在剪贴板")
        return False
    if not result.activated or not result.pasted:
        overlay.set_status("自动粘贴失败，文本已在剪贴板")
        return False
    overlay.hide()
    return True


def _delivery_run_is_current(api, run) -> bool:
    """A delayed delivery may finish after the next generation has started."""
    return bool(
        run
        and not run.cancelled
        and getattr(api, "_latest_recording_generation", None) == run.generation
    )


def _resolve_audio_device(devices, saved_id=None, saved_name=""):
    """Resolve a persisted microphone without trusting a reused enum index."""
    normalized_name = str(saved_name or "").strip().casefold()
    parsed_id = None
    if saved_id not in (None, ""):
        try:
            parsed_id = int(saved_id)
        except (TypeError, ValueError):
            pass
    if normalized_name:
        matches = [
            item for item in devices
            if str(item.get("name") or "").strip().casefold() == normalized_name
        ]
        if parsed_id is not None:
            exact = next(
                (item for item in matches if int(item.get("id")) == parsed_id), None
            )
            if exact is not None:
                return int(exact["id"]), str(exact["name"])
        if len(matches) == 1:
            return int(matches[0]["id"]), str(matches[0]["name"])
        default = next((item for item in matches if item.get("is_default")), None)
        if default is not None:
            return int(default["id"]), str(default["name"])
        return (None, "")
    match = next(
        (item for item in devices if parsed_id is not None and int(item.get("id")) == parsed_id),
        None,
    )
    if match is None:
        return (None, "")
    return int(match["id"]), str(match.get("name") or "")


class Api:
    """pywebview JS→Python 桥接"""

    def __init__(self):
        self._snap_running = False
        self._snap_target = ""
        self._snap_thread = None
        self._snap_stop = threading.Event()
        self._snap_generation = 0
        self._webview_window = None  # 由 main() 设置
        self._port = 18765  # 由 main() 覆盖

        # ── 桌面增强（原生音频 / 快捷键 / 文本注入）──
        self._audio_capture = None   # NativeAudioCapture
        self._hotkey = None          # HotkeyService
        self._injector = None        # TextInjector
        self._socketio = None        # Flask-SocketIO 实例

        # ── 迷你模式 ──
        self._mini_window = None     # pywebview mini window
        self._is_mini = False
        self._mini_sid = None        # 迷你窗口的 SocketIO sid
        self._lite_sid = None        # Lite 主界面的 SocketIO sid
        self._native_recording_sid = None  # 当前原生录音绑定的 sid
        self._mouse_monitor = None   # GlobalMouseMonitor

        # ── 录音浮层 ──
        self._voice_prompt_window = None   # compat shim（已被 native overlay 取代）
        self._voice_prompt_ns_win = None
        self._native_voice_prompt = None   # non-activating WebView2 overlay
        self._native_marquee = None        # NativeMarqueeOverlay（跑马灯模式）

        # ── 文字浮层 ──
        self._text_overlay_window = None   # compat shim（已被 native overlay 取代）
        self._text_overlay_ns_win = None
        self._native_text_overlay = None   # editable WebView2 overlay

        # ── 系统级悬浮柯基球（NativeMiniBall）──
        self._native_ball = None           # NativeMiniBall 实例

        # ── 智能粘贴 ──
        self._smart_paste = None           # SmartPaste instance
        self._recording_start = None
        self._recording_stop = None
        self._recording_cancel = None
        self._recording_run = None
        self._recording_lock = None
        self._last_recording_error = ""
        self._audio_owner_generation = None
        self._text_overlay_history_record_id = None
        self._text_overlay_delivery_hwnd = None
        self._quit_app = None
        self._last_external_hwnd = None

    def copy_to_clipboard(self, text):
        if not text:
            return False
        try:
            pyperclip.copy(text)
            return True
        except Exception as e:
            print(f"[OneTalk] clipboard error: {e}")
            return False

    def open_in_browser(self, path="/demo"):
        """JS 调用：用系统默认浏览器打开指定路径"""
        import webbrowser
        url = f"http://127.0.0.1:{self._port}{path}"
        webbrowser.open(url)
        return {"ok": True, "url": url}

    def quit_app(self):
        if callable(self._quit_app):
            self._quit_app()
            return {"ok": True}
        return {"ok": False, "error": "quit coordinator unavailable"}

    # ── 桌面增强：原生音频 / 快捷键 / 文本注入 ──

    def get_audio_devices(self):
        """JS 调用：获取麦克风设备列表"""
        if self._audio_capture:
            try:
                return {
                    "ok": True,
                    "devices": self._audio_capture.list_devices(),
                    "selected": self._audio_capture.selected_device,
                }
            except Exception as exc:
                return {"ok": False, "error": str(exc), "devices": []}
        return {"ok": False, "error": "audio capture not initialized"}

    def select_audio_device(self, device_id):
        """JS 调用：切换麦克风设备"""
        if self._audio_capture:
            if self._audio_capture.is_recording:
                return {"ok": False, "error": "录音中不能切换麦克风"}
            previous = self._audio_capture.selected_device
            try:
                selected = None if device_id in (None, "") else int(device_id)
                selected_name = ""
                if selected is not None:
                    available = self._audio_capture.list_devices()
                    selected_device = next(
                        (device for device in available if int(device["id"]) == selected),
                        None,
                    )
                    if selected_device is None:
                        raise ValueError("所选麦克风已不可用，请重新选择")
                    selected_name = str(selected_device.get("name") or "")
                self._audio_capture.select_device(selected)
                self._persist_desktop_setting("audio_device_id", selected)
                self._persist_desktop_setting("audio_device_name", selected_name)
                return {"ok": True, "selected": selected}
            except Exception as exc:
                try:
                    self._audio_capture.select_device(previous)
                except Exception:
                    pass
                return {"ok": False, "error": str(exc)}
        return {"ok": False}

    def get_hotkey_status(self):
        """JS 调用：查询快捷键录音状态"""
        if self._hotkey:
            registered = self._hotkey.is_registered
            return {
                "ok": True,
                "active": self._hotkey.is_active,
                "combo": self._hotkey.combo,
                "registered": registered,
                "error": "" if registered else "快捷键被其他应用占用，请在设置中更换",
            }
        return {
            "ok": False,
            "active": False,
            "registered": False,
            "error": "快捷键服务未初始化",
        }

    def set_hotkey(self, combo):
        if not self._hotkey:
            return {"ok": False, "error": "快捷键服务未初始化"}
        if self._audio_capture and self._audio_capture.is_recording:
            return {"ok": False, "error": "录音中不能修改快捷键"}
        try:
            from onetalk.platform_win.hotkey import parse_hotkey

            combo = str(combo or "").strip()
            parse_hotkey(combo)
            previous = self._hotkey.combo
            self._hotkey.set_hotkey(combo, ensure_running=True)
            try:
                self._persist_desktop_setting("hotkey", combo)
            except Exception:
                self._hotkey.set_hotkey(previous, ensure_running=True)
                raise
            return {"ok": True, "combo": self._hotkey.combo}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    @staticmethod
    def _persist_desktop_setting(key, value) -> None:
        from onetalk.web.backend import app

        with app.test_client() as client:
            response = client.post("/api/app_config/save", json={key: value})
            if response.status_code >= 400:
                raise RuntimeError(f"设置保存失败: {key}")

    def register_lite_sid(self, sid):
        """JS 调用（Lite 主界面）：注册 SocketIO sid，供原生音频转发"""
        old = self._lite_sid
        self._lite_sid = sid
        print(f"[SID] register_lite_sid: old={old} → new={sid}", flush=True)
        return {"ok": True}

    def native_begin_recording(self):
        """Compatibility alias for the unified desktop recording coordinator."""
        return self.desktop_start_recording("lite")

    def native_stop_recording(self):
        """Compatibility alias for the unified desktop recording coordinator."""
        return self.desktop_stop_recording("lite")

    def desktop_start_recording(self, source="lite"):
        if not callable(self._recording_start):
            return {"ok": False, "error": "recording coordinator unavailable"}
        try:
            active = bool(self._recording_start(str(source or "lite")))
        except Exception as exc:
            print(f"[DesktopRecording] start error: {exc}", flush=True)
            active = False
            self._last_recording_error = self._last_recording_error or str(exc)
        if self._hotkey:
            self._hotkey.set_active(active)
        result = {"ok": active, "active": active}
        if not active:
            result["error"] = self._last_recording_error or "无法开始录音"
        return result

    def desktop_stop_recording(self, source="lite"):
        if not callable(self._recording_stop):
            return {"ok": False, "error": "recording coordinator unavailable"}
        active = bool(self._recording_stop(str(source or "lite")))
        if self._hotkey:
            self._hotkey.set_active(active)
        return {"ok": True, "active": active}

    def desktop_cancel_recording(self, source="lite"):
        if not callable(self._recording_cancel):
            return {"ok": False, "error": "recording coordinator unavailable"}
        active = bool(self._recording_cancel(str(source or "lite")))
        if self._hotkey:
            self._hotkey.set_active(active)
        return {"ok": True, "active": active}

    def mini_toggle_recording(self):
        if self._audio_capture and self._audio_capture.is_recording:
            return self.desktop_stop_recording("ball")
        return self.desktop_start_recording("ball")

    def test_processing_effect(self, style=None):
        """调试/预览：触发 ball 特效 3 秒后自动停止。
        style 2-4 指定特效；传 0/None/非法值时用 config 里选定的特效"""
        ball = getattr(self, '_native_ball', None)
        print(f"[DBG] test_processing_effect called, style={style}, ball={ball}", flush=True)
        if ball:
            try:
                style = int(style)
            except (TypeError, ValueError):
                style = 0
            if style not in (2, 3, 4):
                style = _get_processing_effect()
            # 快速连点切换预览时，取消上一次的关闭定时器，避免新特效被旧 Timer 提前停掉
            old_timer = getattr(self, '_fx_preview_timer', None)
            if old_timer:
                old_timer.cancel()
            ball.set_processing_state(True, style=style)
            import threading
            t = threading.Timer(3.0, lambda: ball.set_processing_state(False))
            self._fx_preview_timer = t
            t.start()
        return {"ok": True}

    def overlay_close(self):
        """text_overlay 关闭按鈕/ESC 回调：隐藏文字浮层"""
        if self._audio_capture and self._audio_capture.is_recording:
            return self.desktop_cancel_recording("overlay")
        nto = getattr(self, '_native_text_overlay', None)
        if nto:
            nto.hide()
        return {"ok": True}

    def overlay_message(self, action: str, kind: str = ""):
        if action == "cancel":
            return self.voice_prompt_cancel()
        if action == "confirm":
            return self.voice_prompt_confirm()
        if action == "resize_for_corr":
            overlay = getattr(self, "_native_text_overlay", None)
            if overlay:
                overlay.resize_for_corrections()
            return {"ok": True}
        overlay = {
            "voice": getattr(self, "_native_voice_prompt", None),
            "text": getattr(self, "_native_text_overlay", None),
            "marquee": getattr(self, "_native_marquee", None),
        }.get(kind)
        if overlay:
            overlay.hide()
        return {"ok": True}

    def debug_log(self, msg: str):
        """JS 调用：在 Python 终端打印调试信息"""
        print(f"[JS-dbg] {msg}", flush=True)
        return {"ok": True}

    def arm_smart_paste(self):
        """JS 调用：录音开始时保存当前前台 App 作为粘贴目标"""
        if self._smart_paste:
            self._smart_paste.arm()
        return {"ok": True}

    def trigger_smart_paste(self):
        """JS 调用（保留兼容）：触发智能粘贴。当前主流程已由 Python clipboard hook 自动触发。"""
        if self._smart_paste:
            self._smart_paste.trigger()
        return {"ok": True}

    def cancel_smart_paste(self):
        """JS 调用：取消等待中的粘贴"""
        if self._smart_paste:
            self._smart_paste.cancel()
        return {"ok": True}

    def overlay_update_final(self, text: str):
        """Lite 处理完成回调：更新文字浮层为 LLM 润色后文本"""
        nto = getattr(self, '_native_text_overlay', None)
        if nto:
            nto.set_final_text(text)
        return {"ok": True}

    def voice_prompt_cancel(self):
        """Stop and discard the current recording without paste or history."""
        self.desktop_cancel_recording("overlay")
        for overlay in (
            getattr(self, '_native_voice_prompt', None),
            getattr(self, '_native_text_overlay', None),
            getattr(self, '_native_marquee', None),
        ):
            if overlay:
                overlay.hide()
        if callable(getattr(self, "_ball_reset_state", None)):
            self._ball_reset_state()
        return {"ok": True}

    def voice_prompt_confirm(self):
        """波形浮层确认按鈕：提前停止（效果同松开快捷键）"""
        return self.desktop_stop_recording("overlay")

    def set_voice_prompt_status(self, text: str):
        """JS 回调：更新 voice_prompt 状态文字；空字符串 = 处理完成，隐藏浮层并重置 ball"""
        if callable(getattr(self, "_set_vp_status", None)):
            self._set_vp_status(text)
        if not text:
            if callable(getattr(self, "_ball_reset_state", None)):
                self._ball_reset_state()
        return {"ok": True}

    def is_desktop_mode(self):
        """JS 调用：检测是否在桌面模式下运行"""
        return {"ok": True, "desktop": True}

    # ── 迷你模式 ──

    def shrink_to_mini(self):
        """JS 调用：主窗口缩小为迷你柯基图标"""
        if self._is_mini:
            return {"ok": True, "msg": "already mini"}
        self._is_mini = True
        w = self._webview_window
        if w:
            w.hide()
        if self._native_ball:
            self._native_ball.show()
        # 自动吸附微信
        if not self._snap_running:
            self.start_snap("微信")
        print("[OneTalk] shrink to mini")
        return {"ok": True}

    def restore_from_mini(self):
        """JS 调用（迷你窗口）：恢复主窗口"""
        if not self._is_mini:
            return {"ok": True}
        self._is_mini = False
        self.stop_snap()
        # 清除全局鼠标监听区域
        if self._mouse_monitor:
            self._mouse_monitor._mini_bounds = None
            self._mouse_monitor._inside = False
        if self._native_ball:
            self._native_ball.hide()
        try:
            from onetalk.web.backend import _load_app_config

            if _load_app_config().get("overlay_mode", "waveform") != "marquee":
                marquee = getattr(self, "_native_marquee", None)
                if marquee:
                    marquee.hide()
        except Exception:
            pass
        # 显示主窗口
        w = self._webview_window
        if w:
            w.show()
        print("[OneTalk] restored from mini")
        return {"ok": True}

    def register_mini_sid(self, sid):
        """JS 调用（迷你窗口）：注册 SocketIO sid，供原生音频转发"""
        self._mini_sid = sid
        print(f"[OneTalk] mini sid registered: {sid}")
        return {"ok": True}

    def mini_native_start(self):
        return self.desktop_start_recording("ball")

    def mini_native_stop(self):
        return self.desktop_stop_recording("ball")

    def mini_drag_begin(self):
        ball = self._native_ball
        if not ball:
            return {"ok": False}
        import win32gui

        self.stop_snap()
        ball._is_being_dragged = True
        self._mini_drag_cursor = win32gui.GetCursorPos()
        self._mini_drag_origin = ball.position()
        return {"ok": True}

    def mini_drag_move(self):
        ball = self._native_ball
        if not ball or not ball._is_being_dragged:
            return {"ok": False}
        import win32gui

        cx, cy = win32gui.GetCursorPos()
        sx, sy = self._mini_drag_cursor
        ox, oy = self._mini_drag_origin
        ball.move(ox + cx - sx, oy + cy - sy)
        return {"ok": True}

    def mini_drag_end(self):
        if self._native_ball:
            self._native_ball._is_being_dragged = False
        return {"ok": True}

    def _feed_audio_to_session(self, sid, pcm_bytes):
        """直接把 PCM 数据喂给指定 sid 的 ASR session（同进程内调用）。
        session 未建好时帧进积压区（app.py 建好 session 后按序 flush），不丢弃。"""
        from onetalk.web.backend import (
            _feed_or_backlog,
            active_sessions,
            active_sessions_secondary,
            audio_backlog,
            audio_backlog_secondary,
        )
        # 主 ASR
        try:
            _feed_or_backlog(active_sessions, audio_backlog, sid, pcm_bytes)
        except Exception as e:
            print(f"[OneTalk] feed audio error: {e}")
        # 副 ASR（双重校验）
        try:
            _feed_or_backlog(
                active_sessions_secondary,
                audio_backlog_secondary,
                sid,
                pcm_bytes,
            )
        except Exception as e:
            print(f"[OneTalk] feed audio error (2nd): {e}")

    def mini_show_text_bar(self, show):
        """Show or hide the native feedback strip attached to the mini ball."""
        marquee = getattr(self, "_native_marquee", None)
        if marquee:
            marquee.show(anchor="side") if show else marquee.hide()
        return {"ok": True}

    # ── 窗口吸附 ──

    def start_snap(self, target_app="微信"):
        """JS 调用：启动吸附"""
        if self._snap_thread and self._snap_thread.is_alive() and not self._snap_stop.is_set():
            return {"ok": True, "msg": "already running"}
        self._snap_target = target_app
        self._snap_running = True
        self._snap_generation += 1
        generation = self._snap_generation
        stop_event = threading.Event()
        self._snap_stop = stop_event
        self._snap_thread = threading.Thread(
            target=self._snap_loop,
            args=(stop_event, generation),
            daemon=True,
        )
        self._snap_thread.start()
        print(f"[OneTalk] snap started: {target_app}")
        return {"ok": True}

    def stop_snap(self):
        """JS 调用：停止吸附"""
        self._snap_running = False
        self._snap_stop.set()
        thread = self._snap_thread
        if thread and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1)
        print("[OneTalk] snap stopped")
        return {"ok": True}

    def get_snap_status(self):
        """JS 调用：查询吸附状态"""
        return {"running": self._snap_running, "target": self._snap_target}

    def _snap_loop(self, stop_event, generation):
        """200ms 轮询，悬浮球跟随目标窗口（右侧偏上 1/3）"""
        import win32api
        import win32con

        ball = self._native_ball
        if not ball:
            print("[OneTalk] snap: no native ball, exiting")
            self._snap_running = False
            return

        btn_size = ball.BTN_SIZE
        cur_x = cur_y = None     # 当前实际位置
        LERP = 0.35              # 每 tick 移动 35% 的距离差

        while not stop_event.is_set():
            try:
                # 拖拽期间暂停吸附，松手后自动回弹
                if ball._is_being_dragged:
                    cur_x = cur_y = None   # 重置，松手后强制刷新位置
                    stop_event.wait(0.08)
                    continue

                bounds = self._get_target_bounds()
                if bounds and bounds.get("found"):
                    wx, wy = bounds["x"], bounds["y"]
                    ww, wh = bounds["width"], bounds["height"]
                    tgt_x = wx + ww
                    tgt_y = wy + wh // 3
                else:
                    left = win32api.GetSystemMetrics(win32con.SM_XVIRTUALSCREEN)
                    top = win32api.GetSystemMetrics(win32con.SM_YVIRTUALSCREEN)
                    width = win32api.GetSystemMetrics(win32con.SM_CXVIRTUALSCREEN)
                    height = win32api.GetSystemMetrics(win32con.SM_CYVIRTUALSCREEN)
                    tgt_x = left + width - btn_size - 18
                    tgt_y = top + int(height * 0.45)

                if cur_x is None:
                    cur_x, cur_y = tgt_x, tgt_y
                else:
                    cur_x += (tgt_x - cur_x) * LERP
                    cur_y += (tgt_y - cur_y) * LERP

                # 差值足够小时吸附到精确位置
                if abs(cur_x - tgt_x) < 0.5 and abs(cur_y - tgt_y) < 0.5:
                    cur_x, cur_y = tgt_x, tgt_y

                ball.move(cur_x, cur_y)

            except Exception as e:
                print(f"[OneTalk] snap error: {e}")

            stop_event.wait(0.08)

        if self._snap_generation == generation:
            self._snap_running = False

    def _get_target_bounds(self):
        """Return the visible target window bounds in physical screen pixels."""
        try:
            from onetalk.platform_win.windowing import find_window_matching, window_rect

            target = find_window_matching(self._snap_target, exclude_process_id=os.getpid())
            if target:
                left, top, right, bottom = window_rect(target.hwnd)
                return {
                    "found": True,
                    "x": left,
                    "y": top,
                    "width": right - left,
                    "height": bottom - top,
                    "hwnd": target.hwnd,
                }
        except Exception as e:
            print(f"[OneTalk] bounds error: {e}")
        return None

def find_free_port(preferred=18765):
    """尝试 preferred 端口，被占用则自动寻找空闲端口"""
    s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", preferred))
        s.close()
        return preferred
    except OSError:
        s.close()
        s2 = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
        s2.bind(("127.0.0.1", 0))
        port = s2.getsockname()[1]
        s2.close()
        return port

def main():
    global _api_instance
    from onetalk.platform_win.single_instance import (
        SingleInstance,
        wait_for_peer_processes_exit,
    )
    from onetalk.platform_win.windowing import set_process_dpi_awareness

    set_process_dpi_awareness()
    single_instance = SingleInstance()
    if "--shutdown-for-update" in sys.argv:
        if not single_instance.is_primary:
            single_instance.request_existing_shutdown()
        single_instance.close()
        # The installer replaces files next; return only once the old
        # process has fully exited, not merely released the mutex.
        if getattr(sys, "frozen", False):
            wait_for_peer_processes_exit(sys.executable, timeout=20)
        return
    if not single_instance.is_primary:
        single_instance.activate_existing()
        single_instance.close()
        return
    # WebView2 emits a handled Windows first-chance RPC exception during its
    # controller bootstrap. Enable native crash capture only after page load.
    setup_file_logging(enable_fault_handler=False)
    port = find_free_port(18765)
    url = f"http://127.0.0.1:{port}"

    # 在后台线程中启动 Flask-SocketIO
    from onetalk.web.backend import (
        _initialize,
        _load_app_config,
        app,
        bind_desktop_api,
        socketio,
    )
    _initialize()
    desktop_config = _load_app_config()

    def start_server():
        socketio.run(
            app,
            host="127.0.0.1",
            port=port,
            allow_unsafe_werkzeug=True,
            log_output=False,
        )

    server_thread = threading.Thread(target=start_server, daemon=True)
    server_thread.start()

    # 等待 server 就绪
    server_ready = False
    for _ in range(100):
        try:
            s = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
            s.connect(("127.0.0.1", port))
            s.close()
            server_ready = True
            break
        except ConnectionRefusedError:
            time.sleep(0.1)
    if not server_ready:
        raise RuntimeError(f"OneTalk local server did not start on port {port}")

    print(f"🎙  OneTalk Desktop running at {url}")
    print(f"   Lite UI:  {url}/")

    # ── 桌面增强：原生音频 + 快捷键 + 全局鼠标 ──
    from onetalk.core.audio import NativeAudioCapture
    from onetalk.platform_win.hotkey_service import HotkeyService

    api = Api()
    audio_capture = NativeAudioCapture(sample_rate=16000, channels=1, chunk_ms=200)
    configured_device = desktop_config.get("audio_device_id")
    configured_device_name = desktop_config.get("audio_device_name", "")
    if configured_device not in (None, "") or configured_device_name:
        try:
            selected_id, selected_name = _resolve_audio_device(
                audio_capture.list_devices(),
                configured_device,
                configured_device_name,
            )
            if selected_id is None:
                raise ValueError("saved audio device is unavailable")
            audio_capture.select_device(selected_id)
            if selected_id != configured_device or selected_name != configured_device_name:
                api._persist_desktop_setting("audio_device_id", selected_id)
                api._persist_desktop_setting("audio_device_name", selected_name)
        except Exception:
            audio_capture.select_device(None)
            api._persist_desktop_setting("audio_device_id", None)
            api._persist_desktop_setting("audio_device_name", "")
            desktop_config["audio_device_id"] = None
            desktop_config["audio_device_name"] = ""
            print("[OneTalk] cleared unavailable saved audio device", flush=True)

    import webview
    api._audio_capture = audio_capture
    api._socketio = socketio

    from onetalk.platform_win.paste import SmartPaste

    api._smart_paste = SmartPaste()
    print("[OneTalk] SmartPaste ready", flush=True)

    _api_instance = api
    bind_desktop_api(api)

    foreground_stop = threading.Event()

    def _track_external_foreground():
        import win32gui
        import win32process

        while not foreground_stop.wait(0.1):
            hwnd = win32gui.GetForegroundWindow()
            if not hwnd or not win32gui.IsWindow(hwnd):
                continue
            _, process_id = win32process.GetWindowThreadProcessId(hwnd)
            if process_id != os.getpid():
                api._last_external_hwnd = hwnd

    foreground_thread = threading.Thread(
        target=_track_external_foreground,
        name="OneTalkForegroundTracker",
        daemon=True,
    )
    foreground_thread.start()

    # 快捷键回调：完整流水线 — 录音 → ASR → LLM → 剪贴板
    _recording_lock = threading.RLock()
    api._recording_lock = _recording_lock
    _recording_generation = 0

    def _get_overlay_mode() -> str:
        """waveform | text | marquee，实时读 config，默认 waveform"""
        try:
            from onetalk.web.backend import _load_app_config

            return _load_app_config().get("overlay_mode", "waveform")
        except Exception:
            return "waveform"

    def _emit_native(event, payload=None):
        for client_sid in {api._lite_sid, api._mini_sid} - {None}:
            socketio.emit(event, payload or {}, to=client_sid)

    def _show_recording_error(message: str, source: str, expected_run=None) -> bool:
        if expected_run is not None:
            with _recording_lock:
                if not _recording_run_matches(
                    api._recording_run,
                    expected_run,
                    _recording_generation,
                    allow_finished=True,
                ):
                    return False
        api._last_recording_error = message
        mode = (
            expected_run.overlay_mode
            if expected_run is not None
            else _get_overlay_mode()
        )
        overlay = {
            "waveform": getattr(api, "_native_voice_prompt", None),
            "text": getattr(api, "_native_text_overlay", None),
            "marquee": getattr(api, "_native_marquee", None),
        }.get(mode)
        if overlay:
            overlay.show()
        _set_vp_status(message)
        _emit_native("native_recording_error", {"error": message, "source": source})
        return True

    def _report_delivery_failure(run, message: str) -> None:
        if run.smart_paste:
            run.smart_paste.cancel()
        print(f"[SmartPaste] {message}", flush=True)
        with _recording_lock:
            current = _delivery_run_is_current(api, run)
        if not current:
            return
        socketio.emit(
            "smart_paste_failed",
            {"message": message, "source": run.source},
        )
        _set_vp_status(message)

    def _schedule_smart_paste(run, text: str, *, clear_on_success: bool = True):
        if not run.smart_paste:
            return

        def _trigger():
            with _recording_lock:
                current = _delivery_run_is_current(api, run)
            if not current:
                run.smart_paste.cancel()
                return
            try:
                result = run.smart_paste.trigger(text)
            except Exception as exc:
                print(f"[SmartPaste] trigger error: {exc}", flush=True)
                result = None
            if result is not None and result.pasted:
                if clear_on_success:
                    with _recording_lock:
                        current = _delivery_run_is_current(api, run)
                    if current:
                        _set_vp_status("已复制并粘贴")
                return
            _report_delivery_failure(
                run, "自动粘贴失败，文本已在剪贴板，可手动粘贴"
            )

        timer = threading.Timer(0.1, _trigger)
        timer.daemon = True
        timer.start()

    def _recording_start(source="hotkey"):
        nonlocal _recording_generation
        api._last_recording_error = ""
        print(f"[DBG-HK] _hotkey_start() called, is_recording={audio_capture.is_recording}, "
              f"device_open={audio_capture._device_open}, wake_pending={audio_capture._wake_recovery_pending}", flush=True)
        with _recording_lock:
            from onetalk.web.backend import (
                _browser_operation_is_busy,
                _sessions_lock,
                active_sessions,
                active_sessions_secondary,
            )

            with _sessions_lock:
                session_ids = tuple(active_sessions) + tuple(active_sessions_secondary)
            browser_sessions = {
                sid for sid in session_ids if not str(sid).startswith("desktop-")
            }
            if browser_sessions:
                print("[DesktopRecording] browser recording is already active", flush=True)
                api._last_recording_error = "浏览器录音正在进行，请先结束当前录音"
                return False
            if _browser_operation_is_busy():
                print("[DesktopRecording] browser result is still being delivered", flush=True)
                api._last_recording_error = "浏览器录音仍在整理和交付，请稍候"
                return False
            if audio_capture.is_recording or api._audio_owner_generation is not None:
                current = api._recording_run
                return bool(current and current.is_recording_phase())
            previous = api._recording_run
            if previous is not None and previous.blocks_restart():
                api._last_recording_error = "上一段语音仍在识别和整理，请稍候"
                _show_recording_error(api._last_recording_error, str(source))
                return False
            from onetalk.web.backend import get_configured_asr_channels

            (_pp, _pm), (_sp, _sm) = get_configured_asr_channels()
            print(f"[DBG-HK] global models: primary={_pp}/{_pm}, secondary={_sp}/{_sm}", flush=True)
            if not (
                os.environ.get("ONETALK_ACCEPTANCE") == "1"
                and os.environ.get("ONETALK_ACCEPTANCE_FAKE_SERVICES") == "1"
            ) and not _asr_credentials_ready(_pp):
                message = "未接入语音识别服务，请先在设置中填写并保存语音服务凭证。"
                _show_recording_error(message, str(source))
                return False
            _recording_generation += 1
            sid = f"desktop-{_recording_generation}"
            from onetalk.web.backend import _load_app_config

            run_paste = SmartPaste() if _load_app_config().get("smart_paste", False) else None
            run = RecordingRun(
                _recording_generation,
                sid,
                str(source),
                smart_paste=run_paste,
                overlay_mode=_get_overlay_mode(),
            )
            api._recording_run = run
            api._latest_recording_generation = run.generation
            api._audio_owner_generation = run.generation
            api._smart_paste = run_paste
            api._native_recording_sid = sid
            if run_paste:
                target = run_paste.arm(
                    exclude_process_id=os.getpid(),
                    fallback_hwnd=api._last_external_hwnd,
                )
                run.delivery_hwnd = target.hwnd if target is not None else api._last_external_hwnd
            else:
                run.delivery_hwnd = api._last_external_hwnd
            api._text_overlay_delivery_hwnd = run.delivery_hwnd

        def _run_is_current():
            return (
                run.is_recording_phase()
                and api._recording_run is run
                and api._audio_owner_generation == run.generation
            )

        def _stop_owned_audio():
            _stop_audio_generation(
                api,
                audio_capture,
                _recording_lock,
                run.generation,
                starter_done=True,
            )

        def _abort_run_sessions():
            from onetalk.web.backend import (
                _sessions_lock,
                active_sessions,
                active_sessions_secondary,
            )

            for sessions in (active_sessions, active_sessions_secondary):
                with _sessions_lock:
                    session = sessions.pop(sid, None)
                if session is not None:
                    try:
                        session.abort()
                    except Exception:
                        pass
        _fwd_count[0] = 0  # reset forward audio debug counter
        wake_recovery = bool(audio_capture._wake_recovery_pending)
        try:
            lookback = audio_capture.begin_recording(lookback_ms=200)
        except Exception as exc:
            run.cancel()
            api._native_recording_sid = None
            _stop_owned_audio()
            if api._recording_run is run:
                api._recording_run = None
            message = f"麦克风打开失败: {exc}"
            _show_recording_error(message, run.source)
            raise RuntimeError(message) from exc
        if lookback:
            try:
                import numpy as np

                samples = np.frombuffer(lookback, dtype=np.int16).astype(np.float32)
                if samples.size:
                    run.collect_rms(
                        float(np.sqrt(np.mean(samples ** 2))) / 32768.0
                    )
            except Exception:
                pass
        if not _run_is_current():
            _stop_owned_audio()
            _abort_run_sessions()
            return False
        print(f"[DBG-HK] begin_recording done, lookback={len(lookback) if lookback else 0}b, "
              f"device_open={audio_capture._device_open}, stream_active={audio_capture._stream.active if audio_capture._stream else 'N/A'}", flush=True)

        print(f"[DBG-HK] sid={sid}, lite_sid={api._lite_sid}, mini_sid={api._mini_sid}", flush=True)
        if sid:

            # ── 关键修复：直接在 Python 侧创建 ASR session ──
            # WKWebView 在后台时 JS 被节流，不能依赖前端来创建 session
            # （API Key 由 _start_asr_session → provider.create_session 单点注入）
            from onetalk.web.backend import (active_sessions, active_sessions_secondary,
                             _start_asr_session,
                             _load_app_config, get_configured_asr_channels,
                             _sessions_lock)

            # 从 app_config 读取调试后台设置
            _acfg = _load_app_config()
            _bilingual = _acfg.get('bilingual', True)
            _dual_pass = _acfg.get('dual_pass', True)
            _use_itn   = _acfg.get('use_itn', True)
            print(f"[DBG-HK] cfg: bilingual={_bilingual}, dual_pass={_dual_pass}, use_itn={_use_itn}", flush=True)

            with _sessions_lock:
                session_keys = list(active_sessions)
            print(f"[DBG-HK] existing active_sessions keys={session_keys}", flush=True)

            def _wait_network(max_wait=8):
                """等待网络恢复（DNS 可解析），最多等 max_wait 秒。
                检测目标 = 主通道 provider 的 health_host（多服务商化，M2.2）"""
                import socket as _sock
                from onetalk.web.backend import get_asr_health_host
                _host, _port = get_asr_health_host()
                for i in range(max_wait * 2):  # 每 0.5s 检测一次
                    try:
                        _sock.getaddrinfo(_host, _port, type=_sock.SOCK_STREAM)
                        print(f"[DBG-HK] network ready (waited {i*0.5:.1f}s)", flush=True)
                        return True
                    except Exception:
                        time.sleep(0.5)
                print(f"[DBG-HK] !! network still not ready after {max_wait}s", flush=True)
                return False

            _primary_connect_failure = threading.Event()

            def _on_primary_connect_failed(message):
                if _primary_connect_failure.is_set() or not _run_is_current():
                    return
                _primary_connect_failure.set()
                error = f"语音服务连接失败: {message}"

                def _cancel_after_failure():
                    _cancel_failed_run(run, error)

                threading.Thread(
                    target=_cancel_after_failure,
                    daemon=True,
                    name=f"ASR-connect-failed-{run.generation}",
                ).start()

            def _create_asr_sessions(_sid):
                """创建主/副 ASR session，返回是否成功"""
                if not _run_is_current():
                    return False
                _pri_ok = False
                try:
                    _start_asr_session(
                        _sid, _pp, _pm, active_sessions, channel="primary",
                        bilingual=_bilingual, use_itn=_use_itn,
                        text_hook=run.collect, active_predicate=run.is_active,
                        connect_failure_hook=_on_primary_connect_failed,
                    )
                    print(f"[DBG-HK] primary ASR session created OK for sid={_sid}", flush=True)
                    _pri_ok = True
                except Exception as _e:
                    print(f"[DBG-HK] !! primary ASR FAILED: {_e}", flush=True)
                if not _run_is_current():
                    _abort_run_sessions()
                    return False
                if _pri_ok and _dual_pass:
                    try:
                        _start_asr_session(
                            _sid, _sp, _sm, active_sessions_secondary,
                            channel="secondary", bilingual=_bilingual, use_itn=_use_itn,
                            text_hook=run.collect, active_predicate=run.is_active,
                        )
                        print(f"[DBG-HK] secondary ASR session created OK for sid={_sid}", flush=True)
                    except Exception as _e:
                        print(f"[DBG-HK] !! secondary ASR session FAILED: {_e}", flush=True)
                if not _run_is_current():
                    _abort_run_sessions()
                    return False
                return _pri_ok

            # 如果是唤醒后首次录音，先等网络再创建 ASR（后台线程，不阻塞 UI）
            if wake_recovery:
                print(f"[DBG-HK] wake recovery: waiting for network then creating ASR", flush=True)
                audio_capture._wake_recovery_pending = False
                def _bg_asr_create():
                    if not _wait_network(max_wait=8):
                        print(f"[DBG-HK] !! giving up ASR creation, no network", flush=True)
                        if _run_is_current():
                            _cancel_failed_run(run, "网络不可用")
                        return
                    ok = _create_asr_sessions(sid)
                    if not ok and _run_is_current():
                        _cancel_failed_run(run, "语音服务连接失败")
                        return
                threading.Thread(target=_bg_asr_create, daemon=True).start()
            else:
                if not _create_asr_sessions(sid):
                    if not _run_is_current():
                        _stop_owned_audio()
                        _abort_run_sessions()
                        return False
                    _cancel_failed_run(run, "语音服务连接失败")
                    return False
                print(f"[DBG-HK] ASR sessions created directly in Python for sid={sid}", flush=True)

            if lookback:
                api._feed_audio_to_session(sid, lookback)
                print(f"[DBG-HK] lookback fed to session", flush=True)

        if not _run_is_current():
            _stop_owned_audio()
            _abort_run_sessions()
            return False

        # 在浮层显示前保存目标 HWND。Windows 浮层使用 SW_SHOWNOACTIVATE，
        # 因此不会破坏编辑控件焦点。
        # 通知前端（波形动画 + 录音状态）
        if api._lite_sid or api._mini_sid:
            _emit_native("native_recording_start", {"source": source})
            print("[DBG-HK] emitted native_recording_start", flush=True)
        else:
            print("[DBG-HK] WARNING: no lite_sid, cannot notify frontend!", flush=True)

        # 文字浮层内容标记重置（用于无语音时自动关闭）
        _cancel_vp_timer()
        api._text_overlay_has_content = False
        api._text_overlay_history_record_id = None

        # 按模式弹出对应浮层
        _mode = run.overlay_mode
        if _mode == "text":
            nto = getattr(api, '_native_text_overlay', None)
            if nto: nto.show()
        elif _mode == "waveform":
            nvp = getattr(api, '_native_voice_prompt', None)
            if nvp: nvp.show()
        elif _mode == "marquee":
            nmo = getattr(api, '_native_marquee', None)
            if nmo: nmo.show(anchor="below")
        if api._is_mini and _mode != "marquee":
            nmo = getattr(api, '_native_marquee', None)
            if nmo: nmo.show(anchor="side")

        # 同步 ball 视觉状态（无论是快捷键还是 ball 触发）
        if api._native_ball:
            api._native_ball.set_recording_state(True)
        # 同步 HotkeyService._is_active（ball 直接调此函数会绕过 _toggle，导致状态漂移）
        try:
            hotkey.set_active(True)
        except Exception:
            pass
        print(f"[Hotkey] recording started, sid={sid}", flush=True)
        print(f"[DBG-HK] _hotkey_start() completed, native_recording_sid={api._native_recording_sid}", flush=True)
        return True

    def _recording_finalize(run, primary_text, secondary_text):
        """快捷键录音结束后：收集文本 → LLM 润色 → 复制 → 粘贴（全 Python 侧）"""
        print(f"[DBG-HK] finalize: generation={run.generation}, primary_len={len(primary_text)}, secondary_len={len(secondary_text)}", flush=True)

        def _is_stale():
            """检查是否已被新录音接管（代次过期）"""
            return run.cancelled or api._recording_run is not run

        # 混合策略容错：primary 2-pass 模型可能超时未返回，fallback 用 secondary
        if not primary_text.strip() and secondary_text.strip():
            print("[DBG-HK] primary empty, falling back to secondary text", flush=True)
            primary_text = secondary_text
        if not primary_text.strip():
            print("[DBG-HK] no speech detected", flush=True)
            if not _is_stale():
                _set_vp_status("未检测到语音")
                _emit_native(
                    "native_recording_empty",
                    {"source": run.source},
                )
            if run.smart_paste:
                run.smart_paste.cancel()
            return

        raw_text = primary_text.strip()
        record_id = uuid.uuid4().hex
        history_written = False

        # 更新浮层状态（仅当未被新录音接管时）
        if not _is_stale():
            _set_vp_status("整理中")

        try:
            from onetalk.web.backend import (load_llm_config, build_prompt_messages, build_prompt_preview,
                             _apply_hard_corrections, get_history_keywords,
                             update_history_keywords, get_profile_context,
                             update_user_profile, match_industry_terms, _copy_to_clipboard,
                             _load_app_config, extract_keywords, _last_clipboard_snapshot,
                             _extract_llm_keywords, _call_configured_llm)

            raw_text = _apply_hard_corrections(raw_text)
            cfg = load_llm_config()
            model_name = cfg.get("model_name", "")
            _acfg2 = _load_app_config()
            _bilingual2 = _acfg2.get('bilingual', True)

            # 读取系统剪贴板，提取关键词（排除上次 OneTalk 写入的内容）
            clip_kws = []
            try:
                clip_text = pyperclip.paste() or ""
                clip_text = clip_text.strip()[:200]
                if clip_text and clip_text != _last_clipboard_snapshot[0]:
                    clip_kws = extract_keywords(clip_text, top_n=10)
                print(f"[DBG-HK] clipboard keywords collected: count={len(clip_kws)}", flush=True)
            except Exception as e:
                print(f"[DBG-HK] clipboard read error: {e}", flush=True)

            # 构建 LLM 请求数据（与前端 processWithLLM 等价）
            # Merge 提示词的模型名与实际会话同源（channels，M2.3）
            from onetalk.web.backend import get_configured_asr_channels as _gcac
            (_, _hk_pri_model), (_, _hk_sec_model) = _gcac()
            data = {
                "text": raw_text,
                "low_volume": run.is_low_volume(),
                "bilingual": _bilingual2,
                "dual_pass": bool(secondary_text.strip()),
                "secondary_text": secondary_text.strip(),
                "primary_model": _hk_pri_model,
                "secondary_model": _hk_sec_model if secondary_text.strip() else "",
                "clipboard_keywords": clip_kws,
            }

            hist_kw = get_history_keywords()
            if hist_kw:
                data["history_keywords"] = hist_kw

            profile_ctx = get_profile_context()
            profile_words = profile_ctx.get("top_words", [])
            all_signal_kw = data.get("clipboard_keywords", []) + data.get("history_keywords", []) + profile_words
            if all_signal_kw:
                industry = match_industry_terms(all_signal_kw)
                if industry:
                    data["industry_terms"] = industry

            messages = build_prompt_messages(cfg, data)
            _prompt_preview = build_prompt_preview(cfg, data)

            print(f"[LLM] request model={model_name}, messages={len(messages)}, input_chars={len(raw_text)}", flush=True)

            print("[DBG-HK] calling LLM...", flush=True)
            if _is_stale():
                return
            raw_llm_output, _llm_usage = _call_configured_llm(cfg, messages)

            # 解析 [Keywords: ...] 标记，分离润色文本和关键词
            refined, llm_kws = _extract_llm_keywords(raw_llm_output)
            if llm_kws is not None:
                print(f"[DBG-HK] LLM keywords extracted: count={len(llm_kws)}", flush=True)
            print(f"[DBG-HK] LLM result chars={len(refined)}", flush=True)

            _stale = _is_stale()
            if _stale:
                print(f"[DBG-HK] finalize: generation stale after LLM; discarding result", flush=True)
                return

            update_history_keywords(refined, llm_keywords=llm_kws)
            update_user_profile(refined)

            # 写入历史记录（与 Full UI addHistory 等价，即使被接管也保留）
            try:
                from onetalk.web.backend import _estimate_cost, _prepend_history
                from datetime import datetime as _dt
                _now = _dt.now()

                # prompt 预览（已在 LLM 调用前构建）

                # token 用量 + 费用（嵌套到 llm 子对象，与 Full UI addHistory 结构对齐）
                if _llm_usage:
                    _pt = _llm_usage.get("prompt_tokens", 0)
                    _ct = _llm_usage.get("completion_tokens", 0)
                    _llm_usage["cost"] = _estimate_cost(model_name, _pt, _ct)

                # ASR 费用预估（与前端 _buildAsrUsage 逻辑对齐）——
                # 价目从 catalog 动态取（M5 起含腾讯），不再手工同步价目表
                _ASR_PRICING = {}
                try:
                    from onetalk.core.asr_providers import get_provider as _gp
                    from onetalk.web.backend import CATALOG_PROVIDER_IDS as _pids
                    for _pid in _pids:
                        for _m in _gp(_pid).list_models():
                            if _m.get("price_per_sec"):
                                _ASR_PRICING[_m["id"]] = _m["price_per_sec"]
                except Exception:
                    pass
                if not _ASR_PRICING:   # 兜底：catalog 不可用时退回旧硬编码价目
                    _ASR_PRICING = {
                        'paraformer-realtime-v2': 0.00024,
                        'fun-asr-realtime': 0.00033,
                        'qwen3-asr-flash-realtime': 0.00033,
                    }
                _rec_dur = round(time.time() - run.started_at, 1)
                _pri_model = data.get("primary_model", "fun-asr-realtime")
                _sec_model = data.get("secondary_model", "")
                def _build_asr_usage(mid, dur):
                    price = _ASR_PRICING.get(mid, 0.00033)
                    # 最长前缀匹配
                    if mid not in _ASR_PRICING:
                        for k in sorted(_ASR_PRICING, key=len, reverse=True):
                            if mid.startswith(k):
                                price = _ASR_PRICING[k]; break
                    short = mid[:14] if len(mid) > 14 else mid
                    return {"model": short, "seconds": dur, "cost": round(dur * price, 4)}

                _asr1 = _build_asr_usage(_pri_model, _rec_dur)
                _asr2 = _build_asr_usage(_sec_model, _rec_dur) if _sec_model else None

                _record = {
                    "recordId": record_id,
                    "rawText": raw_text,
                    "llmText": refined,
                    "humanText": "",
                    "primaryText": primary_text.strip(),
                    "secondaryText": secondary_text.strip(),
                    "time": _now.strftime("%H:%M:%S"),
                    "date": _now.strftime("%Y-%m-%d"),
                    "source": run.source,
                    "promptPreview": _prompt_preview,
                    "usage": {"asr1": _asr1, "asr2": _asr2, "llm": _llm_usage},
                }
                _prepend_history(_record)
                history_written = True
                if not _stale:
                    api._text_overlay_history_record_id = record_id
            except Exception as _he:
                print(f"[DBG-HK] history save error: {_he}", flush=True)

            # 更新文字浮层并交付结果（仅当未被新录音接管时）
            if not _stale:
                _mode = run.overlay_mode
                if _mode == "text":
                    nto = getattr(api, '_native_text_overlay', None)
                    if nto: nto.set_final_text(refined)
                elif _mode == "marquee":
                    nmo = getattr(api, '_native_marquee', None)
                    if nmo: nmo.set_final_text(refined)
                if api._is_mini and _mode != "marquee":
                    nmo = getattr(api, '_native_marquee', None)
                    if nmo: nmo.set_final_text(refined)

                clipboard_ok = _copy_to_clipboard(refined)
                _emit_native(
                    "native_recording_result",
                    {
                        "text": refined,
                        "source": run.source,
                        "record_id": api._text_overlay_history_record_id,
                    },
                )

            # 隐藏浮层 + 智能粘贴（仅当未被新录音接管时）
            if not _stale:
                if not clipboard_ok:
                    _report_delivery_failure(
                        run, "复制失败，未自动粘贴，请在文字面板中重试"
                    )
                elif run.smart_paste:
                    _schedule_smart_paste(run, refined)
                else:
                    _set_vp_status("已复制")
            else:
                print(f"[DBG-HK] finalize: stale, skipping vp_status reset and smart_paste", flush=True)

            print("[DBG-HK] hotkey finalize completed successfully", flush=True)

        except Exception as e:
            print(f"[DBG-HK] hotkey finalize error: {e}", flush=True)
            import traceback
            traceback.print_exc()
            fallback_text = raw_text.strip() or primary_text.strip() or secondary_text.strip()
            if _is_stale() or not fallback_text:
                if run.smart_paste:
                    run.smart_paste.cancel()
                return

            fallback_record_id = record_id if history_written else None
            try:
                from datetime import datetime as _dt
                from onetalk.web.backend import _prepend_history

                if not history_written:
                    _now = _dt.now()
                    fallback_record_id, _ = _prepend_history(
                        {
                            "recordId": record_id,
                            "rawText": fallback_text,
                            "llmText": fallback_text,
                            "humanText": "",
                            "primaryText": primary_text.strip(),
                            "secondaryText": secondary_text.strip(),
                            "time": _now.strftime("%H:%M:%S"),
                            "date": _now.strftime("%Y-%m-%d"),
                            "source": run.source,
                            "promptPreview": [],
                            "usage": {},
                            "llmFallback": True,
                        }
                    )
                api._text_overlay_history_record_id = fallback_record_id
            except Exception as history_exc:
                print(f"[DBG-HK] fallback history save error: {history_exc}", flush=True)

            _mode = run.overlay_mode
            if _mode == "text":
                nto = getattr(api, '_native_text_overlay', None)
                if nto:
                    nto.set_final_text(fallback_text)
                    api._text_overlay_has_content = True
            elif _mode == "marquee":
                nmo = getattr(api, '_native_marquee', None)
                if nmo:
                    nmo.set_final_text(fallback_text)
            if api._is_mini and _mode != "marquee":
                nmo = getattr(api, '_native_marquee', None)
                if nmo:
                    nmo.set_final_text(fallback_text)

            from onetalk.web.backend import _copy_to_clipboard

            clipboard_ok = _copy_to_clipboard(fallback_text)
            _emit_native(
                "native_recording_result",
                {
                    "text": fallback_text,
                    "source": run.source,
                    "record_id": fallback_record_id,
                    "fallback": True,
                },
            )
            warning = "整理失败，已保留原文"
            _set_vp_status(warning)
            _emit_native(
                "native_recording_error",
                {"error": warning, "source": run.source, "fallback": True},
            )
            if not clipboard_ok:
                _report_delivery_failure(
                    run, "复制失败，未自动粘贴，请在文字面板中重试"
                )
            elif run.smart_paste:
                _schedule_smart_paste(
                    run, fallback_text, clear_on_success=False
                )

    _vp_hide_timer = [None]   # 超时关闭 voice_prompt 的 Timer

    def _cancel_vp_timer():
        if _vp_hide_timer[0]:
            _vp_hide_timer[0].cancel()
            _vp_hide_timer[0] = None

    def _set_vp_status(text: str):
        """更新浮层状态文字：waveform/text/marquee 各模式分别处理"""
        # 同步 ball 处理特效：仅"整理中"时显示（特效风格读 config），其他状态停掉
        if api._native_ball:
            if text == "整理中":
                api._native_ball.set_processing_state(True, style=_get_processing_effect())
            else:
                api._native_ball.set_processing_state(False)
            current_run = api._recording_run
            _mode = (
                current_run.overlay_mode
                if current_run is not None
                else _get_overlay_mode()
            )
        try:
            if text:
                if _mode == "text":
                    nto = getattr(api, '_native_text_overlay', None)
                    if nto: nto.set_status(text)
                elif _mode == "waveform":
                    nvp = getattr(api, '_native_voice_prompt', None)
                    if nvp: nvp.set_status(text)
                elif _mode == "marquee":
                    nmo = getattr(api, '_native_marquee', None)
                    if nmo: nmo.set_status(text)
                if api._is_mini and _mode != "marquee":
                    nmo = getattr(api, '_native_marquee', None)
                    if nmo:
                        nmo.show(anchor="side")
                        nmo.set_status(text)
                # 无语音短暂提示；网络/服务错误保留更久供用户看清。
                _cancel_vp_timer()
                import threading as _th
                timeout = (
                    1.5
                    if text in {"已复制", "已复制并粘贴"}
                    else 2.0
                    if text == "未检测到语音"
                    else 20.0
                )
                t = _th.Timer(timeout, lambda: _set_vp_status(""))
                t.daemon = True
                t.start()
                _vp_hide_timer[0] = t
            else:
                _cancel_vp_timer()
                if _mode == "waveform":
                    nvp = getattr(api, '_native_voice_prompt', None)
                    if nvp: nvp.hide()
                elif _mode == "marquee":
                    nmo = getattr(api, '_native_marquee', None)
                    if nmo: nmo.hide()
                elif _mode == "text":
                    # 无内容（未检测到语音）时自动关闭；有内容时保留让用户编辑
                    if not getattr(api, '_text_overlay_has_content', True):
                        nto = getattr(api, '_native_text_overlay', None)
                        if nto: nto.auto_hide_if_empty()
                if api._is_mini and _mode != "marquee":
                    nmo = getattr(api, '_native_marquee', None)
                    if nmo: nmo.hide()
        except Exception:
            pass

    api._set_vp_status = _set_vp_status

    def _recording_stop(source="hotkey", cancelled=False, expected_run=None):
        with _recording_lock:
            run = api._recording_run
            if run is None or (expected_run is not None and run is not expected_run):
                return False
            if not run.begin_stop(cancelled=cancelled):
                return False
            _stop_audio_generation(
                api,
                audio_capture,
                _recording_lock,
                run.generation,
                starter_done=False,
            )
            if api._native_recording_sid == run.sid:
                api._native_recording_sid = None

        print(
            f"[DesktopRecording] stop generation={run.generation}, "
            f"source={source}, cancelled={cancelled}",
            flush=True,
        )

        # 使用 Windows 原生异步声音播放，避免后台 WebView 音频节流。
        try:
            import winsound

            from onetalk.web.backend import _load_app_config as _lac
            from onetalk.paths import package_resource_path

            _stop_tone = _lac().get('stop_tone', 'Pop')
            _valid_tones = {'Tink', 'Pop', 'Glass', 'Ping', 'Bottle'}
            if _stop_tone == 'off':
                _stop_tone = None
            elif _stop_tone not in _valid_tones:
                _stop_tone = 'Pop'
            if not cancelled and _stop_tone:
                _stop_wav = package_resource_path(
                    'web', 'static', 'sounds', f'{_stop_tone}.wav'
                )
                winsound.PlaySound(
                    str(_stop_wav), winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT
                )
        except Exception as _e:
            print(f"[OneTalk] stop sound error: {_e}", flush=True)

        sid = run.sid
        _emit_native(
            "native_recording_cancel" if cancelled else "native_recording_stop",
            {"source": run.source},
        )

        from onetalk.web.backend import (
            _stop_session,
            _sessions_lock,
            active_sessions,
            active_sessions_secondary,
            audio_backlog,
            audio_backlog_secondary,
        )
        with _sessions_lock:
            s1 = active_sessions.pop(sid, None)
            s2 = active_sessions_secondary.pop(sid, None)
            audio_backlog.pop(sid, None)
            audio_backlog_secondary.pop(sid, None)

        def _drain_and_stop():
            import time as drain_time

            started = drain_time.time()
            primary_done = threading.Event()
            secondary_done = threading.Event()

            if cancelled:
                for session in (s1, s2):
                    if session is not None:
                        threading.Thread(
                            target=session.abort,
                            daemon=True,
                            name="ASR-abort",
                        ).start()
                run.finish_collection()
                if api._recording_run is run:
                    if not api._last_recording_error:
                        _set_vp_status("")
                    api._recording_run = None
                return

            def stop_primary():
                try:
                    if s1:
                        _stop_session(s1)
                except Exception as exc:
                    print(f"[ASR] primary stop error: {exc}", flush=True)
                finally:
                    primary_done.set()

            def stop_secondary():
                try:
                    if s2:
                        _stop_session(s2)
                except Exception as exc:
                    print(f"[ASR] secondary stop error: {exc}", flush=True)
                finally:
                    secondary_done.set()

            threading.Thread(target=stop_primary, daemon=True, name="ASR-stop-pri").start()
            if s2:
                threading.Thread(target=stop_secondary, daemon=True, name="ASR-stop-sec").start()
            else:
                secondary_done.set()

            stop_deadline = drain_time.monotonic() + 5.5
            primary_done.wait(timeout=max(0.0, stop_deadline - drain_time.monotonic()))
            secondary_done.wait(timeout=max(0.0, stop_deadline - drain_time.monotonic()))
            drain_time.sleep(0.1)
            deadline = drain_time.time() + 2.5
            primary_partial, _ = run.partials()
            while primary_partial and drain_time.time() < deadline:
                if api._recording_run is not run or run.cancelled:
                    break
                drain_time.sleep(0.1)
                primary_partial, _ = run.partials()

            print(
                f"[ASR] drain complete generation={run.generation} "
                f"elapsed={drain_time.time() - started:.1f}s",
                flush=True,
            )
            primary_text, secondary_text = run.finish_collection()
            if api._recording_run is not run or run.cancelled:
                return
            _recording_finalize(run, primary_text, secondary_text)
            run.mark_done()
            with _recording_lock:
                if api._recording_run is run:
                    api._recording_run = None

        threading.Thread(
            target=_drain_and_stop,
            daemon=True,
            name=f"OneTalkFinalize-{run.generation}",
        ).start()

        # 保留浮层，切换为“识别中”状态
        _set_vp_status("" if cancelled else "识别中")

        # 同步 ball 视觉状态
        if api._native_ball:
            api._native_ball.set_recording_state(False)
        # 同步 HotkeyService._is_active
        try:
            hotkey.set_active(False)
        except Exception:
            pass
        print("[Hotkey] recording stopped")
        return False

    def _cancel_failed_run(run, error: str) -> bool:
        with _recording_lock:
            if (
                not _recording_run_matches(
                    api._recording_run,
                    run,
                    _recording_generation,
                )
                or run.cancelled
            ):
                return False
            api._last_recording_error = error
            _recording_stop(
                run.source,
                cancelled=True,
                expected_run=run,
            )
            return _show_recording_error(
                error,
                run.source,
                expected_run=run,
            )

    api._recording_start = _recording_start
    api._recording_stop = lambda source="lite": _recording_stop(source, cancelled=False)
    api._recording_cancel = lambda source="lite": _recording_stop(source, cancelled=True)

    hotkey = HotkeyService(
        on_start=lambda: _recording_start("hotkey"),
        on_stop=lambda: _recording_stop("hotkey", cancelled=False),
        combo=str(desktop_config.get("hotkey") or "Ctrl+Shift+Z"),
    )
    api._hotkey = hotkey
    try:
        hotkey.start()
    except Exception as exc:
        hotkey.stop()
        if hotkey.combo.casefold() != "ctrl+shift+z":
            print(f"[Hotkey] saved shortcut unavailable, using Ctrl+Shift+Z: {exc}", flush=True)
            hotkey = HotkeyService(
                on_start=lambda: _recording_start("hotkey"),
                on_stop=lambda: _recording_stop("hotkey", cancelled=False),
                combo="Ctrl+Shift+Z",
            )
            api._hotkey = hotkey
            try:
                hotkey.start()
            except Exception as fallback_exc:
                hotkey.stop()
                print(
                    f"[Hotkey] Ctrl+Shift+Z unavailable; continuing without global hotkey: "
                    f"{fallback_exc}",
                    flush=True,
                )
        else:
            print(
                f"[Hotkey] Ctrl+Shift+Z unavailable; continuing without global hotkey: {exc}",
                flush=True,
            )

    from onetalk.platform_win.power_monitor import PowerMonitor

    def _on_suspend():
        from onetalk.web.backend import _abort_browser_sessions

        _abort_browser_sessions("suspend", event_name="desktop_suspend")
        if api._recording_run is not None:
            api.desktop_cancel_recording("suspend")
        else:
            audio_capture.close()

    power_monitor = PowerMonitor(on_suspend=_on_suspend, on_resume=audio_capture.on_wake)
    power_monitor.start()

    app.config["native_audio"] = audio_capture
    app.config["hotkey_service"] = hotkey

    window = webview.create_window(
        "OneTalk",
        url,
        width=420,
        height=580,
        resizable=True,
        min_size=(360, 480),
        js_api=api,
    )
    api._port = port
    api._webview_window = window

    # 原生音频回调：转发 PCM 给 ASR，同时推音量数据供前端波形
    _fwd_count = [0]
    def _forward_audio(pcm_bytes):
        sid = api._native_recording_sid
        if not sid:
            return
        _fwd_count[0] += 1
        if _fwd_count[0] <= 5:
            from onetalk.web.backend import _sessions_lock, active_sessions
            with _sessions_lock:
                sess = active_sessions.get(sid)
            print(f"[DBG-FWD] chunk #{_fwd_count[0]}: {len(pcm_bytes)}b → sid={sid}, session_exists={sess is not None}", flush=True)
        api._feed_audio_to_session(sid, pcm_bytes)
        # 计算 RMS，推送给 Lite 前端波形 + 录音浮层
        try:
            import numpy as np
            samples = np.frombuffer(pcm_bytes, dtype=np.int16).astype(np.float32)
            rms = float(np.sqrt(np.mean(samples ** 2))) / 32768.0
            run = api._recording_run
            if run is not None and run.sid == sid:
                run.collect_rms(rms)
            _emit_native("audio_level", {"level": round(rms, 4)})
            # 直接驱动录音浮层波形
            current_run = api._recording_run
            _fwd_mode = (
                current_run.overlay_mode
                if current_run is not None
                else _get_overlay_mode()
            )
            if _fwd_mode == "text":
                nto = getattr(api, '_native_text_overlay', None)
                if nto: nto.set_level(rms)
            else:
                nvp = getattr(api, '_native_voice_prompt', None)
                if nvp: nvp.set_level(rms)
        except Exception:
            pass

    audio_capture.on_audio_frame(_forward_audio)

    from onetalk.ui.mini_ball import NativeMiniBall
    from onetalk.ui.overlays import NativeMarqueeOverlay, NativeTextOverlay, NativeVoicePrompt
    from onetalk.web.backend import _text_overlay_hook

    def _asr_to_overlay(text, is_final):
        current_run = api._recording_run
        mode = (
            current_run.overlay_mode
            if current_run is not None
            else _get_overlay_mode()
        )
        if mode == "text":
            api._native_text_overlay.append_text(text, is_final)
            api._text_overlay_has_content = True
        elif mode == "marquee":
            api._native_marquee.set_text(text, is_final)
        if api._is_mini and mode != "marquee":
            api._native_marquee.set_text(text, is_final)

    _text_overlay_hook[0] = _asr_to_overlay

    def _ball_reset_state():
        if not audio_capture.is_recording and api._native_ball:
            api._native_ball.set_recording_state(False)

    api._ball_reset_state = _ball_reset_state

    from onetalk.paths import package_resource_path

    api._native_ball = NativeMiniBall(
        package_resource_path("web", "static", "logo-corgi.png"),
        on_toggle=api.mini_toggle_recording,
        on_restore=api.restore_from_mini,
    )
    api._native_voice_prompt = NativeVoicePrompt(
        on_cancel=api.voice_prompt_cancel,
        on_confirm=api.voice_prompt_confirm,
    )

    def _copy_from_text_overlay(text: str, paste_to_target: bool):
        return _deliver_text_overlay(
            text,
            paste_to_target,
            api._text_overlay_delivery_hwnd,
            api._native_text_overlay,
        )

    def _save_text_overlay_edit(original: str, edited: str):
        if not edited:
            return
        from onetalk.web.backend import _copy_to_clipboard

        _copy_to_clipboard(edited)
        try:
            with app.test_client() as client:
                if api._text_overlay_history_record_id:
                    update = client.post(
                        "/api/history/update",
                        json={
                            "record_id": api._text_overlay_history_record_id,
                            "updates": {"humanText": edited},
                        },
                    )
                    if update.status_code >= 400:
                        print("[TextOverlay] history update failed", flush=True)
                pairs = []
                if original and original != edited:
                    response = client.post(
                        "/api/diff_corrections",
                        json={"before": original, "after": edited},
                    )
                    if response.status_code < 400:
                        pairs = (response.get_json() or {}).get("pairs", [])
                if pairs:
                    lite_sid = getattr(api, "_lite_sid", None)
                    if lite_sid:
                        socketio.emit(
                            "show_correction_bar", {"pairs": pairs}, to=lite_sid
                        )
                    api._native_text_overlay.show_corrections(pairs)
        except Exception as exc:
            print(f"[TextOverlay] human edit error: {exc}", flush=True)
            pairs = []
        if not pairs:
            api._native_text_overlay.hide()

    def _add_text_overlay_corrections(pairs: list[dict]):
        if not pairs:
            return
        try:
            with app.test_client() as client:
                response = client.post(
                    "/api/hotwords/add_corrections",
                    json={"corrections": pairs},
                )
                if response.status_code >= 400:
                    print("[TextOverlay] correction save failed", flush=True)
        except Exception as exc:
            print(f"[TextOverlay] correction save error: {exc}", flush=True)

    api._native_text_overlay = NativeTextOverlay(
        on_cancel=api.voice_prompt_cancel,
        on_confirm=api.voice_prompt_confirm,
        on_close=api.overlay_close,
        on_copy=_copy_from_text_overlay,
        on_human_edit=_save_text_overlay_edit,
        on_add_corrections=_add_text_overlay_corrections,
        is_recording=lambda: audio_capture.is_recording,
    )
    api._native_marquee = NativeMarqueeOverlay(ball_getter=lambda: api._native_ball)

    tray_service = [None]

    def _on_shown():
        if tray_service[0] is None:
            from onetalk.platform_win.tray import TrayService

            def show_main():
                if api._is_mini:
                    api.restore_from_mini()
                else:
                    window.show()

            # 调试后台（Full UI /demo）仅在该模板随构建打包时提供入口；
            # 公开构建移除 Full UI 后此项自动隐藏。
            full_ui_available = package_resource_path(
                "web", "templates", "index.html"
            ).exists()

            tray_service[0] = TrayService(
                package_resource_path("web", "static", "logo-corgi.png"),
                on_show=show_main,
                on_mini=api.shrink_to_mini,
                on_quit=lambda: api.quit_app(),
                on_open_debug=(lambda: api.open_in_browser("/demo"))
                if full_ui_available
                else None,
            )
            tray_service[0].start()

        try:
            api._native_voice_prompt.hide()
            api._native_text_overlay.hide()
            api._native_marquee.hide()
            api._native_ball.setup()
            print("[OneTalk] Windows overlays and mini ball ready", flush=True)
        except Exception as exc:
            print(f"[OneTalk] Windows UI initialization failed: {exc}", flush=True)

    def _on_loaded():
        resume_native_fault_logging()
        print("[OneTalk] Main WebView ready", flush=True)

    cleanup_lock = threading.Lock()

    def _do_full_cleanup():
        """Release native services and child windows on application exit."""
        with cleanup_lock:
            if getattr(api, "_cleanup_done", False):
                return

            def _stop_foreground_worker():
                foreground_stop.set()
                if foreground_thread.is_alive():
                    foreground_thread.join(timeout=1)

            def _cancel_recording():
                if api._recording_run is not None:
                    api.desktop_cancel_recording("quit")

            def _abort_sessions():
                from onetalk.web.backend import _abort_browser_sessions

                _abort_browser_sessions("quit", event_name="desktop_shutdown")

            def _stop_tray():
                if tray_service[0] is not None:
                    tray_service[0].stop()

            children = (
                api._native_voice_prompt,
                api._native_text_overlay,
                api._native_marquee,
                api._native_ball,
            )
            steps = [
                ("snap", api.stop_snap),
                ("foreground_worker", _stop_foreground_worker),
                ("recording", _cancel_recording),
                ("browser_sessions", _abort_sessions),
                ("power_monitor", power_monitor.stop),
                ("hotkey", hotkey.stop),
                ("audio", audio_capture.shutdown),
                ("tray", _stop_tray),
            ]
            steps.extend(
                (f"window_{index}", child.destroy)
                for index, child in enumerate(children)
                if child
            )
            errors = _run_cleanup_steps(steps)
            api._cleanup_errors = errors
            api._cleanup_done = not errors
            if errors:
                print(
                    f"[OneTalk] cleanup incomplete; retryable failures={len(errors)}",
                    flush=True,
                )
            else:
                print("[OneTalk] cleanup done")

    def _on_closing():
        """The title-bar X keeps the background input service running."""
        if not getattr(api, "_allow_quit", False):
            if api._native_ball and api._native_ball.ready:
                api.shrink_to_mini()
            else:
                window.hide()
            print("[OneTalk] main window hidden; background service remains active", flush=True)
            return False
        api._closing = True
        print("[OneTalk] app quitting, running cleanup...", flush=True)
        _do_full_cleanup()
        return True

    def _request_quit():
        if getattr(api, "_allow_quit", False):
            return
        api._allow_quit = True
        threading.Thread(target=window.destroy, name="OneTalkQuit", daemon=True).start()

    api._quit_app = _request_quit

    def _activate_from_second_instance():
        if api._is_mini:
            api.restore_from_mini()
        else:
            window.show()

    single_instance.start_activation_listener(
        _activate_from_second_instance,
        shutdown_callback=_request_quit,
    )

    window.events.closing += _on_closing
    window.events.shown += _on_shown
    window.events.loaded += _on_loaded
    webview.start()
    _do_full_cleanup()
    single_instance.close()

if __name__ == "__main__":
    main()
