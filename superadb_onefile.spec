# -*- mode: python ; coding: utf-8 -*-
"""超级ADB onefile 打包配置（单文件版：单 exe 分发，启动稍慢）

本文件只声明「产物形态」差异，全部共享配置（datas / hiddenimports /
excludes / Qt 二进制剪枝）集中在 build_common.py——那是唯一事实来源。
需要调整打包内容时改 build_common.py，两个 spec 自动同步。

onefile 独有的体积敏感点：每次启动都要把整包解压到临时目录，所以
libmpv（约 120MB）默认不打包，缺失时自动回退 PyAV 软解。

构建：
    python -m PyInstaller superadb_onefile.spec --noconfirm
产物：
    dist/SuperADB_onefile.exe
带硬解 mpv：
    set SUPERADB_BUNDLE_MPV=1 && python -m PyInstaller superadb_onefile.spec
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
    a.binaries,
    a.datas,
    [],
    name='SuperADB_onefile',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    runtime_tmpdir=None,
    console=False,
    icon=os.path.join(PROJ, 'app', 'ui', 'icon.ico'),
)
