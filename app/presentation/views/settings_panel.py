"""
设置页面（原设置弹窗转为面板页）

按功能分区：通用 / ADB / 存储位置 / 性能 / 关于
- 进入页面时加载当前配置；点「保存」写入全部设置并提示
- 主题下拉即时预览（save 后由 controller 重新应用主题）
- 「恢复默认设置」只重置配置项，不动快捷键分组
"""

import os

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QFrame,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ... import __version__
from ..widgets import style_factory as sf
from ..widgets import ui_helpers
from ..widgets.styled_combo_box import StyledComboBox
from ..widgets.ui_helpers import open_in_explorer, styled_primary, styled_secondary


class SettingsPanel(QWidget):
    """设置页面（QStackedWidget 中的一个页面）"""

    # 保存按钮点击：携带全部设置字典（controller 负责写入 config 并应用主题）
    save_requested = Signal(dict)
    # 恢复默认设置（controller 写回默认值并刷新界面状态）
    reset_requested = Signal()

    # ADB 测试完成信号：用独立 QObject 中转，避免类级 Signal 被多实例共享
    class _TestSignalEmitter(QObject):
        adb_test_done = Signal(bool, str)
        # 诊断包导出结果：(成功?, 路径或错误信息)
        diag_export_done = Signal(bool, str)

    INPUT_H = 34
    LABEL_W = 108  # 标签列宽：容纳「关闭时最小化」等最长标签

    def __init__(self, config_service, theme_service, autostart_manager, adb_service, parent=None):
        super().__init__(parent)
        self._config = config_service
        self._theme = theme_service
        self._autostart = autostart_manager
        self._adb = adb_service
        self._signal_emitter = SettingsPanel._TestSignalEmitter()
        self._signal_emitter.adb_test_done.connect(self._on_test_adb_done)
        self._signal_emitter.diag_export_done.connect(self._on_diag_export_done)
        self._colors: dict[str, str] = {}
        # apply_colors 需要统一刷新的控件集合（构造时登记，避免运行时反查布局）
        self._form_labels: list[QLabel] = []
        self._cards: list[QGroupBox] = []
        self._sec_btns: list[QPushButton] = []
        self._spins: list[QSpinBox] = []
        self._init_ui()
        self.load_values()

    # ---- 构建 ----

    def _init_ui(self):
        # 外层：滚动区适配更多设置项
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        outer.addWidget(scroll)

        body = QWidget()
        scroll.setWidget(body)

        layout = QVBoxLayout(body)
        layout.setContentsMargins(20, 16, 20, 16)
        layout.setSpacing(10)

        self._title = QLabel("设置")
        self._title.setStyleSheet("font-size:15px; font-weight:700;")
        layout.addWidget(self._title)

        self._build_general(layout)
        self._build_adb(layout)
        self._build_storage(layout)
        self._build_performance(layout)
        self._build_about(layout)

        layout.addStretch()

        # 底部操作行：恢复默认（左）+ 保存（右）
        btn_layout = QHBoxLayout()
        btn_layout.setSpacing(10)
        reset_btn = styled_secondary(QPushButton("恢复默认设置"))
        reset_btn.setFixedHeight(self.INPUT_H)
        reset_btn.setCursor(Qt.PointingHandCursor)
        reset_btn.setToolTip("将除快捷键分组外的所有设置恢复为出厂默认值")
        reset_btn.clicked.connect(self._on_reset)
        self._sec_btns.append(reset_btn)
        btn_layout.addWidget(reset_btn)
        btn_layout.addStretch()

        save_btn = styled_primary(QPushButton("保存"))
        save_btn.setFixedHeight(self.INPUT_H)
        save_btn.setCursor(Qt.PointingHandCursor)
        save_btn.clicked.connect(self._on_save)
        save_btn.setDefault(True)
        self._save_btn_ref = save_btn
        btn_layout.addWidget(save_btn)
        layout.addLayout(btn_layout)

        # 测试结果标签放在保存行之后：测试 adb 的反馈紧邻按钮，视线不跳
        self._test_label = QLabel("")
        self._test_label.setStyleSheet("font-size:11px;")
        layout.addWidget(self._test_label)

    def _add_section(self, layout, title: str) -> QGridLayout:
        """新增一个设置分区（QGroupBox 卡片 + 内嵌表单网格）"""
        box = QGroupBox(title)
        grid = QGridLayout(box)
        grid.setContentsMargins(12, 18, 12, 12)
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(9)
        grid.setColumnMinimumWidth(0, self.LABEL_W)
        grid.setColumnStretch(1, 1)
        layout.addWidget(box)
        self._cards.append(box)
        return grid

    def _label(self, text: str) -> QLabel:
        """表单标签：固定宽度右对齐，登记到统一配色列表"""
        lab = QLabel(text)
        lab.setFixedHeight(self.INPUT_H)
        lab.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._form_labels.append(lab)
        return lab

    def _spacer(self) -> QLabel:
        """左列占位（复选框行没有标签）"""
        s = QLabel("")
        s.setFixedHeight(self.INPUT_H)
        s.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        return s

    def _spin(self, lo: int, hi: int, step: int, suffix: str) -> QSpinBox:
        """数值输入：统一样式、范围与单位后缀"""
        sp = QSpinBox()
        sp.setRange(lo, hi)
        sp.setSingleStep(step)
        sp.setSuffix(suffix)
        sp.setFixedHeight(self.INPUT_H)
        # QSpinBox 宽度随位数变化会导致表单抖动，固定为可容纳 6 位数的宽度
        sp.setFixedWidth(140)
        sp.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self._spins.append(sp)
        return sp

    def _dir_row(self, edit: QLineEdit, browse_slot) -> QHBoxLayout:
        """目录输入行：输入框 + 浏览按钮"""
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(edit, 1)
        btn = styled_secondary(QPushButton("浏览..."))
        btn.setFixedHeight(self.INPUT_H)
        btn.setCursor(Qt.PointingHandCursor)
        btn.clicked.connect(browse_slot)
        self._sec_btns.append(btn)
        row.addWidget(btn)
        return row

    # ---- 分区：通用 ----

    def _build_general(self, layout):
        grid = self._add_section(layout, "通用")
        row = 0

        grid.addWidget(self._label("主题："), row, 0)
        self._theme_combo = StyledComboBox()
        self._theme_combo.setFixedHeight(self.INPUT_H)
        for name in self._theme.get_theme_names():
            self._theme_combo.addItem(name)
        grid.addWidget(self._theme_combo, row, 1)

        row += 1
        grid.addWidget(self._spacer(), row, 0)
        self._top_check = QCheckBox("窗口默认置顶")
        self._top_check.setToolTip("启动后可保持窗口浮于其他程序之上")
        grid.addWidget(self._top_check, row, 1)

        row += 1
        grid.addWidget(self._spacer(), row, 0)
        self._tray_check = QCheckBox("关闭窗口时最小化到托盘")
        self._tray_check.setToolTip(
            "开启后点窗口 X 只在托盘保留运行，不退出程序；\n"
            "退出请使用托盘菜单「退出」。系统托盘不可用时此项不生效")
        grid.addWidget(self._tray_check, row, 1)

        row += 1
        grid.addWidget(self._spacer(), row, 0)
        self._autostart_check = QCheckBox("开机自启动")
        grid.addWidget(self._autostart_check, row, 1)

    # ---- 分区：ADB ----

    def _build_adb(self, layout):
        grid = self._add_section(layout, "ADB")
        row = 0

        grid.addWidget(self._label("ADB 路径："), row, 0)
        adb_row = QHBoxLayout()
        adb_row.setSpacing(6)
        self._adb_edit = QLineEdit()
        self._adb_edit.setFixedHeight(self.INPUT_H)
        self._adb_edit.setPlaceholderText("留空则使用系统 PATH 中的 adb")
        adb_row.addWidget(self._adb_edit, 1)

        adb_btn = styled_secondary(QPushButton("浏览..."))
        adb_btn.setFixedHeight(self.INPUT_H)
        adb_btn.setCursor(Qt.PointingHandCursor)
        adb_btn.clicked.connect(self._browse_adb)
        self._sec_btns.append(adb_btn)
        adb_row.addWidget(adb_btn)

        adb_test_btn = styled_secondary(QPushButton("测试"))
        adb_test_btn.setFixedHeight(self.INPUT_H)
        adb_test_btn.setCursor(Qt.PointingHandCursor)
        adb_test_btn.setToolTip("使用上方路径（或 PATH 中的 adb）测试设备连接")
        adb_test_btn.clicked.connect(self._test_adb)
        self._adb_test_btn = adb_test_btn
        self._sec_btns.append(adb_test_btn)
        adb_row.addWidget(adb_test_btn)
        grid.addLayout(adb_row, row, 1)

        row += 1
        grid.addWidget(self._label("命令超时："), row, 0)
        self._timeout_spin = self._spin(5, 300, 5, " 秒")
        self._timeout_spin.setToolTip(
            "单条 ADB 命令的最长等待时间，超时后终止该命令\n"
            "设备响应较慢时可调大；大批量截图/长命令不受此限制")
        timeout_row = QHBoxLayout()
        timeout_row.setSpacing(8)
        timeout_row.addWidget(self._timeout_spin)
        self._timeout_hint = QLabel("超时后自动终止该条命令")
        timeout_row.addWidget(self._timeout_hint, 1)
        grid.addLayout(timeout_row, row, 1)

    # ---- 分区：存储位置 ----

    def _build_storage(self, layout):
        grid = self._add_section(layout, "存储位置")
        row = 0

        grid.addWidget(self._label("截图目录："), row, 0)
        self._screenshot_edit = QLineEdit()
        self._screenshot_edit.setFixedHeight(self.INPUT_H)
        self._screenshot_edit.setPlaceholderText("留空则使用 主目录/超级ADB/截图/")
        grid.addLayout(self._dir_row(self._screenshot_edit, self._browse_screenshot),
                       row, 1)

        row += 1
        grid.addWidget(self._label("录屏目录："), row, 0)
        self._record_edit = QLineEdit()
        self._record_edit.setFixedHeight(self.INPUT_H)
        self._record_edit.setPlaceholderText("留空则使用 主目录/超级ADB/录屏/")
        grid.addLayout(self._dir_row(self._record_edit, self._browse_record),
                       row, 1)

        row += 1
        grid.addWidget(self._label("配置文件："), row, 0)
        cfg_row = QHBoxLayout()
        cfg_row.setSpacing(6)
        self._about_path = QLabel("")
        cfg_row.addWidget(self._about_path, 1)
        open_cfg_btn = styled_secondary(QPushButton("打开目录"))
        open_cfg_btn.setFixedHeight(self.INPUT_H)
        open_cfg_btn.setCursor(Qt.PointingHandCursor)
        open_cfg_btn.setToolTip("在资源管理器中打开配置文件所在目录")
        open_cfg_btn.clicked.connect(self._open_config_dir)
        self._sec_btns.append(open_cfg_btn)
        cfg_row.addWidget(open_cfg_btn)
        grid.addLayout(cfg_row, row, 1)

        # 数据目录来源说明：免安装绿色版的核心预期是「拷走程序目录，
        # 配置与用例库一起走」。用户必须能一眼确认数据实际落在哪里，
        # 否则换机后找不到数据会以为是程序 bug。
        row += 1
        grid.addWidget(self._label("数据位置："), row, 0)
        self._data_source_label = QLabel("")
        self._data_source_label.setWordWrap(True)
        grid.addWidget(self._data_source_label, row, 1)

    # ---- 分区：性能 ----

    def _build_performance(self, layout):
        grid = self._add_section(layout, "性能")
        row = 0

        grid.addWidget(self._label("活跃轮询："), row, 0)
        self._poll_active_spin = self._spin(1, 60, 1, " 秒")
        self._poll_active_spin.setToolTip(
            "ADB / 投屏 / 串口页面检查设备插拔的间隔\n"
            "调小插拔感知更快，但会增加 adb 调用次数")
        grid.addWidget(self._poll_active_spin, row, 1)

        row += 1
        grid.addWidget(self._label("空闲轮询："), row, 0)
        self._poll_idle_spin = self._spin(1, 300, 5, " 秒")
        self._poll_idle_spin.setToolTip(
            "设置 / 诊断等页面检查设备插拔的间隔\n"
            "调大更省资源，但插入设备后需要更久才能看到")
        grid.addWidget(self._poll_idle_spin, row, 1)

        row += 1
        grid.addWidget(self._label("控制台行数："), row, 0)
        self._console_spin = self._spin(200, 100000, 500, " 行")
        self._console_spin.setToolTip(
            "ADB 控制台保留的最大输出行数，超出后自动丢弃最旧内容\n"
            "调大能回看更多历史，但占用更多内存")
        grid.addWidget(self._console_spin, row, 1)

        row += 1
        grid.addWidget(self._label("投屏空闲停止："), row, 0)
        self._mirror_idle_spin = self._spin(1, 60, 1, " 分钟")
        self._mirror_idle_spin.setToolTip(
            "离开投屏页后，投屏在后台继续运行的时间\n"
            "超时后自动停止投屏以释放 USB 带宽与 CPU\n"
            "调大可避免「看别的页面再切回」时被中断")
        idle_row = QHBoxLayout()
        idle_row.setSpacing(8)
        idle_row.addWidget(self._mirror_idle_spin)
        self._mirror_idle_hint = QLabel("切回投屏页会取消计时")
        idle_row.addWidget(self._mirror_idle_hint, 1)
        grid.addLayout(idle_row, row, 1)

    # ---- 分区：关于 ----

    def _build_about(self, layout):
        grid = self._add_section(layout, "关于")
        row = 0

        grid.addWidget(self._label("版本："), row, 0)
        self._version_label = QLabel(f"超级ADB  v{__version__}")
        self._version_label.setFixedHeight(self.INPUT_H)
        grid.addWidget(self._version_label, row, 1)

        row += 1
        grid.addWidget(self._spacer(), row, 0)
        self._about_hint = QLabel("设备调试工具箱：ADB 指令 / 快捷键组 / 截图录屏 / 投屏 / 诊断")
        grid.addWidget(self._about_hint, row, 1)

        # 一键诊断包：现场报障时把版本/环境/日志/配置摘要打成 zip。
        # 这是把「技术支持来回问三四轮」压缩成「点一下发过来」的关键入口
        row += 1
        grid.addWidget(self._label("问题反馈："), row, 0)
        diag_row = QHBoxLayout()
        diag_row.setSpacing(6)
        self._diag_hint = QLabel("遇到异常时导出诊断包发给开发")
        diag_row.addWidget(self._diag_hint, 1)
        self._diag_btn = styled_secondary(QPushButton("导出诊断包"))
        self._diag_btn.setFixedHeight(self.INPUT_H)
        self._diag_btn.setCursor(Qt.PointingHandCursor)
        self._diag_btn.setToolTip(
            "打包版本信息、环境检测、设备列表（脱敏）、配置摘要与日志，\n"
            "便于开发定位问题。不会修改任何现有配置")
        self._diag_btn.clicked.connect(self._on_export_diagnostics)
        self._sec_btns.append(self._diag_btn)
        diag_row.addWidget(self._diag_btn)
        grid.addLayout(diag_row, row, 1)

    def _on_export_diagnostics(self):
        """导出诊断包（后台线程执行，避免打包大日志时界面冻结）"""
        from PySide6.QtWidgets import QFileDialog
        try:
            from ...core import diagnostics as diag
            name = diag.default_export_name()
        except Exception:
            name = "SuperADB_diag.zip"
        path, _ = QFileDialog.getSaveFileName(
            self.window(), "保存诊断包", name, "ZIP 压缩包 (*.zip)")
        if not path:
            return
        self._diag_btn.setEnabled(False)
        self._diag_btn.setText("导出中...")

        def _worker():
            try:
                dest = diag.export_diagnostic_package(
                    path,
                    adb_service=self._adb,
                    config_service=self._config,
                    include_logs=True,
                    include_rotated=True)
                ok, payload = True, dest
            except Exception as e:
                ok, payload = False, str(e)
            try:
                self._signal_emitter.diag_export_done.emit(ok, payload)
            except RuntimeError:
                # 面板已销毁，emit 无接收方
                pass

        import threading
        threading.Thread(target=_worker, daemon=True,
                         name="DiagExport").start()

    def _on_diag_export_done(self, ok: bool, payload: str):
        """诊断包导出完成（主线程回调）"""
        self._diag_btn.setEnabled(True)
        self._diag_btn.setText("导出诊断包")
        if not ok:
            ui_helpers.show_error(
                self, "导出失败",
                f"诊断包生成失败：{payload}\n\n可直接把日志文件发送给开发：\n"
                f"{self._config.get_db_path()}")
            return
        ui_helpers.show_info(
            self, "导出完成",
            f"诊断包已保存：\n{payload}\n\n"
            "设备序列号与本地路径已脱敏，可直接发给开发排查。")

    # ---- 数据 ----

    def load_values(self):
        """加载当前配置（每次进入设置页时由 controller 调用）"""
        c = self._config
        self._adb_edit.setText(c.get_adb_path() or "")
        self._screenshot_edit.setText(c.get_screenshot_dir() or "")
        self._record_edit.setText(c.get_record_dir() or "")

        current_theme = self._theme.get_current_theme()
        idx = self._theme_combo.findText(current_theme)
        if idx >= 0:
            self._theme_combo.setCurrentIndex(idx)

        self._top_check.setChecked(c.get("always_on_top", False))
        self._autostart_check.setChecked(self._autostart.is_enabled())
        self._tray_check.setChecked(c.get_close_to_tray())
        self._timeout_spin.setValue(c.get_adb_timeout())
        # 配置存毫秒，界面按秒展示（向下取整到秒，最小 1）
        self._poll_active_spin.setValue(max(1, c.get_poll_interval_active() // 1000))
        self._poll_idle_spin.setValue(max(1, c.get_poll_interval_idle() // 1000))
        self._console_spin.setValue(c.get_console_max_lines())
        self._mirror_idle_spin.setValue(c.get_mirror_idle_timeout())

        db_path = c.get_db_path()
        self._about_path.setText(db_path)
        self._about_path.setToolTip(db_path)
        # 数据来源说明：便携=跟着程序目录走；否则提示换机需单独备份
        try:
            from ...core import paths as app_paths
            source = app_paths.data_source()
            self._data_source_label.setText(
                f"● {source}\n便携模式下，整个程序目录即完整数据（可直接拷贝迁移）"
                if app_paths.is_portable()
                else f"● {source}\n换电脑需单独备份并拷回此目录")
        except Exception:
            self._data_source_label.setText("")

    def collect_values(self):
        """收集表单值；无效路径项不写键（保留原配置），返回 (values, ignored)"""
        adb_path = self._adb_edit.text().strip() or None
        screenshot_dir = self._screenshot_edit.text().strip() or None
        record_dir = self._record_edit.text().strip() or None
        theme_name = self._theme_combo.currentText() or self._theme.get_current_theme()
        values = {
            "theme": theme_name,
            "always_on_top": self._top_check.isChecked(),
            "autostart": self._autostart_check.isChecked(),
            "close_to_tray": self._tray_check.isChecked(),
            "adb_timeout": self._timeout_spin.value(),
            "poll_interval_active": self._poll_active_spin.value() * 1000,
            "poll_interval_idle": self._poll_idle_spin.value() * 1000,
            "console_max_lines": self._console_spin.value(),
            "mirror_idle_timeout": self._mirror_idle_spin.value(),
        }
        ignored = []
        if adb_path and not self._adb.validate_path(adb_path):
            ignored.append("ADB 路径")
        else:
            values["adb_path"] = adb_path
        if screenshot_dir and not os.path.isdir(screenshot_dir):
            ignored.append("截图目录")
        else:
            values["screenshot_dir"] = screenshot_dir
        if record_dir and not os.path.isdir(record_dir):
            ignored.append("录屏目录")
        else:
            values["record_dir"] = record_dir
        return values, ignored

    def _on_save(self):
        values, ignored = self.collect_values()
        self.save_requested.emit(values)
        if ignored:
            ui_helpers.show_warning(
                self, "部分设置未保存",
                "以下设置项无效，已忽略（保留原配置）：\n" + "、".join(ignored))

    def _on_reset(self):
        """恢复默认设置：二次确认，避免误点清空配置"""
        if ui_helpers.ask_confirm(
                self, "恢复默认设置",
                "将把除快捷键分组外的所有设置恢复为默认值。\n是否继续？",
                yes_text="恢复默认"):
            self.reset_requested.emit()
            self.load_values()  # 表单立即反映默认值，无需手动重新进入页面

    # ---- 浏览 / 测试 ----

    def _browse_adb(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 adb 可执行文件", os.path.expanduser("~"))
        if path:
            self._adb_edit.setText(path)

    def _browse_screenshot(self):
        path = QFileDialog.getExistingDirectory(
            self, "选择截图保存目录", os.path.expanduser("~"))
        if path:
            self._screenshot_edit.setText(path)

    def _browse_record(self):
        path = QFileDialog.getExistingDirectory(
            self, "选择录屏保存目录", os.path.expanduser("~"))
        if path:
            self._record_edit.setText(path)

    def _open_config_dir(self):
        """打开配置文件所在目录"""
        try:
            open_in_explorer(os.path.dirname(self._config.get_db_path()))
        except Exception:
            pass

    def _test_adb(self):
        test_path = self._adb_edit.text().strip() or None
        self._adb_test_btn.setEnabled(False)
        # 提示色随主题（深色下提亮，避免 #546E7A 对比度不足）
        hint = self._colors.get("hint_fg", "#90A4AE") if self._colors else "#90A4AE"
        self._test_label.setStyleSheet(f"font-size:11px; color:{hint};")
        self._test_label.setText("测试中...")

        def _worker():
            try:
                ok, msg = self._adb.test_connection(test_path)
            except Exception as e:
                # test_connection 内部异常也必须回报，否则按钮永久停在禁用态
                ok, msg = False, f"测试异常: {e}"
            try:
                self._signal_emitter.adb_test_done.emit(ok, msg)
            except RuntimeError:
                # 面板已销毁，emit 无接收方：无需恢复按钮（控件也随之销毁）
                pass

        import threading
        threading.Thread(target=_worker, daemon=True, name="AdbTest").start()

    def _on_test_adb_done(self, ok, msg):
        self._adb_test_btn.setEnabled(True)
        if ok:
            self._test_label.setStyleSheet("font-size:11px; color:#2E7D32;")
            self._test_label.setText("连接成功")
        else:
            self._test_label.setStyleSheet("font-size:11px; color:#C62828;")
            self._test_label.setText(f"失败: {msg}")

    # ---- 主题 ----

    def apply_colors(self, colors: dict[str, str]):
        """主题联动：卡片 / 输入框 / 按钮 / 标签统一配色"""
        self._colors = colors
        accent = colors.get("accent", "#2196F3")
        border = colors.get("card_border", "#E0E8F0")
        fg = colors.get("panel_fg", "#37474F")
        panel_bg = colors.get("panel_bg", "#FFFFFF")

        self._title.setStyleSheet(f"color:{fg}; font-size:15px; font-weight:700;")

        # 分区卡片
        card_style = sf.group_box(colors)
        for box in self._cards:
            box.setStyleSheet(card_style)

        for edit in (self._adb_edit, self._screenshot_edit, self._record_edit):
            edit.setStyleSheet(sf.line_edit(colors))
            sf.apply_placeholder_color(edit, colors)

        for sp in self._spins:
            sp.setStyleSheet(sf.spin_box(colors))

        self._theme_combo.setStyleSheet(sf.combo_box(colors))
        self._theme_combo.setPopupColors(panel_bg, border, accent, fg)

        # 按钮悬浮效果：sf 工厂 QSS
        for b in self._sec_btns:
            b.setStyleSheet(sf.secondary_button(colors))
        if hasattr(self, "_save_btn_ref"):
            self._save_btn_ref.setStyleSheet(sf.primary_button(colors))

        check_style = sf.check_box(colors)
        for chk in (self._top_check, self._tray_check, self._autostart_check):
            chk.setStyleSheet(check_style)

        # 表单标签
        for lab in self._form_labels:
            lab.setStyleSheet(
                f"color:{fg}; font-size:12px; background:transparent;")

        # 辅助说明与关于信息
        hint_style = sf.hint_label_style(colors)
        for lab in (self._timeout_hint, self._about_path, self._about_hint,
                    self._mirror_idle_hint, self._data_source_label):
            lab.setStyleSheet(hint_style)
        self._version_label.setStyleSheet(f"color:{fg}; font-size:12px;")
