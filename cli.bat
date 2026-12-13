@echo off
REM SuperADB CLI launcher (ASCII only - cmd reads .bat as ANSI before chcp)
REM
REM Solves three real Windows obstacles:
REM   1. python.exe may not be on PATH (set SUPERADB_PYTHON to override)
REM   2. Install path may contain CJK chars and spaces
REM   3. Console defaults to GBK; switch to UTF-8 for Chinese output
REM
REM Usage: cli.bat adb devices
REM        cli.bat monkey run --packages com.x --duration 480
REM        cli.bat diag run --cases cases.xlsx --port COM3 --out result.csv

chcp 65001 >nul
cd /d "%~dp0"

set "PY=%SUPERADB_PYTHON%"
if not defined PY set "PY=python"

"%PY%" -m app.cli %*
exit /b %ERRORLEVEL%