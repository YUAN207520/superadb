"""录屏控件"""
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from ..widgets import style_factory as sf
from ..widgets.base_panel import BasePanel
from ..widgets.icon_library import IconLib
from ..widgets.ui_helpers import open_in_explorer


class RecordWidget(BasePanel):
    """录屏控件：开始/停止、计时、路径显示、打开文件夹"""

    def __init__(self, record_service, parent=None):
        super().__init__(parent)
        self._svc = record_service
        self._colors = {}  # apply_colors 注入；hint 色随主题
        # 录屏进行中标志：_on_failed 据此判断是否处于录屏态需恢复按钮。
        # 不可用 start_btn.isEnabled() 推断（按钮状态与服务状态可能不同步）
        self._recording = False
        self._init_ui()
        self._refresh_dir_label()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*sf.PANEL_MARGIN)
        layout.setSpacing(6)

        # 标题行：标题左 + 文件夹按钮右
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        title = QLabel("录屏")
        title.setStyleSheet(f"font-size:{sf.FONT_HEAD}px; font-weight:bold;")
        header.addWidget(title)
        header.addStretch()
        self._folder_btn = QPushButton()
        self._folder_btn.setFixedSize(26, 26)
        self._folder_btn.setIconSize(QSize(14, 14))
        self._folder_btn.setCursor(Qt.PointingHandCursor)
        self._folder_btn.setToolTip("打开录屏文件夹")
        self._folder_btn.setIcon(IconLib.folder())
        self._folder_btn.setStyleSheet(sf.folder_icon_button(self._colors))
        self._folder_btn.clicked.connect(self._on_open_folder)
        header.addWidget(self._folder_btn)
        layout.addLayout(header)

        self._dir_label = QLabel("")
        self._dir_label.setStyleSheet(sf.hint_label_style(self._colors))
        self._dir_label.setWordWrap(True)
        layout.addWidget(self._dir_label)

        self._timer_label = QLabel("00:00")
        self._timer_label.setStyleSheet(f"font-size:{sf.FONT_TIMER}px; font-weight:bold;")
        self._timer_label.setAlignment(Qt.AlignCenter)
        layout.addWidget(self._timer_label)

        layout.addStretch()

        btn_row = QHBoxLayout()
        self._start_btn = QPushButton("开始录屏")
        self._start_btn.setFixedHeight(sf.BTN_H_LARGE)
        self._start_btn.setCursor(Qt.PointingHandCursor)
        self._start_btn.clicked.connect(self._on_start)
        btn_row.addWidget(self._start_btn, 1)
        self._stop_btn = QPushButton("停止")
        self._stop_btn.setFixedHeight(sf.BTN_H_LARGE)
        self._stop_btn.setCursor(Qt.PointingHandCursor)
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._on_stop)
        btn_row.addWidget(self._stop_btn, 1)
        layout.addLayout(btn_row)

        # 连接服务信号：tick 计时，stopped/saved/failed 同步 UI 状态
        # 本 widget 由 AdbPanel 构造时创建一次、随应用退出销毁
        # （AdbPanel.refresh_groups 只重建分组 widget，不重建本控件）。
        # UniqueConnection 防重复连接，也免去 disconnect 未连接时
        # 打印 RuntimeWarning 的噪音。
        for sig, slot in [
            (self._svc.tick, self._on_tick),
            (self._svc.started, self._on_started),
            (self._svc.stopped, self._on_stopped),
            (self._svc.saved, self._on_saved),
            (self._svc.failed, self._on_failed),
        ]:
            sig.connect(slot, Qt.UniqueConnection)

    def _refresh_dir_label(self):
        target = self._svc.get_target_dir()
        self._dir_label.setText("保存到: " + str(target))
        # 复位样式：_on_open_folder 失败时会把 dir_label 染红，
        # 不复位会导致后续每次刷新都保持红色错误样式
        self._dir_label.setStyleSheet(sf.hint_label_style(self._colors))

    def _format_time(self, seconds):
        m = seconds // 60
        s = seconds % 60
        return "%02d:%02d" % (m, s)

    def _on_start(self):
        device = None
        if self._device_provider:
            try:
                dev = self._device_provider()
                device = dev if dev else None
            except Exception:
                device = None
        if not device:
            # 无可用设备：给出可见提示，不进入录屏流程
            self._dir_label.setText("未识别到设备，请先连接 ADB 设备")
            self._dir_label.setStyleSheet("font-size:11px; color:#C62828;")
            return
        # 异步启动：adb 校验/Popen 在后台线程（防 UI 卡顿），
        # 按钮状态由 started/failed 信号驱动（见 _on_started/_on_failed）
        self._start_btn.setEnabled(False)
        self._svc.start(device=device)

    def _on_stop(self):
        # 点击停止后立即置灰防重复点击；UI 状态由 stopped/failed 信号统一恢复
        self._stop_btn.setEnabled(False)
        # 仅触发停止；按钮恢复路径不变（手动/自动停止同一路径）
        self._svc.stop()

    def _reset_ui(self):
        """恢复到未录屏状态"""
        self._recording = False
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)
        self._timer_label.setText("00:00")
        self._refresh_dir_label()

    def _on_stopped(self):
        """录屏已停止（手动或到达时间限制自动停止）→ 恢复按钮"""
        self._reset_ui()

    def _on_saved(self, _path):
        """录屏文件已保存 → 刷新目录显示"""
        self._refresh_dir_label()

    def _on_started(self):
        """录屏已真正启动（后台 worker 完成 Popen）→ 进入录屏态"""
        self._recording = True
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)

    def _on_failed(self, _msg):
        """录屏失败（启动失败/拉取失败等）→ 恢复按钮。
        启动失败路径 _recording 仍为 False，但按钮已在 _on_start 置灰，
        必须无条件恢复。"""
        self._reset_ui()

    def _on_tick(self, seconds):
        self._timer_label.setText(self._format_time(seconds))

    def _on_open_folder(self):
        """用系统资源管理器打开录屏保存目录"""
        target = self._svc.get_target_dir()
        path = str(target)
        try:
            open_in_explorer(path)
        except Exception as e:
            # 打开失败时给出可见提示（对照 screenshot_widget 做法），而非静默吞掉
            self._dir_label.setText(f"打开文件夹失败: {e}")
            self._dir_label.setStyleSheet(sf.error_label_style())

    def on_dir_changed(self):
        self._refresh_dir_label()

    def apply_colors(self, colors):
        self._colors = colors
        accent_pressed = colors.get("accent_pressed", "#1565C0")
        # 开始按钮：accent 大按钮（13px 字号与截图按钮保持一致）
        self._start_btn.setStyleSheet(sf.primary_button(colors, font_size=13))
        # 停止按钮：语义红 #C62828 + hover #EF5350，禁用态跟随主题
        self._stop_btn.setStyleSheet(
            "QPushButton{background-color:#C62828;color:white;border:none;"
            "border-radius:6px;font-size:13px;font-weight:600;}"
            "QPushButton:hover{background-color:#EF5350;}"
            f"QPushButton:disabled{{background-color:{sf.disabled_bg(colors)};}}"
        )
        self._timer_label.setStyleSheet(
            f"font-size:{sf.FONT_TIMER}px; font-weight:bold; color:" + accent_pressed + ";")
        self._dir_label.setStyleSheet(sf.hint_label_style(colors))
        self._folder_btn.setStyleSheet(sf.folder_icon_button(colors))
        self._folder_btn.setIcon(IconLib.folder(QColor(colors.get("hint_fg", "#90A4AE"))))
