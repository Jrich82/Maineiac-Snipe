@echo off
REM Maineiac-Snipe shortcut. Examples:
REM   maineiac start        maineiac doctor      maineiac status
REM   maineiac summary      maineiac sweep       maineiac verify
REM
REM Prefers .venv if one exists. A bare "python" picks up whatever is first on
REM PATH, which is usually a system install with none of the requirements in it,
REM and every command then dies with ModuleNotFoundError: solders.
cd /d %~dp0
if exist "%~dp0.venv\Scripts\python.exe" (
    "%~dp0.venv\Scripts\python.exe" -m bot.cli %*
) else (
    python -m bot.cli %*
)
