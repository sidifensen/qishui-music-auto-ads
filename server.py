"""Soda Music Helper —— 控制台后端

把 soda_music_helper.py 的自动化逻辑包成一个可在浏览器里看、可操作的服务：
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
import subprocess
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

SCRIPT_DIR = Path(__file__).resolve().parent
TOOLS_DIR = SCRIPT_DIR / "tools" / "platform-tools"
BUNDLED_ADB = TOOLS_DIR / "adb.exe"
STATS_FILE = SCRIPT_DIR / "stats.json"
DEBUG_DIR = SCRIPT_DIR / "debug_clicks"
APP_PACKAGE = "com.luna.music"

ADB = str(BUNDLED_ADB) if BUNDLED_ADB.is_file() else "adb"

app = FastAPI(title="Soda Music Helper Console")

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
        return -1, b"", "找不到 adb，请确认 tools/platform-tools/adb.exe 存在".encode()
    except subprocess.TimeoutExpired:
        return -2, b"", b"adb command timeout"


def list_devices():
    """列出设备，并按「同一台手机」去重。

    Android 11+ 的无线调试会通过 mDNS 广播服务，adb 自动连上一条；
    用户再手动 adb connect 就会多出第二条。两条其实是同一台手机，
    不去重的话脚本执行 adb 命令会报 more than one device。
    去重规则：同一 product+model 视为同一设备，优先保留 mDNS 连接。
    """
    rc, out, err = adb("devices", "-l")
    if rc != 0:
        return [], err.decode("utf-8", "replace").strip()

    raw = []
    stale = []
    for line in out.decode("utf-8", "replace").splitlines()[1:]:
        line = line.strip()
        if not line:
            continue
        parts = line.split()
        serial = parts[0]
        state = parts[1] if len(parts) > 1 else "unknown"
        # offline 的连接不参与，顺手清掉，否则会导致 more than one device
        if state != "device":
            if ":" in serial:
                stale.append(serial)
            continue
        info = {}
        for p in parts[2:]:
            if ":" in p:
                k, v = p.split(":", 1)
                info[k] = v
        raw.append({
            "serial": serial,
            "state": state,
            "model": info.get("model", ""),
            "product": info.get("product", ""),
            "wireless": ":" in serial or "_adb-tls" in serial,
            "_mdns": "_adb-tls" in serial,
        })

    # 按 product+model 去重，mDNS 连接优先
    seen = {}
    for d in raw:
        key = (d["product"], d["model"])
        if key == ("", ""):
            key = (d["serial"],)
        if key not in seen:
            seen[key] = d
        elif d["_mdns"] and not seen[key]["_mdns"]:
            seen[key] = d

    for sr in stale:
        try:
            adb("disconnect", sr, timeout=5)
        except Exception:
            pass

    devices = []
    for d in seen.values():
        d.pop("_mdns", None)
        devices.append(d)
    return devices, ""


def pick_device():
    devices, _ = list_devices()
    for d in devices:
        if d["state"] == "device":
            return d
    return None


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
    """截一张图，返回 BGR ndarray 或 None。

    必须带 -s 锁定设备：USB 和无线同时连着一台手机时，
    不带 -s 会报 more than one device/emulator，预览就黑屏。
    """
    dev = pick_device()
    if not dev:
        return None
    rc, out, _ = adb("-s", dev["serial"], "exec-out", "sh", "-c",
                     "screencap -p /data/local/tmp/_cs.png && cat /data/local/tmp/_cs.png",
                     timeout=25)
    if rc != 0:
        return None
    return _decode_png(out)


def device_snapshot():
    dev = pick_device()
    if not dev:
        return {"connected": False, "devices": list_devices()[0]}
    rc, out, _ = adb("-s", dev["serial"], "shell", "dumpsys", "window")
    focus = ""
    m = re.search(r"mCurrentFocus=Window\{[^}]*?\s([\w.]+/[\w.$]+)", out.decode("utf-8", "replace"))
    if m:
        focus = m.group(1)
    rc2, out2, _ = adb("-s", dev["serial"], "shell", "wm", "size")
    size = out2.decode("utf-8", "replace").strip().splitlines()
    rc3, out3, _ = adb("-s", dev["serial"], "shell", "dumpsys", "battery")
    battery = ""
    mb = re.search(r"level:\s*(\d+)", out3.decode("utf-8", "replace"))
    if mb:
        battery = mb.group(1) + "%"
    serial = dev["serial"]
    # 市场名：vivo 用 ro.vivo.market.name，其他厂商回退到 model
    market = ""
    for prop in ("ro.vivo.market.name", "ro.config.marketing_name",
                 "ro.product.marketname", "ro.oppo.market.name",
                 "ro.product.model"):
        rc, out, _ = adb("-s", serial, "shell", "getprop", prop)
        v = out.decode("utf-8", "replace").strip()
        if v:
            market = v
            break

    brand = ""
    rc, out, _ = adb("-s", serial, "shell", "getprop", "ro.product.brand")
    if rc == 0:
        brand = out.decode("utf-8", "replace").strip()

    # 手机自身 WiFi 地址，给连接框做默认值
    wifi_ip = ""
    rc, out, _ = adb("-s", serial, "shell", "ip", "-f", "inet", "addr", "show", "wlan0")
    m_ip = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", out.decode("utf-8", "replace"))
    if m_ip:
        wifi_ip = m_ip.group(1)

    return {
        "connected": True,
        "devices": list_devices()[0],
        "serial": serial,
        "model": market or dev["model"],
        "raw_model": dev["model"],
        "brand": brand,
        "wireless": dev["wireless"],
        "focus": focus,
        "size": size[-1] if size else "",
        "battery": battery,
        "wifi_ip": wifi_ip,
        "in_app": focus.startswith(APP_PACKAGE),
    }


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

SCRIPT = SCRIPT_DIR / "soda_music_helper.py"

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
            env = os.environ.copy()
            env["PYTHONIOENCODING"] = "utf-8"
            env["PYTHONUTF8"] = "1"
            env["SODA_CFG"] = json.dumps(self.config, ensure_ascii=False)
            self.proc = subprocess.Popen(
                ["python", "-u", str(SCRIPT)],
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
            "running": running,
            "pid": self.proc.pid if running else None,
            "session_seconds": round(session),
            "last_session": round(self.last_session),
            "config": self.config,
        }


_NT_DLL = None


def _suspend(pid):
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


@app.get("/api/status")
def api_status():
    runner_state = runner.state()
    return {
        "device": device_snapshot(),
        "runner": runner_state,
        "stats": stats.snapshot(runner_state["session_seconds"]),
        "adb": ADB,
    }


@app.get("/api/screen.jpg")
def api_screen():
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


class ConnectBody(BaseModel):
    host: str


@app.post("/api/connect")
def api_connect(body: ConnectBody):
    host = body.host.strip()
    if not host:
        raise HTTPException(400, "请填写 IP:端口")
    rc, out, err = adb("connect", host, timeout=15)
    msg = (out + err).decode("utf-8", "replace").strip()
    return {"ok": rc == 0 and "connected" in msg, "message": msg}


@app.post("/api/disconnect")
def api_disconnect():
    rc, out, err = adb("disconnect", timeout=15)
    return {"ok": True, "message": (out + err).decode("utf-8", "replace").strip()}


@app.post("/api/device/launch-app")
def api_launch_app():
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    adb("-s", dev["serial"], "shell", "monkey", "-p", APP_PACKAGE,
        "-c", "android.intent.category.LAUNCHER", "1")
    return {"ok": True}


@app.post("/api/device/wake")
def api_wake():
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    adb("-s", dev["serial"], "shell", "input", "keyevent", "KEYCODE_WAKEUP")
    return {"ok": True}


@app.post("/api/device/screen-off")
def api_screen_off():
    """息屏运行：关掉屏幕后脚本仍能工作（screencap 在息屏时返回黑图，
    所以这里只关显示，不动 CPU/网络，并保持 App 在前台）。"""
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    # 先唤醒确保不是脏状态，再关屏
    adb("-s", dev["serial"], "shell", "input", "keyevent", "KEYCODE_WAKEUP")
    adb("-s", dev["serial"], "shell", "input", "keyevent", "KEYCODE_SLEEP")
    return {"ok": True}


@app.post("/api/device/screen-on")
def api_screen_on():
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    adb("-s", dev["serial"], "shell", "input", "keyevent", "KEYCODE_WAKEUP")
    # 部分机型唤醒后停在锁屏，上滑一下
    adb("-s", dev["serial"], "shell", "input", "keyevent", "KEYCODE_MENU")
    return {"ok": True}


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


@app.get("/api/device/brightness")
def api_brightness_get():
    dev = pick_device()
    if not dev:
        return {"ok": False, "pct": 50, "level": None, "saved": None, "dnd": False}
    raw = get_brightness(dev["serial"])
    return {
        "ok": True,
        "level": raw,
        "pct": level_to_pct(raw),
        "saved": _saved_brightness["value"],
        "min": BRIGHT_MIN,
        "max": BRIGHT_MAX,
        "dnd": _saved_dnd["on"],
    }


class DimBody(BaseModel):
    pct: int = 50          # 0~100 界面百分比
    restore: bool = False


@app.post("/api/device/dim")
def api_dim(body: DimBody):
    """按百分比调亮度。

    pct=0 即「黑屏运行」（映射到实测最暗的 16，而不是会被系统忽略的 0）。
    restore=True 时还原到调暗前记住的原始值。
    """
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    serial = dev["serial"]

    if body.restore:
        target = _saved_brightness["value"]
        if target is None:
            target = get_brightness(serial) or 128
        set_brightness(serial, target)
        _saved_brightness["value"] = None
        return {"ok": True, "level": target, "pct": level_to_pct(target), "restored": True}

    lv = pct_to_level(body.pct)

    # 调到很暗之前，先记住原亮度，供「恢复亮度」还原
    if body.pct <= 15 and _saved_brightness["value"] is None:
        _saved_brightness["value"] = get_brightness(serial) or 128

    set_brightness(serial, lv)
    # 延迟一拍确认，没生效就再补一次
    time.sleep(0.25)
    if get_brightness(serial) != lv:
        set_brightness(serial, lv)
        time.sleep(0.15)

    if body.pct > 15:
        _saved_brightness["value"] = None
    return {"ok": True, "level": lv, "pct": body.pct,
            "actual": get_brightness(serial)}


class MuteBody(BaseModel):
    on: bool = True


_saved_volume = {"music": None, "muted": False}


def get_volume(serial):
    """读媒体音量。settings 里的 volume_music 最可靠。"""
    rc, out, _ = adb("-s", serial, "shell", "settings", "get", "system", "volume_music")
    txt = out.decode("utf-8", "replace").strip()
    try:
        return int(txt)
    except Exception:
        return 8


def set_volume(serial, level):
    """设媒体音量并写回 settings（两条路一起走，确保生效）。"""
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
    return {"muted": _saved_volume["muted"], "saved": _saved_volume["music"]}


class DndBody(BaseModel):
    on: bool = True


@app.post("/api/device/dnd")
def api_dnd(body: DndBody):
    """勿扰模式：运行脚本时屏蔽通知横幅，避免挡住右上角按钮。"""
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
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    val = "3" if body.on else "0"   # 3 = 充电时常亮 + 允许息屏
    adb("-s", dev["serial"], "shell", "settings", "put", "global",
        "stay_on_while_plugged_in", val)
    return {"ok": True, "stay_on": body.on}


@app.post("/api/device/tap")
def api_tap(x: int, y: int):
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    adb("-s", dev["serial"], "shell", "input", "tap", str(x), str(y))
    return {"ok": True}


@app.post("/api/device/back")
def api_back():
    dev = pick_device()
    if not dev:
        raise HTTPException(503, "没有可用设备")
    adb("-s", dev["serial"], "shell", "input", "keyevent", "4")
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


@app.get("/api/stats/reset")
def api_stats_reset():
    stats.counts = {}
    stats.cycles = 0
    stats.timeline.clear()
    stats.save()
    return {"ok": True}


@app.get("/api/stream")
async def api_stream(request: Request):
    """SSE：日志 + 关键状态增量推送。"""

    async def gen():
        last_log = 0
        tick = 0
        while True:
            if await request.is_disconnected():
                break
            logs = list(runner.logs)
            if len(logs) > last_log:
                for item in logs[last_log:]:
                    yield f"event: log\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
                last_log = len(logs)
            tick += 1
            if tick % 10 == 0:
                rs = runner.state()
                payload = {
                    "runner": rs,
                    "stats": stats.snapshot(rs["session_seconds"]),
                    "device": device_snapshot(),
                }
                yield f"event: state\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
            await asyncio.sleep(0.3)

    return StreamingResponse(gen(), media_type="text/event-stream")


def main():
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=7788, log_level="warning")


if __name__ == "__main__":
    main()
