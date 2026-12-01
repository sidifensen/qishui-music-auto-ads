@echo off
chcp 65001 >nul
title Soda Music Helper
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
set PATH=%~dp0tools\platform-tools;%PATH%
echo Starting...
python -u soda_music_helper.py
pause
