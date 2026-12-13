@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 酒诡代打 · CLI 模式（关掉此窗口即停止）
echo 酒诡代打 CLI 启动（截图识别 + UE4SS 桥接）
echo 完整流程：点“和梵一决胜负”→ 开场对话 → 喝酒选杯(安全优先)
echo   → 喝酒动画(点跳过) → 技能牌(按攻略出牌) → 问号选杯 → 规则/弃牌
echo   → 回到 3D 探索场景（一把打完）自动停止。
echo 日志写入 run.log，紧急停止：鼠标甩到屏幕左上角 或 Ctrl+C。
echo.
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" -u auto_drink.py --timeout 420 --interval 0.2
echo.
echo 脚本已结束。按任意键关闭窗口。
pause >nul
