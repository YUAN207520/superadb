"""
主控制器
协调服务与视图
"""

import logging
import threading

from PySide6.QtCore import QObject, Qt, QTimer, Signal

logger = logging.getLogger("超级ADB.MainController")

from ...core.models.shortcut import Shortcut
from ...core.services import can_service_factory
from ...core.services.adb_service import AdbService
from ...core.services.config_service import ConfigService
from ...core.services.execution_service import ExecutionService
from ...core.services.memory_write_service import MemoryWriteService
from ...core.services.monkey_service import MonkeyService
from ...core.services.record_service import RecordService
from ...core.services.scrcpy_service import ScrcpyService
from ...core.services.screenshot_service import ScreenshotService
from ...core.services.serial_service import SerialService
from ...core.services.shortcut_service import ShortcutService
from ...core.services.theme_service import ThemeService
from ...infrastructure.system.autostart_manager import AutostartManager
from ...infrastructure.system.window_manager import WindowManager
from ..views.adb_panel import AdbPanel
from ..views.diag_panel import DiagPanel
from ..views.group_edit_dialog import GroupEditDialog
from ..views.main_view import MainView
from ..views.memory_write_panel import MemoryWritePanel
from ..views.mirror_panel import MirrorPanel
from ..views.monkey_panel import MonkeyPanel
from ..views.serial_panel import SerialPanel
from ..views.settings_panel import SettingsPanel
from ..views.shortcut_edit_dialog import ShortcutEditDialog


