@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 打包 Bistro · PukeyTrainer.exe

if not exist ".venv\Scripts\pyinstaller.exe" (
    echo [错误] 未找到 .venv\Scripts\pyinstaller.exe，请先创建 Python 3.12 虚拟环境并安装 requirements.txt
    pause
    exit /b 1
)

echo [1/2] 清理旧打包缓存...
if exist "build" rmdir /s /q "build"
if exist "dist\PukeyTrainer" rmdir /s /q "dist\PukeyTrainer"

echo [2/2] 开始 PyInstaller 打包（含 ui、assets、data、ue4ss_bridge、pywebview、rapidocr_onnxruntime 模型）...
set "ICON_ARG="
if exist "packaging\app.ico" set "ICON_ARG=--icon packaging\app.ico"
".venv\Scripts\pyinstaller.exe" --noconfirm --onedir --windowed --name "PukeyTrainer" %ICON_ARG% ^
  --add-data "ui;ui" ^
  --add-data "assets;assets" ^
  --add-data "data;data" ^
  --add-data "ue4ss_bridge;ue4ss_bridge" ^
  --collect-all webview ^
  --collect-all rapidocr_onnxruntime ^
  --collect-all onnxruntime ^
  PukeyTrainer.py

if errorlevel 1 (
    echo [失败] 打包过程中出现错误，请检查上方输出。
    pause
    exit /b 1
)

echo.
echo [成功] 打包完成！输出目录：dist\PukeyTrainer\PukeyTrainer.exe
pause
