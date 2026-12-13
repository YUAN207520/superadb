"""串口功能面板：连接状态栏 + 快捷指令 + 串口终端控制台"""
import os
import queue
import re
import sys
import threading
import uuid
from datetime import datetime

from PySide6.QtCore import QEvent, QPoint, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QPalette
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ...core.services.serial_service import (
    NEWLINE_OPTIONS,
    SerialConfig,
    SerialService,
    list_serial_ports,
)
from ..widgets import style_factory as sf
from ..widgets.icon_library import IconLib
from ..widgets.serial_terminal import SerialTerminal
from ..widgets.styled_combo_box import StyledComboBox
from .serial_config_dialog import SerialConfigDialog
from .serial_shortcut_edit_dialog import SerialShortcutEditDialog

# ANSI/C0 控制字符可见化：设备发来的 ESC[H、ESC[J 等控制序列在 Qt 字体里
# 没有字形，会显示成方框 □，看起来像乱码。转成 \x1B 形式既保留真相又不误导。
# 保留 \n（多行批合并用）与 \t（对齐输出），其余 C0 与 DEL 一律转义。
_VISIBLE_CTRL = {
    c: f"\\x{c:02X}"
    for c in list(range(0x00, 0x20)) + [0x7F]
    if c not in (0x0A, 0x09)
}


def visible_controls(text: str) -> str:
    """把不可打印的控制字符转成 \\xNN 可见形式，正常文本原样返回"""
    if not text:
        return text
    return text.translate(_VISIBLE_CTRL)


# ANSI CSI 序列（ESC [ 参数 终止符）：设备用它做光标定位/清屏等界面重绘。
# 常见于 dtach 会话切换、登录程序、top/vi 等全屏应用。
_ANSI_CSI_RE = re.compile(r"\x1b\[([0-9;?]*)([A-Za-z])")

# 终止符 → 人类可读语义。只收录实际会遇到的常用项，
# 未收录的保留 \x1B 转义形式，避免猜测错误误导用户
_CSI_MEANING = {
    "H": "光标归位",
    "J": "清除屏幕",
    "K": "清除行",
    "A": "光标上移",
    "B": "光标下移",
    "C": "光标右移",
    "D": "光标左移",
    "m": "设置显示属性",
    "h": "启用模式",
    "l": "关闭模式",
}


def describe_ansi(text: str) -> str:
    """把 ANSI 控制序列转成人类可读提示，避免用户看到 \x1B 天书。

    三种情况：
      1. 整行只是控制序列 → 合并成一句「[终端控制] 清除屏幕 + 光标归位」，
         这是 dtach/登录程序重绘界面的正常动作，明确告知不是报错
      2. 混杂文本与控制序列 → 剥掉控制序列只留文本（界面刷新噪声不必显示）
      3. 没有控制序列 → 原样返回

    未被识别的序列仍走 visible_controls 转义，保留原始字节信息——
    升级固件/新协议调试时不能把未知序列直接吞掉。
    """
    if not text or "\x1b" not in text:
        return text

    meanings = []
    unknown = []

    def _collect(m):
        final = m.group(2)
        desc = _CSI_MEANING.get(final)
        if desc is None:
            unknown.append(m.group(0))
            return ""
        if desc not in meanings:
            meanings.append(desc)
        return ""

    stripped = _ANSI_CSI_RE.sub(_collect, text)

    if unknown:
        # 含未识别序列：整行退回转义显示，不隐藏任何字节
        return visible_controls(text)

    if meanings:
        label = " + ".join(meanings)
        if stripped.strip():
            return f"{stripped.strip()}  [终端控制] {label}"
        return f"[终端控制] {label}（设备在刷新界面，非报错）"

    # 有 ESC 但不是标准 CSI（如 ESC(0 切换字符集）：保守转义
    return visible_controls(text)


# 触发「本地提示符失效」的控制序列终止符：设备重绘整个画面 = 会话/上下文
# 已切换，本地记住的 "# "/"$ " 属于上一个 shell，继续显示会误导用户
# （典型场景：QNX 的 # 一直显示着，但人已经在 Android 的 $ 里）
_SCREEN_REDRAW_FINALS = ("J",)


def ansi_clears_screen(text: str) -> bool:
    """该行是否含清屏/重绘类控制序列（ESC[J 等）"""
    if not text or "\x1b" not in text:
        return False
    return any(m.group(2) in _SCREEN_REDRAW_FINALS
               for m in _ANSI_CSI_RE.finditer(text))


class _DragScrollArea(QScrollArea):
    """横向拖拽平移的滚动区（无滚动条）：按住鼠标左右拖动滚动内容；
    拖动超过阈值时抑制按钮点击，避免拖动误触发指令"""

    DRAG_THRESHOLD = 5  # 超过此位移判定为拖动（px）

    def __init__(self, parent=None):
        super().__init__(parent)
        self._dragging = False
        self._pressed = False
        self._start_pos = None
        self._start_hbar = 0
        self._moved = False
        self.setMouseTracking(True)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self._moved = False
            self._start_pos = event.position().toPoint()
            self._start_hbar = self.horizontalScrollBar().value()
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._pressed and self._start_pos is not None:
            delta = event.position().x() - self._start_pos.x()
            if abs(delta) > self.DRAG_THRESHOLD:
                self._moved = True
            self.horizontalScrollBar().setValue(self._start_hbar - int(delta))
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._pressed = False
        if self._moved and event.button() == Qt.LeftButton:
            # 拖动结束：吃掉本次释放，阻断事件传给按钮（防误触发点击）
            self._moved = False
            # 拖动中被平移的按钮可能残留 hover 态（收不到 release/leave），
            # 统一补发 Leave 清掉视觉残留。
            # 注意：PySide6 没有 QLeaveEvent 类，Leave 事件统一用
            # QEvent(QEvent.Leave) 构造（每个控件需要独立实例）
            for w in self.findChildren(QWidget):
                if w.underMouse():
                    QApplication.sendEvent(w, QEvent(QEvent.Leave))
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        # 拖动后的双击残余也吞掉，避免连击误触发
        if self._moved:
            self._moved = False
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class _HeaderDragSpacer(QWidget):
    """头部行空白占位：按住此处左右拖动可平移当前分组按钮区"""

    DRAG_THRESHOLD = 5

    def __init__(self, panel, parent=None):
        super().__init__(parent)
        self._panel = panel
        self._pressed = False
        self._start_x = 0
        self._start_hbar = 0
        self.setCursor(Qt.OpenHandCursor)

    def _target_scroll(self):
        """当前显示分组的按钮滚动区（第一个 _GroupFlowScroll）"""
        return next(iter(self._panel.findChildren(_GroupFlowScroll)), None)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self._start_x = int(event.position().x())
            sc = self._target_scroll()
            self._start_hbar = sc.horizontalScrollBar().value() if sc else 0
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._pressed:
            delta = int(event.position().x()) - self._start_x
            sc = self._target_scroll()
            if sc:
                sc.horizontalScrollBar().setValue(self._start_hbar - delta)
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        self._pressed = False
        super().mouseReleaseEvent(event)


