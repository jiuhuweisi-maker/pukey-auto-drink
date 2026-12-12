@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 酒诡代打 - 内存修改器
echo 内存修改器启动。使用前先打开游戏。
echo 首次使用：先用 mem_scan.py 扫描定位地址，填进 addresses.json，再开锁定。
echo.
"C:\Users\ASUS\.workbuddy\binaries\python\versions\3.13.12\python.exe" trainer.py
