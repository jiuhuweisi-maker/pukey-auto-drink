@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 打包并发布 Bistro Trainer

set "PY=.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
if not exist "%PY%" if not exist ".venv\Scripts\python.exe" set "PY=py -3"

echo ============================================================
echo   一键流程：全量单测 -^> PyInstaller 打包 -^> 压缩 -^> 打 tag -^> 发 Release
echo   参数： --skip-tests  跳过单测
echo          --no-upload   只本地打包
echo          --tag v1.3.0  指定发布 tag
echo          --force       允许工作区有未提交改动
echo ============================================================
echo.

"%PY%" "packaging\make_release.py" %*
if errorlevel 1 (
    echo.
    echo [失败] 见上方输出，未完成发版。
    pause
    exit /b 1
)
echo.
echo [完成] 见上方 Release 链接。
pause
