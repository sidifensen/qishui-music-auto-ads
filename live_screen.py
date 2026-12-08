"""实时屏幕影像源

Windows 用 scrcpy 命名管道，macOS 用 FIFO，PyAV 解 H.264（约 30 FPS）；
失败时自动回退到 adb screencap（约 0.7 FPS）。

相比纯截图的三个好处：
  1. scrcpy 支持 --turn-screen-off，手机真正熄屏仍能推流；
  2. 帧率高 40 倍，点击响应从 1.5 秒降到 0.1 秒；
  3. 预览和脚本共用同一份帧流，不再互相抢带宽。
"""

import os
import tempfile
import uuid
import subprocess
import threading
import time
from pathlib import Path

import cv2
import numpy as np

from device_backend import find_scrcpy as _find_scrcpy

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
# 管道名带随机后缀：避免上一次会话残留的句柄导致 CreateNamedPipe 报 231
PIPE_BASE = "\\\\.\\pipe\\soda_helper_"
PIPE_NAME = PIPE_BASE + uuid.uuid4().hex[:12]


def _popen_flags():
    return {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}


def find_scrcpy():
    """兼容旧接口：实际查找逻辑统一放在 device_backend.find_scrcpy。"""
    found = _find_scrcpy()
    return Path(found) if found else None


class _PipeReader:
    """给 PyAV 当 file-like 对象，从命名管道持续读字节。"""

    def __init__(self, handle):
        self.handle = handle
        self.closed = False

    def read(self, n=-1):
        if self.closed:
            return b""
        if n is None or n < 0:
            n = 65536
        try:
            import win32file
            _hr, data = win32file.ReadFile(self.handle, max(int(n), 1))
            return data or b""
        except Exception:
            return b""

    def seek(self, *a, **k):
        return 0

    def tell(self):
        return 0

    def close(self):
        self.closed = True


