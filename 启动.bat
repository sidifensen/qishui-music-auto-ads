@echo off
chcp 65001 >nul
title Soda Music Helper
cd /d "%~dp0"

set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set PATH=%~dp0tools\platform-tools;%~dp0tools\scrcpy;%PATH%

echo ==========================================
echo   Soda Music Helper
echo ==========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found
    echo.
    echo Please install Python 3.9 or newer:
    echo   https://www.python.org/downloads/
    echo Check "Add Python to PATH" during install.
    echo.
    pause
    exit /b 1
)

python -c "import fastapi,uvicorn,cv2,rapidocr_onnxruntime,av,win32pipe" >nul 2>nul
if errorlevel 1 (
    echo [INFO] Installing dependencies...
    echo.
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo [ERROR] pip install failed. Check your network.
        pause
        exit /b 1
    )
    echo.
    echo [OK] Dependencies installed.
    echo.
)

python -c "import socket,sys;s=socket.socket();r=s.connect_ex(('127.0.0.1',7788));s.close();sys.exit(0 if r==0 else 1)"
if not errorlevel 1 (
    echo [INFO] Port 7788 in use, opening existing instance...
    timeout /t 2 >nul
    start http://127.0.0.1:7788
    exit /b 0
)

echo Starting server, browser will open in a few seconds...
echo Close this window to stop everything.
echo.

start "" /min cmd /c "timeout /t 3 >nul && start http://127.0.0.1:7788"

python -u server.py
set RC=%ERRORLEVEL%

echo.
echo Cleaning up...
timeout /t 1 >nul

echo Server stopped. (exit code %RC%)
pause
