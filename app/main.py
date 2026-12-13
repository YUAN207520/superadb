"""
超级ADB - 应用主入口
"""

import logging
import os
import sys
import threading
import traceback
from datetime import datetime

# 确保能找到 app 模块
if not getattr(sys, 'frozen', False):
    _base_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if _base_path not in sys.path:
        sys.path.insert(0, _base_path)

# 配置日志（控制台 + 文件延迟初始化，main() 中 os.chdir 后再确定文件路径）
_log_file = None
_file_handler = None
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(name)s:%(lineno)d - %(message)s',
    handlers=[logging.StreamHandler()],
)
logger = logging.getLogger("超级ADB")

# 日志目录解析依赖程序目录判定，必须在 sys.path 设置之后导入
from app.core import paths as app_paths


def _cleanup_stale_meipass():
    """清理 PyInstaller onefile 残留的 _MEI 临时目录。

    退出时 bootloader 删除解压目录可能因杀软瞬时锁定文件而失败
    （打印 "Failed to remove temporary directory"），残留目录会
    在 Temp 累积。启动时删除超过 24h 的旧 _MEI* 目录——正在运行的
    其他实例的 _MEI（含本进程 sys._MEIPASS）创建时间必小于 24h，
    不会误删；目录被占用时 rmtree 静默跳过。
    """
    if not getattr(sys, 'frozen', False):
        return
    import glob as _glob
    import shutil as _shutil
    import tempfile
    import time as _time
    try:
        current = os.path.abspath(getattr(sys, "_MEIPASS", ""))
        cutoff = _time.time() - 24 * 3600
        for d in _glob.glob(os.path.join(tempfile.gettempdir(), "_MEI*")):
            try:
                if os.path.abspath(d) == current:
                    continue
                if os.path.getmtime(d) < cutoff:
                    _shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass  # 被占用/无权限，留给下次
    except Exception:
        pass  # 清理失败绝不阻断启动


def _setup_file_logging(log_dir: str):
    """在确定工作目录后添加文件日志 handler"""
    global _file_handler
    # 先移除旧的 file handler（热重启场景）
    if _file_handler is not None:
        root = logging.getLogger()
        try:
            root.removeHandler(_file_handler)
        except Exception:
            pass
    try:
        os.makedirs(log_dir, exist_ok=True)
        log_path = os.path.join(log_dir, "_app.log")
        # 轮转：单文件 2MB，保留 5 个备份——数天长跑（车机稳定性测试）
        # 约 12MB 回溯窗口，兼顾排障与磁盘占用
        from logging.handlers import RotatingFileHandler
        _file_handler = RotatingFileHandler(
            log_path, encoding='utf-8', maxBytes=2*1024*1024, backupCount=5)
        _file_handler.setFormatter(logging.Formatter(
            '%(asctime)s [%(levelname)s] %(name)s:%(lineno)d - %(message)s'))
        logging.getLogger().addHandler(_file_handler)
    except Exception as e:
        # 日志文件创建失败不应阻断启动
        logging.getLogger("超级ADB").warning(f"无法创建日志文件: {e}")


_crash_file = None


def _setup_faulthandler(data_dir: str):
    """native 崩溃兜底：把 C 层段错误/访问违例的 Python 栈落盘

    Python 层异常有 excepthook 兜住，但 ctypes 调用的 DLL（libmpv）、
    PyAV/OpenGL 驱动等 native 崩溃会直接杀死进程，Python 根本来不及
    记录——表现为「程序突然消失，日志最后一行还停在正常运行」。这类
    问题没有栈就无从查起。

    faulthandler 把 native 信号（SIGSEGV/SIGSEGV/SIGABRT）发生时的
    全部线程 Python 栈写入文件。投屏退出那个 access violation 正是
    靠这类机制才定位到 _schedule_mpv_health_check。
    """
    global _crash_file
    try:
        import faulthandler
        crash_dir = os.path.join(data_dir, "crash")
        os.makedirs(crash_dir, exist_ok=True)
        # 按启动时间命名：多次崩溃各自留档，不会被覆盖
        name = f"crash_{datetime.now():%Y%m%d_%H%M%S}.log"
        path = os.path.join(crash_dir, name)
        _crash_file = open(path, "a", encoding="utf-8")
        faulthandler.enable(file=_crash_file, all_threads=True)
        logging.getLogger("超级ADB").info(f"native 崩溃栈将写入: {path}")
    except Exception as e:
        logging.getLogger("超级ADB").warning(f"faulthandler 启动失败: {e}")


