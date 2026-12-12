@echo off
chcp 65001 >nul
cd /d "%~dp0"
"C:\Users\ASUS\.workbuddy\binaries\python\versions\3.13.12\python.exe" auto_drink.py --dry-run
echo.
echo 预览已结束。按任意键关闭窗口。
pause >nul
