@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 无人值守预览（dry-run：只识别与打日志，不做任何点击）
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" auto_drink.py --dry-run
echo.
echo 预览已结束。按任意键关闭窗口。
pause >nul
