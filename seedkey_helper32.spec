# -*- mode: python ; coding: utf-8 -*-
"""
SeedKey 32 位辅助程序打包（PyInstaller onefile）

用途：主程序是 64 位，无法加载 32 位 SeedKey DLL（WinError 193）。
本 spec 用 32 位 Python 编出 seedkey_helper32.exe，随主程序一起分发，
由 SeedKeyProvider 在需要时以子进程调用。

构建（必须用 32 位解释器）：
    "C:\Program Files (x86)\Python39-32\python.exe" -m PyInstaller \
        --noconfirm --clean seedkey_helper32.spec

产物：dist/seedkey_helper32.exe（约 6~8MB）
"""

import os

PROJ = os.path.abspath(SPECPATH)

a = Analysis(
    [os.path.join(PROJ, 'app', 'core', 'services', 'seedkey_helper.py')],
    pathex=[PROJ],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # 纯 ctypes/stdlib 脚本：把能砍的全砍掉，控制体积
    excludes=[
        'tkinter', 'unittest', 'pydoc_data', 'test',
        'xml', 'email', 'html', 'http', 'urllib', 'ssl', 'socket',
        'sqlite3', 'multiprocessing', 'asyncio', 'concurrent',
        'logging', 'argparse', 'unittest', 'pytest',
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='seedkey_helper32',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
runtime_tmpdir=None,
    # 必须 console=True：windowed 子系统下 sys.stdout 为 None，
    # print 的 JSON 无法被父进程捕获。父进程用 CREATE_NO_WINDOW 起子进程，
    # 因此不会闪黑窗。
    console=True,
    icon=None,
)