"""PyInstaller 打包共享配置（onedir / onefile 唯一事实来源）

方案：把 datas、hiddenimports、excludes、Qt 二进制剪枝全部集中到这里，
两个 spec 文件只保留「产物形态」（单目录 / 单文件）的差异声明。

为什么不在 spec 里 import 本模块：PyInstaller 执行 spec 时只把 spec 所在
目录加入 sys.path，`import build_common` 可用；但仍需保证在任意 cwd 下
构建都能工作，故 spec 里显式 sys.path.insert(SPECPATH)。

历史背景：项目曾有四份 spec（superadb_*.spec 与 超级ADB*.spec），内容
高度相似但细节不一致——旧版仍引用已被代码弃用的 scrcpy-server-v2.4.jar，
且 hiddenimports 与实际依赖不符。四份并存导致每次调 excludes 都要改多处、
遗漏即产生运行时缺模块或产物膨胀。本模块统一为单一来源。
"""

import os
import sys

# 项目根：本文件位于 <root>/build_common.py
PROJ = os.path.dirname(os.path.abspath(__file__))

# ---------------- 基础数据文件 ----------------

def base_datas():
    """随包分发的资源与二进制（与产物形态无关）"""
    datas = [
        (os.path.join(PROJ, 'app', 'ui', 'icon.ico'), 'app/ui'),
        # scrcpy-server jar：投屏核心。代码只使用 1.25 与 3.2 两个版本
        # （见 scrcpy_service.JAR_SHA256），v2.4 未被引用故不打包。
        (os.path.join(PROJ, 'vendor', 'scrcpy-server-v1.25.jar'), 'vendor'),
        (os.path.join(PROJ, 'vendor', 'scrcpy-server-v3.2.jar'), 'vendor'),
        # monkey 悬浮窗 APK：monkey 测试期间在车机上显示进度/统计。
        # 缺失时 monkey_overlay.apk_available() 返回 False，功能静默降级
        # （不影响 monkey 测试本身），故与 scrcpy jar 同等对待必须打包。
        (os.path.join(PROJ, 'vendor', 'monkey-overlay.apk'), 'vendor'),
        # adb 运行时：目标机器无 PATH 时由 find_adb 兜底
        (os.path.join(PROJ, 'adb.exe'), '.'),
        (os.path.join(PROJ, 'AdbWinApi.dll'), '.'),
        (os.path.join(PROJ, 'AdbWinUsbApi.dll'), '.'),
        # SeedKey 32 位辅助程序：主程序 64 位无法加载 32 位 SeedKey DLL
        # （WinError 193）。先用 build_seedkey_helper.bat 构建此 exe
        (os.path.join(PROJ, 'app', 'core', 'services', 'seedkey_helper32.exe'),
         'app/core/services'),
        (os.path.join(PROJ, 'app', 'core', 'services', 'seedkey_helper.py'),
         'app/core/services'),
    ]
    # libmpv 硬解渲染 DLL（约 120MB，静态链接全部解码器）。
    # 默认**不随包分发**：体积占整个分发包三成以上，而它只是「硬解投屏」
    # 的加速路径——缺失时 ensure_mpv_dll 返回 None，_try_setup_mpv 捕获后
    # 自动回退 PyAV 软解，功能完整、仅 CPU 占用略高。
    # 需要硬解：设 SUPERADB_BUNDLE_MPV=1 重新构建，或把 _mpvdev/ 放到
    # exe 同级（ensure_mpv_dll 会在 exe 目录查找）。
    if os.environ.get('SUPERADB_BUNDLE_MPV') == '1':
        datas.append(
            (os.path.join(PROJ, '_mpvdev', 'libmpv-2.dll'), '_mpvdev'))
    return datas


def zlg_library_datas():
    """周立功 CAN 的 library 目录（zlgcan.dll + bitrate.cfg.yaml 等）

    该目录不在 PyPI wheel 内，需从 rust-can 仓库 zlg-lib 分支获取后放到
    项目根的 library/。缺失时跳过多——程序照常启动，仅 ZLG 厂商不可用。

    仅收集 windows/：本程序只跑 Windows，library/linux 下的 .so、PDF 手册、
    头文件全部无用（约 8MB）。
    """
    out = []
    lib_dir = os.path.join(PROJ, 'library')
    if not os.path.isdir(lib_dir):
        return out
    for root, dirs, files in os.walk(lib_dir):
        rel = os.path.relpath(root, PROJ).replace('\\', '/')
        if rel.split('/')[0:2] == ['library', 'linux']:
            # 截断递归：仅 continue 虽不会收文件，os.walk 仍会遍历
            # library/linux/** 的每一级子目录（手册目录层级较深）
            dirs[:] = []
            continue
        for f in files:
            out.append((os.path.join(root, f),
                        os.path.relpath(root, PROJ)))
    return out


def all_datas():
    """完整 datas 列表 = 基础资源 + ZLG 驱动"""
    return base_datas() + zlg_library_datas()


# ---------------- 模块收集 ----------------

# 静态分析容易漏掉的动态导入（try/except 内 import、.pyd 扩展）
HIDDEN_IMPORTS = [
    'py7zr',     # 内存写入服务的 7z 压缩（函数内 import）
    'openpyxl',  # 诊断用例 Excel 导入导出
    'PIL',       # 截图处理
    'av',        # PyAV 视频解码（投屏软解路径）
    'shiboken6',  # PySide6 绑定层
    # 周立功 CAN：zlgcan 的 import 在 try/except 里，静态分析可能漏掉。
    # zlgcan_driver 是 Rust 编译的 .pyd 扩展，需显式声明。
    'zlgcan',
    'zlgcan_driver',
    'can',
]