from PySide6.QtCore import QRect, QSharedMemory
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication


def get_icon_path() -> str | None:
    """获取图标路径"""
    if getattr(sys, 'frozen', False):
        # getattr 防御：frozen 但缺 _MEIPASS（非标准打包器）时回退 exe 目录
        meipass = getattr(sys, "_MEIPASS", None)
        icon_path = os.path.join(meipass, "app", "ui", "icon.ico") if meipass \
            else os.path.join(os.path.dirname(sys.executable), "app", "ui", "icon.ico")
        if os.path.exists(icon_path):
            return icon_path
        exe_dir = os.path.dirname(sys.executable)
        icon_path = os.path.join(exe_dir, "app", "ui", "icon.ico")
        if os.path.exists(icon_path):
            return icon_path
    else:
        base_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        icon_path = os.path.join(base_path, "app", "ui", "icon.ico")
        if os.path.exists(icon_path):
            return icon_path
    return None


def handle_exception(exc_type, exc_value, exc_traceback):
    """全局异常处理"""
    if issubclass(exc_type, KeyboardInterrupt):
        logger.info("程序被用户中断 (Ctrl+C)")
        return
    logger.error(f"未捕获的异常: {exc_type.__name__}: {exc_value}")
    logger.error("".join(traceback.format_exception(exc_type, exc_value, exc_traceback)))


def handle_thread_exception(args):
    """工作线程未捕获异常钩子：默认只打印到 stderr，长跑排障时
    后台线程的异常栈不会进日志文件"""
    if issubclass(args.exc_type, SystemExit):
        return
    logger.error(
        f"工作线程未捕获异常({args.name}): "
        f"{args.exc_type.__name__}: {args.exc_value}")
    logger.error("".join(traceback.format_exception(
        args.exc_type, args.exc_value, args.exc_traceback)))


def _offer_legacy_migration():
    """便携模式下发现旧版用户级配置时静默迁移（一次性）

    旧版本把配置写到 %APPDATA%\\超级ADB。改为便携优先后，老用户升级
    会看到「设置、用例库、快捷指令全没了」——自动迁移避免数据丢失。
    只在便携模式且目标位置尚无数据库时触发，因此迁移过的用户不会被
    反复打扰。

    不弹窗询问：迁移只做复制（原数据保留不删），失败也只是回到「使用
    全新配置」的原有行为，没有需要用户决策的破坏性后果。首次启动即
    打断用户反而更差。
    """
    try:
        legacy_db = app_paths.has_legacy_user_data()
    except Exception:
        logger.exception("检测历史配置失败")
        return
    if not legacy_db:
        return
    logger.info("检测到旧版配置（%s），自动迁移到便携目录", legacy_db)
    if app_paths.migrate_legacy_data(legacy_db):
        logger.info("旧配置已复制到便携目录: %s（原数据保留）",
                    app_paths.data_dir())
    else:
        logger.warning("自动迁移旧配置未成功，将使用全新配置启动")


