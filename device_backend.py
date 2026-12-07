"""跨平台设备后端。

这个文件把「截图 / 点击 / 滑动 / 打开 App」这些动作从具体平台里抽出来：

* Android：走 adb（Windows、macOS、Linux 主机都能用）
* iOS    ：走 pymobiledevice3 的 CoreDevice 服务（macOS 主机，iOS 17+，免越狱）

原来的脚本和网页控制台只认识 adb，这里补上 iOS 后，核心识别逻辑
（OCR → 找按钮 → 点击）完全不用改，换的只是最底下这一层。
"""

from __future__ import annotations

import asyncio
import inspect
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

import cv2
import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent


# ============================================================
# 通用工具
# ============================================================


def find_adb() -> str:
    """优先用项目自带的 adb；其次 Homebrew / Android SDK / PATH。"""
    candidates = [
        SCRIPT_DIR / "tools" / "platform-tools" / ("adb.exe" if os.name == "nt" else "adb"),
        SCRIPT_DIR / "tools" / "platform-tools-darwin" / "adb",
        SCRIPT_DIR / "tools" / "platform-tools-mac" / "adb",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)

    found = shutil.which("adb")
    if found:
        return found

    home = Path.home()
    for p in (
        home / "Library" / "Android" / "sdk" / "platform-tools" / "adb",
        home / "Android" / "Sdk" / "platform-tools" / "adb",
        Path("/opt/homebrew/bin/adb"),
        Path("/usr/local/bin/adb"),
    ):
        if p.is_file():
            return str(p)
    return "adb"


def find_scrcpy() -> Optional[str]:
    """优先项目自带 scrcpy，其次 PATH / Homebrew。"""
    candidates = [
        SCRIPT_DIR / "tools" / "scrcpy" / ("scrcpy.exe" if os.name == "nt" else "scrcpy"),
        SCRIPT_DIR / "tools" / "scrcpy-mac" / "scrcpy",
        SCRIPT_DIR / "tools" / "scrcpy-darwin" / "scrcpy",
    ]
    for p in candidates:
        if p.is_file():
            return str(p)
    found = shutil.which("scrcpy")
    if found:
        return found
    for p in (Path("/opt/homebrew/bin/scrcpy"), Path("/usr/local/bin/scrcpy")):
        if p.is_file():
            return str(p)
    return None


def _decode_png(raw: bytes) -> Optional[np.ndarray]:
    if not raw:
        return None
    magic = b"\x89PNG\r\n\x1a\n"
    for data in (raw, raw.replace(b"\r\n", b"\n")):
        idx = data.find(magic)
        if idx < 0:
            continue
        img = cv2.imdecode(np.frombuffer(data[idx:], np.uint8), cv2.IMREAD_COLOR)
        if img is not None:
            return img
    return None


# ============================================================
# Android
# ============================================================


