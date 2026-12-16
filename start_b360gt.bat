@echo off
chcp 65001 >nul
title AIO LCD Studio - Valkyrie B360-GT
cd /d "%~dp0"
echo Dang khoi dong AIO LCD Studio (http://127.0.0.1:8765) ...
echo Nhan Ctrl+C hoac dong cua so nay khi muon tat stream.
echo.
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" web_app.py %*
) else (
    python web_app.py %*
)
if errorlevel 1 (
    echo.
    echo [!] App dung do co loi. Xem thong bao phia tren.
    pause
)
