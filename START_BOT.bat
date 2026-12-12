@echo off
chcp 65001 >nul
cd /d "%~dp0"
title 酒诡代打 v3 - 自动运行中（关掉此窗口即停止）
echo 酒诡代打 v3 启动
echo 游戏窗口会自动切到最前；纯截图识别，PrintWindow 抓图不怕被挡。
echo 完整流程：点“和梵一决胜负”→ 开场对话 → 喝酒选杯(安全优先)
echo   → 喝酒动画(点跳过) → 技能牌(按攻略出牌) → 问号选杯 → 规则/弃牌
echo   → 回到 3D 探索场景（一把打完）自动停止。
echo 核心策略：自己绝不超限，把恶魔灌过上限；危险回合用免饮牌。
echo 日志写入 run.log，紧急停止：鼠标甩到屏幕左上角 或 Ctrl+C。
echo.
"C:\Users\ASUS\.workbuddy\binaries\python\versions\3.13.12\python.exe" -u auto_drink.py --timeout 420 --interval 0.2
echo.
echo 脚本已结束。按任意键关闭窗口。
pause >nul
