#!/bin/bash
# 汽水音乐自动看广告工具 —— macOS 一键环境安装
set -e

cd "$(dirname "$0")"

echo "=========================================="
echo "  汽水音乐自动看广告工具 · macOS 环境安装"
echo "=========================================="

PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  for candidate in python3.12 python3.11 python3.13 python3; do
    if command -v "$candidate" >/dev/null 2>&1; then
      PY="$candidate"
      break
    fi
  done
fi
if [ -z "$PY" ]; then
  echo "[错误] 没找到 Python 3。请先安装：https://www.python.org/downloads/"
  exit 1
fi

echo "[1/4] 使用 Python: $($PY --version)"

if [ ! -d .venv ]; then
  "$PY" -m venv .venv
fi

echo "[2/4] 安装 Python 依赖（首次会比较久）..."
./.venv/bin/pip install --upgrade pip -q
./.venv/bin/pip install -r requirements.txt

echo "[3/4] 检查 Android 工具（adb / scrcpy）..."
if command -v adb >/dev/null 2>&1 && command -v scrcpy >/dev/null 2>&1; then
  echo "      adb:    $(command -v adb)"
  echo "      scrcpy: $(command -v scrcpy)"
else
  if command -v brew >/dev/null 2>&1; then
    echo "      正在用 Homebrew 安装 android-platform-tools 和 scrcpy..."
    brew install android-platform-tools || true
    brew install scrcpy || true
  else
    echo "      [提示] 没有 Homebrew。要控制安卓手机，请手动安装："
    echo "        - Android platform-tools: https://developer.android.com/studio/releases/platform-tools"
    echo "        - scrcpy:                https://github.com/Genymobile/scrcpy/releases"
    echo "      或者先安装 Homebrew: https://brew.sh"
  fi
fi

echo "[4/4] 检查 iPhone 工具（pymobiledevice3）..."
if ./.venv/bin/python -c "import pymobiledevice3" >/dev/null 2>&1; then
  ./.venv/bin/pymobiledevice3 version 2>/dev/null || true
  echo "      pymobiledevice3 已安装"
else
  echo "      [提示] 需要控制 iPhone 时，执行："
  echo "        ./.venv/bin/pip install pymobiledevice3"
fi

cat <<'EOF'

安装完成。启动方式：
  - 双击 start_mac.command
  - 或终端执行：./start_mac.command

控制安卓手机：USB 连接 → 手机开 USB 调试 → 网页里点「一键连接」。
控制 iPhone（iOS 17+，免越狱）：
  1. iPhone 打开「设置 → 隐私与安全性 → 开发者模式」
  2. 数据线连接 Mac，手机上点「信任」
  3. 首次执行：./.venv/bin/pymobiledevice3 mounter auto-mount
  4. 网页平台选择「iPhone」，点「一键连接」

EOF

echo
./.venv/bin/python doctor.py || true
