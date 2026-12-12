@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" (
    start "" ".venv\Scripts\pythonw.exe" PukeyTrainer.py
) else (
    start "" pyw -3.12 PukeyTrainer.py
)
exit /b 0
