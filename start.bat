@echo off
cd /d "%~dp0"
echo Starting Contest Tracker...
start "" /b cmd /c "timeout /t 2 /nobreak >nul && start http://127.0.0.1:8765"
".venv\Scripts\python.exe" app.py
pause
