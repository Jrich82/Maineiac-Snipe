@echo off
REM Double-click to start everything: preflight, bot API, dashboard, browser.
REM Ctrl+C in this window stops the bot. For other commands see CHEATSHEET.md
REM or run: maineiac help
cd /d %~dp0
call "%~dp0maineiac.bat" start
pause
