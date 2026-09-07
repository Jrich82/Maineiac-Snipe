@echo off
REM Maineiac-Snipe shortcut. Examples:
REM   maineiac start        maineiac doctor      maineiac status
REM   maineiac summary      maineiac sweep       maineiac verify
cd /d %~dp0
python -m bot.cli %*
