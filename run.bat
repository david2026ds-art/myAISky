@echo off
REM ============================================================
REM  myAISky - FastAPI backend launcher (Windows)
REM  Double-click or run "run.bat" from the project root.
REM ============================================================
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [ERROR] Python not found. Install Python 3.9+ from https://www.python.org and check "Add to PATH".
    pause
    exit /b 1
)

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] Creating virtual environment .venv ...
    python -m venv .venv || (echo [ERROR] venv creation failed & pause & exit /b 1)
)

echo [2/3] Installing requirements ...
".venv\Scripts\python.exe" -m pip install -q --disable-pip-version-check -r requirements.txt || (echo [ERROR] pip install failed & pause & exit /b 1)

echo [3/3] Starting myAISky server ...
echo   Dashboard : http://127.0.0.1:8000
echo   API Docs  : http://127.0.0.1:8000/docs
echo   Stop      : Ctrl + C
echo.
start "" /b powershell -NoProfile -Command "Start-Sleep 3; Start-Process 'http://127.0.0.1:8000'"
".venv\Scripts\python.exe" -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000

pause
endlocal
