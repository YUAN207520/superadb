# -*- mode: python ; coding: utf-8 -*-
"""超级ADB onedir 打包配置（目录版：启动快，便于排障/换 adb）

本文件只声明「产物形态」差异，全部共享配置（datas / hiddenimports /
excludes / Qt 二进制剪枝）集中在 build_common.py——那是唯一事实来源。
需要调整打包内容时改 build_common.py，两个 spec 自动同步。

构建：
    python -m PyInstaller superadb_onedir.spec --noconfirm
产物：
    dist/SuperADB/SuperADB.exe + _internal/
带硬解 mpv：
    set SUPERADB_BUNDLE_MPV=1 && python -m PyInstaller superadb_onedir.spec
"""
import os
import sys

PROJ = os.path.abspath(SPECPATH)
if PROJ not in sys.path:
    sys.path.insert(0, PROJ)

import build_common as BC

block_cipher = None

a = Analysis(
    [os.path.join(PROJ, 'main.py')],
    pathex=[PROJ],
    binaries=[],
    datas=BC.prune_datas(BC.all_datas()),
    hiddenimports=BC.HIDDEN_IMPORTS,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=BC.EXCLUDES,
    noarchive=False,
)

pyz = PYZ(a.pure, a.zipped_data, cipher=block_cipher)

a.binaries = BC.prune_qt_binaries(a.binaries)
a.datas = [(d, s, t) for d, s, t in a.datas
           if not d.replace('/', os.sep).split(os.sep).count('translations')]

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='SuperADB',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    icon=os.path.join(PROJ, 'app', 'ui', 'icon.ico'),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='SuperADB',
)
