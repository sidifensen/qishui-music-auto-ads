"""汽水音乐自动看广告工具的控制台后端。

通过本地网页查看和操作 qishui_music_auto_ads.py 的自动化流程：
  - 设备：扫描 / 连接 / 断开 / 截图预览
  - 脚本：启动 / 停止 / 暂停，参数热改
  - 统计：今日领取次数、连续运行时长、点击明细
  - 日志：SSE 实时推送

启动：python server.py
"""

import asyncio
import json
import os
import re
import signal
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime, date
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

import cv2
import numpy as np

from device_backend import (
    AndroidDevice,
    IOSDeviceService,
    clear_backend_cache,
    create_backend,
    find_adb,
    find_scrcpy,
    list_all_devices,
)

SCRIPT_DIR = Path(__file__).resolve().parent
TOOLS_DIR = SCRIPT_DIR / "tools" / "platform-tools"
STATS_FILE = SCRIPT_DIR / "stats.json"
DEBUG_DIR = SCRIPT_DIR / "debug_clicks"
LAST_ADDR_FILE = SCRIPT_DIR / "last_addr.txt"   # 记住上次连上的无线地址，避免写死在代码里
PLATFORM_FILE = SCRIPT_DIR / "platform.txt"     # 控制台选的平台：auto / android / ios
APP_PACKAGE = "com.luna.music"

ADB = find_adb()

app = FastAPI(title="汽水音乐自动看广告工具")


# ============================================================
# 平台选择
# ============================================================


def _read_platform_pref() -> str:
    try:
        value = PLATFORM_FILE.read_text(encoding="utf-8").strip().lower()
        if value in ("auto", "android", "ios"):
            return value
    except Exception:
        pass
    return os.environ.get("SODA_PLATFORM", "auto").lower()


_platform_pref = _read_platform_pref()


def get_backend(force_platform: str | None = None):
    """返回当前选中的设备后端。自动模式优先 Android，没安卓再找 iPhone。"""
    pref = force_platform or _platform_pref
    return create_backend(pref)


def current_platform() -> str:
    return get_backend().kind


def _ios_guard(feature: str):
    """Android 专用的接口在 iPhone 模式下返回友好提示。"""
    if current_platform() == "ios":
        return {"ok": False, "message": f"iPhone 模式不支持{feature}（Android 专用）"}
    return None

# ============================================================
# 设备
# ============================================================


def adb(*args, timeout=30):
    try:
        r = subprocess.run(
            [ADB, *args], capture_output=True, timeout=timeout
        )
        return r.returncode, r.stdout, r.stderr
    except FileNotFoundError:
        return -1, b"", "找不到 adb。macOS 可执行：brew install android-platform-tools".encode()
    except subprocess.TimeoutExpired:
        return -2, b"", b"adb command timeout"


def list_devices():
    """Android 设备列表（保留原来的返回签名）。"""
    return AndroidDevice().devices(), ""


def pick_device():
    return AndroidDevice().pick()


def _decode_png(raw: bytes):
    if not raw:
        return None
    magic = b"\x89PNG\r\n\x1a\n"
    for data in (raw, raw.replace(b"\r\n", b"\n")):
        i = data.find(magic)
        if i < 0:
            continue
        img = cv2.imdecode(np.frombuffer(data[i:], np.uint8), cv2.IMREAD_COLOR)
        if img is not None:
            return img
    return None


def grab_screen():
    """按当前平台截一张图，返回 BGR ndarray 或 None。"""
    try:
        return get_backend().screenshot()
    except Exception:
        return None


def device_snapshot():
    try:
        snap = get_backend().snapshot()
    except Exception as e:
        snap = {"connected": False, "devices": [], "error": str(e)}
    snap["platform"] = get_backend().kind
    snap["platform_pref"] = _platform_pref
    return snap


# ============================================================
# 统计
# ============================================================


class Stats:
    def __init__(self):
        self.lock = threading.Lock()
        self.today = date.today().isoformat()
        self.counts = {}          # 目标 -> 次数
        self.timeline = deque(maxlen=2000)   # [{t, target}]
        self.cycles = 0
        self.total_runtime = 0.0
        self._load()

    def _load(self):
        if not STATS_FILE.is_file():
            return
        try:
            data = json.loads(STATS_FILE.read_text("utf-8"))
            self.today = data.get("date", self.today)
            self.counts = data.get("counts", {})
            self.cycles = data.get("cycles", 0)
            self.total_runtime = data.get("runtime", 0.0)
        except Exception:
            pass

    def save(self):
        try:
            STATS_FILE.write_text(json.dumps({
                "date": self.today,
                "counts": self.counts,
                "cycles": self.cycles,
                "runtime": round(self.total_runtime, 1),
            }, ensure_ascii=False, indent=2), "utf-8")
        except Exception:
            pass

    def _roll(self):
        today = date.today().isoformat()
        if today != self.today:
            self.today = today
            self.counts = {}
            self.cycles = 0

    def hit(self, target):
        with self.lock:
            self._roll()
            self.counts[target] = self.counts.get(target, 0) + 1
            self.timeline.append({"t": time.time(), "target": target})
            if target == "领取奖励":
                self.cycles += 1
            self.save()

    def snapshot(self, session_seconds=None):
        """session_seconds 由 Runner 传入，Stats 自己不保存开始时间。"""
        with self.lock:
            self._roll()
            now = time.time()
            session = session_seconds if session_seconds else 0
            hour = {}  # {小时: 次数}，用于柱状图
            for e in self.timeline:
                h = datetime.fromtimestamp(e["t"]).strftime("%H")
                hour[h] = hour.get(h, 0) + 1
            return {
                "date": self.today,
                "counts": dict(self.counts),
                "total": sum(self.counts.values()),
                "cycles": self.cycles,
                "session_seconds": round(session),
                "total_runtime": round(self.total_runtime + session),
                "hourly": [{"h": f"{i:02d}", "n": hour.get(f"{i:02d}", 0)} for i in range(24)],
                "recent": [e for e in list(self.timeline)[-30:]][::-1],
            }


stats = Stats()


# ============================================================
# 脚本进程控制
# ============================================================

SCRIPT = SCRIPT_DIR / "qishui_music_auto_ads.py"