class _GroupFlowScroll(_DragScrollArea):
    """分组按钮滚动区：宽度始终对齐整数个按钮（N*88+(N-1)*8），
    最后一个按钮永不截断，随容器可用宽度自适应；超出部分拖拽查看。
    宽度基准取父容器宽度，避免基于自身宽度反复收缩的死循环"""

    def __init__(self, btn_w, spacing, parent=None):
        super().__init__(parent)
        self._btn_w = btn_w
        self._spacing = spacing

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._snap_width()

    def _snap_width(self):
        host = self.parentWidget()
        if host is None:
            return
        avail = host.width()
        n = max(1, (avail + self._spacing) // (self._btn_w + self._spacing))
        snapped = int(n * self._btn_w + (n - 1) * self._spacing)
        if snapped != self.width():
            self.setFixedWidth(snapped)


class SerialPanel(QWidget):
    """串口页面：连接参数弹窗配置、快捷指令按钮、终端式串口控制台"""

    run_sequence_requested = Signal(dict)   # 快捷指令点击（dict 含 commands/interval 等）
    stop_sequence_requested = Signal()      # 停止序列
    log_notify = Signal(str)                # 日志子系统提示（写线程 emit → 主线程显示）

    SERIAL_SHORTCUTS_KEY = "serial_shortcuts"
    SERIAL_PARAMS_KEY = "serial_params"

    def __init__(self, serial_service: SerialService, config_service, parent=None):
        super().__init__(parent)
        self._svc = serial_service
        self._config = config_service
        self._colors = {}
        self._shortcut_btns = []            # [(btn, shortcut_dict)]
        self._params = {}                   # 当前连接参数（弹窗保存）
        self._raw_requested = False          # 是否已向服务端申请 rx_bytes
        # 日志文件状态：写线程与主线程都会访问，统一由 _log_lock 保护。
        # RLock 因为 _flush_log_lines 持锁时会再调 _open_log_file
        self._log_lock = threading.RLock()
        self._log_file = None               # 串口日志文件句柄
        self._log_path = ""                 # 当前日志文件路径
        self._log_open_failed = False       # 日志打开/写入失败标志（避免反复重试）
        self._log_day = ""                  # 当前日志文件对应的日期（跨天滚动用）
        self._log_append_mode = True        # 追加模式快照：写线程不读 QCheckBox
        # 开关状态快照：_write_log 可能被非主线程的调用链触达，读 QWidget
        # 状态不规范（Qt 控件只保证在 GUI 线程可安全访问）
        self._log_save_enabled = False
        # 异步落盘：主线程只入队，写线程批量 flush，避免磁盘 IO 阻塞 UI
        self._log_queue = queue.Queue(maxsize=20000)
        self._log_thread = None
        self._log_stop = threading.Event()
        self._log_dropped = 0               # 队列满时丢弃的行数（上报给用户）
        self._open_thread = None            # SerialOpen 连接线程（shutdown 时回收）
        self._close_thread = None           # SerialClose 关闭线程（同上）
        # HEX 显示攒批：高频原始帧逐帧 append 会拖垮主线程
        self._hex_buf = []
        self._hex_timer = QTimer(self)
        self._hex_timer.setSingleShot(True)
        self._hex_timer.setInterval(50)
        self._hex_timer.timeout.connect(self._flush_hex_output)
        # 清屏后的提示符探测定时器（见 _schedule_prompt_probe）
        self._probe_timer = QTimer(self)
        self._probe_timer.setSingleShot(True)
        self._probe_timer.setInterval(120)
        self._probe_timer.timeout.connect(self._send_prompt_probe)
        self._init_ui()
        self._connect_signals()
        self._load_config()
        self._refresh_ports()

    # ---- UI 构建 ----

    def _init_ui(self):
        """面板骨架：连接行 / 日志工具+终端 / 快捷指令区

        各段由独立 _build_* 方法构建，改一段不影响其余。
        """
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)

        layout.addLayout(self._build_conn_row())
        layout.addLayout(self._build_log_row())
        layout.addLayout(self._build_console_header())
        layout.addWidget(self._build_terminal(), 1)
        layout.addLayout(self._build_shortcut_header())
        layout.addWidget(self._build_shortcut_area())

    def _build_conn_row(self) -> QHBoxLayout:
        """顶部连接状态行：设置 / 状态 / 停止序列 / 连接"""
        top = QHBoxLayout()
        top.setSpacing(8)

        self._cfg_btn = QPushButton("连接设置")
        self._cfg_btn.setFixedHeight(30)
        self._cfg_btn.setCursor(Qt.PointingHandCursor)
        self._cfg_btn.clicked.connect(self._on_open_config)
        top.addWidget(self._cfg_btn)

        self._status_label = QLabel("未连接")
        self._status_label.setStyleSheet("font-size:12px;")  # 颜色由 apply_colors 刷新
        top.addWidget(self._status_label)
        top.addStretch()

        # 序列执行中显示停止按钮（隐藏占位防重排）
        self._stop_seq_btn = QPushButton("停止序列")
        self._stop_seq_btn.setFixedHeight(30)
        self._stop_seq_btn.setFixedWidth(90)
        self._stop_seq_btn.setCursor(Qt.PointingHandCursor)
        self._stop_seq_btn.setVisible(False)
        self._stop_seq_btn.clicked.connect(self.stop_sequence_requested.emit)
        top.addWidget(self._stop_seq_btn)

        self._connect_btn = QPushButton("连接")
        self._connect_btn.setFixedHeight(30)
        self._connect_btn.setFixedWidth(80)
        self._connect_btn.setCursor(Qt.PointingHandCursor)
        self._connect_btn.clicked.connect(self._on_toggle_connect)
        top.addWidget(self._connect_btn)
        return top

    def _build_log_row(self) -> QHBoxLayout:
        """日志工具行：打开目录 / 保存日志 / 追加模式"""
        log_row = QHBoxLayout()
        log_row.setSpacing(10)
        self._log_btn = QPushButton("日志")
        self._log_btn.setToolTip("打开串口日志保存文件夹")
        self._log_btn.setFixedHeight(24)
        self._log_btn.setCursor(Qt.PointingHandCursor)
        self._log_btn.clicked.connect(self._on_open_log_dir)
        log_row.addWidget(self._log_btn)

        self._log_save_check = QCheckBox("保存日志")
        self._log_save_check.setToolTip("将串口收发数据记录到日志文件")
        self._log_save_check.toggled.connect(self._on_log_save_toggled)
        log_row.addWidget(self._log_save_check)

        self._log_append_check = QCheckBox("追加模式")
        self._log_append_check.setToolTip("追加到已有日志；取消勾选则每次连接覆盖旧日志")
        self._log_append_check.setChecked(True)
        self._log_append_check.toggled.connect(self._on_log_mode_toggled)
        log_row.addWidget(self._log_append_check)
        log_row.addStretch()
        return log_row

    def _build_console_header(self) -> QHBoxLayout:
        """串口控制台标题行：HEX 发送/显示、换行符、清空"""
        con_header = QHBoxLayout()
        self._console_label = QLabel("串口控制台")
        self._console_label.setStyleSheet("font-size:13px; font-weight:bold;")
        con_header.addWidget(self._console_label)
        con_header.addStretch()

        self._hex_check = QPushButton("HEX发送")
        self._hex_check.setCheckable(True)
        self._hex_check.setFixedHeight(22)
        self._hex_check.setCursor(Qt.PointingHandCursor)
        self._hex_check.setToolTip("按十六进制发送（如 01 A2 FF）")
        con_header.addWidget(self._hex_check)

        self._hex_show_btn = QPushButton("HEX显示")
        self._hex_show_btn.setCheckable(True)
        self._hex_show_btn.setFixedHeight(22)
        self._hex_show_btn.setCursor(Qt.PointingHandCursor)
        self._hex_show_btn.setToolTip("接收数据按原始字节十六进制显示（排查乱码用）")
        # 开启时才向服务端申请 rx_bytes：关闭时该信号不发射，省主线程开销
        self._hex_show_btn.toggled.connect(self._on_hex_show_toggled)
        con_header.addWidget(self._hex_show_btn)

        self._nl_check = QPushButton("追加换行")
        self._nl_check.setCheckable(True)
        self._nl_check.setChecked(True)
        self._nl_check.setFixedHeight(22)
        self._nl_check.setCursor(Qt.PointingHandCursor)
        self._nl_check.setToolTip("发送时自动在末尾追加回车符(\\r)")
        self._nl_check.toggled.connect(self._on_newline_toggled)
        con_header.addWidget(self._nl_check)

        # 换行符类型：不同设备认 \r / \n / \r\n 各不相同，写死 \r 会让
        # 认 \n 的设备完全无响应
        self._nl_type_combo = StyledComboBox()
        self._nl_type_combo.addItems(list(NEWLINE_OPTIONS.keys()))
        self._nl_type_combo.setFixedHeight(22)
        self._nl_type_combo.setFixedWidth(104)
        self._nl_type_combo.setToolTip("换行符类型（配合「追加换行」使用）")
        self._nl_type_combo.currentTextChanged.connect(
            self._on_newline_type_changed)
        con_header.addWidget(self._nl_type_combo)

        self._clear_btn = QPushButton("清空")
        self._clear_btn.setFixedHeight(22)
        self._clear_btn.setCursor(Qt.PointingHandCursor)
        self._clear_btn.clicked.connect(self._on_clear_console)
        con_header.addWidget(self._clear_btn)
        return con_header

    def _build_terminal(self) -> QFrame:
        """CMD 式终端卡片：输出与输入同一区域，prompt 后直接打字回车发送"""
        console_frame = QFrame()
        console_frame.setObjectName("serialConsoleCard")
        cf = QVBoxLayout(console_frame)
        cf.setContentsMargins(0, 0, 0, 0)
        cf.setSpacing(0)

        self._console = SerialTerminal()
        self._console.command_submitted.connect(self._on_send_command)
        self._console.control_char.connect(self._on_control_char)
        cf.addWidget(self._console, 1)
        return console_frame

    def _build_shortcut_header(self) -> QHBoxLayout:
        """快捷指令区标题行：分组菜单 / 分组名 / 拖拽占位 / 新增指令"""
        sc_header = QHBoxLayout()
        sc_header.setSpacing(8)

        self._sc_icon_btn = QPushButton()
        self._sc_icon_btn.setIcon(IconLib.layers())
        self._sc_icon_btn.setIconSize(QSize(sf.ICON, sf.ICON))
        self._sc_icon_btn.setToolTip("选择要显示的分组（同时显示 1 组）")
        self._sc_icon_btn.setFixedSize(28, 24)
        self._sc_icon_btn.setCursor(Qt.PointingHandCursor)
        self._sc_icon_btn.clicked.connect(self._on_show_group_menu)
        sc_header.addWidget(self._sc_icon_btn)

        # 当前显示的分组名提示（颜色在 apply_colors 里随主题刷新）
        self._group_hint_label = QLabel("")
        sc_header.addWidget(self._group_hint_label)
        # 空白占位可拖拽：按住此区域左右拖动平移分组按钮
        self._header_spacer = _HeaderDragSpacer(self)
        sc_header.addWidget(self._header_spacer, 1)

        self._add_sc_btn = QPushButton("+ 新增指令")
        self._add_sc_btn.setFixedHeight(24)
        self._add_sc_btn.setCursor(Qt.PointingHandCursor)
        self._add_sc_btn.clicked.connect(self._on_add_shortcut)
        sc_header.addWidget(self._add_sc_btn)
        return sc_header

    def _build_shortcut_area(self) -> QScrollArea:
        """分组式快捷指令按钮网格（最多同时显示2组）"""
        self._sc_scroll = QScrollArea()
        self._sc_scroll.setWidgetResizable(True)
        self._sc_scroll.setFrameShape(QFrame.NoFrame)
        self._sc_scroll.setStyleSheet(self._scroll_style(self._colors or None))
        self._sc_scroll.setAutoFillBackground(True)
        self._sc_scroll.viewport().setAutoFillBackground(True)
        self._sc_scroll.setFixedHeight(150)
        self._sc_container = QWidget()
        self._sc_container.setAutoFillBackground(True)
        self._sc_grid_host = QWidget()
        self._sc_grid = QGridLayout(self._sc_grid_host)
        self._sc_grid.setContentsMargins(0, 0, 0, 0)
        self._sc_grid.setSpacing(8)
        self._sc_grid.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        box = QVBoxLayout(self._sc_container)
        box.setContentsMargins(0, 0, 0, 0)
        box.addWidget(self._sc_grid_host)
        box.addStretch()
        self._sc_scroll.setWidget(self._sc_container)
        return self._sc_scroll

    def _sync_scroll_height(self):
        """快捷指令区高度自适应内容（行高 = 按钮高 + 行距），下限 34、上限 150；
        内容变化后立即重排，让控制台占满剩余空间、快捷指令贴住窗口底部"""
        rows = 0
        for r in range(self._sc_grid.rowCount()):
            if any(self._sc_grid.itemAtPosition(r, c) for c in (0, 1)):
                rows += 1
        row_h = self.BTN_H + self.BTN_SPACING      # 22 + 8 = 30px/行
        if rows == 0:
            h = row_h + 4
        else:
            h = min(150, max(34, rows * row_h + 4))
        self._sc_scroll.setFixedHeight(h)

    @staticmethod
    def _scroll_style(colors: dict = None):
        """滚动条样式：colors 传入则随主题（深色适配），缺省浅色兜底"""
        if colors:
            return sf.scroll_bar(colors)
        return """
            QScrollBar:vertical { background: transparent; width: 8px; margin: 2px 2px 2px 0px; }
            QScrollBar::handle:vertical { background: #E0E8F0; border-radius: 4px; min-height: 30px; }
            QScrollBar::handle:vertical:hover { background: #64B5F6; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0px; }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
        """

    def _connect_signals(self):
        """连接服务信号。UniqueConnection 防重复连接，免去
        先 disconnect 时未连接会刷 RuntimeWarning 的问题"""
        pairs = [
            (self._svc.connected, self._on_connected),
            (self._svc.disconnected, self._on_disconnected),
            (self._svc.error, self._on_error),
            (self._svc.data_received, self._on_data_received),
            (self._svc.rx_bytes, self._on_raw_received),
            (self._svc.send_done, self._on_send_done),
            (self._svc.sequence_started, self._on_sequence_started),
            (self._svc.sequence_output, self._on_sequence_output),
            (self._svc.sequence_finished, self._on_sequence_finished),
        ]
        for sig, slot in pairs:
            sig.connect(slot, Qt.UniqueConnection)
        # 日志子系统（写线程）提示 → 主线程显示
        self.log_notify.connect(self.append_output)

    # ---- 配置持久化 ----

    def _load_config(self):
        params = self._config.get(self.SERIAL_PARAMS_KEY)
        self._params = params if isinstance(params, dict) else {}
        # 换行选项（默认：追加开、\r）。加载时阻断信号，读完统一同步给
        # 服务端，避免初始化期间多次下发
        self._nl_check.blockSignals(True)
        self._nl_type_combo.blockSignals(True)
        self._nl_check.setChecked(
            bool(self._config.get("serial_newline_on", True)))
        nl_type = self._config.get("serial_newline_type", "\\r (CR)")
        if nl_type in NEWLINE_OPTIONS:
            self._nl_type_combo.setCurrentText(nl_type)
        self._nl_check.blockSignals(False)
        self._nl_type_combo.blockSignals(False)
        self._apply_send_newline()
        # 日志选项（默认：保存关、追加开）
        self._log_save_check.blockSignals(True)
        self._log_save_check.setChecked(bool(self._config.get("serial_log_save", False)))
        self._log_save_check.blockSignals(False)
        self._log_append_check.blockSignals(True)
        self._log_append_check.setChecked(bool(self._config.get("serial_log_append", True)))
        self._log_append_check.blockSignals(False)
        with self._log_lock:
            self._log_append_mode = self._log_append_check.isChecked()
            self._log_save_enabled = self._log_save_check.isChecked()
        if self._log_save_check.isChecked():
            err = self._open_log_file()
            if err:
                self.append_output(f"[错误] 日志文件打开失败: {err}")
        self._refresh_shortcuts()
        self._update_status_text()

    def _update_status_text(self):
        """状态栏文本 = 连接状态 + 参数摘要（颜色跟随主题深浅）
        setStyleSheet 会触发整棵子树样式重算，重复设置同一字符串仍是开销，
        故缓存上次样式，仅在真正变化时更新。"""
        hint = sf.hint_text(self._colors or {}) if self._colors else "#90A4AE"
        if self._svc.is_open():
            p = self._params
            self._status_label.setText(
                f"已连接 {p.get('port', '?')} @ {p.get('baudrate', '?')} "
                f"{p.get('bytesize', 8)}{p.get('parity', 'N')}{p.get('stopbits', 1)}")
            self._set_status_style(
                f"font-size:12px; color:{sf.status_color(self._colors or {}, 'ok')};"
                f" font-weight:600;")
        elif self._params.get("port"):
            self._status_label.setText(
                f"未连接（{self._params.get('port')} @ {self._params.get('baudrate', 115200)}）")
            self._set_status_style(f"font-size:12px; color:{hint};")
        else:
            self._status_label.setText("未配置")
            self._set_status_style(f"font-size:12px; color:{hint};")

    def _set_status_style(self, qss: str):
        """状态标签样式去重：相同样式不重复下发"""
        if getattr(self, '_status_qss', None) == qss:
            return
        self._status_qss = qss
        self._status_label.setStyleSheet(qss)

    # ---- 端口与连接 ----

    def _refresh_ports(self):
        """枚举端口（缓存给设置弹窗用）"""
        self._ports = list_serial_ports()

    def _on_open_config(self):
        """打开连接设置弹窗；确定后保存参数并直接发起连接"""
        self._refresh_ports()
        result = SerialConfigDialog.show_dialog(self, self._ports, self._params)
        if not result:
            return
        self._params = result
        self._config.set(self.SERIAL_PARAMS_KEY, result)
        self._update_status_text()
        if not self._svc.is_open():
            self._do_connect()

    def _do_connect(self):
        """按当前参数发起连接（后台线程）"""
        # 新连接开始前取消上一台设备遗留的提示符探测
        self._probe_timer.stop()
        t = self._open_thread
        if t is not None and t.is_alive():
            return  # 上一次连接仍在进行，避免并发打开同一端口
        p = self._params
        self._connect_btn.setEnabled(False)
        self._status_label.setText("连接中...")
        self._set_status_style(
            f"font-size:12px; color:{sf.hint_text(self._colors or {})};")
        self._cfg_btn.setEnabled(False)

        def _worker():
            me = threading.current_thread()
            try:
                self._svc.open(SerialConfig.from_params(p))
            finally:
                # 仅清自己的引用：连点连接时旧线程退出不能抹掉新线程的句柄
                if self._open_thread is me:
                    self._open_thread = None
        self._open_thread = threading.Thread(
            target=_worker, daemon=True, name="SerialOpen")
        self._open_thread.start()

    def _on_toggle_connect(self):
        if self._svc.is_open():
            self._close_async()
            return
        if not self._params.get("port"):
            self._on_open_config()
            return
        self._do_connect()

    def _close_async(self):
        """后台线程关闭串口：close() 内部要 join 序列/写/读三个线程
        （最坏约 7s），在 UI 线程同步调用会冻结界面。

        断开后 UI 状态由 disconnected 信号驱动，这里只做按钮防重入。
        """
        t = self._close_thread
        if t is not None and t.is_alive():
            return
        self._connect_btn.setEnabled(False)
        self._status_label.setText("断开中...")
        self._set_status_style(
            f"font-size:12px; color:{sf.hint_text(self._colors or {})};")

        def _worker():
            try:
                self._svc.close()
            except Exception:
                pass
            finally:
                me = threading.current_thread()
                if self._close_thread is me:
                    self._close_thread = None
        self._close_thread = threading.Thread(
            target=_worker, daemon=True, name="SerialClose")
        self._close_thread.start()

    def _on_connected(self, port: str):
        self._connect_btn.setEnabled(True)
        self._connect_btn.setText("断开")
        self._cfg_btn.setEnabled(False)
        self._update_status_text()
        p = self._params
        self.append_output(
            f"已连接 {port} @ {p.get('baudrate', '?')} "
            f"{p.get('bytesize', 8)}{p.get('parity', 'N')}{p.get('stopbits', 1)}",
            "[信息] ")
        # 主动探测真实提示符：设备串口 shell 不主动推送提示符，只有收到
        # 回车才回显（"# "/"$ "/"> "）。不发这一次回车，界面会一直停在
        # SerialTerminal 的中性占位符上，用户看到的第一行回车"提示符"与
        # 设备真实用户状态不符（例如 root 设备却显示普通用户提示符）。
        # 用单 \r 而非用户配置的换行符：探测必须与设备行结束符无关，
        # 三种行结束符（\r / \n / \r\n）里的 \r 是唯一被嵌入式 shell
        # 与 Unix 都接受的提交符，且不会引入多余空行。
        # 不打印 TX 记录——这是软件内部探测，不是用户发出的指令。
        self._svc.send_async("", append_newline=True, newline="\r")

    def _on_disconnected(self):
        self._connect_btn.setEnabled(True)
        self._connect_btn.setText("连接")
        self._cfg_btn.setEnabled(True)
        self._stop_seq_btn.setVisible(False)
        # 取消等待中的提示符探测：否则重连到另一台设备后，旧探测的
        # 120ms 定时器会向新设备误发一个回车（可能打断它在跑的全屏程序）
        self._probe_timer.stop()
        # 异常断开时序列可能仍在跑（线程内继续向已关闭端口写），
        # 直接请求停止，不等 UI 信号链
        self._svc.stop_sequence()
        self.append_output("[信息] 串口已断开")
        # 提示符恢复中性占位符：换一台设备重连后，上一台设备的 "# "
        # 会残留到新会话，直到新设备回显首个提示符——期间用户看到的
        # 是错误设备的用户状态
        self._console.reset_prompt()
        self._update_status_text()

    def _on_error(self, msg: str):
        self.append_output(f"[错误] {msg}")
        if not self._svc.is_open():
            self._connect_btn.setEnabled(True)
            self._cfg_btn.setEnabled(True)
            self._status_label.setText("未连接" if self._params.get("port") else "未配置")
            self._status_label.setStyleSheet(
                f"font-size:12px; color:{sf.hint_text(self._colors or {})};")

    # ---- 控制台 ----

    def append_output(self, text: str, prefix: str = ""):
        """向终端追加一行输出（带时间戳）；保留正在输入的半成品指令

        控制字符在此统一可见化：这是所有输出的唯一出口（TX/RX/提示/错误），
        放这一层能保证终端显示与日志文件都不出现方框乱码。
        """
        shown = visible_controls(text)
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        self._console.append_line(f"[{ts}] {prefix}{shown}")
        # 同步写入串口日志文件（勾选保存日志时）
        self._write_log(shown, prefix)

    def _on_data_received(self, text: str):
        if self._hex_show_btn.isChecked():
            return  # HEX 显示模式由 _on_raw_received 处理，避免双重打印
        # ANSI 控制序列转可读提示：设备重绘界面（dtach 切换会话、清屏）
        # 时发 ESC[H/ESC[J，直接显示是 \x1B 天书，用户会误判成乱码
        self.append_output(describe_ansi(text), "RX: ")
        if ansi_clears_screen(text):
            # 清屏 = 设备重新绘制整个画面，会话上下文已变（如 QNX→Android
            # 的 dtach 切换）。终端里那句提示符是软件本地绘制的，不是设备
            # 回显的，旧值必须丢弃——但**不能直接 return**：设备常把
            # 清屏序列和新提示符放在同一批数据里（ESC[H ESC[J + "$ "），
            # 直接返回会跳过下面的提示符识别，导致停在占位符上
            self._console.reset_prompt()
            self._schedule_prompt_probe()
        # 从 RX 中识别 shell 提示符（# / $），同步控制台输入行提示符
        if self._console.detect_prompt(text):
            self._console.refresh_prompt()

    def _schedule_prompt_probe(self):
        """清屏后安排一次提示符探测：发个回车，向新会话"要"提示符。

        根因：设备切换会话（dtach QNX→Android）时只发清屏序列，**不主动
        推送新提示符**——shell 只有收到回车才回显。连接时已用同样的手法
        探测过（见 _on_connected），但切换会话后没人再问，界面就一直停在
        占位符上，用户以为没切换成功、再点一次才"生效"。

        延迟 120ms 再发：清屏序列与新提示符可能同批到达，此时上面的
        detect_prompt 已识别出真实提示符；_send_prompt_probe 会检查这个
        条件并跳过，避免往设备多塞一个回车。
        """
        if not self._svc.is_open():
            return
        # 单次定时器：连续清屏只保留最后一次，避免积压多个探测回车
        self._probe_timer.start(120)

    def _send_prompt_probe(self):
        """定时器回调：确认仍停在占位符时，才向设备发一个裸回车。

        加这层判断是因为自动注入回车有副作用：若设备此时正跑 vi/top 等
        全屏程序，一个回车可能改变用户正在编辑的内容。只有「清屏后仍是
        本地占位符」才说明真的没拿到提示符，值得探测。

        与连接时的探测（_on_connected）用同一种手法，且同样不打印 TX 记录
        ——这是软件内部探测，不是用户发出的指令。用单 \\r：它是嵌入式
        shell 与 Unix 都接受的提交符，且不引入多余空行。
        """
        if not self._svc.is_open():
            return
        # 已有真实提示符（同批数据里带回来了），无需探测
        if self._console.PROMPT != self._console.DEFAULT_PROMPT:
            return
        self._svc.send_async("", append_newline=True, newline="\r")

    def _on_raw_received(self, data: bytes):
        """HEX 显示模式：原始字节按十六进制串显示（攒批 50ms，防高频刷屏）

        走 rx_bytes 直通通道：数据未被行切分/rstrip，能看到真实字节
        （含 \\r 与行边界），排查协议问题才有意义。
        """
        if not self._hex_show_btn.isChecked():
            return
        if not data:
            return
        # 单次 read 可能上千字节，整块转 HEX 会拼出超长行拖慢 QTextEdit。
        # 按 128 字节一段拆开入批，_flush_hex_output 再按 20 段合并
        for i in range(0, len(data), 128):
            self._hex_buf.append(" ".join(f"{b:02X}" for b in data[i:i + 128]))
        if not self._hex_timer.isActive():
            self._hex_timer.start()

    def _flush_hex_output(self):
        """把攒批的 HEX 文本合并成一次 append（单次最多 20 帧，防超长行）"""
        if not self._hex_buf:
            return
        batch, self._hex_buf = self._hex_buf[:20], self._hex_buf[20:]
        self.append_output(" | ".join(batch), "RX: ")
        if self._hex_buf:
            # 仍有积压：继续下一轮，避免一次性拼出巨长字符串
            self._hex_timer.start()

    def _on_hex_show_toggled(self, checked: bool):
        """HEX 显示开关变化时向服务端申请/释放 rx_bytes"""
        svc = self._svc
        if not hasattr(svc, 'request_raw_bytes'):
            return
        # 用状态标记防止重复计数（request/release 必须成对）
        if checked and not self._raw_requested:
            svc.request_raw_bytes()
            self._raw_requested = True
        elif not checked and self._raw_requested:
            svc.release_raw_bytes()
            self._raw_requested = False

    def _on_newline_toggled(self, checked: bool):
        """「追加换行」开关：关掉时行结束符为空"""
        self._config.set("serial_newline_on", bool(checked))
        self._apply_send_newline()

    def _on_newline_type_changed(self, text: str):
        """换行符类型变化：立即同步到服务端，下一条指令即生效"""
        self._config.set("serial_newline_type", text)
        self._apply_send_newline()

    def _apply_send_newline(self):
        """把「是否追加」+「换行符类型」合成为实际行结束符下发给服务端"""
        if not self._nl_check.isChecked():
            nl = ""
        else:
            nl = NEWLINE_OPTIONS.get(self._nl_type_combo.currentText(), "\r")
        self._svc.set_send_options(newline=nl)
        self._nl_check.setToolTip(
            "发送时自动追加 " + ("无" if not nl else
                            self._nl_type_combo.currentText()))

    def _on_send_done(self, text: str):
        # 空文本是连接后的提示符探测（见 _on_connected），不是用户指令，
        # 不打印 TX 记录以免控制台出现莫名其妙的空行
        if not text:
            return
        self.append_output(text, "TX: ")

    def _on_clear_console(self):
        self._console.clear_all()

    # ---- 串口日志文件 ----

    LOG_DIR_NAME = "串口日志"

    def _log_dir(self) -> str:
        """串口日志目录：项目根（开发态）/ exe 目录（打包态）"""
        if getattr(sys, 'frozen', False):
            base = os.path.dirname(sys.executable)
        else:
            base = os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__)))))
        d = os.path.join(base, self.LOG_DIR_NAME)
        os.makedirs(d, exist_ok=True)
        return d

    def _on_open_log_dir(self):
        """在资源管理器中打开串口日志文件夹"""
        QDesktopServices.openUrl(QUrl.fromLocalFile(self._log_dir()))

    def _on_log_save_toggled(self, checked: bool):
        """保存日志开关：开启时立即建文件；关闭时收尾"""
        self._config.set("serial_log_save", bool(checked))
        with self._log_lock:
            self._log_save_enabled = bool(checked)   # 快照，写线程据此判断
            self._log_open_failed = False   # 重新开启时允许重试打开
        if checked:
            err = self._open_log_file()
            if err:
                self.append_output(f"[错误] 日志文件打开失败: {err}")
                # 打开失败时把勾选撤回，避免"显示已开启但实际未记录"
                self._log_save_check.blockSignals(True)
                self._log_save_check.setChecked(False)
                self._log_save_check.blockSignals(False)
                self._config.set("serial_log_save", False)
                with self._log_lock:
                    self._log_save_enabled = False
                return
            self.append_output(f"[信息] 串口日志已开启：{os.path.basename(self._log_path)}")
        else:
            # 关闭日志：丢弃队列残留，否则重开时会把旧行写入新文件
            self._stop_log_writer(purge=True)
            self._close_log_file()
            self.append_output("[信息] 串口日志已关闭")

    def _on_log_mode_toggled(self, checked: bool):
        """追加/覆盖模式：下次打开生效（快照给写线程用，避免跨线程读控件）"""
        self._config.set("serial_log_append", bool(checked))
        with self._log_lock:
            self._log_append_mode = bool(checked)

    def _current_log_file(self) -> str | None:
        """当前应写入的日志文件路径（不含创建动作）"""
        return os.path.join(
            self._log_dir(), f"serial_{datetime.now().strftime('%Y%m%d')}.log")

    def _open_log_file(self, force_append: bool = False):
        """按当前模式打开日志文件（追加 or 覆盖）。
        返回 None 表示成功/跳过，返回字符串表示失败原因。
        本方法只碰文件系统，不访问任何 QWidget，写线程也可安全调用；
        失败提示由调用方自行决定（主线程直接显示，写线程走 log_notify）。
        force_append=True 用于跨天滚动：新一天的文件必须续写，避免覆盖模式截断。"""
        with self._log_lock:
            if self._log_file and not self._log_file.closed:
                return None
            if self._log_open_failed:
                # 上次打开已失败（权限/被锁）：本轮静默跳过，勾选切换时才重试
                return None
            append = True if force_append else self._log_append_mode
            mode = "a" if append else "w"
            try:
                path = self._current_log_file()
                f = open(path, mode, encoding="utf-8", buffering=1)
                self._log_path = path
                self._log_file = f
                self._log_day = datetime.now().strftime("%Y%m%d")
                if not append:
                    f.write(
                        f"==== {datetime.now().strftime('%Y-%m-%d %H:%M:%S')} "
                        f"覆盖模式 ====\n")
                return None
            except OSError as e:
                self._log_file = None
                self._log_open_failed = True
                return str(e)

    def _start_log_writer(self):
        """启动日志写线程（幂等）"""
        if self._log_thread is not None and self._log_thread.is_alive():
            return
        self._log_stop.clear()
        self._log_thread = threading.Thread(
            target=self._log_write_loop, daemon=True, name="SerialLogWriter")
        self._log_thread.start()

    def _log_write_loop(self):
        """后台写线程：批量取出队列内容并 flush（间隔 300ms 或满 200 行）"""
        buf = []
        while not self._log_stop.is_set():
            try:
                line = self._log_queue.get(timeout=0.3)
                buf.append(line)
            except queue.Empty:
                pass
            # 继续非阻塞地把队列里已排队的都取走（攒批）
            while len(buf) < 200:
                try:
                    buf.append(self._log_queue.get_nowait())
                except queue.Empty:
                    break
            if not buf:
                continue
            self._flush_log_lines(buf)
            buf.clear()
        # 退出前把剩余内容写完
        while True:
            try:
                buf.append(self._log_queue.get_nowait())
            except queue.Empty:
                break
        if buf:
            self._flush_log_lines(buf)

    def _flush_log_lines(self, lines):
        """把一批日志行写入文件（仅在写线程调用）。
        不访问任何 QWidget：打开/关闭句柄全部在 _log_lock 保护下操作，
        需要提示用户时通过 log_notify 信号回主线程。"""
        with self._log_lock:
            if self._log_file is None:
                # 写线程不能直接 append_output，失败信息交给主线程
                err = self._open_log_file()
                if self._log_file is None:
                    if err:
                        self.log_notify.emit(f"[错误] 日志文件打开失败: {err}")
                    return
            # 跨天滚动：日期变了换新文件，强制追加避免截断当天内容
            today = datetime.now().strftime("%Y%m%d")
            if self._log_day != today:
                self._close_log_file_locked()
                err = self._open_log_file(force_append=True)
                if self._log_file is None:
                    if err:
                        self.log_notify.emit(f"[错误] 日志滚动换文件失败: {err}")
                    return
            try:
                self._log_file.writelines(lines)
                self._log_file.flush()
            except Exception as e:
                # 写失败（磁盘满/句柄失效）：关闭句柄并停止重试，必须告知用户，
                # 否则界面仍显示"保存日志已勾选"而实际早已停止记录
                self._close_log_file_locked()
                self._log_open_failed = True
                self.log_notify.emit(f"[错误] 日志写入失败，已停止记录: {e}")

    def _close_log_file_locked(self):
        """关闭句柄（调用方必须已持有 _log_lock）"""
        f = self._log_file
        self._log_file = None
        if f is not None:
            try:
                f.close()
            except Exception:
                pass

    def _close_log_file(self):
        with self._log_lock:
            self._close_log_file_locked()

    def _write_log(self, text: str, prefix: str = ""):
        """把一行日志放入异步队列（主线程零阻塞）"""
        with self._log_lock:
            enabled = self._log_save_enabled
        if not enabled or not text:
            return
        self._start_log_writer()
        ts = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        try:
            self._log_queue.put_nowait(f"[{ts}] {prefix}{text}\n")
        except queue.Full:
            # 磁盘/队列跟不上：丢弃并计数，绝不阻塞 UI
            self._log_dropped += 1
            n = self._log_dropped
            # 前 3 次每次都提示，之后每 1000 次提示一次（不静默）
            if n <= 3 or n % 1000 == 0:
                self.append_output(
                    f"[警告] 日志写入跟不上，已丢弃 {n} 行（磁盘可能过慢或已满）")

    def _stop_log_writer(self, purge: bool = False):
        """停止写线程并刷完剩余内容（退出/关闭日志时调用）。
        purge=True 时丢弃队列残留（关闭日志场景），避免重开时写出陈旧行"""
        self._log_stop.set()
        t = self._log_thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        self._log_thread = None
        if purge:
            try:
                while True:
                    self._log_queue.get_nowait()
            except queue.Empty:
                pass
            self._log_dropped = 0

    def _on_send_command(self, text: str):
        """终端回车提交指令（历史/换行已由 SerialTerminal 处理）"""
        if not text:
            return
        if not self._svc.is_open():
            self.append_output("[提示] 串口未连接，请先点击「连接」")
            return
        # HEX 模式提前校验，避免发送瞬间才报错。
        # 必须复用 SerialService._encode 的解析规则，不能自己 fromhex：
        # fromhex 会接受 "1 2"（拼成 0x12）而 _encode 逐 token 解析必失败，
        # 又拒绝 _encode 支持的 "0x01 0x0A"——两套规则会让校验结论与
        # 实际发送结果相反
        if self._hex_check.isChecked():
            try:
                SerialService._encode(text, hex_mode=True, append_newline=False)
            except ValueError:
                self.append_output("[错误] HEX 格式无效（示例: 01 A2 FF）")
                return
        self._svc.send_async(text,
                             hex_mode=self._hex_check.isChecked(),
                             append_newline=self._nl_check.isChecked())

    def _on_control_char(self, code: int):
        """终端 Ctrl+字母 透传：以单字节控制字符发给设备（0x01~0x1A）

        不追加换行、不做文本编码——这些字节必须原样落在线上，设备端
        的 tty 行规程才能识别（dtach 的 Ctrl+Z detach、Ctrl+C 中断、
        Ctrl+D EOF 等）。HEX 模式与此无关：用户按的是物理按键，不是
        在输入框里敲 HEX 文本。
        """
        if code < 1 or code > 26:
            return
        if not self._svc.is_open():
            self.append_output("[提示] 串口未连接，请先点击「连接」")
            return
        # 回显（^Z）由终端 keyPressEvent 负责，这里只发字节，避免重复
        self._svc.send_async(f"{code:02X}", hex_mode=True,
                             append_newline=False)

    # ---- 分组显示管理（最多同时显示 1 组） ----

    MAX_VISIBLE_GROUPS = 1
    # 快捷按钮尺寸与间距常量（_GroupFlowScroll 用）
    BTN_W, BTN_H, BTN_SPACING = 88, 22, 8
    GROUP_SELECT_KEY = "serial_groups_visible"

    def _all_groups(self) -> list:
        """全部分组名（保持首次出现顺序）"""
        groups = []
        for sc in self._get_shortcuts():
            g = sc.get("group") or "默认分组"
            if g not in groups:
                groups.append(g)
        return groups

    def _visible_groups(self) -> list:
        """当前勾选显示的分组列表（最多 1 个）"""
        saved = self._config.get(self.GROUP_SELECT_KEY)
        saved = saved if isinstance(saved, list) else None
        all_g = self._all_groups()
        if saved is None:
            # 默认：第 1 个分组
            return all_g[:self.MAX_VISIBLE_GROUPS]
        # 过滤已删除的分组 + 截断到上限
        vis = [g for g in all_g if g in saved]
        return vis[:self.MAX_VISIBLE_GROUPS]

    def _on_show_group_menu(self):
        """点击图标：弹出分组单选菜单（勾选另一组时替换当前显示）"""
        all_g = self._all_groups()
        if not all_g:
            self.append_output("[提示] 暂无分组，请先「+ 新增指令」")
            return
        vis = self._visible_groups()
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        for g in all_g:
            act = menu.addAction(g)
            act.setCheckable(True)
            act.setChecked(g in vis)

        def _on_triggered(action):
            g = action.text()
            # 单选语义：勾选即替换，取消勾选则清空
            current = [g] if action.isChecked() else []
            self._config.set(self.GROUP_SELECT_KEY, current)
            self._refresh_shortcuts()

        menu.triggered.connect(_on_triggered)
        # 向上展开：先算好菜单尺寸，把弹出点上移一个菜单高度
        menu.adjustSize()
        pos = self._sc_icon_btn.mapToGlobal(self._sc_icon_btn.rect().topLeft())
        menu.exec(QPoint(pos.x(), pos.y() - menu.height()))

    # ---- 快捷指令 ----

    def _get_shortcuts(self):
        data = self._config.get(self.SERIAL_SHORTCUTS_KEY)
        return data if isinstance(data, list) else []

    def _set_shortcuts(self, shortcuts):
        self._config.set(self.SERIAL_SHORTCUTS_KEY, shortcuts)

    def _refresh_shortcuts(self):
        """按分组重建快捷指令区：仅渲染勾选的分组（≤2 组），每组一行"""
        while self._sc_grid.count():
            item = self._sc_grid.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._shortcut_btns.clear()

        shortcuts = self._get_shortcuts()
        if not shortcuts:
            hint = QLabel("暂无快捷指令，点击右上角「+ 新增指令」添加")
            hint.setStyleSheet(
                f"font-size:12px; color:{sf.hint_text(self._colors or {})};")
            hint.setAlignment(Qt.AlignCenter)
            self._sc_grid.addWidget(hint, 0, 0, 1, 3)
            self._group_hint_label.setText("")
            self._sync_scroll_height()
            if self._colors:
                self.apply_colors(self._colors)
            return

        vis = self._visible_groups()
        self._group_hint_label.setText(" / ".join(vis) if vis else "未选择分组")

        # 按 group 分组（无 group 的归入"默认分组"），保持首次出现顺序
        groups: dict[str, list] = {}
        for sc in shortcuts:
            g = sc.get("group") or "默认分组"
            groups.setdefault(g, []).append(sc)

        row = 0
        for gname, items in groups.items():
            if gname not in vis:
                continue
            # 组内按钮：隐藏滚动条的横向滚动区 + 鼠标按住拖动平移
            flow_scroll = _GroupFlowScroll(self.BTN_W, self.BTN_SPACING)
            flow_scroll.setWidgetResizable(True)
            flow_scroll.setFrameShape(QFrame.NoFrame)
            flow_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            flow_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
            flow_scroll.setFixedHeight(26)
            flow_host = QWidget()
            flow = QHBoxLayout(flow_host)
            flow.setContentsMargins(0, 0, 0, 0)
            flow.setSpacing(8)
            for sc in items:
                btn = QPushButton(sc.get("name", ""))
                # 宽度按文字自适应：测量字体与 QSS（secondary_button:12px/600）一致，
                # 否则实际渲染更宽导致截断。余量 28px = 左右 padding + 边框。
                from PySide6.QtGui import QFont, QFontMetrics
                f = QFont(btn.font())
                f.setPixelSize(12)        # 与 QSS font-size:12px 一致
                f.setBold(True)           # font-weight:600
                text_w = QFontMetrics(f).horizontalAdvance(btn.text())
                btn.setFixedSize(min(max(text_w + 32, 88), 170), 24)
                btn.setCursor(Qt.PointingHandCursor)
                if sc.get("hex_mode"):
                    btn.setToolTip("HEX 模式指令")
                btn.clicked.connect(lambda _=False, s=sc: self._on_run_shortcut(s))
                btn.setContextMenuPolicy(Qt.CustomContextMenu)
                btn.customContextMenuRequested.connect(
                    lambda pos, b=btn, s=sc: self._show_sc_menu(b, s))
                flow.addWidget(btn)
                self._shortcut_btns.append((btn, sc))
            flow.addStretch()
            flow_scroll.setWidget(flow_host)
            self._sc_grid.addWidget(flow_scroll, row, 0, 1, 2)
            row += 1
        # 高度自适应 + 重套主题
        self._sync_scroll_height()
        if self._colors:
            self.apply_colors(self._colors)

    def _on_run_shortcut(self, sc: dict):
        if not self._svc.is_open():
            self.append_output(f"[提示] 串口未连接，无法执行「{sc.get('name')}」")
            return
        self.run_sequence_requested.emit(sc)

    def _show_sc_menu(self, btn, sc: dict):
        menu = QMenu(self)
        act_left = menu.addAction("左移")
        act_right = menu.addAction("右移")
        menu.addSeparator()
        act_edit = menu.addAction("编辑")
        act_del = menu.addAction("删除")
        action = menu.exec(btn.mapToGlobal(btn.rect().bottomLeft()))
        if action == act_left:
            self._on_move_shortcut(sc, -1)
        elif action == act_right:
            self._on_move_shortcut(sc, 1)
        elif action == act_edit:
            self._on_edit_shortcut(sc)
        elif action == act_del:
            self._on_delete_shortcut(sc)

    def _on_move_shortcut(self, sc: dict, offset: int):
        """在同一分组内左右移动快捷指令，调整按钮显示顺序"""
        group = sc.get("group") or "默认分组"
        shortcuts = self._get_shortcuts()
        # 同组元素的索引（在完整列表中的位置），保证跨组不动
        same_group = [i for i, s in enumerate(shortcuts)
                      if (s.get("group") or "默认分组") == group]
        cur_pos = next((n for n, i in enumerate(same_group)
                        if shortcuts[i].get("id") == sc.get("id")), -1)
        if cur_pos < 0:
            return
        new_pos = cur_pos + offset
        if not 0 <= new_pos < len(same_group):
            return  # 已在组内边缘，不可移动
        # 交换两条数据在完整列表中的位置
        i_a, i_b = same_group[cur_pos], same_group[new_pos]
        shortcuts[i_a], shortcuts[i_b] = shortcuts[i_b], shortcuts[i_a]
        self._set_shortcuts(shortcuts)
        self._refresh_shortcuts()

    def _on_add_shortcut(self):
        result = SerialShortcutEditDialog.show_dialog(self, None)
        if result:
            shortcuts = self._get_shortcuts()
            result["id"] = uuid.uuid4().hex
            shortcuts.append(result)
            self._set_shortcuts(shortcuts)
            self._refresh_shortcuts()

    def _on_edit_shortcut(self, sc: dict):
        result = SerialShortcutEditDialog.show_dialog(self, sc)
        if result:
            shortcuts = self._get_shortcuts()
            for i, item in enumerate(shortcuts):
                if item.get("id") == sc.get("id"):
                    result["id"] = sc.get("id")
                    shortcuts[i] = result
                    break
            self._set_shortcuts(shortcuts)
            self._refresh_shortcuts()

    def _on_delete_shortcut(self, sc: dict):
        shortcuts = [s for s in self._get_shortcuts()
                     if s.get("id") != sc.get("id")]
        self._set_shortcuts(shortcuts)
        self._refresh_shortcuts()

    # ---- 快捷指令序列回调（service 信号） ----

    def _on_sequence_started(self, name: str):
        self._stop_seq_btn.setVisible(True)
        self.append_output(f"[信息] 开始执行快捷指令「{name}」")

    def _on_sequence_output(self, text: str):
        self.append_output(text)

    def _on_sequence_finished(self):
        self._stop_seq_btn.setVisible(False)

    # ---- 退出清理 ----

    def shutdown(self):
        """应用退出时关闭串口与日志文件"""
        if self._raw_requested:
            try:
                self._svc.release_raw_bytes()
            except Exception:
                pass
            self._raw_requested = False
        try:
            # shutdown 而非 close：置永久关闭标记，拒绝迟到的 SerialOpen 线程
            self._svc.shutdown()
        except Exception:
            pass
        # 回收连接线程：避免面板销毁后它才完成 open，遗留句柄与 reader
        t = self._open_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=5.0)
        self._open_thread = None
        t = self._close_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=5.0)
        self._close_thread = None
        # HEX 攒批定时器：窗口销毁后回调会访问已释放控件
        self._hex_timer.stop()
        self._hex_buf = []
        # 清屏提示符探测定时器：同理，窗口销毁后不得再触发
        self._probe_timer.stop()
        # 先停写线程（刷完队列），再关文件句柄
        self._stop_log_writer(purge=True)
        self._close_log_file()

    # ---- 主题 ----

    def apply_colors(self, colors):
        self._colors = colors
        bg = colors.get("background", "#F5F8FC")

        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        self.setPalette(pal)
        spal = self.palette()
        spal.setColor(QPalette.Window, QColor(bg))
        self._sc_scroll.setPalette(spal)
        self._sc_scroll.viewport().setPalette(spal)
        self._sc_container.setPalette(spal)
        self._sc_scroll.setStyleSheet(self._scroll_style(colors))   # 滚动条随主题

        # 顶部按钮（统一样式工厂；深色由工厂内部处理）
        self._cfg_btn.setStyleSheet(sf.secondary_button(colors))
        self._sc_icon_btn.setStyleSheet(sf.secondary_button(colors))
        self._log_btn.setStyleSheet(sf.secondary_button(colors))
        # 日志复选框
        check_style = sf.check_box(colors)
        self._log_save_check.setStyleSheet(check_style)
        self._log_append_check.setStyleSheet(check_style)
        self._add_sc_btn.setStyleSheet(sf.secondary_button(colors))

        # 停止序列按钮
        self._stop_seq_btn.setStyleSheet(sf.stop_button())

        # 连接按钮
        self._apply_connect_btn_style()

        # 快捷指令按钮：accent 描边（字号 12px，与上方宽度测量一致）
        for btn, _ in self._shortcut_btns:
            btn.setStyleSheet(sf.secondary_button(colors))
        # 分组提示标签 / 状态标签（深浅色随主题）
        hint = sf.hint_text(colors)
        self._group_hint_label.setStyleSheet(f"font-size:11px; color:{hint};")
        self._update_status_text()
        # 分组名徽章
        for glabel in self._sc_grid_host.findChildren(QLabel):
            if glabel.property("is_group_label"):
                glabel.setStyleSheet(sf.badge(colors))

        # 控制台小按钮（胶囊切换）
        small_btn = sf.pill_button(colors)
        self._hex_check.setStyleSheet(small_btn)
        self._hex_show_btn.setStyleSheet(small_btn)
        self._nl_check.setStyleSheet(small_btn)
        self._clear_btn.setStyleSheet(small_btn)
        # 换行符下拉：与应用主题的下拉框样式一致
        panel_bg = colors.get("background", "#FFFFFF")
        self._nl_type_combo.setStyleSheet(sf.combo_box(colors))
        self._nl_type_combo.setPopupColors(
            panel_bg, colors.get("border", "#E0E8F0"),
            colors.get("accent", "#2196F3"), colors.get("foreground", "#263238"))

        # 标题
        self._console_label.setStyleSheet(sf.section_title(colors))

        # 终端卡片（输出区+输入行统一边框）
        console_card = self.findChild(QFrame, "serialConsoleCard")
        if console_card:
            console_card.setStyleSheet(sf.card(colors, "serialConsoleCard"))
        self._console.setStyleSheet(sf.console(colors))

    def _apply_connect_btn_style(self):
        """连接/断开按钮按状态切换配色"""
        if self._connect_btn.text() == "断开":
            self._connect_btn.setStyleSheet(sf.stop_button())
        else:
            self._connect_btn.setStyleSheet(
                sf.primary_button(self._colors or {}))
