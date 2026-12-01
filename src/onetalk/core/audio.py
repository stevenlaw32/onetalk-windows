"""
native_audio.py — 原生音频采集模块
用 sounddevice 持续采集麦克风 PCM 数据（16kHz/16bit/mono）。
应用启动时打开设备常驻运行，按需录音。
"""

import threading
import collections
import queue
import time as _time
import numpy as np
# sounddevice 懒加载，避免 import 时 PortAudio 初始化点亮麦克风灯


class RingBuffer:
    """线程安全的环形缓冲区，支持回溯。

    存储 PCM int16 帧，每帧 = chunk_samples 个采样点。
    """

    def __init__(self, max_seconds=60, sample_rate=16000, chunk_samples=3200):
        self._sample_rate = sample_rate
        self._chunk_samples = chunk_samples
        max_chunks = (max_seconds * sample_rate) // chunk_samples
        self._buf = collections.deque(maxlen=max_chunks)
        self._lock = threading.Lock()

    def write(self, pcm_int16: bytes):
        """写入一帧 PCM bytes"""
        with self._lock:
            self._buf.append(pcm_int16)

    def read_last(self, seconds: float) -> bytes:
        """回溯读取最近 N 秒的 PCM 数据"""
        n_chunks = int((seconds * self._sample_rate) / self._chunk_samples)
        if n_chunks <= 0:
            return b""
        with self._lock:
            sliced = list(self._buf)[-n_chunks:] if n_chunks < len(self._buf) else list(self._buf)
        return b"".join(sliced)

    def clear(self):
        with self._lock:
            self._buf.clear()


