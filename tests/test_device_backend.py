import os
import stat
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from device_backend import AndroidDevice, IOSDeviceService, create_backend, find_adb  # noqa: E402


def test_find_adb_never_picks_windows_binary_on_posix():
    if os.name == "nt":
        return
    assert not find_adb().lower().endswith(".exe")


def test_android_devices_parse_and_dedupe(tmp_path):
    fake = tmp_path / "adb"
    fake.write_text(
        "#!/bin/sh\n"
        "cat <<'OUT'\n"
        "List of devices attached\n"
        "abc123\tdevice product:foo model:Bar device:foo\n"
        "abc123\tdevice product:foo model:Bar device:foo\n"
        "OUT\n",
        encoding="utf-8",
    )
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    dev = AndroidDevice()
    dev.adb_path = str(fake)
    devices = dev.devices()
    assert len(devices) == 1
    assert devices[0]["serial"] == "abc123"
    assert devices[0]["model"] == "Bar"


def test_ios_coordinate_normalisation():
    svc = IOSDeviceService()
    svc._screen_size = (1179, 2556)
    assert svc._norm(0, 0) == (0, 0)
    assert svc._norm(589.5, 1278) == (32768, 32768)
    assert svc._norm(1179, 2556) == (65535, 65535)


def test_create_backend_explicit_ios():
    backend = create_backend("ios", "dummy-udid")
    assert backend.kind == "ios"
