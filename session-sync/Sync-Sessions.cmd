@echo off
chcp 65001 >nul
title Antigravity 跨设备会话同步 (Google Drive)
python "%~dp0sync.py" sync %*
pause
