@echo off
chcp 65001 >nul
title Antigravity 远程免密 + 本地反代 一键初始化
python "%~dp0bootstrap.py" %*
