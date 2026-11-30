@echo off
chcp 65001 >nul
title Antigravity 持久 SSH 隧道 (dev-remote)
python "%~dp0tunnel.py" %*
pause
