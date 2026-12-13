@echo off
rem 用 %~dp0 自适应脚本所在目录，不写死项目路径。
rem Python 优先取环境变量 SUPERADB_PYTHON（便于切换 3.9/3.13），
rem 否则用 PATH 里的 python；都不用绝对硬编码路径，换机器不用改脚本。
chcp 65001 >nul 2>&1
cd /d "%~dp0"

set "PY=%SUPERADB_PYTHON%"
if not defined PY set "PY=python"

"%PY%" main.py > _err.txt 2>&1
if errorlevel 1 (
    echo 启动失败，详见 _err.txt
    type _err.txt
    pause
    exit /b 1
)
