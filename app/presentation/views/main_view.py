"""
主视图 - 800x560 窗口
左侧深色导航栏（标题/设备识别/功能分组/设置入口）+ 右侧 QStackedWidget 内容区 + 底部状态栏
"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QHBoxLayout, QStackedWidget, QVBoxLayout, QWidget

from ..widgets.side_nav_bar import SideNavBar


class MainView(QWidget):
    """主视图"""

    # 面板切换完成（controller 用于投屏空闲兜底计时等）
    panel_switched = Signal(int)

    # 内容区保持原有尺寸 800x560；窗口 = 内容区 + 左侧导航栏宽度
    CONTENT_WIDTH = 800
    WINDOW_HEIGHT = 560
    WINDOW_WIDTH = CONTENT_WIDTH + SideNavBar.WIDTH
    # 投屏面板在堆栈中的 index（setup_panels 装入后按实际 index 动态覆盖）
    MIRROR_PANEL_INDEX = 3
    # 串口面板在堆栈中的 index（setup_panels 后动态写入类属性）
    SERIAL_PANEL_INDEX = 3
    # 诊断测试面板在堆栈中的 index（setup_panels 后动态写入类属性）
    DIAG_PANEL_INDEX = 5
    # CAN 诊断面板在堆栈中的 index（setup_panels 后动态写入类属性）
    CAN_DIAG_PANEL_INDEX = 6
    # 设置页在堆栈中的 index（setup_panels 后动态写入类属性）
    SETTINGS_PANEL_INDEX = 4

    def __init__(self, parent=None):
        super().__init__(parent)
        self._colors: dict[str, str] = {}

        # 面板引用
        self._adb_panel = None
        self._blank_panels = []
        self._settings_panel = None

        # 组件
        self._nav: SideNavBar = None
        self._stack: QStackedWidget = None
        self._content_wrapper: QWidget = None

        self._init_ui()

    def _init_ui(self):
        """初始化UI：左导航 + 右内容"""
        self.setFixedSize(self.WINDOW_WIDTH, self.WINDOW_HEIGHT)
        self.setWindowTitle("车机测试工具箱")
        # 窗口图标由 main.py 的 get_icon_path() 统一设置（打包态读
        # _MEIPASS/app/ui/icon.ico）。此处不再重复查找——原先按
        # icon.png 查找，而打包配置只带 icon.ico，属静默失败的死代码。
        # Windows 固定尺寸窗口：用 Dialog 样式消除拖动时的非客户区抖动
        self.setWindowFlags(self.windowFlags() | Qt.MSWindowsFixedSizeDialogHint)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        # 左侧导航栏
        self._nav = SideNavBar()
        layout.addWidget(self._nav)

        # 右侧：内容堆栈 + 状态栏
        self._content_wrapper = QWidget()
        content_layout = QVBoxLayout(self._content_wrapper)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)

        self._stack = QStackedWidget()
        content_layout.addWidget(self._stack, 1)

        layout.addWidget(self._content_wrapper, 1)

        # 导航切换
        self._nav.nav_selected.connect(self._on_nav_selected)
        self._nav.settings_clicked.connect(self._on_settings_clicked)

    def setup_panels(self, adb_panel, blank_panels, settings_panel):
        """装入 ADB 面板、功能面板（Monkey/内存写入/串口/投屏/诊断/CAN诊断）、设置面板

        堆栈索引约定：ADB=0, Monkey=1, 内存写入=2, 串口=3, 投屏=4,
        诊断=5, CAN诊断=6, 设置=最后
        """
        self._adb_panel = adb_panel
        self._blank_panels = blank_panels
        self._settings_panel = settings_panel
        self._stack.addWidget(self._adb_panel)     # index 0
        for p in self._blank_panels:
            self._stack.addWidget(p)               # index 1..N
        self._stack.addWidget(self._settings_panel)

        # 按实际堆栈 index 动态解析并写入类属性（controller 读类属性）
        if self._blank_panels:
            mirror = self._blank_panels[3]   # 投屏面板固定第 4 个功能面板
            idx = self._stack.indexOf(mirror)
            if idx >= 0:
                MainView.MIRROR_PANEL_INDEX = idx
            # 串口面板（blank_panels[2]）
            if len(self._blank_panels) >= 3:
                MainView.SERIAL_PANEL_INDEX = self._stack.indexOf(self._blank_panels[2])
            # 诊断面板（blank_panels[4]）
            if len(self._blank_panels) >= 5:
                MainView.DIAG_PANEL_INDEX = self._stack.indexOf(self._blank_panels[4])
            # CAN 诊断面板（blank_panels[5]）
            if len(self._blank_panels) >= 6:
                MainView.CAN_DIAG_PANEL_INDEX = self._stack.indexOf(
                    self._blank_panels[5])
        if self._settings_panel is not None:
            MainView.SETTINGS_PANEL_INDEX = self._stack.indexOf(self._settings_panel)

        # 默认选中 ADB 页
        self._stack.setCurrentIndex(0)
        self._sync_nav_active(0)

    @classmethod
    def mirror_panel_index(cls) -> int:
        return cls.MIRROR_PANEL_INDEX

    @classmethod
    def settings_panel_index(cls) -> int:
        return cls.SETTINGS_PANEL_INDEX

    # ---- 导航切换 ----

    def _sync_nav_active(self, index: int):
        """同步导航选中态；只有设置页需要额外知道「设置」按钮对应哪个索引"""
        # 仅当设置面板确实入栈时传索引：否则类属性默认值(4)会与「投屏」页
        # 撞号，导致切到投屏时「设置」按钮也被点亮
        settings_idx = (self._stack.indexOf(self._settings_panel)
                        if self._settings_panel is not None else None)
        self._nav.set_active(index, settings_idx)

    def _on_nav_selected(self, index: int):
        """导航点击功能项：切换面板"""
        self._stack.setCurrentIndex(index)
        self._sync_nav_active(index)
        self.panel_switched.emit(index)

    def _on_settings_clicked(self):
        """导航点击设置：切到设置页并重新加载当前配置"""
        if self._settings_panel is None:
            return
        self._settings_panel.load_values()
        idx = self._stack.indexOf(self._settings_panel)
        self._stack.setCurrentIndex(idx)
        self._sync_nav_active(idx)
        self.panel_switched.emit(idx)

    def navigate_away_from_mirror(self):
        """从设置/功能页通用切换入口（controller 如需程序化切页时使用）"""
        self._stack.setCurrentIndex(0)
        self._sync_nav_active(0)

    # ---- 状态提示 ----

    @property
    def adb_panel(self):
        """ADB 面板（供 controller 下发运行时设置，如控制台最大行数）"""
        return self._adb_panel

    def set_status(self, text: str, level: str = "info"):
        """状态提示：落在 ADB 页面底部。level: info/warn/error

        为什么不在导航栏底部：导航栏是全局常驻区域，把 ADB 指令的执行反馈
        放在那里会让人误以为是全局提示，且切到设置/串口等页面时仍在显示。
        反馈属于 ADB 页面，跟随页面显示即可。
        """
        if self._adb_panel is not None:
            self._adb_panel.set_status(text, level)

    # ---- 设备下拉（转发给导航栏） ----

    def refresh_devices(self, devices: list[str], selected: str = None):
        """刷新设备下拉框，保留用户当前选择；无设备时显示提示"""
        combo = self._nav.device_combo()
        current = selected or combo.currentData() or ""
        existing = []
        for i in range(combo.count()):
            existing.append(combo.itemData(i) or "")
        # "未检测到设备"占位项 data 为 ""，与空设备列表区分；
        # 仅当项目内容一致且当前非禁用态时才可跳过（修复：启动时首次
        # 空列表与初始空列表相等被 early-return，导致下拉可点且为空）
        if existing == list(devices) and (devices or not combo.isEnabled()):
            return
        combo.blockSignals(True)
        try:
            combo.clear()
            if not devices:
                combo.addItem("未检测到设备", "")
                combo.setEnabled(False)
            else:
                combo.setEnabled(True)
                for d in devices:
                    combo.addItem(d, d)
                idx = combo.findData(current)
                if idx >= 0:
                    combo.setCurrentIndex(idx)
                else:
                    combo.setCurrentIndex(0)
        finally:
            combo.blockSignals(False)

    def get_selected_device(self) -> str:
        data = self._nav.device_combo().currentData()
        return data if data else ""

    # ---- 主题 ----

    def set_colors(self, colors: dict[str, str]):
        """应用主题颜色 - 各组件单独设样式，避免窗口级全局样式表导致拖动抖动"""
        self._colors = colors
        bg = colors.get("background", "#F5F8FC")

        # 主窗口背景用 QPalette（系统原生绘制），避免 QSS 背景在拖动时抖动
        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        self.setPalette(pal)

        # 右侧内容容器同样用 QPalette
        self._content_wrapper.setAutoFillBackground(True)
        cpal = self._content_wrapper.palette()
        cpal.setColor(QPalette.Window, QColor(bg))
        self._content_wrapper.setPalette(cpal)

        # 导航栏（深色固定底色，仅强调色随主题）
        self._nav.apply_colors(colors)

        # ADB 面板
        if self._adb_panel:
            self._adb_panel.apply_colors(colors)

        # 功能面板
        for p in self._blank_panels:
            p.apply_colors(colors)

        # 设置面板
        if self._settings_panel:
            self._settings_panel.apply_colors(colors)

    def get_current_panel_index(self) -> int:
        return self._stack.currentIndex()

    def is_device_sensitive_panel(self) -> bool:
        """当前面板是否依赖设备列表实时性（决定轮询用 3s 还是长间隔）
        索引在 setup_panels 中按实际布局回填，故此处读类属性而非写死常量"""
        idx = self.get_current_panel_index()
        sensitive = [0, self.MIRROR_PANEL_INDEX, self.SERIAL_PANEL_INDEX]
        return idx in sensitive