class MainController(QObject):
    """主控制器"""

    # 设备轮询间隔默认值：设备敏感页（ADB/投屏/串口）需要及时感知插拔，
    # 其余页（设置/诊断）降为长间隔，避免空闲时每 3s 起一次 adb 子进程。
    # 实际值可在设置页调整（config: poll_interval_active/idle）
    POLL_INTERVAL_ACTIVE = 3000
    POLL_INTERVAL_IDLE = 15000

    # 后台设备扫描完成（回主线程）
    _devices_ready = Signal(list)
    # 后台屏幕 ID 扫描完成（回主线程）
    _display_ids_ready = Signal(list)
    # 后台设备 SDK 查询完成（回主线程，限制编码选择等能力）
    _device_sdk_ready = Signal(object)  # (sdk, has_hevc)
    # 快捷键执行前置检查完成（回主线程）
    _shortcut_check_done = Signal(object, object, bool, str)  # (shortcut, device, ok, msg)
    # 控制台指令执行完成（工作线程 emit，queued 回主线程）
    _adb_command_done = Signal(str, int, str)  # (command, returncode, output)

    def __init__(self, parent=None):
        super().__init__(parent)

        # 服务
        self.config_service = ConfigService()
        self.theme_service = ThemeService()
        self.theme_service.set_config_service(self.config_service)

        self.adb_service = AdbService(self.config_service)
        self.shortcut_service = ShortcutService(self.config_service, self)
        self.execution_service = ExecutionService(self.adb_service, self)
        self.screenshot_service = ScreenshotService(self.adb_service, self.config_service, self)
        self.record_service = RecordService(self.adb_service, self.config_service, self)
        self.monkey_service = MonkeyService(self.adb_service, self.config_service, self)
        self.memory_write_service = MemoryWriteService(self.adb_service, self.config_service, self)
        self.mirror_service = ScrcpyService(self.adb_service, self, self.config_service)
        self.serial_service = SerialService(self)
        # CAN 服务按配置的厂商构造（旧配置无 vendor 字段 -> TOSUN）。
        # 用工厂的共享实例：驱动必须常驻（见 base_can_service 模块说明），
        # diag_panel 切换厂商时要能复用同一对象。
        can_cfg = self.config_service.get("can_diag_config") or {}
        vendor = can_service_factory.normalize_vendor(
            can_cfg.get("vendor") if isinstance(can_cfg, dict) else None)
        self.can_service = can_service_factory.get_shared(vendor, self)

        # 系统管理
        self.window_manager = WindowManager(self.config_service)
        self.autostart_manager = AutostartManager()

        # 视图
        self.view: MainView = None

    @staticmethod
    def _safe_connect(signal, slot):
        """UniqueConnection 防重复连接，避免槽被多次调用"""
        signal.connect(slot, Qt.UniqueConnection)

    def initialize(self, parent):
        """初始化视图与绑定"""
        self.view = MainView(parent)

        # 创建 ADB 面板
        adb_panel = AdbPanel(
            self.screenshot_service,
            self.record_service,
            self.shortcut_service,
            self.execution_service,
            None
        )
        self._safe_connect(adb_panel.run_shortcut, self._on_run_shortcut)
        self._safe_connect(adb_panel.edit_shortcut, self._on_edit_shortcut)
        self._safe_connect(adb_panel.add_shortcut, self._on_add_shortcut)
        self._safe_connect(adb_panel.delete_shortcut, self._on_delete_shortcut)
        self._safe_connect(adb_panel.edit_group, self._on_edit_group)
        self._safe_connect(adb_panel.add_group, self._on_add_group)
        self._safe_connect(adb_panel.delete_group, self._on_delete_group)
        self._safe_connect(adb_panel.stop_execution, self._on_stop_execution)
        self._safe_connect(adb_panel.run_adb_command, self._on_run_adb_command)

        # 创建面板：功能2=Monkey测试页，功能3=内存写入，功能4=串口，功能5=投屏
        monkey_panel = MonkeyPanel(self.monkey_service, self.config_service)
        memory_write_panel = MemoryWritePanel(self.memory_write_service)
        serial_panel = SerialPanel(self.serial_service, self.config_service)
        mirror_panel = MirrorPanel(self.mirror_service)
        diag_panel = DiagPanel(self.serial_service, self.config_service)
        # CAN 诊断页：自建 CAN 连接（厂商可切换），不依赖串口
        can_diag_panel = DiagPanel(
            self.serial_service, self.config_service,
            can_service=self.can_service)
        blank_panels = [
            monkey_panel,
            memory_write_panel,
            serial_panel,
            mirror_panel,
            diag_panel,
            can_diag_panel,
        ]

        # 设置页面（原设置弹窗转为堆栈页面）
        settings_panel = SettingsPanel(
            self.config_service,
            self.theme_service,
            self.autostart_manager,
            self.adb_service,
        )
        self._safe_connect(settings_panel.save_requested, self._on_settings_saved)
        self._safe_connect(settings_panel.reset_requested,
                           self.reset_settings_to_defaults)

        self.view.setup_panels(adb_panel, blank_panels, settings_panel)

        # 保存面板引用，便于主题应用
        self._monkey_panel = monkey_panel
        self._memory_write_panel = memory_write_panel
        self._serial_panel = serial_panel
        self._mirror_panel = mirror_panel
        self._diag_panel = diag_panel
        self._can_diag_panel = can_diag_panel
        # 注入设备选择回调：panel 启动测试前从顶部下拉框取选中设备
        monkey_panel.set_device_provider(self.view.get_selected_device)
        memory_write_panel.set_device_provider(self.view.get_selected_device)
        mirror_panel.set_device_provider(self.view.get_selected_device)
        # ADB 面板同样注入：截图/录屏/快捷键执行时传入选中设备
        adb_panel.set_device_provider(self.view.get_selected_device)

        # 应用主题
        colors = self.theme_service.get_current_colors()
        self.view.set_colors(colors)

        # 恢复窗口位置
        self.window_manager.restore_position(
            self.view,
            self.view.WINDOW_WIDTH,
            self.view.WINDOW_HEIGHT
        )

        # 置顶状态恢复（顶部按钮已移除，仅恢复窗口置顶状态本身）
        on_top = self.config_service.get("always_on_top", False)
        if on_top:
            self.window_manager.set_pending_on_top(True)

        # 控制台最大行数：启动时下发一次（设置页后续保存会再次下发）
        try:
            adb_panel.set_console_max_lines(
                self.config_service.get_console_max_lines())
        except Exception:
            logger.exception("下发控制台行数上限失败")

        # 设备下拉框（导航栏内）切换时刷新屏幕 ID
        self._safe_connect(self.view._nav.device_combo().currentIndexChanged, self._on_device_changed)

        # 面板切换（导航栏）：切走投屏面板时停止投屏，避免后台帧线程空转浪费 CPU
        # 其他后台任务（monkey/内存写入）是长时稳定任务，切走时保留运行；
        # 投屏是高频轮询任务，切走时应停止
        self._safe_connect(self.view.panel_switched, self._on_panel_switched)

        # 截图信号
        self._safe_connect(self.screenshot_service.captured, self._on_screenshot_captured)
        self._safe_connect(self.screenshot_service.failed, self._on_screenshot_failed)

        # 录屏信号
        self._safe_connect(self.record_service.started, self._on_record_started)
        self._safe_connect(self.record_service.stopped, self._on_record_stopped)
        self._safe_connect(self.record_service.saved, self._on_record_saved)
        self._safe_connect(self.record_service.failed, self._on_record_failed)
        self._safe_connect(self.record_service.tick, self._on_record_tick)

        # 执行信号
        self._safe_connect(self.execution_service.command_started, self._on_execution_started)
        self._safe_connect(self.execution_service.command_output, self._on_execution_output)
        self._safe_connect(self.execution_service.command_finished, self._on_execution_cmd_finished)
        self._safe_connect(self.execution_service.finished, self._on_execution_finished)
        self._safe_connect(self.execution_service.stopped, self._on_execution_stopped)
        self._safe_connect(self.execution_service.error, self._on_execution_error)

        # 分组变更信号 -> 刷新 ADB 面板
        self._safe_connect(self.shortcut_service.changed, adb_panel.refresh_groups)

        # 串口快捷指令序列（面板校验连接后转交 service 执行；循环次数由 controller 展开为重复序列）
        self._safe_connect(serial_panel.run_sequence_requested, self._on_run_serial_sequence)
        self._safe_connect(serial_panel.stop_sequence_requested, self.serial_service.stop_sequence)

        # 诊断页的串口状态自管：串口诊断使用独立自建连接（MCU 诊断口），
        # 与串口助手页的物理端口不同，不再联动其连接状态。

        # 状态栏初始提示
        self._set_status("就绪", "info")

        # ADB 可用性检查不在此处同步执行：is_available() 冷缓存下会试跑
        # 内置 adb（最多 3×0.8s 重试），而 initialize() 在 splash 动画期间
        # 运行，同步阻塞会让启动画面卡住数秒。
        # 改为由下面首次 _refresh_devices 的后台结果驱动状态栏（见 _apply_devices）。

        # 设备列表刷新：立即刷新一次 + 定时轮询（多设备插拔场景）
        # 后台线程执行 adb devices，完成后经信号回主线程更新 UI，避免同步阻塞冻结
        self._safe_connect(self._devices_ready, self._apply_devices)
        self._safe_connect(self._display_ids_ready, self._apply_display_ids)
        self._safe_connect(self._device_sdk_ready, self._apply_device_sdk)
        self._safe_connect(self._shortcut_check_done, self._on_shortcut_check_done)
        self._safe_connect(self._adb_command_done, self._on_adb_command_done)
        self._device_fetching = False
        self._refresh_devices()
        # 先停止旧定时器（防止 initialize 被多次调用时创建多个定时器）
        if hasattr(self, '_device_timer') and self._device_timer is not None:
            try:
                self._device_timer.stop()
            except Exception:
                pass
        self._device_timer = QTimer(self)  # parent=self 而非 view，避免 view 销毁后 timer 访问已释放对象
        self._device_timer.setInterval(self.POLL_INTERVAL_ACTIVE)
        self._safe_connect(self._device_timer.timeout, self._refresh_devices)
        self._device_timer.start()

    def _refresh_devices(self):
        """后台异步扫描设备列表（不阻塞 UI 线程）"""
        if self._device_fetching:
            return  # 上一次扫描未完成，跳过防堆积
        self._device_fetching = True

        def _worker():
            try:
                devs = self.adb_service.get_devices()
            except Exception:
                # 不能静默：UI 会显示"无设备"，用户无法区分是没插设备
                # 还是 adb 挂了/扫描出错
                logger.exception("扫描设备列表失败")
                devs = []
            self._devices_ready.emit(devs)

        t = threading.Thread(target=_worker, daemon=True, name="DeviceScan")
        t.start()

    def _sync_device_poll_interval(self):
        """按当前面板是否依赖设备实时性切换轮询间隔（可在设置页调整）"""
        timer = getattr(self, '_device_timer', None)
        if timer is None:
            return
        sensitive = bool(self.view and self.view.is_device_sensitive_panel())
        if sensitive:
            interval = self.config_service.get_poll_interval_active()
        else:
            interval = self.config_service.get_poll_interval_idle()
        if timer.interval() != interval:
            timer.setInterval(interval)

    def _apply_devices(self, devices):
        """主线程：应用扫描到的设备列表到下拉框并同步 service"""
        # 无条件重置标志，防止下方 early return 导致后续扫描永久停摆
        self._device_fetching = False
        if not self.view:
            return
        # 记录之前选中的设备，判断是否实际变化
        prev_device = self.view.get_selected_device()
        self.view.refresh_devices(devices)
        # 投屏面板同步设备可用性（无设备时"开始"置灰+点击提示）
        if hasattr(self, '_mirror_panel') and self._mirror_panel:
            # 投屏运行中不置灰：正在投的设备拔线由服务断流回调处理
            if not self._mirror_panel._svc.is_running():
                self._mirror_panel.set_devices_available(bool(devices))
        # 测试运行中不覆盖 service 的设备，避免拔出/切换导致后续命令发到错误设备
        if self.monkey_service.is_running():
            return
        selected = self.view.get_selected_device()
        self.monkey_service.set_device(selected if selected else None)
        # 仅在选中设备变化时刷新屏幕 ID，避免轮询时重复扫描
        if selected != prev_device:
            self._refresh_display_ids(selected if selected else None)

    def set_selected_device_to_monkey(self):
        """把当前顶部选中的设备同步给 monkey_service（启动测试前调用）"""
        if self.view:
            selected = self.view.get_selected_device()
            self.monkey_service.set_device(selected if selected else None)

    def _refresh_display_ids(self, device):
        """后台检测设备屏幕 ID，完成后经信号回主线程刷新下拉框

        投屏面板（scrcpy）与截图/录屏（screencap）的编号体系不同：
        scrcpy 用 DisplayManager ID，screencap 用 SurfaceFlinger HWC 编号，
        因此两套列表分别获取。
        """
        if not device:
            if self.view and self.view._adb_panel:
                self.view._adb_panel.refresh_display_ids([])
            if hasattr(self, '_mirror_panel') and self._mirror_panel:
                self._mirror_panel.refresh_display_ids([])
            return
        self._display_ids_token = getattr(self, '_display_ids_token', 0) + 1
        token = self._display_ids_token
        def _worker():
            sf_ids, dm_ids = [], []
            try:
                sf_ids = self.adb_service.get_display_ids(device=device)
            except Exception:
                pass
            try:
                dm_ids = self.adb_service.get_mirror_display_ids(device=device)
            except Exception:
                pass
            # 设备 SDK 版本（投屏编码能力判断：v1.25 老设备仅 H.264）
            sdk = 0
            try:
                r = self.adb_service.run_command(
                    "shell getprop ro.build.version.sdk", device=device, timeout=8)
                if r.returncode == 0 and r.stdout:
                    sdk = int(r.stdout.strip())
            except Exception:
                pass
            # 注：曾尝试 SDK<31 时探测 HEVC 编码器（media_codecs.xml）放开
            # H.265 选项——车机有 OMX.qcom.video.encoder.hevc 且握手/解码
            # 均通过，但 v3.2 server 在 Android 11 车机上运行数秒即断流
            # （server 端自杀，重连循环），客户端无法修复，故回退为按 SDK
            # 版本一刀切：SDK < 31 仅显示 H.264（走稳定的 v1.25 协议）
            # has_hevc 仅在 SDK 明确 >= 31 时为 True；sdk==0（探测失败）
            # 不放开 H.265，避免未知设备走 v3.2 协议导致断流
            has_hevc = sdk >= 31
            # 只处理最新一次请求，丢弃过时结果
            if token != self._display_ids_token:
                return
            self._display_ids_ready.emit((sf_ids, dm_ids))
            self._device_sdk_ready.emit((sdk, has_hevc))
        t = threading.Thread(target=_worker, daemon=True, name="DisplayIdScan")
        t.start()

    def _apply_display_ids(self, ids):
        """主线程：刷新截图控件（SF 编号）和投屏面板（DisplayManager 编号）

        信号经 Qt 的 list 参数包装后 tuple 可能变 list，不能用
        isinstance(tuple) 判断——按结构探测：长度 2 且两个元素都是
        list/序列 → (sf_ids, dm_ids)；否则视为旧形态（两面板同源）。
        """
        if (isinstance(ids, (list, tuple)) and len(ids) == 2
                and all(isinstance(x, (list, tuple)) for x in ids)):
            sf_ids, dm_ids = ids[0], ids[1]
        else:
            # 兼容旧信号形态
            sf_ids, dm_ids = ids, ids
        if self.view and self.view._adb_panel:
            self.view._adb_panel.refresh_display_ids(sf_ids)
        if hasattr(self, '_mirror_panel') and self._mirror_panel:
            self._mirror_panel.refresh_display_ids(dm_ids)

    def _on_device_changed(self):
        """用户手动切换设备下拉框时刷新屏幕 ID"""
        selected = self.view.get_selected_device() if self.view else None
        self._refresh_display_ids(selected if selected else None)

    def _apply_device_sdk(self, sdk_info):
        """主线程：按设备 SDK + HEVC 编码器探测结果更新投屏面板编码能力"""
        if hasattr(self, '_mirror_panel') and self._mirror_panel:
            try:
                sdk, has_hevc = sdk_info
            except (TypeError, ValueError):
                sdk, has_hevc = sdk_info, False
            self._mirror_panel.set_device_capabilities(int(sdk), bool(has_hevc))

    def _on_panel_switched(self, index: int):
        """面板切换回调：
        - 切走投屏面板：后台继续跑（画面/触摸均保持），但启动 5 分钟
          兜底定时器——长时间没人看就自动停，避免视频线程/车机端
          MediaCodec 编码器无限期空转浪费资源
        - 5 分钟内切回：取消定时器，画面无感恢复（连接未断，无重连黑屏）
        """
        # 统一走 MainView 的查询接口（setup_panels 已把实际 index 写入
        # 类属性；不直接读类属性，避免与视图侧解析逻辑分叉）
        self._sync_device_poll_interval()
        mirror_idx = self.view.mirror_panel_index() if self.view \
            else MainView.MIRROR_PANEL_INDEX
        if index != mirror_idx:
            if (hasattr(self, 'mirror_service')
                    and self.mirror_service.is_running()):
                # 首次切走才启动定时器（期间反复切走/切回不重置计时，
                # 从最早切走时刻算起）。超时值可在设置页调整
                if getattr(self, '_mirror_idle_timer', None) is None:
                    from PySide6.QtCore import QTimer
                    # 不传 parent：controller 正常构造时 self 是 QObject，
                    # 但单测会用 __new__ 绕过 QObject.__init__，此时
                    # QTimer(self) 会抛 RuntimeError。定时器生命周期由
                    # _mirror_idle_timer 引用 + 切回时 deleteLater 管理
                    timer = QTimer()
                    timer.setSingleShot(True)
                    timer.timeout.connect(self._on_mirror_idle_timeout)
                    minutes = self.config_service.get_mirror_idle_timeout()
                    timer.start(minutes * 60 * 1000)
                    self._mirror_idle_timer = timer
                    self._mirror_idle_minutes = minutes
            return
        # 切回投屏页：取消兜底定时器
        timer = getattr(self, '_mirror_idle_timer', None)
        if timer is not None:
            timer.stop()
            timer.deleteLater()
            self._mirror_idle_timer = None

    def _on_mirror_idle_timeout(self):
        """投屏页离开超时：投屏无人在看，自动停止省资源"""
        timer = getattr(self, '_mirror_idle_timer', None)
        if timer is not None:
            timer.stop()
            timer.deleteLater()
        self._mirror_idle_timer = None
        if (hasattr(self, 'mirror_service')
                and self.mirror_service.is_running()):
            minutes = getattr(self, '_mirror_idle_minutes', 5)
            # 不能在这里 stop(wait=True)：本槽在 UI 线程执行，而 wait=True
            # 会同步跑 pkill + adb forward --remove（各带超时，最坏十几秒），
            # 界面会整个卡死——偏偏用户此刻多半正在切页/点别处。
            # stop(wait=False) 内部已把清理放后台线程，语义不变。
            try:
                self.mirror_service.stop(wait=False)
                logger.info(f"投屏页离开超 {minutes} 分钟，已自动停止投屏")
            except Exception as e:
                logger.warning(f"空闲超时停止投屏失败: {e}")

    # ---- 串口快捷指令 ----
    def _on_run_serial_sequence(self, sc: dict):
        """串口面板快捷指令：循环次数交给 service 展开"""
        self.serial_service.run_sequence_with_loop(
            sc.get("name", ""),
            list(sc.get("commands", [])),
            loop_count=max(1, int(sc.get("loop_count", 1))),
            interval=float(sc.get("interval", 0.0)),
            hex_mode=bool(sc.get("hex_mode", False)),
            append_newline=True)

    # ---- 快捷键执行 ----
    def _on_run_shortcut(self, shortcut: Shortcut):
        # 未连接 ADB 时拒绝执行并提示。
        # 前置检查（is_available/get_devices 是同步 adb 子进程，adb 卡住
        # 时最长 timeout 秒）放后台线程，避免冻结 UI 线程
        # 多设备场景：取顶部选中的设备传给执行引擎，避免操作到错误设备
        device = None
        if self.view:
            dev = self.view.get_selected_device()
            device = dev if dev else None

        def _worker():
            err = self.adb_service.ensure_ready()
            if err:
                self._shortcut_check_done.emit(shortcut, device, False, err)
                return
            self._shortcut_check_done.emit(shortcut, device, True, "")

        t = threading.Thread(target=_worker, daemon=True, name="ShortcutCheck")
        t.start()

    def _on_shortcut_check_done(self, shortcut: Shortcut, device, ok: bool, msg: str):
        """快捷键前置检查完成（主线程）"""
        if not ok:
            self._set_status(msg, "error")
            # 仅在执行引擎无任务时才恢复按钮，避免打断真正执行中的任务
            if self.view:
                adb_panel = self.view._adb_panel
                if adb_panel and not self.execution_service.is_running():
                    adb_panel.on_execution_finished()
            return
        self._set_status(f"执行中：{shortcut.name}", "info")
        self.execution_service.execute_shortcut(shortcut, device=device)

    def _on_stop_execution(self):
        self.execution_service.stop()

    def _on_run_adb_command(self, command_text: str):
        """直接执行用户在控制台输入的 ADB 指令（执行体在 AdbService）。

        is_available/get_devices 是同步 adb 子进程，放 UI 线程会阻塞且
        异常时无 try/except 导致 on_adb_command_finished 不被调（面板
        永久禁用）——UI 线程只留本地校验。
        """
        if not command_text or not command_text.strip():
            if self.view and self.view._adb_panel:
                self.view._adb_panel.append_output("[错误] 指令不能为空")
                self.view._adb_panel.on_adb_command_finished()
            return
        device = None
        if self.view:
            dev = self.view.get_selected_device()
            device = dev if dev else None
        self.adb_service.execute_async(
            command_text, device,
            on_done=lambda rc, out: self._adb_command_done.emit(
                command_text, rc, out))

    def _on_adb_command_done(self, command_text: str, returncode: int, output: str):
        """控制台指令执行完成，输出结果"""
        try:
            if self.view and self.view._adb_panel:
                self.view._adb_panel.append_output(f"$ {command_text}\n{output}")
        finally:
            # 无论输出是否成功都必须恢复输入与按钮，否则面板永久禁用
            try:
                if self.view and self.view._adb_panel:
                    self.view._adb_panel.on_adb_command_finished()
            except Exception:
                logger.exception("恢复 ADB 控制台按钮失败")
        if returncode != 0:
            self._set_status(f"指令执行失败 (返回码 {returncode})", "warn")
        else:
            self._set_status("指令执行完成", "info")

    def _on_execution_started(self, global_index, seq_index, seq_len, lap, loop_count):
        """执行真正开始时显示停止按钮"""
        if self.view:
            adb_panel = self.view._adb_panel
            if adb_panel:
                adb_panel.show_stop_button()

    def _on_execution_output(self, text: str):
        self._set_status(text[:200], "info")
        # 同时输出到 ADB 控制台，便于查看完整输出
        if self.view and self.view._adb_panel:
            self.view._adb_panel.append_output(text)

    def _on_execution_cmd_finished(self, returncode: int, seq_index: int):
        if returncode != 0:
            self._set_status(f"指令 #{seq_index+1} 执行失败 (返回码 {returncode})", "warn")

    def _on_execution_finished(self):
        self._set_status("执行完成", "info")
        if self.view:
            adb_panel = self.view._adb_panel
            if adb_panel:
                adb_panel.on_execution_finished()

    def _on_execution_stopped(self):
        self._set_status("已停止", "warn")
        if self.view:
            adb_panel = self.view._adb_panel
            if adb_panel:
                adb_panel.on_execution_finished()

    def _on_execution_error(self, msg: str):
        self._set_status(msg, "error")
        if self.view:
            adb_panel = self.view._adb_panel
            if adb_panel:
                adb_panel.on_execution_finished()

    # ---- 截图 ----
    def _on_screenshot_captured(self, path: str):
        self._set_status(f"截图已保存：{path}", "info")

    def _on_screenshot_failed(self, msg: str):
        self._set_status(f"截图失败：{msg}", "error")

    # ---- 录屏 ----
    def _on_record_started(self):
        self._set_status("录屏已开始", "info")

    def _on_record_stopped(self):
        self._set_status("录屏已停止，正在拉取...", "info")

    def _on_record_saved(self, path: str):
        self._set_status(f"录屏已保存：{path}", "info")

    def _on_record_failed(self, msg: str):
        self._set_status(f"录屏失败：{msg}", "error")

    def _on_record_tick(self, seconds: int):
        # 不抢状态栏（录屏计时由控件单独显示）
        pass

    # ---- 快捷键/分组编辑 ----
    def _on_edit_shortcut(self, group_id: str, shortcut: Shortcut):
        result = ShortcutEditDialog.show_dialog(self.view, shortcut, group_id)
        if result:
            sc = Shortcut(
                id=shortcut.id if shortcut else "",
                name=result["name"],
                commands=result["commands"],
                interval=result["interval"],
                loop_count=result["loop_count"],
                group_id=group_id,
            )
            if shortcut:
                self.shortcut_service.update_shortcut(sc)
                self._set_status("快捷键已保存", "info")
            else:
                if self.shortcut_service.add_shortcut(group_id, sc):
                    self._set_status("快捷键已保存", "info")
                else:
                    self._set_status("保存失败：分组不存在", "error")

    def _on_add_shortcut(self, group_id: str):
        result = ShortcutEditDialog.show_dialog(self.view, None, group_id)
        if result:
            sc = Shortcut(
                name=result["name"],
                commands=result["commands"],
                interval=result["interval"],
                loop_count=result["loop_count"],
                group_id=group_id,
            )
            self.shortcut_service.add_shortcut(group_id, sc)
            self._set_status("快捷键已添加", "info")

    def _on_delete_shortcut(self, shortcut_id: str):
        self.shortcut_service.remove_shortcut(shortcut_id)
        self._set_status("快捷键已删除", "info")

    def _on_edit_group(self, group_id: str, current_name: str):
        name = GroupEditDialog.show_dialog(self.view, current_name)
        if name:
            self.shortcut_service.update_group(group_id, name)

    def _on_add_group(self):
        name = GroupEditDialog.show_dialog(self.view, "新分组")
        if name:
            self.shortcut_service.add_group(name)
            self._set_status("分组已添加", "info")

    def _on_delete_group(self, group_id: str):
        self.shortcut_service.remove_group(group_id)
        self._set_status("分组已删除", "info")

    # ---- 置顶 ----
    # 顶部置顶按钮已移除（设置页中有"窗口默认置顶"选项），
    # 仅保留启动时按配置恢复置顶状态

    def apply_pending_top_level(self):
        if self.window_manager.pending_on_top:
            self.window_manager.apply_always_on_top(self.view, True)
            self.config_service.set("always_on_top", True)

    # ---- 设置 ----
    def _on_settings_saved(self, values):
        """设置页保存：写入配置并应用主题/自启/置顶"""
        # ADB 路径 / 截图录屏目录：仅当页面提供了该键才写入。
        # 无效路径在页面层被剔除（不写键以保留原配置）；键值为 None 表示用户主动清空
        if "adb_path" in values:
            self.config_service.set_adb_path(values.get("adb_path"))
        if "screenshot_dir" in values:
            self.config_service.set_screenshot_dir(values.get("screenshot_dir"))
        if "record_dir" in values:
            self.config_service.set_record_dir(values.get("record_dir"))

        # 主题
        if values.get("theme"):
            self.theme_service.set_theme(values["theme"])
            colors = self.theme_service.get_current_colors()
            self.view.set_colors(colors)

        # 置顶默认（立即生效，替代原顶部按钮）
        on_top = bool(values.get("always_on_top", False))
        self.config_service.set("always_on_top", on_top)
        try:
            self.window_manager.apply_always_on_top(self.view, on_top)
        except Exception:
            logger.exception("应用置顶状态失败")

        # 自启动
        if values.get("autostart"):
            self.autostart_manager.enable()
        else:
            self.autostart_manager.disable()

        # 关闭时最小化到托盘（行为开关，main.py 的 closeEvent 每次实时读取）
        if "close_to_tray" in values:
            self.config_service.set_close_to_tray(values["close_to_tray"])

        # ADB 命令超时（服务层每次调用时读取，立即生效）
        if "adb_timeout" in values:
            self.config_service.set_adb_timeout(values["adb_timeout"])

        # 设备轮询间隔：写入后立即重算当前定时器间隔
        if "poll_interval_active" in values:
            self.config_service.set_poll_interval_active(values["poll_interval_active"])
        if "poll_interval_idle" in values:
            self.config_service.set_poll_interval_idle(values["poll_interval_idle"])
        if ("poll_interval_active" in values) or ("poll_interval_idle" in values):
            self._sync_device_poll_interval()

        # 控制台最大行数：下发给 ADB 面板
        if "console_max_lines" in values:
            lines = values["console_max_lines"]
            self.config_service.set_console_max_lines(lines)
            if self.view is not None and self.view.adb_panel is not None:
                self.view.adb_panel.set_console_max_lines(
                    self.config_service.get_console_max_lines())

        # 投屏空闲停止超时：下一次切走投屏页时按新值计时
        if "mirror_idle_timeout" in values:
            self.config_service.set_mirror_idle_timeout(
                values["mirror_idle_timeout"])

        self._set_status("设置已保存", "info")

    def reset_settings_to_defaults(self):
        """设置页「恢复默认设置」：写回默认值并同步界面状态。

        快捷键分组（groups）与窗口位置不在重置范围内——前者是用户
        长期积累的数据，后者丢失会导致窗口跳位。
        """
        self.config_service.reset_to_defaults()
        # 主题回默认
        colors = self.theme_service.get_current_colors()
        if self.view is not None:
            self.view.set_colors(colors)
        # 置顶回默认
        on_top = bool(self.config_service.get("always_on_top", False))
        try:
            self.window_manager.apply_always_on_top(self.view, on_top)
        except Exception:
            logger.exception("恢复默认设置后应用置顶状态失败")
        # 自启动回默认（注册表需同步移除）
        try:
            if self.config_service.get("autostart", False):
                self.autostart_manager.enable()
            else:
                self.autostart_manager.disable()
        except Exception:
            logger.exception("恢复默认设置后同步自启动失败")
        # 轮询间隔与控制台行数回默认
        self._sync_device_poll_interval()
        if self.view is not None and self.view.adb_panel is not None:
            self.view.adb_panel.set_console_max_lines(
                self.config_service.get_console_max_lines())
        self._set_status("已恢复默认设置", "info")

    # ---- 状态栏 ----
    def _set_status(self, text: str, level: str = "info"):
        """操作反馈统一落点：显示在导航栏底部（窗口无独立状态栏）。
        info 6 秒后自动消失，warn/error 常驻到被下次提示覆盖，
        保证失败信息不会被用户错过。"""
        if not self.view:
            return
        try:
            self.view.set_status(text, level)
        except (RuntimeError, AttributeError):
            # view 已销毁（退出流程）：状态提示不构成失败，静默忽略
            pass

    # ---- 生命周期 ----
    def on_minimize(self):
        if self.view:
            self.window_manager.save_position(self.view)

    def on_close_qt(self):
        """Qt 对象清理（必须在主线程调用，aboutToQuit 同步段）：
        定时器 stop/deleteLater、读 QWidget geometry 保存窗口位置等
        Qt 调用在事件循环退出后转后台线程执行属跨线程未定义行为，
        故从 on_close 拆出，由 main.py 在启动清理线程前同步调用"""
        try:
            # 投屏空闲兜底定时器（挂在本对象上，随 controller 生存，
            # 显式停掉避免退出瞬间触发 _on_mirror_idle_timeout）
            timer = getattr(self, '_mirror_idle_timer', None)
            if timer is not None:
                timer.stop()
                timer.deleteLater()
                self._mirror_idle_timer = None
        except Exception:
            logger.exception("退出时清理投屏空闲定时器失败")
        try:
            if hasattr(self, '_device_timer'):
                self._device_timer.stop()
        except Exception:
            logger.exception("退出时停止设备轮询定时器失败")
        try:
            if self.view:
                self.window_manager.save_position(self.view)
        except Exception:
            logger.exception("退出时保存窗口位置失败")

    def save_window_position_if_visible(self):
        """退出前（窗口尚未 hide）保存窗口位置。
        on_close_qt 里的 save_position 在 view.hide() 之后执行，
        isVisible()=False 会跳过保存——此方法在 hide 之前由 main.py 调用"""
        try:
            if self.view:
                self.window_manager.save_position(self.view)
        except Exception:
            logger.exception("退出前保存窗口位置失败")

    def on_close(self):
        """应用真正退出时清理（幂等，全程异常保护确保配置落盘）
        在后台线程执行：仅含纯 IO/子进程操作，Qt 对象清理见 on_close_qt"""
        if getattr(self, '_cleaned', False):
            return
        self._cleaned = True
        # 配置落盘前移一次：后续录屏 pull / monkey 导出等长操作若被
        # 退出超时强杀，配置不会因此丢失（flush 幂等，末尾仍会再刷一次兜底）
        try:
            self.config_service.flush()
        except Exception:
            logger.exception("退出前预刷配置失败")
        # 每步独立 try/except：任一步失败不阻断后续清理，保证 config 最终落盘
        try:
            # Qt 定时器/窗口位置的清理已移入 on_close_qt（主线程），
            # 此处不再持 Qt 对象操作
            pass
        except Exception:
            pass
        try:
            if self.record_service.is_recording():
                self.record_service.stop()
                # 同步等待 pull 完成，防退出时 daemon 线程被杀导致视频文件丢失
                self.record_service.wait_pull(timeout=30)
        except Exception:
            logger.exception("退出时停止录屏失败")
        try:
            if self.monkey_service.is_running():
                self.monkey_service.stop(wait_export=True)
        except Exception:
            logger.exception("退出时停止 Monkey 测试失败")
        try:
            self.monkey_service.cleanup_device_monkey_data()
        except Exception:
            logger.exception("退出时清理设备端 monkey 残留数据失败")
        try:
            if self.memory_write_service.is_running():
                self.memory_write_service.stop(wait=True, timeout=5.0)
        except Exception:
            logger.exception("退出时停止内存写入失败")
        try:
            if self._serial_panel:
                self._serial_panel.shutdown()
        except Exception:
            logger.exception("退出时关闭串口失败")
        try:
            if getattr(self, '_diag_panel', None):
                self._diag_panel.shutdown()
        except Exception:
            logger.exception("退出时停止诊断测试失败")
        try:
            if getattr(self, '_can_diag_panel', None):
                self._can_diag_panel.shutdown()
        except Exception:
            logger.exception("退出时关闭 CAN 诊断失败")
        try:
            # 必须走工厂：用户可能在面板里切过厂商，两台服务的驱动
            # 都已加载，只 shutdown 当前这个会漏掉另一台的硬件连接
            can_service_factory.shutdown_all()
        except Exception:
            logger.exception("退出时释放 CAN 服务失败")
        try:
            self.execution_service.stop(wait=True, timeout=5.0)
        except Exception:
            logger.exception("退出时停止执行引擎失败")
        try:
            if self.mirror_service.is_running():
                self.mirror_service.stop(wait=True)
        except Exception:
            logger.exception("退出时停止投屏失败")
        try:
            self.adb_service.terminate_all()
        except Exception:
            logger.exception("退出时终止 adb 子进程失败")
        # 配置落盘必须最后执行，且独立保护——这是最重要的清理步骤
        try:
            self.config_service.flush()
        except Exception:
            logger.exception("退出时 flush 配置失败")
        try:
            self.config_service.shutdown()
        except Exception:
            logger.exception("退出时 shutdown 配置失败")
