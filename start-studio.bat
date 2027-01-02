@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

echo ==========================================================
echo   SliceThePrompt - 3D-Pruefstand
echo ==========================================================

set "PY_EXE="
if exist "%~dp0.venv\Lib\site-packages\numpy" if exist "%~dp0.venv\Scripts\python.exe" (
    set "PY_EXE=%~dp0.venv\Scripts\python.exe"
)

if not defined PY_EXE (
    REM In einer Git-Worktree-Kopie liegt .venv meist im Hauptordner nebenan
    for /f "delims=" %%G in ('git rev-parse --git-common-dir 2^>nul') do (
        set "GIT_COMMON=%%G"
        set "GIT_COMMON=!GIT_COMMON:/=\!"
        for %%I in ("!GIT_COMMON!") do (
            if exist "%%~dpI.venv\Scripts\python.exe" set "PY_EXE=%%~dpI.venv\Scripts\python.exe"
        )
    )
)

if not defined PY_EXE (
    if exist "%~dp0..\slicetheprompt\.venv\Scripts\python.exe" (
        set "PY_EXE=%~dp0..\slicetheprompt\.venv\Scripts\python.exe"
    )
)

REM Aktuellen Ordner zuerst in PYTHONPATH setzen, damit immer der lokale Stand (auch im Worktree) laeuft
set "PYTHONPATH=%~dp0;%PYTHONPATH%"

if defined PY_EXE (
    "%PY_EXE%" -m slicetheprompt.cli ui %*
) else (
    uv run --no-sync python -m slicetheprompt.cli ui %*
)

if errorlevel 1 (
    echo.
    echo Ein Fehler ist aufgetreten - Fehlercode: %ERRORLEVEL%
    pause
)