class AndroidDevice:
    kind = "android"
    app_id = "com.luna.music"

    def __init__(self, serial: Optional[str] = None):
        self.adb_path = find_adb()
        self.serial = serial

    # ---------- 基础 ----------
    def adb(self, *args: str, timeout: float = 30) -> subprocess.CompletedProcess:
        target = ["-s", self.serial] if self.serial else []
        return subprocess.run(
            [self.adb_path, *target, *args],
            capture_output=True,
            timeout=timeout,
        )

    def _text(self, *args: str, timeout: float = 30) -> str:
        try:
            r = self.adb(*args, timeout=timeout)
            return r.stdout.decode("utf-8", "replace").strip()
        except Exception:
            return ""

    def devices(self) -> list[dict[str, Any]]:
        """列出 adb 设备，并按 product+model 去重（处理无线调试的重复连接）。"""
        try:
            r = subprocess.run(
                [self.adb_path, "devices", "-l"],
                capture_output=True,
                timeout=8,
            )
            out = r.stdout.decode("utf-8", "replace")
        except Exception:
            return []

        raw: list[dict[str, Any]] = []
        stale: list[str] = []
        for line in out.splitlines()[1:]:
            line = line.strip()
            if not line:
                continue
            parts = line.split()
            serial = parts[0]
            state = parts[1] if len(parts) > 1 else "unknown"
            if state != "device":
                if ":" in serial:
                    stale.append(serial)
                continue
            info: dict[str, str] = {}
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

        # offline 的连接顺手清掉，否则多设备命令会报 more than one device
        for sr in stale:
            try:
                subprocess.run([self.adb_path, "disconnect", sr],
                               capture_output=True, timeout=5)
            except Exception:
                pass

        seen: dict[tuple, dict[str, Any]] = {}
        for d in raw:
            key = (d["product"], d["model"])
            if key == ("", ""):
                key = (d["serial"],)
            if key not in seen:
                seen[key] = d
            elif d["_mdns"] and not seen[key]["_mdns"]:
                seen[key] = d

        result = []
        for d in seen.values():
            d.pop("_mdns", None)
            result.append(d)
        return result

    def pick(self) -> Optional[dict[str, Any]]:
        devices = self.devices()
        if not devices:
            return None
        if self.serial:
            for d in devices:
                if d["serial"] == self.serial:
                    return d
        return devices[0]

    @property
    def connected(self) -> bool:
        return self.pick() is not None

    # ---------- 截图与输入 ----------
    def screenshot(self) -> Optional[np.ndarray]:
        serial = self.serial or (self.pick() or {}).get("serial")
        target = ["-s", serial] if serial else []
        try:
            r = subprocess.run(
                [self.adb_path, *target, "exec-out", "sh", "-c",
                 "screencap -p /data/local/tmp/_soda_shot.png && cat /data/local/tmp/_soda_shot.png"],
                capture_output=True,
                timeout=10,
            )
            if r.returncode == 0:
                return _decode_png(r.stdout)
        except Exception:
            pass
        return None

    def tap(self, x: float, y: float) -> None:
        self.adb("shell", "input", "tap", str(int(x)), str(int(y)), timeout=10)

    def swipe(self, x1: float, y1: float, x2: float, y2: float,
              duration_ms: int = 300) -> None:
        self.adb("shell", "input", "swipe",
                 str(int(x1)), str(int(y1)), str(int(x2)), str(int(y2)),
                 str(int(duration_ms)), timeout=10)

    def back(self) -> None:
        self.adb("shell", "input", "keyevent", "4", timeout=10)

    def home(self) -> None:
        self.adb("shell", "input", "keyevent", "3", timeout=10)

    def wake(self) -> None:
        self.adb("shell", "input", "keyevent", "KEYCODE_WAKEUP", timeout=10)

    def launch_app(self, bundle_id: Optional[str] = None) -> None:
        pkg = bundle_id or self.app_id
        self.adb("shell", "monkey", "-p", pkg,
                 "-c", "android.intent.category.LAUNCHER", "1", timeout=15)

    def screen_size(self) -> tuple[int, int]:
        txt = self._text("shell", "wm", "size")
        m = re.search(r"(\d+)x(\d+)", txt)
        if m:
            return int(m.group(1)), int(m.group(2))
        img = self.screenshot()
        if img is not None:
            return img.shape[1], img.shape[0]
        return 1080, 1920

    # ---------- 控制台展示 ----------
    def snapshot(self) -> dict[str, Any]:
        dev = self.pick()
        if not dev:
            return {
                "connected": False, "platform": "android",
                "devices": self.devices(),
            }
        serial = dev["serial"]
        focus = ""
        m = re.search(
            r"mCurrentFocus=Window\{[^}]*?\s([\w.]+/[\w.$]+)",
            self._text("shell", "dumpsys", "window", timeout=15),
        )
        if m:
            focus = m.group(1)
        size = self._text("shell", "wm", "size").splitlines()
        battery = ""
        mb = re.search(r"level:\s*(\d+)", self._text("shell", "dumpsys", "battery"))
        if mb:
            battery = mb.group(1) + "%"
        market = ""
        for prop in ("ro.vivo.market.name", "ro.config.marketing_name",
                     "ro.product.marketname", "ro.oppo.market.name",
                     "ro.product.model"):
            v = self._text("shell", "getprop", prop)
            if v:
                market = v
                break
        brand = self._text("shell", "getprop", "ro.product.brand")
        wifi_ip = ""
        m_ip = re.search(r"inet (\d+\.\d+\.\d+\.\d+)",
                         self._text("shell", "ip", "-f", "inet", "addr", "show", "wlan0"))
        if m_ip:
            wifi_ip = m_ip.group(1)
        return {
            "connected": True,
            "platform": "android",
            "devices": self.devices(),
            "serial": serial,
            "model": market or dev["model"],
            "raw_model": dev["model"],
            "brand": brand,
            "wireless": dev["wireless"],
            "link": ("无线 " + serial) if dev["wireless"] else ("USB " + serial),
            "focus": focus,
            "size": size[-1] if size else "",
            "battery": battery,
            "wifi_ip": wifi_ip,
            "in_app": focus.startswith(self.app_id),
        }


