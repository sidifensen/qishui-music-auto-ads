#!/bin/bash
# 双击启动 macOS 版控制台
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  echo "首次运行，正在安装环境..."
  ./setup_mac.sh || {
    echo
    echo "安装失败，按回车退出"
    read -r
    exit 1
  }
fi

if ! ./.venv/bin/python -c "import fastapi, uvicorn, cv2, rapidocr_onnxruntime" >/dev/null 2>&1; then
  echo "依赖缺失，正在安装..."
  ./.venv/bin/pip install -r requirements.txt || {
    echo "依赖安装失败，按回车退出"
    read -r
    exit 1
  }
fi

# 端口已被占用就直接打开网页
if ./.venv/bin/python - <<'PY'
import socket, sys
s = socket.socket()
s.timeout(0.5)
sys.exit(0 if s.connect_ex(("127.0.0.1", 7788)) == 0 else 1)
PY
then
  open "http://127.0.0.1:7788"
  exit 0
fi

echo "=========================================="
echo "  汽水音乐自动看广告工具 · macOS"
echo "  控制台：http://127.0.0.1:7788"
echo "  关闭本窗口即停止"
echo "=========================================="
echo

(sleep 2 && open "http://127.0.0.1:7788") &
exec ./.venv/bin/python -u server.py