class NativeAudioCapture:
    """
    用 sounddevice 持续采集麦克风 PCM。
    - start_device(): 打开麦克风，常驻采集写入 RingBuffer
    - begin_recording(): 标记录音开始，触发回调向 ASR 转发
    - stop_recording(): 标记停止
    """

    def __init__(self, sample_rate=16000, channels=1, chunk_ms=200):
        self.sample_rate = sample_rate
        self.channels = channels
        self.chunk_samples = int(sample_rate * chunk_ms / 1000)  # 200ms = 3200 samples
        self.ring_buffer = RingBuffer(
            max_seconds=60,
            sample_rate=sample_rate,
            chunk_samples=self.chunk_samples,
        )

        self._stream = None
        self._recording = False
        self._device_open = False
        self._callbacks = []  # list of fn(pcm_bytes)
        self._lock = threading.RLock()
        self._selected_device = None  # None = system default
        self._last_callback_time = 0.0   # 上次音频回调时间戳
        self._callback_count = 0         # 音频回调计数
        self._device_open_time = 0.0
        self._recording_generation = 0
        self._wake_recovery_pending = False
        self._dispatch_queue = queue.Queue(maxsize=64)
        self._dispatch_stop = threading.Event()
        self._dispatch_thread = threading.Thread(
            target=self._dispatch_loop,
            name="OneTalkAudioDispatch",
            daemon=True,
        )
        self._dispatch_thread.start()

    # ── 设备管理 ──

    def start_device(self, device=None, _retries=5, _delay_seq=(0.3, 0.5, 1.0, 1.5, 2.0)):
        """打开麦克风设备（不开始录音）。首次录音时懒加载。
        唤醒后 Core Audio 可能还未就绪，自动重试并重初始化 PortAudio。
        """
        import sounddevice as sd  # 懒加载：此时才初始化 PortAudio
        if self._stream is not None:
            self.close()

        self._selected_device = device
        self._callback_count = 0
        self._last_callback_time = 0.0

        for attempt in range(_retries):
            try:
                self._stream = sd.InputStream(
                    samplerate=self.sample_rate,
                    channels=self.channels,
                    dtype="int16",
                    blocksize=self.chunk_samples,
                    device=device,
                    callback=self._audio_callback,
                )
                self._stream.start()
                self._device_open = True
                self._device_open_time = _time.time()
                self._wake_recovery_pending = False
                if attempt > 0:
                    print(f"[NativeAudio] device opened after {attempt} retries: "
                          f"{device or 'default'}, sr={self.sample_rate}")
                else:
                    print(f"[NativeAudio] device opened: {device or 'default'}, "
                          f"sr={self.sample_rate}, chunk={self.chunk_samples}")
                return  # 成功，直接返回
            except Exception as e:
                delay = _delay_seq[min(attempt, len(_delay_seq) - 1)]
                print(f"[NativeAudio] !! open FAILED (attempt {attempt+1}/{_retries}): {e}", flush=True)
                if attempt < _retries - 1:
                    print(f"[NativeAudio] reinitializing PortAudio, retry in {delay}s...", flush=True)
                    # 重初始化 PortAudio —— 清除休眠导致的陈旧内部状态
                    try:
                        sd._terminate()
                        sd._initialize()
                        print(f"[NativeAudio] PortAudio reinitialized OK", flush=True)
                    except Exception as re_err:
                        print(f"[NativeAudio] PortAudio reinit error: {re_err}", flush=True)
                    _time.sleep(delay)
                else:
                    print(f"[NativeAudio] !! all {_retries} attempts FAILED, device NOT open", flush=True)
                    import traceback; traceback.print_exc()

        self._device_open = False

    def close(self):
        """关闭设备。应用退出时调用。"""
        with self._lock:
            self._recording = False
            self._recording_generation += 1
        self._close_stream()
        print("[NativeAudio] device closed")

    def _close_stream(self):
        if self._stream:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception:
                pass
            self._stream = None
        self._device_open = False
        self._device_open_time = 0.0
        # A newly opened device starts a new audio timeline. Retaining frames from
        # the closed stream would replay the previous utterance as lookback.
        self.ring_buffer.clear()

    def shutdown(self):
        """Close PortAudio and stop the non-realtime callback dispatcher."""
        self.close()
        self._dispatch_stop.set()
        try:
            self._dispatch_queue.put_nowait(None)
        except queue.Full:
            try:
                self._dispatch_queue.get_nowait()
            except queue.Empty:
                pass
            try:
                self._dispatch_queue.put_nowait(None)
            except queue.Full:
                pass
        if self._dispatch_thread.is_alive():
            self._dispatch_thread.join(timeout=2.0)

    # ── 录音控制 ──

    def begin_recording(self, lookback_ms=200):
        """开始录音。按需打开设备；可选回溯 lookback_ms 毫秒的音频。

        Returns: lookback PCM bytes (可立即发给 ASR)
        """
        if not self._device_open:
            print(f"[NativeAudio] device not open, opening...", flush=True)
            selected_device = self._selected_device
            self.start_device(selected_device)
            if not self._device_open and selected_device is not None:
                print("[NativeAudio] selected device unavailable, falling back to default", flush=True)
                self.start_device(None, _retries=2, _delay_seq=(0.2, 0.5))
        else:
            # 设备标记为 open，检查流是否还活着
            stream_ok = self._check_stream_health()
            if not stream_ok:
                print(f"[NativeAudio] !! stream unhealthy, reopening device", flush=True)
                self.start_device(self._selected_device)
        if not self._device_open:
            raise RuntimeError("microphone could not be opened")
        with self._lock:
            self._recording_generation += 1
            self._recording = True
        lookback = b""
        if lookback_ms > 0:
            lookback = self.ring_buffer.read_last(lookback_ms / 1000.0)
        print(f"[NativeAudio] recording started, lookback={len(lookback)} bytes, "
              f"device_open={self._device_open}, stream_active={self._stream and self._stream.active if self._stream else False}, "
              f"callback_count={self._callback_count}", flush=True)
        return lookback

    def stop_recording(self, drain_timeout=2.5):
        """Stop capture, deliver queued frames for this generation, then close."""
        with self._lock:
            generation = self._recording_generation
            self._recording = False

        # Stop PortAudio first so no callback can enqueue behind the barrier.
        if self._stream:
            try:
                self._stream.stop()
            except Exception:
                pass

        barrier = threading.Event()
        try:
            self._dispatch_queue.put((generation, None, barrier), timeout=drain_timeout)
            if not barrier.wait(timeout=drain_timeout):
                print("[NativeAudio] dispatch drain timed out", flush=True)
        except queue.Full:
            print("[NativeAudio] dispatch queue stayed full during stop", flush=True)

        with self._lock:
            if self._recording_generation == generation:
                self._recording_generation += 1
        self._close_stream()
        print("[NativeAudio] recording stopped + device closed")

    @property
    def is_recording(self):
        return self._recording

    @property
    def is_device_open(self):
        return self._device_open

    # ── 回调 ──

    def on_audio_frame(self, callback):
        """注册回调：录音期间每帧 PCM 到达时触发 callback(pcm_bytes)"""
        with self._lock:
            self._callbacks.append(callback)

    def remove_callback(self, callback):
        """移除回调"""
        with self._lock:
            try:
                self._callbacks.remove(callback)
            except ValueError:
                pass

    # ── 设备枚举 ──

    @staticmethod
    def list_devices():
        """枚举可用的输入设备。返回 [{id, name, is_default}]"""
        import sounddevice as sd
        devices = sd.query_devices()
        default_input = sd.default.device[0]
        result = []
        for i, d in enumerate(devices):
            if d["max_input_channels"] > 0:
                result.append({
                    "id": i,
                    "name": d["name"],
                    "is_default": i == default_input,
                })
        return result

    def select_device(self, device_id):
        """切换麦克风设备；空闲时延迟到下一次录音才打开。"""
        device_id = None if device_id in (None, "") else int(device_id)
        was_recording = self._recording
        if was_recording:
            self._recording = False
            self.start_device(device=device_id)
            with self._lock:
                self._recording_generation += 1
                self._recording = True
            return
        if self._device_open or self._stream is not None:
            self.close()
        self._selected_device = device_id

    @property
    def selected_device(self):
        return self._selected_device

    # ── 内部回调 ──

    def _check_stream_health(self):
        """检查音频流是否健康（有回调到达）"""
        if not self._stream:
            print(f"[NativeAudio] health: no stream object", flush=True)
            return False
        try:
            active = self._stream.active
            stopped = self._stream.stopped
            closed = self._stream.closed
            now = _time.time()
            elapsed = now - self._last_callback_time if self._last_callback_time > 0 else -1
            open_elapsed = now - self._device_open_time if self._device_open_time > 0 else -1
            print(f"[NativeAudio] health: active={active}, stopped={stopped}, closed={closed}, "
                  f"callback_count={self._callback_count}, last_cb={elapsed:.1f}s ago, "
                  f"open_for={open_elapsed:.1f}s", flush=True)
            if not active or stopped or closed:
                return False
            # 如果设备已打开超过 2 秒但没有任何回调，认为流已死
            if self._callback_count == 0:
                return 0 <= open_elapsed <= 2.0
            if elapsed > 2.0:
                print(f"[NativeAudio] !! stream stale: no callback for {elapsed:.1f}s", flush=True)
                return False
            return True
        except Exception as e:
            print(f"[NativeAudio] health check error: {e}", flush=True)
            return False

    def on_wake(self):
        """系统唤醒时调用：标记需要恢复，下次录音前会重建流"""
        print(f"[NativeAudio] on_wake: device_open={self._device_open}, recording={self._recording}, "
              f"callback_count={self._callback_count}", flush=True)
        self._wake_recovery_pending = True
        # 如果当前没在录音但设备打开着，主动关闭（PortAudio 流可能已死）
        if self._device_open and not self._recording:
            print(f"[NativeAudio] on_wake: closing idle device proactively", flush=True)
            self.close()

    def _audio_callback(self, indata, frames, time_info, status):
        """sounddevice 回调（在音频线程中执行）"""
        self._callback_count += 1
        self._last_callback_time = _time.time()
        if status:
            print(f"[NativeAudio] !! status flag: {status}", flush=True)

        pcm_bytes = indata.tobytes()

        # 始终写入环形缓冲区（用于回溯）
        self.ring_buffer.write(pcm_bytes)

        # PortAudio 实时线程只入队。网络、SocketIO 和 WebView 调用由 worker 执行。
        with self._lock:
            recording = self._recording
            generation = self._recording_generation
        if recording:
            item = (generation, pcm_bytes)
            try:
                self._dispatch_queue.put_nowait(item)
            except queue.Full:
                try:
                    self._dispatch_queue.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._dispatch_queue.put_nowait(item)
                except queue.Full:
                    pass

    def _dispatch_loop(self):
        while not self._dispatch_stop.is_set():
            try:
                item = self._dispatch_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                return
            if len(item) == 2:
                generation, pcm_bytes = item
                barrier = None
            else:
                generation, pcm_bytes, barrier = item
            with self._lock:
                current_generation = generation == self._recording_generation
                if not current_generation:
                    if barrier is not None:
                        barrier.set()
                    continue
                callbacks = tuple(self._callbacks)
            if barrier is not None:
                barrier.set()
                continue
            for callback in callbacks:
                try:
                    callback(pcm_bytes)
                except Exception as e:
                    print(f"[NativeAudio] callback error: {e}")
