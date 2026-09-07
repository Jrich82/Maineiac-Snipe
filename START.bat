@echo off
echo ================================
echo   MAINEIAC SNIPE - Starting up
echo ================================
echo.

REM Start the bot API in a new window
start "Maineiac Bot" cmd /k "cd /d %~dp0 && python -m uvicorn api.server:app --host 127.0.0.1 --port 8000"

REM Wait 3 seconds for bot to start
timeout /t 3 /nobreak > nul

REM Start the dashboard in a new window
start "Maineiac Dashboard" cmd /k "cd /d %~dp0dashboard && npm run dev"

REM Wait 3 seconds for dashboard to start
timeout /t 3 /nobreak > nul

REM Open browser
start http://localhost:5173

echo.
echo Both windows are running!
echo Bot API:   http://localhost:8000
echo Dashboard: http://localhost:5173
echo.
echo Close the two PowerShell windows to stop everything.
pause
