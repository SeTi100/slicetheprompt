@echo off
chcp 65001 >nul
title Druck starten (Kobra S1)
set PYTHONUTF8=1
cd /d "%~dp0..\.."
uv run --no-sync python "%~dp0druck_start.py" %*
echo.
pause
