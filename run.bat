@echo off
REM myAISky - backend server launcher (Windows)
cd /d "%~dp0"
if exist ".venv\Scripts\activate.bat" call ".venv\Scripts\activate.bat"
python -m uvicorn backend.main:app --reload --host 127.0.0.1 --port 8000
