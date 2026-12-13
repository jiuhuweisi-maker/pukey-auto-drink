@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 酒诡代打 - 内存修改器
echo 内存修改器启动。使用前先打开游戏。
echo 首次使用：先用 mem_scan.py 扫描定位地址，填进 addresses.json，再开锁定。
echo.
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" trainer.py
