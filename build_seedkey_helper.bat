@echo off
chcp 936 >nul
setlocal

REM ===================================================================
REM  SeedKey 32 位辅助程序构建脚本
REM
REM  为什么需要：主程序跑在 64 位 Python 上，而车辆厂商提供的 SeedKey
REM  DLL 绝大多数是 32 位（Vector/CANoe 时代的产物）。64 位进程用
REM  ctypes.WinDLL 加载 32 位 DLL 会报 WinError 193。本脚本用 32 位
REM  Python 编出一个独立小 exe，主程序在计算 key 时以子进程调用它。
REM
REM  前置条件：系统装有 32 位 Python 3.x（解释器名含 "-32"）
REM  输出：app\core\services\seedkey_helper32.exe（约 3.2MB）
REM ===================================================================

set "PROJ=%~dp0"
cd /d "%PROJ%"

REM ---- 自动定位 32 位 Python ----
set "PY32="
if defined PYTHON32 (
    if exist "%PYTHON32%" set "PY32=%PYTHON32%"
)
if not defined PY32 (
    for %%P in (
        "C:\Program Files (x86)\Python39-32\python.exe"
        "C:\Program Files (x86)\Python38-32\python.exe"
        "C:\Program Files (x86)\Python310-32\python.exe"
        "C:\Program Files (x86)\Python311-32\python.exe"
        "C:\Program Files (x86)\Python312-32\python.exe"
        "C:\Python39-32\python.exe"
        "C:\Python310-32\python.exe"
    ) do (
        if not defined PY32 (
            if exist %%P set "PY32=%%~P"
        )
    )
)

if not defined PY32 (
    echo [错误] 未找到 32 位 Python 解释器。
    echo.
    echo 请安装 32 位 Python 3.x，或设置环境变量指向它：
    echo     set PYTHON32=C:\path\to\python.exe
    echo.
    echo 下载：https://www.python.org/downloads/windows/
    echo        （选 "Windows installer (32-bit)"）
    exit /b 1
)

echo [1/3] 使用 32 位解释器: %PY32%
"%PY32%" -c "import sys; sys.exit(0 if sys.maxsize<=2**32 else 1)"
if errorlevel 1 (
    echo [错误] 该 Python 不是 32 位，请检查 PYTHON32 设置。
    exit /b 1
)

REM ---- 确保 PyInstaller 可用 ----
"%PY32%" -c "import PyInstaller" >nul 2>&1
if errorlevel 1 (
    echo [2/3] 安装 PyInstaller 到 32 位环境...
    "%PY32%" -m pip install pyinstaller --quiet --disable-pip-version-check
    if errorlevel 1 (
        echo [错误] PyInstaller 安装失败，请检查网络或 pip 源。
        exit /b 1
    )
) else (
    echo [2/3] PyInstaller 已就绪
)

REM ---- 构建 ----
echo [3/3] 构建 seedkey_helper32.exe ...
"%PY32%" -m PyInstaller --noconfirm --clean ^
    --distpath "%PROJ%dist_helper32" ^
    --workpath "%PROJ%build_helper32" ^
    "%PROJ%seedkey_helper32.spec"
if errorlevel 1 (
    echo [错误] 构建失败，详见上方日志。
    exit /b 1
)

if not exist "%PROJ%dist_helper32\seedkey_helper32.exe" (
    echo [错误] 未生成 dist_helper32\seedkey_helper32.exe
    exit /b 1
)

REM ---- 复制到模块目录，供打包和开发态共同使用 ----
copy /y "%PROJ%dist_helper32\seedkey_helper32.exe" ^
        "%PROJ%app\core\services\seedkey_helper32.exe" >nul
if errorlevel 1 (
    echo [错误] 复制到 app\core\services 失败。
    exit /b 1
)

echo.
echo ============================================================
echo  构建完成
echo    dist_helper32\seedkey_helper32.exe
echo    app\core\services\seedkey_helper32.exe  ^(已同步^)
echo.
echo  下一步：正常执行主程序打包（spec 已包含此文件）
echo ============================================================
endlocal
exit /b 0