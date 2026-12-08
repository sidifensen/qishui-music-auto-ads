"""环境自检工具。

用法：
    python doctor.py

会检查：Python 版本、adb / scrcpy、Android 设备、iPhone 设备、
pymobiledevice3 是否安装，以及汽水音乐是否已安装（iPhone）。
"""

from __future__ import annotations

import os
import platform
import shutil
import sys


def main() -> int:
    print("=" * 56)
    print(" 汽水音乐自动看广告工具 · 环境自检")
    print("=" * 56)
    print(f"主机系统 : {platform.system()} {platform.release()} ({platform.machine()})")
    print(f"Python   : {sys.version.split()[0]}  {sys.executable}")

    from device_backend import AndroidDevice, IOSDeviceService, find_adb, find_scrcpy

    adb = find_adb()
    scrcpy = find_scrcpy()
    print(f"adb      : {adb}")
    print(f"scrcpy   : {scrcpy or '未找到（Android 实时推流需要）'}")

    print("\n[Android]")
    android = AndroidDevice()
    devices = android.devices()
    if devices:
        for d in devices:
            print(f"  ✅ {d['serial']}  model={d.get('model', '')} "
                  f"({'无线' if d.get('wireless') else 'USB'})")
    else:
        print("  未发现 Android 设备（或未安装 adb）")

    print("\n[iOS]")
    if platform.system() != "Darwin":
        print("  当前不是 macOS，iPhone 模式不可用")
    else:
        try:
            import pymobiledevice3  # noqa: F401
            print("  ✅ pymobiledevice3 已安装")
        except ImportError:
            print("  ❌ pymobiledevice3 未安装：pip install pymobiledevice3")
        ios_devices = IOSDeviceService().devices()
        if ios_devices:
            for d in ios_devices:
                print(f"  ✅ {d['serial']}  连接={d.get('connection')}")
            print("\n  正在检查汽水音乐是否安装（需要先解锁 iPhone）...")
            svc = IOSDeviceService(ios_devices[0]["serial"])
            try:
                if svc.start(timeout=30):
                    apps = svc.list_apps()
                    if isinstance(apps, dict):
                        apps = apps.get("apps", [])
                    found = any(
                        (a.get("bundleIdentifier") or a.get("bundleId") or "") == "com.soda.music"
                        for a in apps
                    )
                    print("  ✅ 汽水音乐已安装 (com.soda.music)" if found
                          else "  ⚠️ 未在 App 列表里找到 com.soda.music，请确认已从 App Store 安装")
                else:
                    print(f"  ❌ 连接失败：{svc.init_error}")
            finally:
                svc.close()
        else:
            print("  未发现 iPhone（请 USB 连接、信任此 Mac、打开开发者模式）")

    print("\n提示：")
    print("  Android：手机设置 → 开发者选项 → USB 调试 + USB 调试（安全设置）")
    print("  iPhone ：设置 → 隐私与安全性 → 开发者模式；首次执行")
    print("           ./.venv/bin/pymobiledevice3 mounter auto-mount")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