class LiveScreen:
    """持续产出最新一帧画面，供脚本识别和界面预览共用。"""

    def __init__(self, adb, serial=None, screen_off=False, on_log=None,
                 max_fps=30, bit_rate="8M"):
        self.adb = adb
        self.serial = serial
        self.screen_off = screen_off
        self.max_fps = max_fps
        self.bit_rate = bit_rate
        self.on_log = on_log or (lambda s: None)
        self.scrcpy_path = find_scrcpy()

        self._lock = threading.Lock()
        self._frame = None
        self._seq = 0
        self._stop = threading.Event()
        self._thread = None
        self.mode = "idle"          # idle | scrcpy | screencap
        self.fps = 0.0
        self._fps_n = 0
        self._fps_t0 = time.time()
        self._proc = None
        self._reader = None

    # ---------- 对外接口 ----------
    def latest(self):
        """取最新一帧（BGR ndarray），没有则返回 None。"""
        with self._lock:
            return None if self._frame is None else self._frame.copy()

    def latest_seq(self):
        return self._seq

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()
        # 先打断 scrcpy / FIFO 的阻塞读，再等线程退出
        try:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
        except Exception:
            pass
        try:
            if self._reader is not None:
                self._reader.close()
        except Exception:
            pass
        if self._thread:
            self._thread.join(timeout=4)
            self._thread = None
        self._proc = None
        self._reader = None
        self.mode = "idle"

    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())

    # ---------- 内部 ----------
    def _log(self, msg):
        try:
            self.on_log(msg)
        except Exception:
            pass

    def _put(self, frame):
        with self._lock:
            self._frame = frame
            self._seq += 1
        self._fps_n += 1
        now = time.time()
        dt = now - self._fps_t0
        if dt >= 1.0:
            self.fps = self._fps_n / dt
            self._fps_t0 = now
            self._fps_n = 0

    def _run(self):
        while not self._stop.is_set():
            try:
                if self.scrcpy_path:
                    n = self._run_scrcpy()
                    if n == 0:
                        time.sleep(1.0)
                else:
                    self._log("未找到 scrcpy，改用截图模式")
                    self._run_screencap_loop()
            except Exception as e:
                self._log(f"影像源异常: {type(e).__name__}: {e}")
                time.sleep(1.0)
            if self._stop.is_set():
                break
            # scrcpy 退出时补几帧，避免界面黑屏
            try:
                self.mode = "screencap"
                for _ in range(3):
                    if self._stop.is_set():
                        break
                    f = self._capture_once()
                    if f is not None:
                        self._put(f)
                    time.sleep(0.2)
            except Exception:
                time.sleep(1.0)

    def _run_scrcpy(self):
        """跑一段 scrcpy 会话，把解出的帧存起来。返回帧数。"""
        if os.name != "nt":
            return self._run_scrcpy_posix()

        try:
            import win32pipe
        except ImportError:
            self._log("缺少 pywin32，无法用 scrcpy 管道")
            return 0

        # 清掉可能残留的 scrcpy，否则会抢设备、占管道
        if os.name == "nt":
            try:
                subprocess.run(["taskkill", "/F", "/IM", "scrcpy.exe"],
                               capture_output=True, timeout=5)
            except Exception:
                pass

        self.mode = "scrcpy"
        self._log("启动 scrcpy 实时流")

        # 每次会话用全新管道名，避免上一次的句柄残留导致 231
        pipe_name = PIPE_BASE + uuid.uuid4().hex[:12]

        try:
            pipe = win32pipe.CreateNamedPipe(
                pipe_name,
                win32pipe.PIPE_ACCESS_INBOUND,
                win32pipe.PIPE_TYPE_BYTE | win32pipe.PIPE_READMODE_BYTE | win32pipe.PIPE_WAIT,
                1, 1 << 22, 1 << 22, 0, None,
            )
        except Exception as e:
            self._log(f"创建管道失败: {e}")
            return 0

        cmd = [
            str(self.scrcpy_path),
            "--no-window",
            f"--record={pipe_name}",
            "--record-format=mkv",
            f"--max-fps={self.max_fps}",
            f"--video-bit-rate={self.bit_rate}",
            "--stay-awake",
        ]
        # 熄屏运行：手机屏幕真正关掉，但仍持续推流
        if self.screen_off:
            cmd += ["--turn-screen-off", "--no-power-on"]
        if self.serial:
            cmd[1:1] = ["-s", self.serial]

        proc = None
        frames = 0
        started = time.time()
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, **_popen_flags())
            self._proc = proc
            win32pipe.ConnectNamedPipe(pipe, None)

            import av
            reader = _PipeReader(pipe)
            box = av.open(reader, format="matroska", mode="r")
            for frame in box.decode(box.streams.video[0]):
                if self._stop.is_set():
                    break
                img = frame.to_ndarray(format="bgr24")
                self._put(img)
                frames += 1
                # 单次会话最长 4 分钟，防止句柄泄漏
                if time.time() - started > 240:
                    break
            try:
                box.close()
            except Exception:
                pass
        except Exception as e:
            self._log(f"scrcpy 会话出错: {type(e).__name__}: {e}")
        finally:
            try:
                if proc and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        proc.kill()
            except Exception:
                pass
            try:
                win32pipe.DisconnectNamedPipe(pipe)
            except Exception:
                pass
            try:
                pipe.close()
            except Exception:
                pass
        return frames

    def _run_scrcpy_posix(self):
        """macOS / Linux：用 FIFO 接 scrcpy 的 MKV 录制流，再用 PyAV 解码。

        scrcpy 在 Windows 上支持命名管道，在 macOS 上没有 Win32 管道，
        所以这里创建一个临时 FIFO，让 scrcpy 把 MKV 流写进去，PyAV 从
        另一端读取。效果和 Windows 命名管道完全一样。
        """
        import fcntl

        self.mode = "scrcpy"
        self._log("启动 scrcpy 实时流（FIFO）")

        fifo_path = os.path.join(
            tempfile.gettempdir(), f"soda_scrcpy_{uuid.uuid4().hex[:12]}.mkv")
        try:
            os.mkfifo(fifo_path, 0o600)
        except Exception as e:
            self._log(f"创建 FIFO 失败: {e}")
            return 0

        cmd = [
            str(self.scrcpy_path),
            "--no-window",
            f"--record={fifo_path}",
            "--record-format=mkv",
            f"--max-fps={self.max_fps}",
            f"--video-bit-rate={self.bit_rate}",
            "--stay-awake",
        ]
        if self.screen_off:
            cmd += ["--turn-screen-off", "--no-power-on"]
        if self.serial:
            cmd[1:1] = ["-s", self.serial]

        proc = None
        fd = None
        frames = 0
        started = time.time()
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            self._proc = proc
            # 先用非阻塞方式打开读端，避免 scrcpy 启动失败时永久卡住
            fd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
            flags = fcntl.fcntl(fd, fcntl.F_GETFL)
            fcntl.fcntl(fd, fcntl.F_SETFL, flags & ~os.O_NONBLOCK)
            reader = os.fdopen(fd, "rb", buffering=0)
            fd = None
            self._reader = reader

            import av
            box = av.open(reader, format="matroska", mode="r")
            for frame in box.decode(box.streams.video[0]):
                if self._stop.is_set():
                    break
                img = frame.to_ndarray(format="bgr24")
                self._put(img)
                frames += 1
                if time.time() - started > 240:
                    break
            try:
                box.close()
            except Exception:
                pass
            try:
                reader.close()
            except Exception:
                pass
        except Exception as e:
            self._log(f"scrcpy 会话出错: {type(e).__name__}: {e}")
        finally:
            try:
                if proc and proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        proc.kill()
            except Exception:
                pass
            if fd is not None:
                try:
                    os.close(fd)
                except Exception:
                    pass
            try:
                os.unlink(fifo_path)
            except Exception:
                pass
        return frames

    def _capture_once(self):
        """回退方案：adb screencap 抓一帧。"""
        serial = ["-s", self.serial] if self.serial else []
        tmp = "/data/local/tmp/_live_shot.png"
        try:
            r = subprocess.run(
                [self.adb] + serial + ["exec-out", "sh", "-c",
                                       f"screencap -p {tmp} && cat {tmp}"],
                capture_output=True, timeout=8,
            )
            if r.returncode != 0 or not r.stdout:
                return None
            data = r.stdout
            idx = data.find(b"\x89PNG\r\n\x1a\n")
            if idx < 0:
                data = data.replace(b"\r\n", b"\n")
                idx = data.find(b"\x89PNG\r\n\x1a\n")
            if idx < 0:
                return None
            return cv2.imdecode(np.frombuffer(data[idx:], np.uint8), cv2.IMREAD_COLOR)
        except Exception:
            return None

    def _run_screencap_loop(self):
        self.mode = "screencap"
        while not self._stop.is_set():
            f = self._capture_once()
            if f is not None:
                self._put(f)
            else:
                time.sleep(1.0)