DEFAULT_CONFIG = {
    "TARGETS": ["领取奖励", "继续观看", "领取成功", "立即解锁", "明日畅听", "提前领"],
    "OCR_SCORE": 0.5,
    "POLL_INTERVAL": 0.5,
    "CLICK_COOLDOWN": 2.0,
    "MISS_LIMIT": 60,
    "FAST_CHECK": True,
    "FAST_INTERVAL": 0.25,
    "FULL_OCR_GAP": 2.0,
    "TIGHT_COUNTDOWN": 3,
    "TIGHT_INTERVAL": 0.05,
    "SUCCESS_MAX_REPEAT": 2,
    "BACK_FAIL_LIMIT": 2,
    "SAVE_CLICK_DEBUG": True,
    "FAST_GRAY": True,
    "EVENT_MODE": True,
    "BLOCK_NOTIFY": True,
    "SCREEN_OFF_RUN": False,
    "AUTO_ENTER_AD": True,      # 自动点开「免费听」入口，不用手动开广告
}


class Runner:
    """用子进程 + 环境变量覆盖配置的方式跑脚本。"""

    def __init__(self):
        self.proc = None
        self.lock = threading.Lock()
        self.logs = deque(maxlen=800)
        self.status = "idle"      # idle | running | paused | error
        self.config = dict(DEFAULT_CONFIG)
        self.started_at = None
        self.last_session = 0.0   # 上一次运行的时长
        self._paused = False
        self.latest_frame: bytes | None = None
        self.latest_frame_at = 0.0

    # ---- 日志 ----
    def push(self, text):
        ts = datetime.now().strftime("%H:%M:%S")
        self.logs.append({"t": ts, "msg": text})

    # ---- 进程 ----
    def start(self):
        with self.lock:
            if self.proc and self.proc.poll() is None:
                return False, "脚本已在运行"
            if not SCRIPT.is_file():
                return False, f"找不到脚本 {SCRIPT.name}"
            backend = get_backend()
            if backend.kind == "android":
                # 启动前自动准备设备：开勿扰 + 保持常亮 + 唤醒 + 打开 App
                dev = pick_device()
                if dev:
                    serial = dev["serial"]
                    if self.config.get("BLOCK_NOTIFY", True):
                        adb("-s", serial, "shell", "cmd", "notification", "set_dnd", "on")
                        _saved_dnd["on"] = True
                        self.push("已开启勿扰，通知不再遮挡屏幕")
                    adb("-s", serial, "shell", "settings", "put", "global",
                        "stay_on_while_plugged_in", "7")
                    adb("-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")
                    adb("-s", serial, "shell", "monkey", "-p", APP_PACKAGE,
                        "-c", "android.intent.category.LAUNCHER", "1")
                    self.push("已打开汽水音乐")
                    time.sleep(3.5)
            else:
                self.push("iPhone 模式：脚本会通过 CoreDevice 自动打开汽水音乐")
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            env["SODA_PLATFORM"] = backend.kind
            if getattr(backend, "serial", None):
                env["SODA_DEVICE"] = str(backend.serial)
            env["SODA_SERVER"] = "http://127.0.0.1:7788"
            env["SODA_CFG"] = json.dumps(self.config, ensure_ascii=False)
            self.proc = subprocess.Popen(
                [sys.executable, "-u", str(SCRIPT)],
                cwd=str(SCRIPT_DIR),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
            self.status = "running"
            self.started_at = time.time()
            self._paused = False
            threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()
            self.push("脚本已启动")
            return True, "已启动"

    NOISE = ("· OCR 无结果", "· 识别:", "· 未找到:", "· 跳过非目标区域",
             "调试截图", "OCR 原文", "归一化文本", "置信度", "点击坐标",
             "相对位置", "允许 ROI", "候选数量", "目标关键字", "=====", ">>> 点击",
             "快速通道连点已达上限", "等待中…", "已点（第", "立即继续",
             "倒计时归零窗口", "长时间未命中", "已打开汽水音乐", "启动（OCR")

    def _pump(self, proc):
        for line in proc.stdout:
            line = line.rstrip("\n")
            if not line:
                continue
            if line.startswith("@@EVENT@@"):
                self._parse(line)
                continue
            if any(n in line for n in self.NOISE):
                continue
            self.push(line)
        code = proc.wait()
        with self.lock:
            if self.status != "paused":
                self.status = "idle"
            if code not in (0, None):
                self.push(f"脚本退出，返回码 {code}")

    def _parse(self, line):
        """解析结构化事件行，喂给统计。"""
        try:
            ev = json.loads(line[len("@@EVENT@@"):])
        except Exception:
            return
        if ev.get("type") == "click" and ev.get("target"):
            stats.hit(ev["target"])

    def stop(self):
        with self.lock:
            if not (self.proc and self.proc.poll() is None):
                self.status = "idle"
                return False, "脚本没有在运行"
            if self.started_at:
                elapsed = time.time() - self.started_at
                self.last_session = elapsed
                stats.total_runtime += elapsed
                stats.save()
                self.started_at = None
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None
            self.status = "idle"
            if _saved_dnd["on"]:
                dev = pick_device()
                if dev:
                    adb("-s", dev["serial"], "shell", "cmd", "notification", "set_dnd", "off")
                _saved_dnd["on"] = False
                self.push("已关闭勿扰")
            self.push("脚本已停止")
            return True, "已停止"

    def toggle_pause(self):
        """暂停 = SIGSTOP / 恢复 = SIGCONT（Windows 走 psutil 不可用时退化为停止）。"""
        with self.lock:
            if not (self.proc and self.proc.poll() is None):
                return False, "脚本没有在运行"
            pid = self.proc.pid
        if self.status == "running":
            if not _suspend(pid):
                return False, "当前平台不支持暂停"
            self.status = "paused"
            self.push("已暂停")
            return True, "已暂停"
        else:
            _resume(pid)
            self.status = "running"
            self.push("已恢复")
            return True, "已恢复"

    def state(self):
        running = bool(self.proc and self.proc.poll() is None)
        if not running and self.status != "idle":
            self.status = "idle"
        session = (time.time() - self.started_at) if (running and self.started_at) else 0
        return {
            "status": self.status,
            "label": {"idle": "空闲", "running": "运行中",
                      "paused": "已暂停"}.get(self.status, self.status),
            "running": running,
            "pid": self.proc.pid if running else None,
            "session_seconds": round(session),
            "last_session": round(self.last_session),
            "config": self.config,
        }


_NT_DLL = None


def _suspend(pid):
    if os.name != "nt":
        try:
            os.kill(pid, signal.SIGSTOP)
            return True
        except Exception:
            return False
    global _NT_DLL
    try:
        import ctypes
        from ctypes import wintypes
        _NT_DLL = ctypes.WinDLL("ntdll.dll")
        handle = ctypes.windll.kernel32.OpenProcess(0x0800, False, pid)
        if not handle:
            return False
        _NT_DLL.NtSuspendProcess(handle)
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    except Exception:
        return False


def _resume(pid):
    if os.name != "nt":
        try:
            os.kill(pid, signal.SIGCONT)
            return True
        except Exception:
            return False
    try:
        import ctypes
        _NT_DLL = ctypes.WinDLL("ntdll.dll")
        handle = ctypes.windll.kernel32.OpenProcess(0x0800, False, pid)
        if not handle:
            return False
        _NT_DLL.NtResumeProcess(handle)
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    except Exception:
        return False


runner = Runner()


# ============================================================
# API
# ============================================================


@app.get("/")
def index():
    return FileResponse(
        SCRIPT_DIR / "ui" / "index.html",
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/favicon.ico")
def favicon():
    f = SCRIPT_DIR / "ui" / "favicon.ico"
    if not f.is_file():
        raise HTTPException(404)
    return FileResponse(f, media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/api/status")
def api_status():
    runner_state = runner.state()
    return {
        "device": device_snapshot(),
        "runner": runner_state,
        "stats": stats.snapshot(runner_state["session_seconds"]),
        "adb": ADB,
        "platform": current_platform(),
        "platform_pref": _platform_pref,
        "platforms": list_all_devices(),
    }


class PlatformBody(BaseModel):
    platform: str = "auto"       # auto | android | ios


@app.post("/api/platform")
def api_platform(body: PlatformBody):
    """切换控制台要操作的目标平台。"""
    global _platform_pref
    value = (body.platform or "auto").lower()
    if value not in ("auto", "android", "ios"):
        return {"ok": False, "message": "platform 只能是 auto / android / ios"}
    _platform_pref = value
    clear_backend_cache()
    try:
        PLATFORM_FILE.write_text(value + "\n", encoding="utf-8")
    except Exception:
        pass
    return {
        "ok": True,
        "platform_pref": value,
        "platform": current_platform(),
        "device": device_snapshot(),
        "platforms": list_all_devices(),
        "message": {"auto": "自动检测", "android": "安卓模式", "ios": "iPhone 模式"}[value],
    }


@app.get("/api/screen.jpg")
def api_screen():
    # iOS 的 CoreDevice 隧道同一时间只能被一个进程占用。脚本运行时如果
    # 网页预览也去截图，会把脚本的截图通道挤掉，出现连续「截图失败」。
    if current_platform() == "ios" and runner.state().get("running"):
        frame = runner.latest_frame
        if frame:
            return Response(frame, media_type="image/jpeg",
                            headers={"Cache-Control": "no-store"})
        raise HTTPException(503, "脚本正在启动，稍等预览画面")
    img = grab_screen()
    if img is None:
        raise HTTPException(503, "截图失败，检查设备连接")
    h, w = img.shape[:2]
    if w > 480:
        img = cv2.resize(img, (480, int(480 * h / w)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 82])
    if not ok:
        raise HTTPException(500, "编码失败")
    return Response(buf.tobytes(), media_type="image/jpeg", headers={"Cache-Control": "no-store"})


@app.post("/api/script/frame")
async def api_script_frame(request: Request):
    """脚本子进程推送最新画面，避免网页预览和脚本抢 iPhone 的 CoreDevice 隧道。"""
    data = await request.body()
    if data[:2] != b"\xff\xd8":
        return {"ok": False, "message": "不是 JPEG"}
    with runner.lock:
        runner.latest_frame = data
        runner.latest_frame_at = time.time()
    return {"ok": True}


class ConnectBody(BaseModel):
    host: str


class AdbCmdBody(BaseModel):
    cmd: str = ""          # restart | reconnect | authorize


@app.post("/api/adb/auto-connect")
def api_auto_connect():
    """一键连上手机。

    顺序很重要：先温和地试，不行才动 adb server。
    因为 vivo 等机型上 adb kill-server 会让手机端无线调试失效，
    反而要重新开一次「无线调试」才能连上。

    关键点：unauthorized 说明 TCP 已经通了，手机正在等用户点「允许」，
    这时立刻返回 needs_auth，前端才好提示用户去看手机屏幕。
    """
    clear_backend_cache()
    backend = get_backend()
    if backend.kind == "ios":
        devices = backend.devices()
        if devices:
            return {
                "ok": True,
                "device": devices[0],
                "devices": devices,
                "steps": ["通过 usbmuxd 检测到 iPhone"],
                "message": f"iPhone 已连接：{devices[0]['serial']}",
            }
        return {
            "ok": False,
            "devices": [],
            "steps": ["未检测到 iPhone"],
            "message": "未检测到 iPhone。请用数据线连接、信任此电脑，"
                       "并在 iPhone 设置 → 隐私与安全性 → 开发者模式 中打开开发者模式。",
        }

    steps = []

    def note(msg):
        steps.append(msg)

    def find_ready():
        devices, _ = list_devices()
        for d in devices:
            if d["state"] == "device":
                return d
        return None

    def find_unauth():
        """原始 devices 输出里找 unauthorized —— list_devices 会把它过滤掉。"""
        rc, out, _ = adb("devices")
        for line in out.decode("utf-8", "replace").splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 2 and parts[1] == "unauthorized":
                return parts[0]
        return ""

    def remember_addr(addr):
        """记住这次连上的地址，下次「一键连接」优先试它。"""
        try:
            if ":" in addr and not addr.startswith("adb-"):
                LAST_ADDR_FILE.write_text(addr + "\n", encoding="utf-8")
        except Exception:
            pass

    def try_connect(addr):
        rc, out, err = adb("connect", addr, timeout=12)
        raw = (out + err).decode("utf-8", "replace")
        note(f"  {addr} → {raw.strip() or '无输出'}")
        # 握手要时间，多等几拍
        for _ in range(4):
            time.sleep(0.8)
            d = find_ready()
            if d:
                remember_addr(d["serial"])
                return d, ""
            u = find_unauth()
            if u:
                return None, u
        return None, ""

    # ---- 1. 已经连上就直接用 ----
    d = find_ready()
    if d:
        note(f"设备已连接：{d['serial']}")
        return {"ok": True, "device": d, "devices": list_devices()[0],
                "steps": steps, "message": "设备已连接"}

    # ---- 2. 不重启 adb，先试已知地址 ----
    note("尝试连接已知地址")
    # 上次连过的地址记在本地文件里，不写死在代码里（避免把内网地址带进仓库）
    known = []
    try:
        if LAST_ADDR_FILE.is_file():
            for ln in LAST_ADDR_FILE.read_text(encoding="utf-8").splitlines():
                ln = ln.strip()
                if ln and ":" in ln:
                    known.append(ln)
    except Exception:
        pass

    # 再从 adb 当前的连接记录里补
    rc, out, _ = adb("devices", "-l")
    for line in out.decode("utf-8", "replace").splitlines()[1:]:
        parts = line.split()
        if parts and ":" in parts[0]:
            if parts[0] not in known:
                known.append(parts[0])

    for addr in known:
        note(f"连接 {addr}")
        d, unauth = try_connect(addr)
        if d:
            note("连接成功")
            return {"ok": True, "device": d, "devices": list_devices()[0],
                    "steps": steps, "message": f"已连接 {d['serial']}"}
        if unauth:
            note("TCP 已通，但手机还没点「允许」")
            return {"ok": False, "needs_auth": True, "serial": unauth,
                    "steps": steps, "devices": list_devices()[0],
                    "message": "已连上手机，请在手机屏幕上点「允许 USB 调试」"}

    # ---- 3. mDNS 发现 ----
    note("扫描局域网无线调试服务")
    targets = []
    rc, out, _ = adb("mdns", "services", timeout=10)
    for line in out.decode("utf-8", "replace").splitlines():
        if "_adb-tls-connect" in line or "_adb._tcp" in line:
            parts = line.split()
            if parts and ":" in parts[-1]:
                addr = parts[-1]
                if addr not in targets and addr not in known:
                    targets.append(addr)
    if targets:
        note(f"发现 {len(targets)} 个服务")

    for addr in targets:
        note(f"连接 {addr}")
        d, unauth = try_connect(addr)
        if d:
            note("连接成功")
            return {"ok": True, "device": d, "devices": list_devices()[0],
                    "steps": steps, "message": f"已连接 {d['serial']}"}
        if unauth:
            note("TCP 已通，但手机还没点「允许」")
            return {"ok": False, "needs_auth": True, "serial": unauth,
                    "steps": steps, "devices": list_devices()[0],
                    "message": "已连上手机，请在手机屏幕上点「允许 USB 调试」"}

    # ---- 4. 最后才重启 adb（有副作用，放最后）----
    note("以上都失败，重启 adb 再试一次")
    adb("kill-server", timeout=10)
    time.sleep(1.5)
    adb("start-server", timeout=15)
    time.sleep(3)

    d = find_ready()
    if d:
        return {"ok": True, "device": d, "devices": list_devices()[0],
                "steps": steps, "message": "设备已连接"}

    # mDNS 再扫一次
    rc, out, _ = adb("mdns", "services", timeout=10)
    for line in out.decode("utf-8", "replace").splitlines():
        if "_adb-tls-connect" in line or "_adb._tcp" in line:
            parts = line.split()
            if parts and ":" in parts[-1]:
                d, unauth = try_connect(parts[-1])
                if d:
                    steps.append("adb 重启后连接成功")
                    return {"ok": True, "device": d, "devices": list_devices()[0],
                            "steps": steps, "message": f"已连接 {d['serial']}"}
                if unauth:
                    steps.append("adb 重启后 TCP 已通，等待手机授权")
                    return {"ok": False, "needs_auth": True, "serial": unauth,
                            "steps": steps, "devices": list_devices()[0],
                            "message": "已连上手机，请在手机屏幕上点「允许 USB 调试」"}

    # ---- 结论 ----
    devices, _ = list_devices()
    unauth = [x for x in devices if x["state"] == "unauthorized"]
    if unauth:
        note("设备已连上但未授权")
        return {"ok": False, "devices": devices, "steps": steps,
                "needs_auth": True,
                "message": "请在手机屏幕上点「允许调试」"}
    return {"ok": False, "devices": devices, "steps": steps,
            "message": "没找到设备。请确认：手机已开无线调试、与电脑同一 WiFi"}



class PairBody(BaseModel):
    host: str            # 配对用的 IP:端口（手机「使用配对码配对设备」页面显示）
    code: str            # 六位配对码


@app.post("/api/adb/pair")
def api_adb_pair(body: PairBody):
    """无线调试配对。

    Android 11+ 的无线调试必须先配对才能连接：
      手机 → 开发者选项 → 无线调试 → 使用配对码配对设备
      拿到 IP:端口 和 六位配对码，填到界面里。
    配对成功后再用主页面显示的端口 connect。
    """
    if (guard := _ios_guard("无线调试配对")):
        return guard
    host = body.host.strip()
    code = body.code.strip()
    if not host or not code:
        return {"ok": False, "message": "请填写配对地址和配对码"}

    # adb pair 是交互式命令，需要把配对码喂给 stdin
    try:
        r = subprocess.run(
            [ADB, "pair", host, code],
            capture_output=True, text=True, timeout=30,
        )
        out = (r.stdout or "") + (r.stderr or "")
        out = out.strip()
    except subprocess.TimeoutExpired:
        return {"ok": False, "message": "配对超时，检查地址和配对码"}
    except Exception as e:
        return {"ok": False, "message": f"配对出错: {e}"}

    ok = "Successfully paired" in out
    if not ok and "error" in out.lower():
        return {"ok": False, "message": out}

    # 配对成功后，试着用常见端口连一次
    ip = host.split(":")[0]
    connected = False
    for port in ("5555",):
        rc, o, e = adb("connect", f"{ip}:{port}", timeout=15)
        msg = ((o or b"") + (e or b"")).decode("utf-8", "replace")
        if "connected" in msg:
            connected = True
            break

    devices, _ = list_devices()
    return {
        "ok": ok,
        "message": out or ("配对成功" if ok else "配对失败"),
        "auto_connected": connected,
        "devices": devices,
    }


@app.post("/api/adb/restart")
def api_adb_restart():
    """重启 adb server。设备显示 offline 或连不上时用。"""
    if (guard := _ios_guard("重启 adb")):
        return guard
    adb("kill-server", timeout=10)
    time.sleep(1.5)
    adb("start-server", timeout=15)
    time.sleep(2)
    devices, _ = list_devices()
    return {"ok": True, "devices": devices,
            "message": f"adb 已重启，当前 {len(devices)} 台设备"}


@app.post("/api/adb/reconnect")
def api_adb_reconnect():
    """断开所有连接后重新扫描，并把 mDNS 和服务端的无线连接都试一遍。"""
    if (guard := _ios_guard("重新扫描 adb")):
        return guard
    adb("disconnect", timeout=10) if False else None
    # 断开所有无线连接
    rc, out, _ = adb("devices", "-l")
    for line in out.decode("utf-8", "replace").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 1 and ":" in parts[0]:
            adb("disconnect", parts[0], timeout=8)

    adb("kill-server", timeout=10)
    time.sleep(1.5)
    adb("start-server", timeout=15)
    time.sleep(3)

    devices, _ = list_devices()
    return {"ok": True, "devices": devices,
            "message": f"已重新扫描，当前 {len(devices)} 台设备"}


@app.post("/api/adb/revoke-tip")
def api_adb_revoke_tip():
    """返回「如何重新授权」的说明文本，供界面展示。"""
    if (guard := _ios_guard("adb 授权")):
        return guard
    return {
        "ok": True,
        "steps": [
            "1. 先看手机屏幕，是否弹出「是否允许 USB 调试」",
            "2. 弹了：勾选「一直允许使用这台计算机进行调试」，点「允许」",
            "3. 没弹窗：点下面「让手机重新弹授权框」，等手机屏幕再弹一次",
            "4. 还是没弹：开发者选项 → 点「撤销 USB 调试授权」，再点上面的按钮",
            "5. 无线调试下无效：关掉「无线调试」重开一次，拿到新的端口再连",
            "6. 最后回到本页点「一键连接」",
        ],
    }


@app.post("/api/adb/reauth")
def api_adb_reauth():
    """让手机重新弹「允许 USB 调试」授权框。

    不弹窗的根因：手机 adb_keys 里已经存着这台电脑的公钥，adbd 认为
    授权状态已知，就不再弹框，而是直接用旧 key 握手 —— 一旦本地
    adbkey 被换过（重装 SDK / 别的版本 adb 生成过新 key），握手就对不上，
    表现成 unauthorized 但手机一声不响。

    做法：备份并换掉本地 adbkey → 重启 adb server → 重新 connect。
    手机看到一个陌生公钥，就会弹出授权框。
    """
    if (guard := _ios_guard("adb 重新授权")):
        return guard
    key = Path.home() / ".android" / "adbkey"
    pub = Path.home() / ".android" / "adbkey.pub"
    steps = []

    try:
        adb("kill-server", timeout=10)
        time.sleep(1.0)

        # 备份旧 key，方便回滚
        if key.is_file():
            bak = key.with_suffix(".key.bak")
            shutil.copy2(key, bak)
            steps.append(f"已备份旧 adbkey → {bak.name}")
            key.unlink()
            pub.unlink(missing_ok=True)
            steps.append("已移除旧 adbkey，下次连接会用新 key")

        adb("start-server", timeout=15)      # 这一步会生成新的 adbkey
        time.sleep(2.5)

        # 重新连现在手上的无线地址
        targets = []
        rc, out, _ = adb("mdns", "services", timeout=10)
        for line in out.decode("utf-8", "replace").splitlines():
            if "_adb._tcp" in line or "_adb-tls-connect" in line:
                parts = line.split()
                if parts and ":" in parts[-1]:
                    targets.append(parts[-1])

        for addr in targets[:3]:
            rc, o, e = adb("connect", addr, timeout=12)
            steps.append(f"重连 {addr}：{(o + e).decode('utf-8', 'replace').strip()}")

    except Exception as e:
        return {"ok": False, "steps": steps, "message": f"操作出错：{e}"}

    time.sleep(1.5)
    rc, out, _ = adb("devices")
    raw = out.decode("utf-8", "replace")
    if "unauthorized" in raw:
        return {"ok": True, "steps": steps,
                "message": "新密钥已发到手机，请立刻看手机屏幕点「允许」"}
    if re.search(r"\sdevice\s*$", raw, re.M):
        return {"ok": True, "steps": steps, "message": "已经连上，无需再授权"}

    return {"ok": False, "steps": steps,
            "message": "换 key 后仍没连上，试试关掉手机的「无线调试」再打开"} 



@app.post("/api/connect")
def api_connect(body: ConnectBody):
    if (guard := _ios_guard("手动 adb 连接")):
        return guard
    host = body.host.strip()
    if not host:
        return {"ok": False, "message": "请填写 IP:端口"}
    rc, out, err = adb("connect", host, timeout=15)
    msg = (out + err).decode("utf-8", "replace").strip()

    # adb connect 的返回不总是可靠，以 devices 列表为准
    time.sleep(1)
    devices, _ = list_devices()
    state = ""
    for d in devices:
        if d["serial"] == host or host in d["serial"]:
            state = d["state"]
            break

    if state == "device":
        try:
            LAST_ADDR_FILE.write_text(host + "\n", encoding="utf-8")
        except Exception:
            pass
        return {"ok": True, "message": f"已连接 {host}", "state": state}
    if state == "unauthorized":
        return {"ok": False, "state": state,
                "message": "已连上但未授权，请在手机上点「允许」后重试"}
    if state == "offline":
        return {"ok": False, "state": state,
                "message": "连接已建立但设备离线，试试「重启 adb」"}
    return {"ok": False, "message": msg or "连接失败，检查 IP 和端口",
            "state": state}


@app.post("/api/disconnect")
def api_disconnect():
    if (guard := _ios_guard("断开 adb")):
        return guard
    rc, out, err = adb("disconnect", timeout=15)
    return {"ok": True, "message": (out + err).decode("utf-8", "replace").strip()}


@app.post("/api/device/launch-app")
def api_launch_app():
    backend = get_backend()
    if not backend.connected:
        raise HTTPException(503, "没有可用设备")
    backend.launch_app()
    return {"ok": True}


@app.post("/api/device/wake")
def api_wake():
    backend = get_backend()
    if not backend.connected:
        raise HTTPException(503, "没有可用设备")
    backend.wake()
    return {"ok": True}


# ---------------- 假熄屏（屏幕黑掉，系统照常在跑）----------------
# vivo 上 svc display off / cmd power set-display-state 都不生效，
# 唯一稳的方式是 scrcpy 的 --turn-screen-off：它把显示关掉但保持
# 系统 Awake，触摸坐标依然有效，脚本能继续点。
# 代价是必须让 scrcpy 常驻，它一退出屏幕就自动亮回去。
_scrcpy_proc = {"proc": None, "serial": ""}


def _scrcpy_exe():
    return find_scrcpy() or ""


def _kill_scrcpy():
    """只杀我们自己起的那个，别误伤用户手动开的 scrcpy。"""
    proc = _scrcpy_proc["proc"]
    if proc and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    _scrcpy_proc["proc"] = None


@app.post("/api/device/screen-off")
def api_screen_off():
    """假熄屏：屏幕黑掉，但系统保持 Awake，脚本照常跑。

    用 scrcpy --turn-screen-off 实现，并且不传 --stay-awake
    （那个参数反而会让屏幕一直亮着）。scrcpy 需要常驻，退出屏幕就亮。
    """
    if (guard := _ios_guard("熄屏运行")):
        return guard
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    serial = dev["serial"]

    exe = _scrcpy_exe()
    if not exe:
        return {"ok": False, "screen_off": False,
                "message": "没找到 scrcpy。macOS 可执行：brew install scrcpy"}

    # 亮度先归位，别把用户原始亮度弄丢
    if _saved_brightness["value"] is not None:
        set_brightness(serial, _saved_brightness["value"])
        _saved_brightness["value"] = None

    # 启动（或复用）常驻 scrcpy，让它把屏幕关掉
    def _spawn():
        # 必须让 scrcpy 真的建起视频流（--record），否则它判定
        # 「video disabled」，--turn-screen-off 直接被跳过，屏幕不会变黑。
        rec = str(SCRIPT_DIR / "_screen_off.mkv")
        return subprocess.Popen(
            [exe, "--serial", serial,
             "--no-window",
             "--record=" + rec,
             "--record-format=mkv",
             "--max-fps=5",                 # 只维持流，不抢脚本性能
             "--video-bit-rate=1M",
             "--turn-screen-off",           # 背光压到近 0，屏幕看起来黑掉
             "--no-audio"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )

    proc = _scrcpy_proc["proc"]
    already = proc and proc.poll() is None and _scrcpy_proc["serial"] == serial
    if not already:
        _kill_scrcpy()
        try:
            _scrcpy_proc["proc"] = _spawn()
            _scrcpy_proc["serial"] = serial
        except Exception as e:
            return {"ok": False, "screen_off": False,
                    "message": u"启动 scrcpy 失败：" + str(e)}

    got = False
    for attempt in range(2):
        for _ in range(16):
            time.sleep(1.0)
            cur = _scrcpy_proc["proc"]
            if cur is not None and cur.poll() is not None:
                break                       # 进程已退出，别再傻等
            if display_is_off(serial)["off"]:
                got = True
                break
        if got:
            break
        # 第一次没成功：重启一次再等（首次握手偶尔失败）
        if attempt == 0:
            _kill_scrcpy()
            time.sleep(1.5)
            try:
                _scrcpy_proc["proc"] = _spawn()
                _scrcpy_proc["serial"] = serial
            except Exception:
                break

    runner.config["SCREEN_OFF_RUN"] = True

    # 熄屏是渐进的（背光要拉下来），返回前再确认一次真实值
    st = display_is_off(serial)
    if not st["off"]:
        for _ in range(10):
            time.sleep(0.6)
            st = display_is_off(serial)
            if st["off"]:
                break

    ok = st["off"]
    msg = u"屏幕已关闭，系统仍在运行" if ok else u"熄屏未生效，请再点一次"
    return {"ok": ok, "screen_off": ok, "message": msg, **st}


@app.post("/api/device/screen-on")
def api_screen_on():
    """点亮屏幕：停掉 scrcpy，屏幕自己就亮回来；再补一次 WAKEUP 兜底。"""
    if (guard := _ios_guard("熄屏运行")):
        return guard
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    serial = dev["serial"]

    runner.config["SCREEN_OFF_RUN"] = False
    _kill_scrcpy()          # scrcpy 一退，--turn-screen-off 的效果就撤销，屏自动亮
    time.sleep(1.2)

    adb("-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP")

    # 背光是慢慢拉回来的，等它真的亮到位再返回，
    # 否则前端会看到 0.005 这种中间值，以为还没亮。
    st = display_is_off(serial)
    for _ in range(16):
        if st.get("brightness", 0) >= 0.1:
            break
        time.sleep(0.6)
        st = display_is_off(serial)

    return {"ok": True, "screen_off": st["off"], "message": u"屏幕已点亮", **st}


_saved_brightness = {"value": None}   # 调暗前记住的原始亮度
_saved_dnd = {"on": False}            # 是否由我们打开的勿扰模式

# 实测背光曲线（vivo V2309A）：
#   settings=0   → 0.00216   ← 真正最暗
#   settings=1   → 0.00216
#   settings=16  → 0.0124
#   settings=255 → 0.3453
# 注意：0 就是最低，不要跳过它。之前误判成"0 反而更亮"是被自动亮度干扰的脏数据。
BRIGHT_MIN = 0
BRIGHT_MAX = 255


def pct_to_level(pct):
    """界面百分比 0~100 → 实测可达的 settings 值。"""
    pct = max(0, min(100, int(pct)))
    return round(BRIGHT_MIN + (BRIGHT_MAX - BRIGHT_MIN) * pct / 100.0)


def level_to_pct(value):
    """settings 值 → 界面百分比，用于同步滑块。"""
    if value is None:
        return 50
    value = max(BRIGHT_MIN, min(BRIGHT_MAX, value))
    return round((value - BRIGHT_MIN) * 100.0 / (BRIGHT_MAX - BRIGHT_MIN))


def get_brightness(serial):
    rc, out, _ = adb("-s", serial, "shell", "settings", "get", "system", "screen_brightness")
    try:
        return int(out.decode("utf-8", "replace").strip())
    except Exception:
        return None


def set_brightness(serial, level):
    """设亮度，并绕过系统调整时的迟滞。

    实测发现两类干扰：
    1. 自动亮度 / 护眼防疲劳(anti_fatigue_brightness) 会在几秒内改写设定；
    2. 从高往低直接设 0 时，系统会把背光卡在前一档（迟滞），
       必须"先降到低位、再设目标值"才真正落到底。

    所以这里统一走：关自动 → 关护眼 → 若目标很暗则先设一个中间低值 → 再设目标。
    """
    lv = max(0, min(255, int(level)))
    adb("-s", serial, "shell", "settings", "put", "system",
        "screen_brightness_mode", "0")
    adb("-s", serial, "shell", "settings", "put", "system",
        "anti_fatigue_brightness", "0")
    if lv <= 30:
        # 先跳到低位打破迟滞，再落目标
        adb("-s", serial, "shell", "settings", "put", "system",
            "screen_brightness", "5")
        time.sleep(0.12)
    adb("-s", serial, "shell", "settings", "put", "system",
        "screen_brightness", str(lv))
    time.sleep(0.12)
    adb("-s", serial, "shell", "settings", "put", "system",
        "screen_brightness", str(lv))


def display_is_off(serial):
    """真实判断屏幕现在是不是「黑掉但系统还在跑」。

    vivo 上 scrcpy --turn-screen-off 的做法是把背光压到接近 0，
    Display State 仍是 ON —— 所以不能拿 mScreenState 当判据，
    要看 dumpsys display 里的 Display Brightness 实际值。

    判定：
      - 亮度 <= 0.02  → 视为已熄屏（黑掉）
      - mWakefulness 仍是 Awake → 系统没睡，脚本能继续跑
    """
    rc, out, _ = adb("-s", serial, "shell", "dumpsys", "display")
    txt = out.decode("utf-8", "replace")

    # 注意：dumpsys display 里会同时出现多个 Display Brightness
    # （前一个是设备面板值，熄屏后仍保持原值；后面才是实际生效值），
    # 必须取最后一个，取第一个永远是亮的，判断会全错。
    vals = re.findall(r"Display Brightness=([0-9.eE+-]+)", txt)
    bright = -1.0
    if vals:
        try:
            bright = float(vals[-1])
        except ValueError:
            bright = -1.0

    ms = re.search(r"Display State=(\w+)", txt)
    state = ms.group(1) if ms else ""

    rc2, out2, _ = adb("-s", serial, "shell", "dumpsys", "power")
    mw = re.search(r"mWakefulness=(\w+)", out2.decode("utf-8", "replace"))
    wake = mw.group(1) if mw else ""

    return {
        "off": bright >= 0 and bright <= 0.02,
        "brightness": bright,
        "screen_state": state,
        "awake": wake == "Awake",
        "wakefulness": wake,
    }


@app.get("/api/device/screen")
def api_screen_state():
    """给前端同步熄屏按钮的真实状态（刷新页面后也能对上）。"""
    if current_platform() == "ios":
        return {"ok": True, "screen_off": False}
    dev = pick_device()
    if not dev:
        return {"ok": False, "screen_off": False}
    st = display_is_off(dev["serial"])
    return {"ok": True, "screen_off": st["off"], **st}


@app.get("/api/device/brightness")
def api_brightness_get():
    if current_platform() == "ios":
        return {"ok": True, "pct": 50, "level": None, "saved": None,
                "dnd": False, "screen_off": False}
    dev = pick_device()
    if not dev:
        return {"ok": False, "pct": 50, "level": None, "saved": None,
                "dnd": False, "screen_off": False}
    raw = get_brightness(dev["serial"])
    st = display_is_off(dev["serial"])
    return {
        "ok": True,
        "level": raw,
        "pct": level_to_pct(raw),
        "saved": _saved_brightness["value"],
        "min": BRIGHT_MIN,
        "max": BRIGHT_MAX,
        "dnd": _saved_dnd["on"],
        "screen_off": st["off"],
    }


class DimBody(BaseModel):
    pct: int = 50              # 0~100 界面百分比
    restore: bool = False      # 恢复到调暗前的亮度
    brightness_only: bool = False   # 只调亮度，不动熄屏开关


@app.post("/api/device/dim")
def api_dim(body: DimBody):
    """黑屏运行。真熄屏靠 scrcpy --turn-screen-off 实现。

    真熄屏需要 scrcpy 参与推流，所以这里只记录一个开关，
    脚本下次启动时由 live_screen 传给 scrcpy。
    同时把屏幕亮度调到最低，作为脚本未运行时的补充。
    """
    if (guard := _ios_guard("亮度调节")):
        return guard
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    serial = dev["serial"]

    if body.restore:
        runner.config["SCREEN_OFF_RUN"] = False
        target = _saved_brightness["value"]
        if target is None:
            target = get_brightness(serial) or 128
        set_brightness(serial, target)
        _saved_brightness["value"] = None
        return {"ok": True, "level": target,
                "pct": level_to_pct(target), "restored": True}

    lv = pct_to_level(body.pct)
    if body.pct <= 15 and _saved_brightness["value"] is None:
        _saved_brightness["value"] = get_brightness(serial) or 128
    set_brightness(serial, lv)
    if body.pct > 15:
        _saved_brightness["value"] = None

    # brightness_only=True 时只动亮度，不改熄屏开关
    # 否则同时把 SCREEN_OFF_RUN 打开，供脚本下次启动时交给 scrcpy
    if not body.brightness_only:
        runner.config["SCREEN_OFF_RUN"] = body.pct <= 15

    return {"ok": True, "level": lv, "pct": body.pct,
            "screen_off": runner.config.get("SCREEN_OFF_RUN", False)}

class MuteBody(BaseModel):
    on: bool = True


class DndBody(BaseModel):
    on: bool = True


_saved_volume = {"music": None, "muted": False}


def get_volume(serial):
    """读媒体音量。settings 里的 volume_music 最可靠。"""
    rc, out, _ = adb("-s", serial, "shell", "settings", "get", "system", "volume_music")
    try:
        return int(out.decode("utf-8", "replace").strip())
    except Exception:
        return 8


def set_volume(serial, level):
    lv = max(0, min(15, int(level)))
    adb("-s", serial, "shell", "cmd", "media_session", "volume",
        "--stream", "3", "--set", str(lv))
    adb("-s", serial, "shell", "settings", "put", "system",
        "volume_music", str(lv))


@app.post("/api/device/mute")
def api_mute(body: MuteBody):
    """一键静音 / 恢复。

    静音：把媒体音量降到 0 并记下原值。
    恢复：还原到静音前的音量，而不是固定某个值。
    """
    if (guard := _ios_guard("一键静音")):
        return guard
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    serial = dev["serial"]

    if body.on:
        if _saved_volume["music"] is None:
            cur = get_volume(serial)
            # 原本就是 0 的话，恢复时给个默认可听音量
            _saved_volume["music"] = cur if cur else 8
        set_volume(serial, 0)
        _saved_volume["muted"] = True
        return {"ok": True, "muted": True, "saved": _saved_volume["music"]}

    level = _saved_volume["music"] or 8
    set_volume(serial, level)
    _saved_volume["muted"] = False
    _saved_volume["music"] = None
    return {"ok": True, "muted": False, "level": level}


@app.get("/api/device/mute")
def api_mute_get():
    if current_platform() == "ios":
        return {"muted": False, "saved": None}
    return {"muted": _saved_volume["muted"], "saved": _saved_volume["music"]}


class DndBody(BaseModel):
    on: bool = True


@app.post("/api/device/dnd")
def api_dnd(body: DndBody):
    """勿扰模式：运行脚本时屏蔽通知横幅，避免挡住右上角按钮。"""
    if (guard := _ios_guard("勿扰模式")):
        return guard
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    serial = dev["serial"]
    if body.on:
        adb("-s", serial, "shell", "cmd", "notification", "set_dnd", "on")
        _saved_dnd["on"] = True
    else:
        adb("-s", serial, "shell", "cmd", "notification", "set_dnd", "off")
        _saved_dnd["on"] = False
    rc, out, _ = adb("-s", serial, "shell", "settings", "get", "global", "zen_mode")
    return {"ok": True, "on": body.on,
            "zen_mode": out.decode("utf-8", "replace").strip()}


class StayOnBody(BaseModel):
    on: bool = True


@app.post("/api/device/stay-awake")
def api_stay_awake(body: StayOnBody):
    """息屏运行的关键：让 CPU 保持唤醒、不锁屏，避免息屏后 adb 掉线。
    stay_on_while_plugged_in 在充电时保持常亮。"""
    if (guard := _ios_guard("保持常亮")):
        return guard
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    val = "3" if body.on else "0"   # 3 = 充电时常亮 + 允许息屏
    adb("-s", dev["serial"], "shell", "settings", "put", "global",
        "stay_on_while_plugged_in", val)
    return {"ok": True, "stay_on": body.on}


@app.post("/api/device/tap")
def api_tap(x: int, y: int):
    backend = get_backend()
    if not backend.connected:
        raise HTTPException(503, "没有可用设备")
    backend.tap(x, y)
    return {"ok": True}


@app.post("/api/device/back")
def api_back():
    backend = get_backend()
    if not backend.connected:
        raise HTTPException(503, "没有可用设备")
    backend.back()
    return {"ok": True}


@app.post("/api/script/start")
def api_start():
    ok, msg = runner.start()
    return {"ok": ok, "message": msg}


@app.post("/api/script/stop")
def api_stop():
    ok, msg = runner.stop()
    return {"ok": ok, "message": msg}


@app.post("/api/script/pause")
def api_pause():
    ok, msg = runner.toggle_pause()
    return {"ok": ok, "message": msg}


class ConfigBody(BaseModel):
    config: dict


@app.post("/api/script/config")
def api_config(body: ConfigBody):
    allowed = set(DEFAULT_CONFIG)
    merged = dict(runner.config)
    for k, v in body.config.items():
        if k in allowed:
            merged[k] = v
    runner.config = merged
    return {"ok": True, "config": merged}


@app.get("/api/logs")
def api_logs(limit: int = 200):
    return {"logs": list(runner.logs)[-limit:]}


@app.post("/api/logs/clear")
def api_logs_clear():
    """清空内存里的运行日志（保留进程本身）。"""
    n = len(runner.logs)
    runner.logs.clear()
    return {"ok": True, "cleared": n, "message": f"已清空 {n} 条日志"}


@app.get("/api/debug/stats")
def api_debug_stats():
    """看一下调试图占了多少空间。"""
    if not DEBUG_DIR.is_dir():
        return {"ok": True, "count": 0, "bytes": 0, "mb": 0}
    files = [p for p in DEBUG_DIR.iterdir()
             if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg")]
    total = sum(p.stat().st_size for p in files)
    return {"ok": True, "count": len(files), "bytes": total,
            "mb": round(total / 1048576, 1)}


@app.post("/api/debug/clear")
def api_debug_clear():
    """删掉 debug_clicks 下的所有调试图。

    这些图只在排查漏点/错点时有用，跑久了会堆到几百 MB。
    """
    if not DEBUG_DIR.is_dir():
        return {"ok": True, "removed": 0, "message": "没有调试图"}
    removed = 0
    for p in DEBUG_DIR.iterdir():
        if p.is_file() and p.suffix.lower() in (".png", ".jpg", ".jpeg"):
            try:
                p.unlink()
                removed += 1
            except Exception:
                pass
    return {"ok": True, "removed": removed,
            "message": f"已删除 {removed} 张调试图"}


@app.get("/api/stats/reset")
def api_stats_reset():
    stats.counts = {}
    stats.cycles = 0
    stats.timeline.clear()
    stats.save()
    return {"ok": True}


@app.get("/api/stream")
async def api_stream(request: Request):
    """SSE：日志 + 状态推送。

    浏览器刷新或关闭标签时连接会突然断开，Windows 上 asyncio 的
    proactor 传输层在清理阶段会抛 ConnectionResetError，
    这个异常发生在事件循环回调里、拿不到，只能靠全局处理器吞掉。
    这里用 try/except 包住生成器，尽量减少触发。
    """

    async def gen():
        last_log = 0
        tick = 0
        try:
            while True:
                if await request.is_disconnected():
                    break

                logs = list(runner.logs)
                if len(logs) > last_log:
                    for item in logs[last_log:]:
                        yield (f"event: log\ndata: "
                               f"{json.dumps(item, ensure_ascii=False)}\n\n")
                    last_log = len(logs)

                tick += 1
                if tick % 10 == 0:
                    rs = runner.state()
                    payload = {
                        "runner": rs,
                        "stats": stats.snapshot(rs["session_seconds"]),
                        "device": device_snapshot(),
                    }
                    yield (f"event: state\ndata: "
                           f"{json.dumps(payload, ensure_ascii=False)}\n\n")

                await asyncio.sleep(0.3)
        except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
            # 客户端断开，正常结束
            return
        except Exception:
            return

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _cleanup_on_exit():
    """服务退出时清理所有子进程。

    直接关掉启动窗口时，server 会被强杀，脚本和 scrcpy 就变成
    孤儿进程留在后台占着手机。这里做兜底清理。
    """
    # 停脚本
    try:
        if runner.proc and runner.proc.poll() is None:
            runner.proc.terminate()
            try:
                runner.proc.wait(timeout=3)
            except Exception:
                runner.proc.kill()
    except Exception:
        pass

    # 停 scrcpy（按名字杀，防止漏网）
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/F", "/IM", "scrcpy.exe"],
                           capture_output=True, timeout=5)
        else:
            _kill_scrcpy()
    except Exception:
        pass

    # 恢复勿扰
    try:
        if _saved_dnd["on"]:
            dev = pick_device()
            if dev:
                adb("-s", dev["serial"], "shell", "cmd",
                    "notification", "set_dnd", "off")
            _saved_dnd["on"] = False
    except Exception:
        pass

    # 释放 iPhone CoreDevice 隧道
    try:
        backend = get_backend()
        if hasattr(backend, "close"):
            backend.close()
    except Exception:
        pass


def _silence_connection_reset(loop, context):
    """屏蔽客户端断开时的 ConnectionResetError。

    Windows 的 asyncio proactor 在 socket 已被对端关闭时调用
    shutdown() 会抛这个异常，属于已知噪音，不影响功能。
    """
    exc = context.get("exception")
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return
    msg = context.get("message", "")
    if "connection_lost" in msg or "ConnectionResetError" in str(exc):
        return
    loop.default_exception_handler(context)


def main():
    import uvicorn

    # 创建事件循环并装上异常过滤器，再交给 uvicorn
    loop = asyncio.new_event_loop()
    loop.set_exception_handler(_silence_connection_reset)
    asyncio.set_event_loop(loop)

    config = uvicorn.Config(app, host="127.0.0.1", port=7788, log_level="warning")
    server = uvicorn.Server(config)

    try:
        loop.run_until_complete(server.serve())
    finally:
        _cleanup_on_exit()


if __name__ == "__main__":
    main()