# ============================================================
# iOS（pymobiledevice3 / CoreDevice）
# ============================================================


class IOSDeviceService:
    """iPhone 后端 —— 通过 pymobiledevice3 的 CoreDevice 服务操作。

    使用的都是苹果给 Xcode / devicectl 用的公开开发者接口：
      * ScreenCaptureService：原生截图（比轮询 usbmux 快很多）
      * UniversalHIDServiceService：归一化坐标点击 / 滑动
      * AppServiceService：启动 App
      * IndigoHIDService：Home 等硬件按键

    这些服务在 iOS 17+ 上通过 pymobiledevice3 自动建立的用户态隧道访问，
    不需要 root，也不需要越狱。首次使用需要：
      1. iPhone 打开「开发者模式」
      2. 信任这台 Mac
      3. `pymobiledevice3 mounter auto-mount` 挂载 Developer Disk Image
    """

    kind = "ios"
    app_id = "com.soda.music"      # 汽水音乐 iOS 的 Bundle ID

    _devices_cache: Optional[list[dict[str, Any]]] = None
    _devices_cache_at: float = 0.0
    _devices_lock = threading.Lock()

    def __init__(self, udid: Optional[str] = None):
        self.udid = udid
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._start_lock = threading.Lock()
        self._ready = threading.Event()
        self._init_error: Optional[BaseException] = None
        self._init_failed_at = 0.0
        self._tunnel = None
        self._rsd = None
        self._screen = None
        self._info = None
        self._app = None
        self._touch_cm = None
        self._touch = None
        self._hid = None
        self._display_unique_id: Optional[str] = None
        self._screen_size: Optional[tuple[int, int]] = None
        self._touch_service_id: Optional[int] = None
        self._lock = threading.RLock()

    # ---------- 设备发现（不建立隧道，速度快） ----------
    @classmethod
    def list_udids(cls, use_cache: bool = True) -> list[dict[str, Any]]:
        now = time.time()
        with cls._devices_lock:
            if use_cache and cls._devices_cache is not None and now - cls._devices_cache_at < 3.0:
                return list(cls._devices_cache)
        try:
            from pymobiledevice3 import usbmux

            # 这个函数可能被 FastAPI 的事件循环线程调用；直接 new_event_loop
            # 会报 "Cannot run the event loop while another loop is running"。
            # 放到独立线程里查，最稳。
            box: dict[str, Any] = {}

            def _query() -> None:
                try:
                    box["devices"] = asyncio.run(usbmux.list_devices())
                except BaseException as exc:  # noqa: BLE001
                    box["error"] = exc

            th = threading.Thread(target=_query, name="usbmux-query", daemon=True)
            th.start()
            th.join(timeout=3.0)
            if "error" in box:
                raise box["error"]
            devices = box.get("devices", [])
            result = [
                {"serial": d.serial, "connection": d.connection_type}
                for d in devices
            ]
        except Exception:
            result = []
        with cls._devices_lock:
            cls._devices_cache = result
            cls._devices_cache_at = now
        return list(result)

    def devices(self) -> list[dict[str, Any]]:
        return [
            {
                "serial": d["serial"],
                "state": "device",
                "model": "iPhone",
                "product": "iOS",
                "wireless": d.get("connection") == "Network",
                "connection": d.get("connection", "USB"),
            }
            for d in self.list_udids(use_cache=False)
        ]

    def pick(self) -> Optional[dict[str, Any]]:
        devices = self.devices()
        if not devices:
            return None
        if self.udid:
            for d in devices:
                if d["serial"].replace("-", "") == self.udid.replace("-", ""):
                    return d
        return devices[0]

    @property
    def serial(self) -> str:
        if self.udid:
            return self.udid
        dev = self.pick()
        return dev["serial"] if dev else ""

    @property
    def connected(self) -> bool:
        return self.pick() is not None

    @property
    def init_error(self) -> Optional[BaseException]:
        return self._init_error

    # ---------- 生命周期 ----------
    def start(self, timeout: float = 30.0) -> bool:
        """建立到 iPhone 的 CoreDevice 隧道。首次连接可能要 5~20 秒。"""
        with self._start_lock:
            if self._ready.is_set() and self._init_error is None:
                return True
            if self._init_error is not None and time.time() - self._init_failed_at < 8.0:
                return False
            if self._thread and self._thread.is_alive():
                ok = self._ready.wait(timeout)
                return ok and self._init_error is None
            self._init_error = None
            self._ready.clear()
            self._thread = threading.Thread(
                target=self._thread_main, name="ios-device-backend", daemon=True)
            self._thread.start()
        ok = self._ready.wait(timeout)
        return ok and self._init_error is None

    def _thread_main(self) -> None:
        loop = asyncio.new_event_loop()
        self._loop = loop
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self._async_init())
            self._ready.set()
            loop.run_forever()
        except BaseException as e:  # noqa: BLE001
            self._init_error = e
            self._init_failed_at = time.time()
            self._ready.set()
        finally:
            try:
                loop.close()
            except Exception:
                pass

    async def _async_init(self) -> None:
        if not sys.platform == "darwin":
            raise RuntimeError("iOS 设备控制只支持 macOS 主机")
        try:
            from pymobiledevice3.remote.userspace_tunnel import UserspaceRsdTunnel
            from pymobiledevice3.exceptions import UserspaceTunnelUnavailableError
        except ImportError as e:
            raise RuntimeError(
                "缺少 pymobiledevice3。请先执行：pip install pymobiledevice3"
            ) from e

        try:
            self._tunnel = UserspaceRsdTunnel(serial=self.udid)
            self._rsd = await self._tunnel.aopen()
        except UserspaceTunnelUnavailableError:
            # iOS 17.0~17.3 没有 CoreDeviceProxy 时，macOS 可以走 remoted 原生隧道（免 root）
            from pymobiledevice3.remote import native_tunnel
            self._rsd = await native_tunnel.establish_native_rsd(serial=self.udid)

        from pymobiledevice3.remote.core_device.device_info import (
            DeviceInfoService, select_display,
        )
        from pymobiledevice3.remote.core_device.screen_capture_service import (
            ScreenCaptureService,
        )

        self._info = DeviceInfoService(self._rsd)
        await self._info.__aenter__()
        try:
            display = select_display(await self._info.get_display_info())
            self._display_unique_id = None if display.get("primary") else display.get("uniqueId")
        except Exception:
            self._display_unique_id = None

        self._screen = ScreenCaptureService(self._rsd)
        await self._screen.__aenter__()

        # 先截一张，确定像素尺寸（后面把像素坐标换算成 0..65535）
        try:
            img = await self._async_screenshot()
            if img is not None:
                self._screen_size = (img.shape[1], img.shape[0])
        except Exception:
            pass

    async def _async_close(self) -> None:
        for obj in (self._touch_cm, self._screen, self._info, self._app, self._hid):
            if obj is None:
                continue
            try:
                if hasattr(obj, "__aexit__"):
                    await obj.__aexit__(None, None, None)
                elif hasattr(obj, "close"):
                    await obj.close()
            except Exception:
                pass
        if self._tunnel is not None:
            try:
                await self._tunnel.aclose()
            except Exception:
                pass

    def close(self) -> None:
        with self._lock:
            loop = self._loop
            if loop is not None and loop.is_running():
                try:
                    asyncio.run_coroutine_threadsafe(self._async_close(), loop).result(timeout=5)
                except Exception:
                    pass
                loop.call_soon_threadsafe(loop.stop)
            if self._thread is not None:
                self._thread.join(timeout=5)
            self._thread = None
            self._loop = None
            self._ready.clear()

    # ---------- 异步基础 ----------
    def _run(self, coro, timeout: float = 10.0):
        if not self.start():
            if inspect.iscoroutine(coro):
                coro.close()
            raise RuntimeError(f"iPhone 连接失败：{self._init_error}")
        assert self._loop is not None
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return fut.result(timeout=timeout)

    async def _async_screenshot(self) -> Optional[np.ndarray]:
        assert self._screen is not None
        response = await self._screen.capture_screenshot(
            display_unique_id=self._display_unique_id)
        raw = response.get("image", b"")
        if isinstance(raw, memoryview):
            raw = bytes(raw)
        return _decode_png(raw)

    async def _ensure_touch(self):
        if self._touch is not None:
            return self._touch
        from pymobiledevice3.remote.core_device.hid_service import touch_session

        self._touch_cm = touch_session(self._rsd)
        self._touch = await self._touch_cm.__aenter__()
        if self._touch_service_id is None:
            self._touch_service_id = await self._touch.active_touchscreen_service_id()
        return self._touch

    async def _ensure_app(self):
        if self._app is not None:
            return self._app
        from pymobiledevice3.remote.core_device.app_service import AppServiceService

        svc = AppServiceService(self._rsd)
        await svc.__aenter__()
        self._app = svc
        return svc

    async def _ensure_hid(self):
        if self._hid is not None:
            return self._hid
        from pymobiledevice3.remote.core_device.hid_service import IndigoHIDService

        svc = IndigoHIDService(self._rsd)
        await svc.__aenter__()
        self._hid = svc
        return svc

    def _size(self) -> tuple[int, int]:
        if self._screen_size:
            return self._screen_size
        img = self.screenshot()
        if img is None:
            raise RuntimeError("无法获取 iPhone 画面")
        return img.shape[1], img.shape[0]

    def _norm(self, x: float, y: float) -> tuple[int, int]:
        w, h = self._size()
        nx = max(0, min(65535, int(round(x / float(w) * 65535))))
        ny = max(0, min(65535, int(round(y / float(h) * 65535))))
        return nx, ny

    # ---------- 对外接口 ----------
    def screenshot(self) -> Optional[np.ndarray]:
        try:
            with self._lock:
                img = self._run(self._async_screenshot(), timeout=10)
            if img is not None:
                self._screen_size = (img.shape[1], img.shape[0])
            return img
        except Exception:
            return None

    def tap(self, x: float, y: float) -> None:
        nx, ny = self._norm(x, y)

        async def _do():
            # 首选 Indigo HID：坐标 0..1，不需要常驻媒体流，延迟更低
            try:
                svc = await self._ensure_hid()
                await svc.tap(nx / 65535.0, ny / 65535.0, hold=0.05)
                return
            except Exception:
                pass
            # 兜底：Universal HID（需要媒体流，见 touch_session 文档）
            from pymobiledevice3.remote.core_device.hid_service import (
                TOUCHSCREEN_STATE_CONTACT, TOUCHSCREEN_STATE_RELEASE,
            )
            svc = await self._ensure_touch()
            tsid = self._touch_service_id or 257
            await svc.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, nx, ny, service_id=tsid)
            await asyncio.sleep(0.05)
            await svc.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, nx, ny, service_id=tsid)

        with self._lock:
            self._run(_do(), timeout=10)

    def swipe(self, x1: float, y1: float, x2: float, y2: float,
              duration_ms: int = 300) -> None:
        nx1, ny1 = self._norm(x1, y1)
        nx2, ny2 = self._norm(x2, y2)
        duration = max(0.05, duration_ms / 1000.0)

        async def _do():
            try:
                svc = await self._ensure_hid()
                await svc.drag(
                    nx1 / 65535.0, ny1 / 65535.0,
                    nx2 / 65535.0, ny2 / 65535.0,
                    steps=20, duration=duration)
                return
            except Exception:
                pass
            from pymobiledevice3.remote.core_device.hid_service import (
                TOUCHSCREEN_STATE_CONTACT, TOUCHSCREEN_STATE_RELEASE,
            )
            svc = await self._ensure_touch()
            tsid = self._touch_service_id or 257
            steps = 20
            for i in range(steps + 1):
                t = i / steps
                x = round(nx1 + (nx2 - nx1) * t)
                y = round(ny1 + (ny2 - ny1) * t)
                await svc.send_touchscreen(TOUCHSCREEN_STATE_CONTACT, x, y, service_id=tsid)
                if i < steps:
                    await asyncio.sleep(duration / steps)
            await svc.send_touchscreen(TOUCHSCREEN_STATE_RELEASE, nx2, ny2, service_id=tsid)

        with self._lock:
            self._run(_do(), timeout=15)

    def back(self) -> None:
        """iOS 没有系统返回键，用左边缘向右滑触发系统返回手势。"""
        w, h = self._size()
        self.swipe(w * 0.02, h * 0.5, w * 0.72, h * 0.5, duration_ms=260)

    def home(self) -> None:
        async def _do():
            from pymobiledevice3.remote.core_device.hid_service import (
                HID_BUTTON_STATE_DOWN, HID_BUTTON_STATE_UP,
            )
            svc = await self._ensure_hid()
            # Consumer page / Menu = iOS Home 键
            await svc.send_button(0x0C, 0x40, HID_BUTTON_STATE_DOWN)
            await asyncio.sleep(0.05)
            await svc.send_button(0x0C, 0x40, HID_BUTTON_STATE_UP)

        with self._lock:
            self._run(_do(), timeout=10)

    def wake(self) -> None:
        # 按一下 Home 键把屏幕唤醒（锁屏状态下仍需 Face ID / 密码解锁一次）
        self.home()

    def launch_app(self, bundle_id: Optional[str] = None) -> None:
        bundle = bundle_id or self.app_id

        async def _do():
            svc = await self._ensure_app()
            await svc.launch_application(bundle, kill_existing=True)

        with self._lock:
            self._run(_do(), timeout=20)

    def list_apps(self) -> list[dict[str, Any]]:
        async def _do():
            svc = await self._ensure_app()
            return await svc.list_apps()

        with self._lock:
            return self._run(_do(), timeout=20) or []

    def screen_size(self) -> tuple[int, int]:
        return self._size()

    def device_info(self) -> dict[str, Any]:
        async def _do():
            await self._ensure_info()
            return await self._info.get_device_info()

        with self._lock:
            try:
                return self._run(_do(), timeout=10) or {}
            except Exception:
                return {}

    async def _ensure_info(self):
        if self._info is None:
            from pymobiledevice3.remote.core_device.device_info import DeviceInfoService
            svc = DeviceInfoService(self._rsd)
            await svc.__aenter__()
            self._info = svc
        return self._info

    def snapshot(self) -> dict[str, Any]:
        dev = self.pick()
        if not dev:
            return {
                "connected": False, "platform": "ios",
                "devices": self.devices(),
            }
        return {
            "connected": True,
            "platform": "ios",
            "devices": self.devices(),
            "serial": dev["serial"],
            "model": "iPhone",
            "raw_model": "iPhone",
            "brand": "Apple",
            "wireless": dev.get("connection") == "Network",
            "link": ("无线 " + dev["serial"]) if dev.get("connection") == "Network"
                    else ("USB " + dev["serial"]),
            "focus": "",
            "size": "",
            "battery": "",
            "wifi_ip": "",
            "in_app": False,
        }