# 明确排除的模块。注意 excludes 只作用于 Python 模块，Qt 二进制需在
# _prune_qt_binaries 里另行过滤。
EXCLUDES = [
    'pytest', 'tests',
    'lxml', 'defusedxml',  # openpyxl 可选加速依赖，有标准库回退
    # 未使用的 Qt 模块（本应用仅用 Widgets/Gui/Core）
    'PySide6.QtQuick', 'PySide6.QtQuick3D', 'PySide6.QtQml',
    'PySide6.QtQmlMeta', 'PySide6.QtPdf', 'PySide6.QtNetwork',
    'PySide6.QtNetworkAuth', 'PySide6.QtWebEngineCore',
    'PySide6.QtWebEngineWidgets', 'PySide6.QtMultimedia',
    'PySide6.QtMultimediaWidgets', 'PySide6.QtSvg', 'PySide6.QtSvgWidgets',
    'PySide6.QtOpenGL', 'PySide6.QtOpenGLWidgets', 'PySide6.QtSql',
    'PySide6.QtTest', 'PySide6.QtDesigner', 'PySide6.QtCharts',
    'PySide6.QtDataVisualization', 'PySide6.Qt3DCore', 'PySide6.Qt3DRender',
    'PySide6.Qt3DInput', 'PySide6.Qt3DLogic', 'PySide6.Qt3DAnimation',
    'PySide6.Qt3DExtras', 'PySide6.QtSensors', 'PySide6.QtPositioning',
    'PySide6.QtLocation', 'PySide6.QtBluetooth', 'PySide6.QtNfc',
    'PySide6.QtSerialPort', 'PySide6.QtWebSockets', 'PySide6.QtWebChannel',
    'PySide6.QtRemoteObjects', 'PySide6.QtScxml', 'PySide6.QtStateMachine',
    'PySide6.QtUiTools', 'PySide6.QtHelp', 'PySide6.QtTextToSpeech',
    'PySide6.QtPdfWidgets', 'PySide6.QtGraphs', 'PySide6.QtGraphsWidgets',
    'PySide6.QtHttpServer', 'PySide6.QtSpatialAudio', 'PySide6.QtQr',
    'PySide6.QtQuickWidgets', 'PySide6.QtQuickControls2',
    # 其他未用
    'tkinter', 'unittest', 'pydoc_data',
]


# ---------------- Qt 二进制剪枝 ----------------

def prune_qt_binaries(binaries):
    """剪除运行期用不到的 Qt 二进制，控制体积（约 40MB）

    - opengl32sw：软件 OpenGL 渲染回退，本应用走 D3D/系统 OpenGL
    - Qt6Quick/Qml/Pdf/Svg/Network/OpenGL/VirtualKeyboard DLL：
      excludes 只作用于 Python 模块，Qt 二进制需在此过滤
    - qpdf/qsvg/tga/tiff/wbmp/webp/icns/gif 图片插件：
      仅 png/jpg/ico（qico 用于应用图标）
    - qdirect2d/qminimal 平台插件：qwindows 是实际渲染路径
    - **保留 qoffscreen**：约 100KB，但它是无人值守自动化验证的唯一途径
      ——排障脚本/回归测试常设 QT_QPA_PLATFORM=offscreen 在无桌面环境下
      启动。删掉它会让这类验证直接报 "no Qt platform plugin could be
      initialized"，把「构建产物是否可用」的自动化检查全部废掉。
    - 虚拟键盘插件/全部翻译文件（中文界面无需 .qm）
    """
    drop_dlls = {
        'opengl32sw.dll', 'Qt6Quick.dll', 'Qt6Qml.dll', 'Qt6QmlMeta.dll',
        'Qt6QmlModels.dll', 'Qt6QmlWorkerScript.dll', 'Qt6Pdf.dll',
        'Qt6Svg.dll', 'Qt6Network.dll', 'Qt6OpenGL.dll',
        'Qt6VirtualKeyboard.dll',
    }
    # 注意：qoffscreen.dll / qwindows.dll 不在此列
    drop_plugin_dirs = ('iconengines', 'platforminputcontexts',
                        'networkinformation', 'tls')
    drop_plugins = {'qpdf.dll', 'qsvg.dll', 'qtga.dll', 'qtiff.dll',
                    'qwbmp.dll', 'qwebp.dll', 'qicns.dll', 'qgif.dll',
                    'qdirect2d.dll', 'qminimal.dll',
                    'qtuiotouchplugin.dll'}
    out = []
    for dest, src, typ in binaries:
        name = os.path.basename(dest)
        if name in drop_dlls:
            continue
        parts = dest.replace('/', os.sep).split(os.sep)
        if ('PySide6' in parts and 'plugins' in parts
                and any(p in drop_plugin_dirs for p in parts)):
            continue
        if name in drop_plugins:
            continue
        if 'PySide6' in parts and 'translations' in parts:
            continue
        out.append((dest, src, typ))
    return out


def prune_datas(datas):
    """剔除 datas 中不需要的内容（当前为空操作，保留接口便于后续扩展）

    许可证目录、示例文件等如需剥离，在此追加规则即可，两个 spec 自动生效。
    """
    return datas


def ensure_spec_importable(spec_path):
    """把项目根加入 sys.path，使 spec 能 import build_common

    PyInstaller 执行 spec 时 sys.path[0] 是 spec 所在目录，但为防某些
    调用方式（绝对路径传入、不同 cwd）失效，这里显式补一次。
    """
    root = os.path.dirname(os.path.abspath(spec_path))
    if root not in sys.path:
        sys.path.insert(0, root)
    return root
