"""ADB 功能面板"""

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPalette, QTextCursor
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ..widgets import style_factory as sf
from ..widgets.base_panel import BasePanel
from ..widgets.icon_library import IconLib
from .record_widget import RecordWidget
from .screenshot_widget import ScreenshotWidget
from .shortcut_group_widget import ShortcutGroupWidget


class AdbPanel(BasePanel):
    run_shortcut = Signal(object)
    edit_shortcut = Signal(str, object)
    add_shortcut = Signal(str)
    delete_shortcut = Signal(str)
    edit_group = Signal(str, str)
    add_group = Signal()
    delete_group = Signal(str)
    stop_execution = Signal()
    run_adb_command = Signal(str)

    def __init__(self, screenshot_svc, record_svc, shortcut_svc, execution_svc, parent=None):
        super().__init__(parent)
        self._screenshot_svc = screenshot_svc
        self._record_svc = record_svc
        self._shortcut_svc = shortcut_svc
        self._execution_svc = execution_svc
        self._colors = {}
        self._group_widgets = []
        self._output_buf: list[str] = []  # 控制台输出攒批缓冲
        self._output_timer = QTimer(self)
        self._output_timer.setSingleShot(True)
        self._output_timer.setInterval(50)
        self._output_timer.timeout.connect(self._flush_output)
        self._init_ui()
        self.refresh_groups()

    def set_device_provider(self, provider):
        """注入设备选择回调：截图/录屏/快捷键执行前同步当前选中的设备"""
        super().set_device_provider(provider)
        # 同步给内部子控件
        self._screenshot_widget.set_device_provider(provider)
        self._record_widget.set_device_provider(provider)

    def refresh_display_ids(self, display_ids):
        """刷新截图控件的屏幕下拉框"""
        self._screenshot_widget.refresh_display_ids(display_ids)

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)

        layout.addLayout(self._build_tools_row())
        layout.addWidget(self._build_stop_placeholder())
        layout.addWidget(self._build_splitter(), 1)
        layout.addWidget(self._build_status_label())

    def _build_tools_row(self) -> QHBoxLayout:
        """顶部：截图 + 录屏两个工具卡片并排"""
        tools_row = QHBoxLayout()
        tools_row.setSpacing(12)
        self._screenshot_widget = ScreenshotWidget(self._screenshot_svc)
        tools_row.addWidget(self._screenshot_widget, 1)
        self._record_widget = RecordWidget(self._record_svc)
        tools_row.addWidget(self._record_widget, 1)
        return tools_row

    def _build_stop_placeholder(self) -> QWidget:
        """停止执行按钮（占位容器，避免 setVisible 重排闪烁）"""
        self._stop_btn = QPushButton("停止执行")
        self._stop_btn.setFixedHeight(30)
        self._stop_btn.setFixedWidth(110)
        self._stop_btn.setCursor(Qt.PointingHandCursor)
        self._stop_btn.setToolTip("中断当前正在执行的 ADB 指令序列")
        self._stop_btn.clicked.connect(self.stop_execution.emit)
        self._stop_btn.setEnabled(False)
        self._stop_btn.setVisible(False)
        self._stop_placeholder = QWidget()
        self._stop_placeholder.setFixedHeight(30)
        stop_layout = QHBoxLayout(self._stop_placeholder)
        stop_layout.setContentsMargins(0, 0, 0, 0)
        stop_layout.addStretch()
        stop_layout.addWidget(self._stop_btn)
        stop_layout.addStretch()
        return self._stop_placeholder

    def _build_splitter(self) -> QSplitter:
        """左右分栏：左=快捷键分组，右=ADB 控制台"""
        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(6)
        splitter.setChildrenCollapsible(False)

        # --- 左侧：快捷键分组 ---
        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(8)

        header_row = QHBoxLayout()
        header_label = QLabel("快捷键分组")
        header_label.setStyleSheet(sf.section_title(self._colors))
        header_row.addWidget(header_label)
        header_row.addStretch()
        self._add_group_btn = QPushButton("新增分组")
        self._add_group_btn.setFixedHeight(sf.BTN_H_SMALL)
        self._add_group_btn.setCursor(Qt.PointingHandCursor)
        self._add_group_btn.setToolTip("创建新的快捷指令分组")
        self._add_group_btn.clicked.connect(self.add_group.emit)
        header_row.addWidget(self._add_group_btn)
        left_layout.addLayout(header_row)

        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.NoFrame)
        # 滚动条样式在 apply_colors 中随主题刷新（深色适配）
        self._scroll.setAutoFillBackground(True)
        self._scroll.viewport().setAutoFillBackground(True)
        self._groups_container = QWidget()
        self._groups_container.setAutoFillBackground(True)
        self._groups_layout = QVBoxLayout(self._groups_container)
        self._groups_layout.setContentsMargins(0, 0, 0, 0)
        self._groups_layout.setSpacing(8)
        self._groups_layout.addStretch()
        self._scroll.setWidget(self._groups_container)
        left_layout.addWidget(self._scroll, 1)
        splitter.addWidget(left_widget)

        # --- 右侧：ADB 控制台 + 指令输入 ---
        right_widget = QWidget()
        right_layout = QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(6)

        console_header = QHBoxLayout()
        self._console_label = QLabel("ADB 控制台")
        self._console_label.setStyleSheet(sf.section_title(self._colors))
        console_header.addWidget(self._console_label)
        console_header.addStretch()
        self._clear_btn = QPushButton("清空")
        self._clear_btn.setFixedHeight(sf.BTN_H_TINY)
        self._clear_btn.setCursor(Qt.PointingHandCursor)
        self._clear_btn.setToolTip("清空控制台输出（不影响执行历史）")
        self._clear_btn.clicked.connect(self.clear_console)
        console_header.addWidget(self._clear_btn)
        right_layout.addLayout(console_header)

        self._console = QPlainTextEdit()
        self._console.setReadOnly(True)
        self._console.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        # 上限由设置页「控制台最大行数」下发；QPlainTextEdit 自动丢弃最旧 block
        self._console.setMaximumBlockCount(5000)
        right_layout.addWidget(self._console, 1)

        input_row = QHBoxLayout()
        input_row.setSpacing(8)
        self._cmd_input = QLineEdit()
        self._cmd_input.setPlaceholderText("输入 ADB 指令后按回车执行…")
        self._cmd_input.setFixedHeight(28)
        self._cmd_input.returnPressed.connect(self._on_run_adb_command)
        input_row.addWidget(self._cmd_input, 1)
        self._run_btn = QPushButton("执行")
        self._run_btn.setFixedHeight(28)
        # 72px：图标(14) + 文字 + secondary/primary 的左右 padding(14×2)，
        # 64px 会把「执行」字挤出可视区（实测 sizeHint=70）
        self._run_btn.setFixedWidth(72)
        self._run_btn.setCursor(Qt.PointingHandCursor)
        self._run_btn.setToolTip("执行输入框中的 ADB 指令（等同回车）")
        self._run_btn.clicked.connect(self._on_run_adb_command)
        input_row.addWidget(self._run_btn)
        right_layout.addLayout(input_row)
        splitter.addWidget(right_widget)

        # 对半分，设最小宽度防止折叠
        left_widget.setMinimumWidth(280)
        right_widget.setMinimumWidth(280)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([370, 370])
        self._splitter = splitter
        return splitter

    def _build_status_label(self) -> QLabel:
        """底部指令执行状态（单行 + 省略号 + tooltip 显示全文）

        只属于 ADB 页面（指令反馈是 ADB 操作的落点）。放在面板底部而非
        导航栏底部：导航栏是全局区域，与其他页面的状态混在一起会让人
        误以为是全局提示。
        """
        self._status_label = QLabel("")
        # 不换行 + 固定高度：状态提示只占单行。
        # 若开启 setWordWrap，长文本会折成 2~3 行（实测 200px 宽时需 42px、
        # 120px 宽时需 56px），但固定 20px 高只画得下第一行，其余被裁掉 ——
        # 既看不清也浪费布局空间。改用「单行 + 省略号 + tooltip 显示全文」。
        self._status_label.setTextFormat(Qt.PlainText)
        # 固定高度：自动换行 + 无高度约束会在垂直布局里抢走剩余空间
        self._status_label.setFixedHeight(20)
        self._status_label.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._status_timer = None   # QTimer，惰性创建（需在有事件循环后）
        self._status_text = ""      # 状态全文（标签上可能是省略形式）
        return self._status_label

    def set_status(self, text: str, level: str = "info"):
        """在 ADB 页面底部显示指令执行反馈。
        level: info/warn/error 决定颜色；info 级 6 秒后自动消失，
        warn/error 常驻直到被下次提示覆盖（失败信息不应被自动隐藏）"""
        if not text:
            return
        # controller 用 info/warn/error 三级，style_factory 用 idle/warn/fail
        kind = {"error": "fail", "warn": "warn"}.get(level, "idle")
        color = sf.status_color(self._colors, kind)
        self._status_label.setStyleSheet(
            f"color:{color}; font-size:11px; padding:0px 2px;")
        self._status_text = text
        self._status_label.setToolTip(text)
        self._refresh_status_text()
        if self._status_timer is None:
            self._status_timer = QTimer(self)
            self._status_timer.setSingleShot(True)
            # 连接一次即可：QTimer.stop() 足以取消尚未触发的清除，
            # 反复 disconnect/connect 在未连接时会刷 RuntimeWarning
            self._status_timer.timeout.connect(self.clear_status)
        self._status_timer.stop()
        if level == "info":
            self._status_timer.start(6000)

    def clear_status(self):
        """清空状态提示（info 级定时器到期时自动调用）"""
        self._status_text = ""
        self._status_label.setText("")
        self._status_label.setToolTip("")

    def resizeEvent(self, event):
        """面板宽度变化时重新计算省略：setText 里的省略基于当时的标签宽度，
        窗口拉伸后若不重算，会出现「明明放得下却还显示省略号」的情况"""
        super().resizeEvent(event)
        if getattr(self, "_status_text", ""):
            self._refresh_status_text()

    def _refresh_status_text(self):
        """把全文按标签当前宽度压成单行（超宽时右端省略）"""
        text = self._status_text
        width = self._status_label.width()
        if width > 8:
            text = self._status_label.fontMetrics().elidedText(
                text, Qt.ElideRight, width - 4)
        else:
            # 布局还没完成：先放全文。首帧之后 Qt 会触发 resizeEvent，
            # 届时 _refresh_status_text 会用真实宽度重新省略。
            QTimer.singleShot(0, self._refresh_status_text)
        self._status_label.setText(text)

    def _on_run_adb_command(self):
        """发送指令到控制器执行"""
        text = self._cmd_input.text().strip()
        if not text:
            return
        # 执行期间禁用输入与按钮，防止并发提交指令
        # 恢复由 controller 完成回调 on_adb_command_finished() 触发
        self._run_btn.setEnabled(False)
        self._cmd_input.setEnabled(False)
        self.run_adb_command.emit(text)
        self._cmd_input.clear()

    def on_adb_command_finished(self):
        """指令执行完成（controller 回调）：恢复输入与执行按钮"""
        self._run_btn.setEnabled(True)
        self._cmd_input.setEnabled(True)

    def _apply_scroll_bg(self, bg: str):
        """给 scroll 相关组件统一设 QPalette 背景"""
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        self._scroll.setPalette(pal)
        self._scroll.viewport().setPalette(pal)
        self._groups_container.setPalette(pal)

    def append_output(self, text: str):
        """向控制台追加输出（攒批 50ms 合并刷新）
        高频输出（如 logcat、for 循环指令）逐行调用会频繁触发 QPlainTextEdit
        重排与滚动条计算，阻塞 UI 线程。此处先入缓冲，由定时器统一 flush。
        单次 flush 超过 50KB 时截断，防止 bugreport 等大量输出撑爆内存"""
        if not text:
            return
        self._output_buf.append(text)
        if not self._output_timer.isActive():
            self._output_timer.start()

    def _flush_output(self):
        """把缓冲的输出一次性写入控制台"""
        if not self._output_buf:
            return
        text = "\n".join(self._output_buf)
        self._output_buf.clear()
        MAX_APPEND = 50000  # 单次追加上限 50KB
        if len(text) > MAX_APPEND:
            text = text[:MAX_APPEND] + "\n... (输出已截断，超过 50KB)"
        sb = self._console.verticalScrollBar()
        at_bottom = sb.value() >= sb.maximum() - sb.singleStep() * 2
        self._console.appendPlainText(text)
        if at_bottom:
            self._console.moveCursor(QTextCursor.End)

    def clear_console(self):
        """清空控制台"""
        self._output_buf.clear()
        self._output_timer.stop()
        self._console.clear()

    def set_console_max_lines(self, lines: int):
        """下发控制台最大保留行数（设置页保存后由 controller 调用）"""
        try:
            n = int(lines)
        except (TypeError, ValueError):
            return
        if n > 0:
            self._console.setMaximumBlockCount(n)

    def refresh_groups(self):
        """增量刷新分组列表：结构未变的分组原地更新，避免整页销毁重建
        （全量重建会导致滚动跳变、按钮闪烁，且阻塞 UI 线程）"""
        groups = self._shortcut_svc.get_groups()
        # 以 id 建立现有控件索引
        existing = {gw.group.id: gw for gw in self._group_widgets}
        new_ids = [g.id for g in groups]

        # 1) 删除已不存在的分组
        for gw in list(self._group_widgets):
            if gw.group.id not in new_ids:
                self._group_widgets.remove(gw)
                self._groups_layout.removeWidget(gw)
                gw.setParent(None)
                gw.deleteLater()

        # 2) 按新顺序更新 / 插入
        for idx, g in enumerate(groups):
            gw = existing.get(g.id)
            if gw is None:
                gw = ShortcutGroupWidget(g, self._execution_svc, on_run=self._on_run, on_edit=self._on_edit, on_add=self._on_add, on_delete=self._on_delete, on_edit_group=self._on_edit_group, on_delete_group=self._on_delete_group, on_busy=self._on_busy)
                if self._colors:
                    gw.apply_colors(self._colors)
                self._group_widgets.append(gw)
            else:
                gw.update_group(g)
            # 仅在位置不正确时重排，减少布局重算
            if self._groups_layout.indexOf(gw) != idx:
                self._groups_layout.insertWidget(idx, gw)

        # 3) 保证尾部 stretch 始终在最后
        stretch_idx = self._groups_layout.count() - 1
        if stretch_idx < len(groups):
            self._groups_layout.addStretch()

    def _on_run(self, shortcut):
        self.run_shortcut.emit(shortcut)
    def _on_busy(self, shortcut):
        """执行进行中点击快捷键：输出提示到控制台（widget 静默 return 用户会以为按钮失灵）"""
        self.append_output(f"[提示] 已有指令序列在执行中，忽略「{shortcut.name}」的运行请求")
    def _on_edit(self, group_id, shortcut):
        self.edit_shortcut.emit(group_id, shortcut)
    def _on_add(self, group_id):
        self.add_shortcut.emit(group_id)
    def _on_delete(self, shortcut_id):
        self.delete_shortcut.emit(shortcut_id)
    def _on_edit_group(self, group_id, name):
        self.edit_group.emit(group_id, name)
    def _on_delete_group(self, group_id):
        self.delete_group.emit(group_id)

    def show_stop_button(self):
        """执行真正开始时调用，显示停止按钮"""
        self._stop_btn.setEnabled(True)
        self._stop_btn.setVisible(True)

    def on_execution_finished(self):
        self._stop_btn.setEnabled(False)
        self._stop_btn.setVisible(False)

    def apply_colors(self, colors):
        self._colors = colors
        bg = colors.get("background", "#F5F8FC")
        # 用 QPalette 设背景（系统原生绘制，避免拖动抖动）
        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        self.setPalette(pal)
        # 同步 scroll 区背景 + 滚动条随主题
        self._apply_scroll_bg(bg)
        self._scroll.setStyleSheet(sf.scroll_bar(colors))
        self._screenshot_widget.apply_colors(colors)
        self._record_widget.apply_colors(colors)
        # 停止按钮（红色警示）/ 新增分组（次按钮）/ 执行（主按钮）/ 清空（次按钮）
        self._stop_btn.setStyleSheet(sf.stop_button())
        self._add_group_btn.setStyleSheet(sf.secondary_button(colors))
        # 图标：primary 按钮（执行）accent 底，图标须白色防同色不可见
        self._stop_btn.setIcon(IconLib.stop())
        self._add_group_btn.setIcon(IconLib.plus())
        self._run_btn.setIcon(IconLib.play(QColor("#FFFFFF")))
        self._clear_btn.setIcon(IconLib.clear())
        for b in (self._stop_btn, self._add_group_btn, self._run_btn, self._clear_btn):
            b.setIconSize(QSize(sf.ICON, sf.ICON))
        for gw in self._group_widgets:
            gw.apply_colors(colors)
        # 控制台标题
        self._console_label.setStyleSheet(sf.section_title(colors))
        # 控制台主题
        self._console.setStyleSheet(sf.console(colors))
        # 占位符文字色随主题（QSS 不作用于 placeholder）
        sf.apply_placeholder_color(self._cmd_input, colors)
        # 输入框主题
        self._cmd_input.setStyleSheet(sf.line_edit(colors))
        # 执行按钮主题
        self._run_btn.setStyleSheet(sf.primary_button(colors))
# 清空按钮主题
        self._clear_btn.setStyleSheet(sf.secondary_button(colors))
        # 底部状态标签（当前无提示时也先给中性色，避免沿用上一个主题的色）
        if not self._status_label.text():
            self._status_label.setStyleSheet(
                f"color:{sf.hint_text(colors)}; font-size:11px; padding:0px 2px;")