def main():
    """主函数"""
    sys.excepthook = handle_exception
    threading.excepthook = handle_thread_exception

    is_autostart = "--autostart" in sys.argv
    logger.info("启动超级ADB应用" + (" (自启动模式)" if is_autostart else ""))

    # 切换工作目录到项目根
    if getattr(sys, 'frozen', False):
        # getattr 防御：frozen 但缺 _MEIPASS 时回退 exe 所在目录
        base_path = getattr(sys, "_MEIPASS", None) \
            or os.path.dirname(sys.executable)
    else:
        base_path = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    # 日志与配置同放一个数据根（便携优先，见 app/core/paths.py）：
    # 用户拷走整个程序目录后日志跟着走，报障时不用再去 %LOCALAPPDATA% 找
    log_dir = app_paths.data_dir()
    # 全局切换 cwd：下游存在依赖相对路径的行为（子进程继承 cwd 的文件
    # 读写、未显式传绝对路径的资源加载等），逐个改造为显式传递 base_path
    # 侵入面大、回归风险高，故保留 chdir。风险：影响本进程及此后派生的
    # 所有子进程的相对路径解析基准——新增代码一律使用绝对路径，勿依赖 cwd
    os.chdir(base_path)

    # 工作目录确定后初始化文件日志
    _setup_file_logging(log_dir)
    logger.info(f"日志文件位置: {os.path.join(log_dir, '_app.log')}")
    # native 崩溃栈与日志同目录（data/crash/），诊断包会一起收集
    _setup_faulthandler(log_dir)

    # 清理上次退出可能残留的 _MEI 临时目录（onefile 解压目录偶发删除失败）
    _cleanup_stale_meipass()

    # 从 argv 移除自启动标记，防止 Qt 解析未知参数告警及未来版本语义冲突
    argv = [a for a in sys.argv if a != "--autostart"]
    app = QApplication(argv)
    app.setApplicationName("超级ADB")
    app.setStyle('Fusion')
    app.setQuitOnLastWindowClosed(False)

    # 便携化迁移：旧版本把配置写在 %APPDATA%，现在优先用程序目录。
    # 首次在便携模式下启动时若发现历史数据，静默复制过来——否则用户会
    # 以为「换了新版，用例库和设置全没了」。必须在读取配置之前完成。
    # 不弹窗：迁移只是复制（原数据保留），失败也只回到全新配置，无需用户决策。
    _offer_legacy_migration()

    # 单实例锁（必须在 QApplication 之后：QSharedMemory 依赖 Qt 运行时）：
    # 双开时两个进程会同时抢 adb 设备与 adb server，导致命令发错设备、
    # server 互相重启。第二个实例直接退出并提示。
    # 自启动模式下更常见的情况是「用户已手动开着，开机又拉起一个」——
    # 此时弹窗会打扰用户，静默退出即可。
    _single = QSharedMemory("SuperADB_SingleInstance_v1")
    if not _single.create(1):
        # create 失败 = 同名段已存在。Windows 的 QSharedMemory 是内核对象，
        # 进程退出即自动释放，attach 能成功说明确实有另一个实例持有着它。
        if _single.attach():
            _single.detach()
            # 自启动场景不要弹窗打扰：用户可能已经手动开着，开机又拉起一个
            if is_autostart:
                logger.info("已有实例在运行，自启动模式静默退出")
            else:
                logger.warning("已有实例在运行，本实例退出")
                from PySide6.QtWidgets import QMessageBox
                QMessageBox.information(
                    None, "超级ADB 已在运行",
                    "超级ADB 已在运行中，请查看任务栏或系统托盘窗口。\n"
                    "（同时运行多个实例会导致 adb 设备争抢、命令发错设备）")
            return
        # attach 也失败：不是"有实例"，而是共享内存不可用（权限/沙箱）。
        # 不能因此拦住启动，记录后继续。
        logger.warning("单实例锁不可用（%s），继续启动",
                       _single.errorString())
    # 必须让 QSharedMemory 活到进程结束（GC 掉会释放段，锁立即失效）
    app._single_instance_lock = _single

    # 启动过渡动画——在主窗口构造之前创建并立即显示：
    # 服务/面板的构造与初始化需要数百毫秒（且 onefile 还要先解压），
    # 动画后置会让用户在双击与首帧之间面对"无响应"空窗期
    from app.presentation.views.splash_screen import SplashScreen
    show_splash = not is_autostart
    splash = None
    if show_splash:
        # 几何：屏幕中心按主窗口尺寸——主窗尚未创建，其真实位置由
        # initialize 中的 restore_position 决定，恢复后再把动画移过去
        screen = app.primaryScreen().availableGeometry()
        from app.presentation.views.main_view import MainView
        sw, sh = MainView.WINDOW_WIDTH, MainView.WINDOW_HEIGHT
        splash_geo = QRect(screen.center().x() - sw // 2,
                           screen.center().y() - sh // 2, sw, sh)
        splash = SplashScreen(splash_geo, None, get_icon_path())
        splash.start()
        # 立即处理绘制事件，确保动画在本函数后续耗时步骤前上屏
        app.processEvents()

    # 主控制器导入/初始化失败给出可见提示，而非闪退（缺 pyserial 等
    # 依赖时 ModuleNotFoundError 只进日志，用户只看到窗口一闪而过）
    try:
        from app.infrastructure.system.tray_manager import TrayManager
        from app.presentation.controllers.main_controller import MainController
    except Exception:
        logger.exception("核心模块导入失败")
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.critical(
            None, "启动失败",
            "核心模块加载失败，详细原因见日志 _app.log。\n"
            "常见原因：缺少依赖（请运行 pip install -r requirements.txt）")
        sys.exit(1)

    try:
        controller = MainController()
        # 自启动模式不传入父窗口，窗口保持隐藏
        controller.initialize(None)
    except Exception:
        logger.exception("主控制器初始化失败")
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.critical(
            None, "启动失败",
            "应用初始化失败，详细原因见日志 _app.log。")
        sys.exit(1)

    icon_path = get_icon_path()
    icon = QIcon()
    if icon_path and controller.view is not None:
        try:
            icon = QIcon(icon_path)
            controller.view.setWindowIcon(icon)
        except Exception as e:
            logger.warning(f"设置图标失败: {e}")

    view = controller.view
    if view is None:
        logger.error("主窗口初始化失败，退出")
        sys.exit(1)

    tray_manager = TrayManager()
    if tray_manager.is_available():
        # 恢复钩子：固定尺寸窗口 hide/show 后偶发漂移，恢复时校正
        # （注入到托盘层，避免 infrastructure 反向依赖 presentation）
        from app.presentation.views.main_view import MainView

        def _restore_hook(w):
            if isinstance(w, MainView):
                w.setFixedSize(MainView.WINDOW_WIDTH, MainView.WINDOW_HEIGHT)

        tray_manager.setup(view, icon, "超级ADB", restore_hook=_restore_hook)
        tray_manager.show()
    else:
        logger.warning("系统托盘不可用")

    # 统一退出清理（托盘退出与窗口 X 都经过此路径）。
    # on_close 在 aboutToQuit 中以后台线程执行，主线程限时等待
    # （threading 用模块顶部导入；此处局部 import 会遮蔽模块名，
    # 令 main() 开头的 threading.excepthook 赋值抛 UnboundLocalError）
    _quit_cleaned = False
    def on_app_quit():
        nonlocal _quit_cleaned
        if _quit_cleaned:
            return
        _quit_cleaned = True
        # 立即隐藏窗口与托盘——后续清理期间不能让用户
        # 面对一个无响应的窗口（视觉上即"卡死"）。
        # 但保存窗口位置必须在 hide() 之前：hide 后 isVisible()=False，
        # save_position 会直接 return，退出时位置永不保存
        try:
            controller.save_window_position_if_visible()
        except Exception:
            logger.exception("退出前保存窗口位置失败")
        try:
            view.hide()
        except Exception:
            pass
        # Qt 对象操作必须在主线程同步执行（事件循环即将退出，转后台
        # 线程调用 timer.deleteLater()/读 QWidget geometry 属跨线程 UB：
        # DeferredDelete 不会被处理、geometry 读取未定义）
        try:
            controller.on_close_qt()
        except Exception:
            logger.exception("退出时 Qt 对象清理失败")
        done = threading.Event()
        def _cleanup():
            try:
                controller.on_close()
            except Exception as e:
                logger.error(f"退出清理失败: {e}")
            finally:
                done.set()
        threading.Thread(target=_cleanup, daemon=True, name="QuitCleanup").start()
        # 等待预算自适应：录屏中退出要拉回视频（wait_pull 上限 30s）并叠加
        # 其余清理，固定 60s 可能不够导致视频损坏；非录屏场景正常几秒完成。
        # 分段等待并在长时间未完成时记日志，便于用户/日志判断卡在哪一步。
        budget = 60.0
        try:
            if controller.record_service.is_recording():
                budget = 120.0
        except Exception:
            pass
        waited = 0.0
        while waited < budget:
            if done.wait(timeout=1.0):
                break
            waited += 1.0
            if waited in (10.0, 30.0, 60.0, 90.0):
                logger.warning(f"退出清理已耗时 {int(waited)}s（上限 {int(budget)}s）")
        else:
            logger.warning(
                f"退出清理超过 {int(budget)}s 未完成，强制退出"
                f"（进行中的文件拉取可能不完整）")
        try:
            tray_manager.hide()
        except Exception:
            pass
    app.aboutToQuit.connect(on_app_quit)

    has_tray = tray_manager.is_available()

    # 绑定关闭事件：X 与托盘"退出"行为一致——直接退出整个进程。
    # on_close 含多个 adb 同步命令（清理 monkey 残留/停录屏等，最坏
    # 累计数十秒），在 closeEvent 内同步执行会阻塞 UI 线程——表现为
    # 窗口卡死一段时间才消失。改为：窗口立即关闭，清理放后台线程，
    # 主线程限时等待后退出（超时则强退，daemon 线程随进程结束）
    # 保存原 closeEvent 并链式调用，保留 MainView 基类/自身的关闭逻辑
    _orig_close_event = view.closeEvent

    def on_close(event):
        # 设置页开启「关闭时最小化到托盘」：X 只隐藏窗口，进程与轮询继续，
        # 由托盘菜单「退出」走真正的退出流程（该路径不经 closeEvent）。
        # 托盘不可用时必须放行关闭，否则窗口消失后无法再唤回（程序假死）
        if has_tray and controller.config_service.get_close_to_tray():
            try:
                _orig_close_event(event)
            except Exception:
                logger.exception("原 closeEvent 执行失败")
            # 关闭前保存位置：hide 后 isVisible()=False，位置将永不落库
            try:
                controller.save_window_position_if_visible()
            except Exception:
                logger.exception("最小化到托盘前保存窗口位置失败")
            try:
                view.hide()
            except Exception:
                logger.exception("隐藏主窗口失败")
            tray_manager.show_message(
                "超级ADB", "已最小化到托盘，双击托盘图标可恢复窗口", 2500)
            event.ignore()
            return
        try:
            _orig_close_event(event)
        except Exception:
            logger.exception("原 closeEvent 执行失败")
        event.accept()
        # setQuitOnLastWindowClosed(False) 下关窗不会自动退出，
        # 显式触发 quit 进入 aboutToQuit 清理流程
        QApplication.quit()
    view.closeEvent = on_close

    if is_autostart:
        # 自启动模式：跳过动画，直接隐藏到托盘
        logger.info("自启动模式：跳过启动动画，直接托盘运行")
        controller.apply_pending_top_level()
        # 托盘不可用时必须显示窗口，否则程序静默运行用户无法操作
        if not has_tray:
            logger.warning("自启动模式下系统托盘不可用，直接显示主窗口")
            view.show()
    else:
        # 主窗口已初始化完毕（动画播放期间完成）——把动画窗口
        # 对齐主窗恢复后的真实位置，随后淡出动画、显示主窗
        controller.apply_pending_top_level()

        def _show_main():
            view.show()
            view.raise_()
            view.activateWindow()

        if splash is not None:
            # 守卫：初始化慢于动画全程走完的极端时序下 splash 可能已
            # deleteLater（C++ 对象已删），再调 Qt 方法会抛 RuntimeError
            # 中止主窗口显示——视为动画结束直接显示主窗
            from shiboken6 import isValid
            if not isValid(splash):
                splash = None

        if splash is not None:
            splash.setGeometry(view.geometry())
            # 主窗初始化与动画并行：动画结束时回调显示主窗。
            # 已带回调则不重设；若动画已自然走完（极端情况：初始化
            # 慢于动画），直接显示主窗
            if splash.get_finished_callback() is None:
                splash.set_finished_callback(_show_main)
                # 若动画正处 hold 且进度已满，手动触发淡出
                if splash.phase == "hold" and splash.progress >= 1.0:
                    splash.fade_out()
            elif splash.phase == "done":
                _show_main()
        else:
            _show_main()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