# ============================================================
# 工厂
# ============================================================


_backend_lock = threading.Lock()
_backend_cache: dict[tuple[str, Optional[str]], Any] = {}


def create_backend(preferred: Optional[str] = None,
                   serial: Optional[str] = None) -> Any:
    """返回一个设备后端。

    preferred: "auto" / "android" / "ios"。auto 时优先 Android，
               没有 Android 设备再尝试 iPhone。
    """
    pref = (preferred or os.environ.get("SODA_PLATFORM") or "auto").lower()
    serial = serial or os.environ.get("SODA_DEVICE") or None
    key = (pref, serial)
    # 注意：auto 也要缓存。iOS 后端的隧道/线程必须复用，否则每次状态轮询
    # 都会新建一条隧道。插拔设备后在网页点「一键连接」会清缓存重新检测。
    use_cache = True
    if use_cache:
        with _backend_lock:
            if key in _backend_cache:
                return _backend_cache[key]

    if pref == "ios":
        backend = IOSDeviceService(serial)
    elif pref == "android":
        backend = AndroidDevice(serial)
    else:
        android = AndroidDevice(serial)
        if android.connected:
            backend = android
        else:
            ios = IOSDeviceService(serial)
            backend = ios if ios.connected else android

    if use_cache:
        with _backend_lock:
            _backend_cache[key] = backend
    return backend


def clear_backend_cache() -> None:
    with _backend_lock:
        old = list(_backend_cache.values())
        _backend_cache.clear()
    for backend in old:
        try:
            backend.close()
        except Exception:
            pass


def list_all_devices() -> dict[str, list[dict[str, Any]]]:
    """给网页控制台展示：当前主机上能看到的 Android / iOS 设备。"""
    return {
        "android": AndroidDevice().devices(),
        "ios": IOSDeviceService().devices(),
    }
