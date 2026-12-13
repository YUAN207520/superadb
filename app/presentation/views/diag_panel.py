"""串口诊断测试页面
PTS 类 UDS 诊断：左侧用例树（分组/项目过滤 + 执行状态），
右侧快捷 HEX 发送 + TX/RX 记录 + 选中用例详情。
依赖串口助手页的 SerialService 连接（共用一个实例）。
"""
import contextlib
import html
import logging
import uuid
from datetime import datetime

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ...core.models.diag_case import (
    MODE_INTERVAL,
    MODE_ONCE,
    MODE_PERIODIC,
    DiagCase,
    cases_from_dicts,
    cases_to_dicts,
    is_placeholder_hex,
    normalize_hex,
)
from ...core.services.can_models import IsoTpConfig
from ...core.services.diag_test_service import (
    PROTO_MCU,
    PROTO_UDS,
    DiagTestService,
)
from ...core.services.seedkey_provider import SeedKeyProvider
from ...core.services.serial_service import SerialConfig, SerialService, list_serial_ports
from ..widgets import style_factory as sf
from ..widgets import ui_helpers
from ..widgets.icon_library import IconLib
from . import diag_report
from .diag_edit_dialog import DiagCaseEditDialog
from .diag_import_dialog import ExcelImportWorker, ImportPreviewDialog

DIAG_CASES_KEY = "diag_cases"

# CAN 诊断面板配置持久化键
CAN_CFG_KEY = "can_diag_config"

# 诊断串口（MCU 诊断口）配置持久化键。与串口助手页的 serial_* 配置分开：
# 两者是不同物理端口，参数（尤其是波特率）通常也不同
DIAG_SERIAL_CFG_KEY = "diag_serial_config"

logger = logging.getLogger("超级ADB.DiagPanel")

# 用例执行状态：列 2 用 IconLib 矢量图标而非 ○⏳✔✘ 文本符号
# （⏳ 会落到彩色 emoji 字体，与其它列字形风格不一致）
STATUS_ICONS = {
    "idle": IconLib.idle,
    "run": IconLib.running,
    "ok": IconLib.ok,
    "fail": IconLib.fail,
    "abort": IconLib.stop,
}

# DiagTestService 手动停止时返回 (ok=True, "[ABORT] ...")：
# 语义上"不算 FAIL"，但不等于"通过"——统计与状态图标都必须排除，
# 否则中止的用例会显示绿勾并计入通过数
ABORT_PREFIX = "[ABORT]"




class DiagPanel(QWidget):
    """串口诊断测试页"""

    # 需要执行/停止时由 controller/service 处理；本页直接持有 service
    panel_activated = Signal(bool)   # 页面显示/隐藏（RX 信号移交用）
    # 诊断串口打开结果（后台线程 emit → 主线程槽刷新 UI）
    _diag_open_done = Signal(bool, str)

    MONITOR_MAX_FRAMES = 500     # 总线监视最多显示帧数，防止周期报文刷屏

    def __init__(self, serial_service: SerialService, config_service,
                 parent=None, can_service=None):
        super().__init__(parent)
        self._svc = serial_service
        self._config = config_service
        # can_service 非空 = CAN 诊断模式：不依赖串口，自建 TOSUN 连接
        self._can = can_service
        self._is_can_mode = can_service is not None
        # 串口诊断模式自建独立连接（MCU 诊断口），不复用串口助手页的实例：
        # 同一条物理串口不能同时被两个 SerialService 打开，而 MCU 诊断口
        # 与用户做 AT/Shell 交互的串口本来就是两条不同的线。复用会导致
        # 「诊断页里发 UDS 指令，实际发到串口助手当前那个口」——用户看到
        # 的是 MCU 周期帧（80 00 80 00…）而不是 UDS 响应。
        self._diag_serial = None if self._is_can_mode else SerialService(self)
        self._diag_cur_port = ""      # 已连接/正在连接的端口名（状态显示用）
        self._diag_raw_requested = False   # rx_bytes 订阅状态（见 _on_rx_hex_toggled）
        self._seedkey = SeedKeyProvider()
        # CAN 模式用自己的连接，串口模式用自建诊断串口（非串口助手实例）
        transport = can_service if self._is_can_mode else self._diag_serial
        self._test_svc = DiagTestService(transport, self)
        self._colors = {}
        self._cases = []            # List[DiagCase]
        self._results = {}          # id -> (ok: bool, rx: str)
        self._running_case_id = None
        self._last_run_ids = set()  # 最近一次执行的用例 id 集合（汇总统计用）
        self._item_by_id = {}       # cid -> QTreeWidgetItem（增量更新用）
        # cid -> DiagCase。执行期每条用例完成都要按 id 取用例名，
        # 原来用 next() 线性扫 _cases（几百条 × 每条一次 = O(n²)）
        self._case_by_id = {}
        self._import_running = False   # Excel 导入线程是否在跑
        self._import_worker = None
        self._summary_pending = False  # 组汇总刷新防抖标记
        self._summary_cache = {}       # 组索引 -> 上次渲染的汇总文本（去重）
        self._init_ui()
        self._connect_signals()
        self._load_cases()

    # ------------------------------------------------------------------ UI

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)

        # ---- 顶部工具栏 ----
        bar = QHBoxLayout()
        bar.setSpacing(8)
        self._run_all_btn = QPushButton("执行全部")
        self._run_sel_btn = QPushButton("执行选中")
        self._stop_btn = QPushButton("停止")
        self._stop_btn.setVisible(False)
        self._import_btn = QPushButton("导入 Excel")
        self._add_btn = QPushButton("新增用例")
        self._export_btn = QPushButton("导出报告")
        self._std_btn = QPushButton("标准用例")
        self._std_btn.setToolTip("加载内置标准 UDS 诊断用例库（Sessions / Reset / Security Access 等）")
        # CAN 模式：连接设置走弹窗，与串口页一致
        self._cfg_btn = QPushButton("连接设置")
        self._cfg_btn.setToolTip(
            "配置 CAN 设备、通道、波特率与诊断 ID" if self._is_can_mode
            else "配置诊断串口、波特率与应用层协议")
        self._status_label = QLabel("未连接")
        self._status_label.setStyleSheet(sf.body_label_style() + f"color:{sf.hint_text(self._colors or {})};")
        for w in (self._run_all_btn, self._run_sel_btn, self._stop_btn,
                  self._import_btn, self._add_btn, self._export_btn,
                  self._std_btn, self._cfg_btn):
            w.setFixedHeight(sf.BTN_H)
            w.setCursor(Qt.PointingHandCursor)
        bar.addWidget(self._run_all_btn)
        bar.addWidget(self._run_sel_btn)
        bar.addWidget(self._stop_btn)
        bar.addWidget(self._import_btn)
        bar.addWidget(self._add_btn)
        bar.addWidget(self._std_btn)
        bar.addWidget(self._export_btn)
        bar.addStretch()
        bar.addWidget(self._status_label)
        bar.addWidget(self._cfg_btn)
        layout.addLayout(bar)

        # ---- 诊断串口连接控制行（仅串口诊断模式可见）----
        # 独立于串口助手页：诊断用 MCU 诊断口，与用户做 AT/Shell 交互的
        # 串口是两条不同的线，必须各自连接、各自配参数。
        #
        # 端口/波特率/协议改在「连接设置」弹窗里配（与 CAN 模式一致）：
        # 顶部工具栏已有 7 个按钮，再摆三个下拉框会挤到换行看不清。
        # 这里只留一行摘要，让用户随时看到即将连接的目标。
        if not self._is_can_mode:
            ctl = QHBoxLayout()
            ctl.setSpacing(8)
            self._diag_summary = QLabel("未配置")
            self._diag_summary.setStyleSheet(
                f"font-size:{sf.FONT_HINT}px;"
                f"color:{sf.hint_text(self._colors or {})};")
            self._diag_connect_btn = QPushButton("连接")
            self._diag_connect_btn.setFixedWidth(88)
            self._diag_disconnect_btn = QPushButton("断开")
            self._diag_disconnect_btn.setFixedWidth(88)
            self._diag_disconnect_btn.setEnabled(False)
            for w in (self._diag_connect_btn, self._diag_disconnect_btn):
                w.setFixedHeight(sf.BTN_H)
                w.setCursor(Qt.PointingHandCursor)
            ctl.addWidget(self._diag_connect_btn)
            ctl.addWidget(self._diag_disconnect_btn)
            ctl.addWidget(self._diag_summary, 1)
            layout.addLayout(ctl)

        # ---- CAN 连接控制行（仅 CAN 诊断模式可见）----
        if self._is_can_mode:
            ctl = QHBoxLayout()
            ctl.setSpacing(8)
            self._can_connect_btn = QPushButton("连接")
            self._can_connect_btn.setFixedWidth(88)
            self._can_disconnect_btn = QPushButton("断开")
            self._can_disconnect_btn.setFixedWidth(88)
            self._can_disconnect_btn.setEnabled(False)
            for w in (self._can_connect_btn, self._can_disconnect_btn):
                w.setFixedHeight(sf.BTN_H)
                w.setCursor(Qt.PointingHandCursor)
            self._can_summary = QLabel("未配置")
            self._can_summary.setStyleSheet(
                f"font-size:{sf.FONT_HINT}px;"
                f"color:{sf.hint_text(self._colors or {})};")
            # 总线监视：显示总线上每一帧（含 TX 回显），排查 ID 配错/无响应
            self._monitor_chk = QCheckBox("总线监视")
            self._monitor_chk.setToolTip(
                "显示总线上的全部原始帧（含自己发出的）。\n"
                "诊断无响应时打开，可确认 ECU 是否应答、响应 ID 是否正确。")
            self._monitor_chk.toggled.connect(self._on_monitor_toggled)
            ctl.addWidget(self._can_connect_btn)
            ctl.addWidget(self._can_disconnect_btn)
            ctl.addWidget(self._monitor_chk)
            ctl.addWidget(self._can_summary, 1)
            layout.addLayout(ctl)

        # ---- 主区：左树 + 右控制台 ----
        splitter = QSplitter(Qt.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_left())
        splitter.addWidget(self._build_right())
        splitter.setStretchFactor(0, 55)
        splitter.setStretchFactor(1, 45)
        splitter.setSizes([620, 500])
        layout.addWidget(splitter, 1)

    def _build_left(self) -> QWidget:
        host = QWidget()
        v = QVBoxLayout(host)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(8)

        # 过滤行
        filt = QHBoxLayout()
        filt.addWidget(QLabel("分组:"))
        self._group_filter = QComboBox()
        self._group_filter.setMinimumWidth(130)
        filt.addWidget(self._group_filter)
        filt.addWidget(QLabel("项目:"))
        self._project_filter = QComboBox()
        self._project_filter.setMinimumWidth(110)
        filt.addWidget(self._project_filter)
        self._periodic_check = QCheckBox("含会话保持")
        self._periodic_check.setChecked(True)
        self._periodic_check.setToolTip("执行时把周期用例（如 3E 80）作为后台保活")
        filt.addWidget(self._periodic_check)
        filt.addStretch()
        v.addLayout(filt)

        # 用例树
        self._tree = QTreeWidget()
        self._tree.setHeaderLabels(["工序", "指令", "状态"])
        self._tree.setRootIsDecorated(True)
        self._tree.setIndentation(14)
        self._tree.setUniformRowHeights(True)
        self._tree.setContextMenuPolicy(Qt.CustomContextMenu)
        # 列宽：全部 ResizeToContents 时，最长组名会把第 0 列撑到 249px，
        # 合计超出视口产生横向滚动条（实测 max=21）。
        # 第 0 列为 Interactive + 固定初始宽，超长组名右侧省略号；
        # 第 1 列吃满剩余；第 2 列固定窄宽（仅图标/计数）
        hdr = self._tree.header()
        hdr.setSectionResizeMode(0, QHeaderView.Interactive)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.Interactive)
        hdr.setStretchLastSection(False)
        self._tree.setColumnWidth(0, 200)
        self._tree.setColumnWidth(2, 72)
        self._tree.setTextElideMode(Qt.ElideRight)
        self._tree.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._tree.setIconSize(QSize(16, 16))
        v.addWidget(self._tree, 1)

        # 进度行
        prog = QHBoxLayout()
        self._progress_label = QLabel("0/0  通过 0")
        # 只设字号占位，颜色由 apply_colors 按主题刷新（见 _apply_colors）
        self._progress_label.setStyleSheet(sf.body_label_style())
        self._progress_bar = QProgressBar()
        self._progress_bar.setTextVisible(False)
        self._progress_bar.setFixedHeight(8)  # 进度条细条，保持
        self._progress_bar.setRange(0, 1)
        self._progress_bar.setValue(0)
        prog.addWidget(self._progress_label)
        prog.addWidget(self._progress_bar, 1)
        v.addLayout(prog)
        return host

    def _build_right(self) -> QWidget:
        host = QWidget()
        v = QVBoxLayout(host)
        v.setContentsMargins(0, 0, 0, 0)
        v.setSpacing(8)

        # 快捷发送卡片
        send_card = QFrame()
        send_card.setObjectName("diagSendCard")
        sv = QVBoxLayout(send_card)
        sv.setContentsMargins(10, 8, 10, 8)
        sv.setSpacing(6)
        row = QHBoxLayout()
        self._hex_input = QLineEdit()
        self._hex_input.setPlaceholderText("HEX 指令，如 10 03 / 22 F1 8A")
        self._hex_input.setFont(self._mono_font())
        self._hex_send_btn = QPushButton("发送")
        self._hex_send_btn.setFixedSize(64, 30)
        self._hex_send_btn.setCursor(Qt.PointingHandCursor)
        self._hex_history = QComboBox()
        self._hex_history.setToolTip("发送历史（选中的回填到输入框）")
        # 接收显示默认关闭：MCU 诊断口会主动周期推送 [DtcFault]/[SYSTEM]
        # 等状态日志，与 UDS 收发无关。诊断页默认只看自己发起的收发，
        # 需要排查「指令发出去没回」时再手动打开接收。
        self._rx_show_chk = QPushButton("接收")
        self._rx_show_chk.setCheckable(True)
        self._rx_show_chk.setFixedHeight(sf.BTN_H_TINY)
        self._rx_show_chk.setToolTip(
            "显示串口接收内容。MCU 诊断口会持续推送状态日志，"
            "默认关闭避免刷屏；排查通信问题时再打开")
        self._rx_show_chk.setCursor(Qt.PointingHandCursor)
        # HEX 显示切换：打开接收后，可选文本还是原始字节
        self._rx_hex_chk = QPushButton("HEX")
        self._rx_hex_chk.setCheckable(True)
        self._rx_hex_chk.setFixedHeight(sf.BTN_H_TINY)
        self._rx_hex_chk.setToolTip("RX 以十六进制显示原始字节（含 \\r\\n）")
        self._rx_hex_chk.setCursor(Qt.PointingHandCursor)
        self._rx_hex_chk.setEnabled(False)
        row.addWidget(self._hex_input, 1)
        row.addWidget(self._hex_send_btn)
        row.addWidget(self._hex_history)
        row.addWidget(self._rx_show_chk)
        row.addWidget(self._rx_hex_chk)
        sv.addLayout(row)
        self._send_hint_label = QLabel("独立快捷发送：直接按 HEX 发送，不经过用例")
        self._send_hint_label.setStyleSheet(sf.hint_label_style(self._colors or {}))
        sv.addWidget(self._send_hint_label)
        v.addWidget(send_card)

        # TX/RX 记录
        self._console = QPlainTextEdit()
        self._console.setReadOnly(True)
        self._console.setFont(self._mono_font())
        self._console.setMaximumBlockCount(5000)
        clear_row = QHBoxLayout()
        self._clear_btn = QPushButton("清空")
        self._clear_btn.setFixedHeight(sf.BTN_H_TINY)
        self._clear_btn.setCursor(Qt.PointingHandCursor)
        clear_row.addStretch()
        clear_row.addWidget(self._clear_btn)
        clear_row.addWidget(QLabel("TX/RX 记录"))
        v.addLayout(clear_row)
        v.addWidget(self._console, 1)

        # 选中用例详情
        detail = QGroupBox("用例详情")
        dv = QVBoxLayout(detail)
        dv.setContentsMargins(10, 6, 10, 8)
        self._detail_label = QLabel("（未选中用例）")
        self._detail_label.setWordWrap(True)
        self._detail_label.setTextFormat(Qt.RichText)
        self._detail_label.setAlignment(Qt.AlignTop | Qt.AlignLeft)
        dv.addWidget(self._detail_label)
        self._run_one_btn = QPushButton("执行此用例")
        self._run_one_btn.setFixedHeight(sf.BTN_H_SMALL)
        self._run_one_btn.setCursor(Qt.PointingHandCursor)
        dv.addWidget(self._run_one_btn)
        detail.setFixedHeight(150)
        v.addWidget(detail)
        return host

    @staticmethod
    def _mono_font():
        from PySide6.QtGui import QFont
        f = QFont("Consolas")
        f.setStyleHint(QFont.Monospace)
        f.setPointSize(10)
        return f

    # ------------------------------------------------------------- 信号/数据

    def _connect_signals(self):
        self._run_all_btn.clicked.connect(self._on_run_all)
        self._run_sel_btn.clicked.connect(self._on_run_selected)
        self._run_one_btn.clicked.connect(self._on_run_selected)
        self._stop_btn.clicked.connect(self._on_stop)
        self._add_btn.clicked.connect(self._on_add_case)
        self._import_btn.clicked.connect(self._on_import)
        self._std_btn.clicked.connect(self._on_load_standard)
        self._export_btn.clicked.connect(self._on_export)
        self._hex_send_btn.clicked.connect(self._on_hex_send)
        self._hex_input.returnPressed.connect(self._on_hex_send)
        self._hex_history.activated.connect(self._on_history_pick)
        self._rx_show_chk.toggled.connect(self._on_rx_show_toggled)
        self._rx_hex_chk.toggled.connect(self._on_rx_hex_toggled)
        self._clear_btn.clicked.connect(self._clear_btn_menu)
        self._tree.itemSelectionChanged.connect(self._on_tree_select)
        self._tree.customContextMenuRequested.connect(self._on_tree_menu)
        # 过滤器信号只连接一次（_refresh_tree 不再重复连接）
        self._group_filter.currentTextChanged.connect(lambda *_: self._refresh_tree())
        self._project_filter.currentTextChanged.connect(lambda *_: self._refresh_tree())
        self._periodic_check.toggled.connect(lambda *_: self._refresh_tree())

        # 全部用 UniqueConnection：与下方 CAN 信号保持同一口径。
        # 当前只在 __init__ 调一次 _connect_signals()，重复连接本不会发生；
        # 但面板若将来支持重建/重绑，重复 connect 会让每条用例回调执行多次
        # （日志重复打印、进度条跳变），且这种 bug 极难察觉。
        self._test_svc.case_started.connect(
            self._on_case_started, Qt.UniqueConnection)
        self._test_svc.case_finished.connect(
            self._on_case_finished, Qt.UniqueConnection)
        self._test_svc.progress.connect(self._on_progress, Qt.UniqueConnection)
        self._test_svc.finished.connect(
            self._on_test_finished, Qt.UniqueConnection)
        self._test_svc.stopped.connect(
            self._on_test_stopped, Qt.UniqueConnection)
        self._test_svc.error.connect(self.append_output, Qt.UniqueConnection)

        # 串口诊断模式：send_done/error 由自建诊断串口提供（在下方模式分支里
        # 按需连接），这里不再引用串口助手实例——两者是不同的物理端口。

        # CAN 诊断模式的专属信号
        if self._is_can_mode:
            self._cfg_btn.clicked.connect(self._on_open_can_config)
            self._can_connect_btn.clicked.connect(self._on_can_connect)
            self._can_disconnect_btn.clicked.connect(self._on_can_disconnect)
            self._bind_can_signals(self._can)
            self._init_can_state()
        else:
            # 诊断串口：自建连接，与串口助手页互不影响
            self._cfg_btn.clicked.connect(self._on_open_diag_serial_config)
            self._diag_connect_btn.clicked.connect(self._on_diag_serial_connect)
            self._diag_disconnect_btn.clicked.connect(
                self._on_diag_serial_disconnect)
            if self._diag_serial is not None:
                self._diag_serial.connected.connect(
                    self._on_diag_serial_connected, Qt.UniqueConnection)
                self._diag_serial.disconnected.connect(
                    self._on_diag_serial_disconnected, Qt.UniqueConnection)
                self._diag_serial.error.connect(
                    self.append_output, Qt.UniqueConnection)
                self._diag_serial.send_done.connect(
                    self._on_send_done, Qt.UniqueConnection)
                # 诊断串口必须显示 RX：MCU 诊断口同时输出周期日志帧，
                # 收到却不显示会让用户以为「连上了但软件没响应」。
                self._diag_serial.data_received.connect(
                    self._on_diag_rx_text, Qt.UniqueConnection)
                self._diag_serial.rx_bytes.connect(
                    self._on_diag_rx_bytes, Qt.UniqueConnection)
            self._diag_open_done.connect(
                self._on_diag_open_done, Qt.UniqueConnection)
            self._init_diag_serial_state()

    def _bind_can_signals(self, svc):
        """把 CAN 服务的信号接到本面板的槽

        单独成方法是因为厂商切换会换掉服务实例（TosunCanService <->
        ZlgCanService）。用 UniqueConnection 保证重复调用幂等；切换时
        旧实例会先解绑（见 _switch_can_vendor），故不会出现两个实例
        同时驱动同一批槽。
        """
        svc.connected.connect(self._on_can_connected, Qt.UniqueConnection)
        svc.disconnected.connect(self._on_can_disconnected, Qt.UniqueConnection)
        svc.error.connect(self.append_output, Qt.UniqueConnection)
        svc.rx_bytes.connect(self._on_can_rx, Qt.UniqueConnection)
        # 异步回调：SDK 调用在后台线程，UI 只接收结果
        svc.connect_finished.connect(
            self._on_can_connect_finished, Qt.UniqueConnection)
        svc.channels_probed.connect(
            self._on_can_channels_probed, Qt.UniqueConnection)
        svc.devices_enumerated.connect(
            self._on_can_devices_enumerated, Qt.UniqueConnection)
        svc.disconnect_finished.connect(
            self._on_can_disconnect_finished, Qt.UniqueConnection)
        svc.bus_frame.connect(self._on_bus_frame, Qt.UniqueConnection)

    def _unbind_can_signals(self, svc):
        """断开旧厂商服务上的信号连接（切换厂商前必须调用）

        先 disconnect 再连接会刷 RuntimeWarning（未连接时 PySide6 只告警
        不抛异常，try/except 拦不住），这里用局部 warnings 抑制这一已知
        无害场景。
        """
        import warnings
        pairs = [
            (svc.connected, self._on_can_connected),
            (svc.disconnected, self._on_can_disconnected),
            (svc.error, self.append_output),
            (svc.rx_bytes, self._on_can_rx),
            (svc.connect_finished, self._on_can_connect_finished),
            (svc.channels_probed, self._on_can_channels_probed),
            (svc.devices_enumerated, self._on_can_devices_enumerated),
            (svc.disconnect_finished, self._on_can_disconnect_finished),
            (svc.bus_frame, self._on_bus_frame),
        ]
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            for sig, slot in pairs:
                try:
                    sig.disconnect(slot)
                except (TypeError, RuntimeError):
                    pass

    def _switch_can_vendor(self, vendor: str):
        """切换到指定厂商的 CAN 服务实例

        旧实例不销毁（驱动常驻策略，见 base_can_service 模块 docstring），
        只断开连接与信号。用户切回原厂商时复用同一实例，避免重复
        initialize 驱动。
        """
        from ...core.services import can_service_factory as factory
        old = self._can
        new = factory.get_shared(vendor, self.window())

        if new is old:
            return
        if old is not None:
            if old.is_open():
                old.close()
            self._unbind_can_signals(old)
        self._can = new
        self._bind_can_signals(new)
        # 执行引擎也要换链路，否则请求仍发往旧厂商的已断开实例
        try:
            self._test_svc.set_transport(new)
        except RuntimeError as e:
            self.append_output(f"[CAN] 传输链路切换失败：{e}")
        self.append_output(
            f"[CAN] 已切换到{factory.vendor_label(vendor)}")

    # ---- 诊断串口：自建连接（MCU 诊断口） ----

    def _diag_serial_cfg(self) -> dict:
        """读取诊断串口配置（带默认值，兼容缺失/损坏配置）"""
        cfg = self._config.get(DIAG_SERIAL_CFG_KEY) or {}
        if not isinstance(cfg, dict):
            cfg = {}
        return {
            "port": str(cfg.get("port") or ""),
            # MCU 诊断口默认 115200（8N1）：实测车机 MCU 的 UDS 通道用该速率。
            # 用户仍可在下拉框里改（含 921600 等高波特率选项）
            "baudrate": int(cfg.get("baudrate") or 115200),
            # 应用层协议：mcu = 中控 MCU 私有 [LEN][DATA][XOR]（工程模式工具
            # 同款），uds = 标准 UDS over ISO-TP。默认 mcu——该口实测不认 UDS，
            # 裸 HEX 发过去只会被原样回显
            "protocol": str(cfg.get("protocol") or PROTO_MCU),
        }

    def _save_diag_serial_cfg(self, cfg: dict):
        self._config.set(DIAG_SERIAL_CFG_KEY, cfg)

    def _diag_target_text(self, cfg: dict) -> str:
        """连接目标的摘要文案（供控制行显示，避免用户连错口）"""
        port = cfg.get("port") or "未选择端口"
        baud = cfg.get("baudrate") or 115200
        proto = "UDS" if cfg.get("protocol") == PROTO_UDS else "MCU 私有"
        return f"{port} @ {baud}  8N1  ·  {proto}"

    def _refresh_diag_summary(self):
        """刷新控制行摘要（仅串口模式）"""
        if self._is_can_mode or self._diag_serial is None:
            return
        self._diag_summary.setText(
            self._diag_target_text(self._diag_serial_cfg()))

    def _init_diag_serial_state(self):
        """恢复配置 + 同步协议到执行引擎（仅串口诊断模式）"""
        if self._is_can_mode:
            return
        cfg = self._diag_serial_cfg()
        # 协议必须在引擎启动前同步：面板构造时引擎默认 UDS，
        # 若配置是 mcu 而这里漏同步，用户点「执行」会用错协议发包
        self._test_svc.set_protocol(cfg["protocol"])
        self._refresh_diag_summary()
        self._update_diag_serial_buttons()

    def _on_open_diag_serial_config(self):
        """打开诊断串口连接设置弹窗（端口/波特率/协议）"""
        if self._is_can_mode or self._diag_serial is None:
            return
        if self._test_svc.is_running():
            self.append_output("[提示] 诊断测试执行中，不能修改连接设置")
            return
        from .diag_serial_config_dialog import DiagSerialConfigDialog
        cfg = self._diag_serial_cfg()
        result = DiagSerialConfigDialog.show_dialog(
            self.window(), list_serial_ports(), cfg)
        if not result:
            return

        proto_changed = result["protocol"] != cfg["protocol"]
        self._save_diag_serial_cfg(result)
        if proto_changed:
            self._test_svc.set_protocol(result["protocol"])
            label = ("MCU 私有协议" if result["protocol"] == PROTO_MCU
                     else "UDS")
            self.append_output(f"[协议] 已切换为 {label}")
            self._warn_protocol_mismatch_cases(label)
        self._refresh_diag_summary()
        self._update_diag_serial_buttons()

    def _warn_protocol_mismatch_cases(self, proto_label: str):
        """切换协议后检查用例树里是否有不匹配的旧用例

        UDS 与 MCU 的应用层语义完全不同（UDS 是 SID 前缀，MCU 是私有
        指令 + 固定偏移结果码），混在一起执行必然有一半超时失败。切换
        协议时若不提醒，用户很容易带着旧用例直接点「运行全部」，然后
        看到整片 FAIL 却不知道是协议选错了。

        MCU 用例的分组统一以 "MCU " 开头，UDS 用例的分组是 Sessions /
        ECU Identification 等英文名，两者无交集，可据此判定。
        """
        is_mcu = "MCU" in proto_label
        wrong = [c for c in self._cases
                 if c.group.startswith("MCU ") != is_mcu]
        if not wrong:
            return
        self.append_output(
            f"[提示] 已加载的 {len(wrong)} 条用例与当前 {proto_label} "
            f"不匹配，执行前请先移除或点「标准用例」重新加载")

    def _update_diag_serial_buttons(self):
        """刷新诊断串口连接按钮状态（仅串口模式）"""
        if self._is_can_mode or self._diag_serial is None:
            return
        open_ = self._diag_serial.is_open()
        running = self._test_svc.is_running()
        self._diag_connect_btn.setEnabled(not open_ and not running)
        self._diag_disconnect_btn.setEnabled(open_ and not running)
        # 执行期间禁止改连接设置：换参数要重连，会让在途用例全部超时
        self._cfg_btn.setEnabled(not open_ and not running)
        self._refresh_diag_summary()
        if open_:
            self._status_label.setText(f"已连接 {self._diag_cur_port}")
            self._status_label.setStyleSheet(
                f"font-size:{sf.FONT_BODY}px;color:#2E7D32;")
        else:
            self._status_label.setText("未连接")
            self._status_label.setStyleSheet(
                f"font-size:{sf.FONT_BODY}px;color:{sf.hint_text(self._colors or {})};")

    def _on_diag_serial_connect(self):
        """按当前配置的端口/波特率建立诊断串口连接（后台线程，避免阻塞 UI）"""
        if self._is_can_mode or self._diag_serial is None:
            return
        if self._test_svc.is_running():
            self.append_output("[提示] 诊断测试执行中，不能重连串口")
            return
        cfg = self._diag_serial_cfg()
        port = cfg["port"]
        baud = cfg["baudrate"]
        if not port:
            self.append_output("[提示] 未配置诊断串口，请先点「连接设置」选择端口")
            return
        self._diag_cur_port = port   # 状态标签显示用（见 _update_diag_serial_buttons）
        self._diag_connect_btn.setEnabled(False)
        self._diag_disconnect_btn.setEnabled(False)
        self._status_label.setText("连接中…")
        self.append_output(f"[诊断串口] 正在连接 {port} @ {baud} …")

        def _worker():
            # 诊断口固定 8N1 + 自动接收编码；波特率取自配置（默认 115200）
            ok = self._diag_serial.open(SerialConfig(
                port=port, baudrate=baud, bytesize=8, parity="N",
                stopbits=1, encoding="auto", send_encoding="utf-8",
                dtr=True, rts=True))
            # 注意：这里是后台线程，不能直接改控件，也不能用
            # QTimer.singleShot（非 GUI 线程调用的定时器绑定到该线程的
            # 事件循环，而它没有 → 永不执行，界面会永久停在「连接中…」）。
            # 用信号跨线程派发：_diag_open_done 连接在主线程的槽上。
            self._diag_open_done.emit(bool(ok), port)

        import threading
        threading.Thread(target=_worker, daemon=True,
                         name="DiagSerialOpen").start()

    def _on_diag_open_done(self, ok: bool, port: str):
        """诊断串口打开完成（主线程）。成功/失败都要恢复按钮状态。"""
        self._update_diag_serial_buttons()
        if ok:
            self.append_output(f"[诊断串口] 已连接 {port}")
        # 失败原因由 SerialService.error 已经打到控制台，不重复

    def _on_diag_serial_disconnect(self):
        if self._is_can_mode or self._diag_serial is None:
            return
        if self._test_svc.is_running():
            self.append_output("[提示] 诊断测试执行中，请先停止再断开")
            return
        self._diag_disconnect_btn.setEnabled(False)
        self._diag_serial.close()

    def _on_diag_serial_connected(self, port: str):
        # 打印由连接发起的 _worker 负责（它知道用户意图），这里只刷状态
        # ——两边都打会出现两条「已连接」。
        self._update_diag_serial_buttons()
        # 重连后按当前 UI 恢复 rx_bytes 订阅：断开时释放过订阅，而
        # 「接收 / HEX」开关仍保持勾选（用户预期还是 HEX 显示）。
        # 不在此恢复的话，重连后 HEX 一直收不到数据，且无任何提示——
        # 实测确认（断开前 req=True，重连后 req=False、RX 恒为 0）。
        if self._rx_hex_chk.isChecked() and self._rx_show_chk.isChecked():
            self._on_rx_hex_toggled(True)

    def _on_diag_serial_disconnected(self):
        # 断开后释放 rx_bytes 订阅：引用计数留在旧值会让下次连接时
        # 无人消费的原始字节照样塞进主线程事件队列
        if self._diag_raw_requested and self._diag_serial is not None:
            with contextlib.suppress(Exception):
                self._diag_serial.release_raw_bytes()
            self._diag_raw_requested = False
        self._update_diag_serial_buttons()
        self.append_output("[诊断串口] 已断开")

    # ---- CAN 诊断：配置弹窗与连接 ----

    def _init_can_state(self):
        """恢复配置 + 后台枚举设备并探测可用 CAN 通道"""
        cfg = self._config.get(CAN_CFG_KEY) or {}
        if not isinstance(cfg, dict):
            cfg = {}
        self._can_cfg = dict(cfg)          # 弹窗保存的完整参数
        self._can_devices = []             # List[CanDevice]
        self._can_channels = []            # List[int] 可用硬件通道
        self._can_busy = False
        self._can_busy_kind = ""           # probe / connect / disconnect
        self._monitor_count = 0             # 总线监视已显示帧数（达上限自动关）

        # 旧配置没有 vendor 字段 -> 按历史默认（TOSUN）处理。
        # 若与构造时注入的实例不一致，换到配置指定的厂商。
        from ...core.services import can_service_factory as factory
        vendor = factory.normalize_vendor(self._can_cfg.get("vendor"))
        self._can_cfg["vendor"] = vendor
        if factory.normalize_vendor(getattr(self._can, "VENDOR", "")) != vendor:
            self._switch_can_vendor(vendor)

        path = cfg.get("seedkey_path") or ""
        if path:
            self._apply_seedkey_path(path, persist=False)
        self._update_can_summary()
        self._refresh_can_devices_and_probe()

    def _update_can_summary(self):
        """状态行下方的一行摘要，显示当前配置"""
        cfg = self._can_cfg
        from ...core.services import can_service_factory as factory
        vendor = factory.normalize_vendor(cfg.get("vendor"))
        # ZLG 无序列号，只靠型号名判断是否已配置；TOSUN 用序列号
        configured = bool(cfg.get("device_serial")) if vendor == "tosun" \
            else bool(cfg.get("device_name"))
        if not configured:
            self._can_summary.setText("未配置，点击「连接设置」选择设备")
            return
        parts = [
            factory.vendor_label(vendor),
            cfg.get("device_name", ""),
            f"CAN{int(cfg.get('channel', 0)) + 1}",
            f"{cfg.get('baudrate', 500)}kbps",
            f"req={cfg.get('req_id', '0x725')}",
            f"res={cfg.get('res_id', '0x7A5')}",
        ]
        if cfg.get("use_fd"):
            parts.append("CAN FD")
        self._can_summary.setText(" · ".join(p for p in parts if p))

    def _refresh_can_devices_and_probe(self):
        """枚举设备后探测可用 CAN 通道（排除 FlexRay 通道）

        枚举走后台线程（SDK 初始化可能耗时数秒），结果回到
        _on_can_devices_enumerated 再启动通道探测。
        """
        self._can_devices = []
        self._can_channels = []
        self._can_busy = True
        self._can_busy_kind = "enumerate"
        self._update_can_buttons()
        self._can.list_devices_async()

    def _on_can_devices_enumerated(self, devices: list):
        """设备枚举结果：无设备则收尾，否则继续探测通道"""
        self._can_devices = list(devices or [])
        self._can_busy = False
        self._can_busy_kind = ""
        if not self._can_devices:
            self._can_channels = []
            self.append_output(
                f"[CAN] 未检测到设备。{self._can.last_error or ''}")
            self._update_can_buttons()
            return
        self.append_output(f"[CAN] 检测到 {len(self._can_devices)} 个设备")
        self._probe_selected_device()

    def _probe_selected_device(self):
        """探测当前配置设备（或第一台）的可用 CAN 通道"""
        if not self._can_devices:
            return
        dev = self._pick_device()
        if dev is None:
            return
        self._can_busy = True
        self._can_busy_kind = "probe"
        self._update_can_buttons()
        # 用弹窗里配置的波特率探测，避免沿用上一次连接的旧值
        baud = int(self._can_cfg.get("baudrate", 500) or 500)
        self.append_output(
            f"[CAN] 正在探测 {dev.name} 的 CAN 通道（{baud}kbps）…")
        self._can.probe_channels_async(dev, baudrate=baud)

    def _pick_device(self):
        """按配置找设备，找不到就退回列表首个

        TOSUN 靠序列号（同型号可能插多台）；ZLG 无序列号，靠型号名。
        """
        serial = self._can_cfg.get("device_serial", "")
        if serial:
            for d in self._can_devices:
                if d.serial == serial:
                    return d
        name = self._can_cfg.get("device_name", "")
        if name:
            for d in self._can_devices:
                if d.name == name:
                    return d
        return self._can_devices[0] if self._can_devices else None

    def _on_can_channels_probed(self, flags: list):
        """通道探测结果：只保留可用作 CAN 的通道"""
        self._can_busy = False
        self._can_busy_kind = ""
        usable = [i for i, ok in enumerate(flags or []) if ok]
        self._can_channels = usable
        total = len(flags or [])
        if not usable:
            self.append_output(
                f"[CAN] 探测了 {total} 个硬件通道，未发现可用 CAN 通道")
        else:
            msg = f"[CAN] 可用 CAN 通道 {len(usable)} 个：CAN" + ", CAN".join(
                str(i + 1) for i in usable)
            skipped = total - len(usable)
            if skipped > 0:
                excluded = [str(i + 1) for i in range(total) if i not in usable]
                msg += f"（已排除 {skipped} 个非 CAN 通道：{', '.join(excluded)}）"
            self.append_output(msg)
            # 配置里的通道若不在可用列表，回落到第一个可用通道
            if self._can_cfg.get("channel") not in usable:
                self._can_cfg["channel"] = usable[0]
                self._update_can_summary()
        self._update_can_buttons()

    def _update_can_buttons(self):
        """根据忙碌/配置状态刷新连接按钮可用性（仅 CAN 模式）"""
        # 串口模式没有 CAN 连接控件，self._can 为 None。
        # 调用方（_start / _on_test_finished / _on_can_config_changed）
        # 是模式无关的公共路径，必须在此短路——否则串口诊断一执行就
        # AttributeError，且异常发生在 _stop_btn.setVisible(True) 之后、
        # test_svc.run() 之前：界面上"停止"按钮亮着，实际测试从未启动，
        # 点停止无任何反应（_running 仍为 False，stop() 直接返回）。
        if not self._is_can_mode or self._can is None:
            # 串口模式：同一批公共调用点（_start/_on_test_finished）也要
            # 刷新诊断串口的连接按钮（执行期间禁止改端口/重连）
            self._update_diag_serial_buttons()
            return
        open_ = self._can.is_open()
        from ...core.services import can_service_factory as factory
        vendor = factory.normalize_vendor(self._can_cfg.get("vendor"))
        # ZLG 无序列号，只靠型号名判断是否已配置
        configured = bool(self._can_cfg.get("device_serial")) \
            if vendor == "tosun" else bool(self._can_cfg.get("device_name"))
        # 只把"探测通道"这一阶段反映到按钮文字，避免连接/断开时误显示探测中
        probing = self._can_busy and self._can_busy_kind == "probe"
        scanning = self._can_busy and self._can_busy_kind == "enumerate"
        can_connect = (not open_ and not self._can_busy
                       and configured and bool(self._can_channels))
        self._can_connect_btn.setEnabled(can_connect)
        if scanning:
            self._can_connect_btn.setText("扫描中…")
        elif probing:
            self._can_connect_btn.setText("探测中…")
        else:
            self._can_connect_btn.setText("连接")
        # 诊断执行期间禁止断开/改配置：中断链路会让正在等待响应的用例
        # 报「已断开」，也会让保活线程向已关闭的驱动发帧
        running = self._test_svc.is_running()
        self._can_disconnect_btn.setEnabled(
            open_ and not self._can_busy and not running)
        self._cfg_btn.setEnabled(not open_ and not running)

    def _on_open_can_config(self):
        """打开连接设置弹窗（与串口页一致的交互）"""
        from ...core.services import can_service_factory as factory
        from .can_config_dialog import CanConfigDialog
        vendor = factory.normalize_vendor(self._can_cfg.get("vendor"))
        result = CanConfigDialog.show_dialog(
            self.window(), self._can_devices, self._can_channels,
            self._can_cfg, self._can_cfg.get("seedkey_path", ""),
            vendor=vendor)
        if not result:
            return

        # 弹窗内切过厂商（设备列表已作废）但用户按了取消：仍要按新厂商
        # 重扫，否则下次打开弹窗拿到的还是旧厂商的设备列表
        if result.pop("_needs_rescan", False) and "device" not in result:
            new_vendor = factory.normalize_vendor(result.get("vendor"))
            self._can_cfg["vendor"] = new_vendor
            self._switch_can_vendor(new_vendor)
            self._config.set(CAN_CFG_KEY, self._can_cfg)
            self._refresh_can_devices_and_probe()
            return
        result.pop("_needs_rescan", None)

        dev = result.pop("device")
        resolved = result.pop("resolved")
        new_vendor = factory.normalize_vendor(result.get("vendor"))
        self._can_cfg.update(result)
        self._can_cfg["vendor"] = new_vendor
        self._can_cfg["device_name"] = dev.name
        self._can_cfg["resolved"] = resolved

        # 弹窗里改了厂商 -> 换服务实例并重新枚举/探测
        if factory.normalize_vendor(getattr(self._can, "VENDOR", "")) != new_vendor:
            self._switch_can_vendor(new_vendor)
            # 换厂商后旧的设备/通道列表作废，必须重新枚举
            self._config.set(CAN_CFG_KEY, self._can_cfg)
            self._refresh_can_devices_and_probe()
            return

        self._config.set(CAN_CFG_KEY, self._can_cfg)
        self._update_can_summary()

        # 密钥文件在弹窗里改了 → 重新加载
        path = self._can_cfg.get("seedkey_path", "")
        if path != self._seedkey.path():
            self._apply_seedkey_path(path, persist=False)

        self._update_can_buttons()
        self.append_output(
            f"[CAN] 配置已保存：{dev.name} "
            f"CAN{self._can_cfg['channel'] + 1} "
            f"@{self._can_cfg['baudrate']}kbps")
        # 与串口页一致：保存后若未连接则直接发起连接
        if not self._can.is_open():
            self._on_can_connect()

    def _on_can_connect(self):
        dev = self._pick_device()
        cfg = self._can_cfg
        if dev is None:
            self.append_output("[CAN] 未检测到设备，请先连接硬件后点「连接设置」")
            return
        from ...core.services import can_service_factory as factory
        vendor = factory.normalize_vendor(cfg.get("vendor"))
        # ZLG 无序列号，只靠型号名判断是否已配置
        configured = bool(cfg.get("device_serial")) if vendor == "tosun" \
            else bool(cfg.get("device_name"))
        if not configured:
            self._on_open_can_config()
            return

        resolved = cfg.get("resolved") or {}
        req_id = resolved.get("req_id") or self._parse_id(cfg.get("req_id"))
        res_id = resolved.get("res_id") or self._parse_id(cfg.get("res_id"))
        func_id = resolved.get("func_id") or self._parse_id(cfg.get("func_id"))
        if req_id <= 0 or res_id <= 0:
            self.append_output("[CAN] 请求 ID / 响应 ID 无效，请重新配置")
            return
        if req_id == res_id:
            # 收发同 ID 时 ECU 响应会被当作 TX 回显丢弃，表现为"全部无响应"
            self.append_output(
                f"[CAN] 请求 ID 与响应 ID 相同 (0x{req_id:03X})，"
                "ECU 响应会被误判为自身回显而丢弃。请在「连接设置」中改正")
            return

        channel = int(cfg.get("channel", 0))
        if channel not in self._can_channels:
            self.append_output(
                f"[CAN] 通道 CAN{channel + 1} 不可用，请在「连接设置」重新选择")
            return

        iso = IsoTpConfig(req_id=req_id, res_id=res_id, func_id=func_id,
                          use_fd=bool(cfg.get("use_fd")))
        baud = int(cfg.get("baudrate", 500))

        self._can_busy = True
        self._can_busy_kind = "connect"
        self._update_can_buttons()
        self._status_label.setText("CAN 连接中…")
        self.append_output(
            f"[CAN] 正在连接 {dev.name} CAN{channel + 1} @{baud}kbps …")
        # 后台线程执行，SDK 阻塞也不会冻结界面
        self._can.open_async(dev, hw_channel=channel,
                             baudrate=baud, config=iso)

    def _on_can_connect_finished(self, ok: bool, reason: str):
        """连接完成（后台线程回调，已在主线程）"""
        self._can_busy = False
        self._can_busy_kind = ""
        if not ok:
            self._status_label.setText("CAN 连接失败")
            # 必须同时重置颜色：上一次成功连接会把状态行染绿，
            # 只改文本会让"CAN 连接失败"显示成绿色的成功样式
            self._status_label.setStyleSheet(
                f"font-size:{sf.FONT_BODY}px;color:#C62828;")
            self.append_output(f"[CAN] 连接失败：{reason}")
        self._update_can_buttons()

    def _on_can_disconnect(self):
        self._can_busy = True
        self._can_busy_kind = "disconnect"
        self._update_can_buttons()
        self._status_label.setText("CAN 断开中…")
        self._can.close_async()

    def _on_can_disconnect_finished(self):
        self._can_busy = False
        self._can_busy_kind = ""
        self._update_can_buttons()

    def _on_can_connected(self, desc: str):
        self._status_label.setText(f"CAN 已连接：{desc}")
        self._status_label.setStyleSheet(
            f"font-size:{sf.FONT_BODY}px;color:#2E7D32;")
        self._update_can_buttons()

    def _on_can_disconnected(self):
        self._status_label.setText("CAN 已断开")
        self._status_label.setStyleSheet(
            f"font-size:{sf.FONT_BODY}px;color:{sf.hint_text(self._colors or {})};")
        self._update_can_buttons()

    def _on_can_rx(self, data: bytes):
        """后台线程 emit 的应用层消息 -> 主线程显示"""
        if data:
            self.append_output(f"RX: {data.hex(' ').upper()}")

    def _on_monitor_toggled(self, on: bool):
        """总线监视开关：只切服务端标志，帧由 _poll_thread 直接发信号"""
        self._can.bus_monitor = bool(on)
        if on:
            self._monitor_count = 0
            self.append_output(
                "[CAN] 总线监视已开启，将显示全部原始帧（含 TX）")
        else:
            self.append_output("[CAN] 总线监视已关闭")

    def _on_bus_frame(self, frames: list):
        """总线监视回调（_poll_thread 按轮批量 emit，排队到主线程）

        frames: [(can_id, data, is_tx), ...]。一次处理一批，减少主线程
        来回切换与逐条追加的开销。
        """
        if not self._monitor_chk.isChecked():
            return
        res_id = self._can.response_id()
        rendered = []
        for can_id, data, is_tx in frames:
            if self._monitor_count >= self.MONITOR_MAX_FRAMES:
                # 总线上常有周期报文（如 0x618），超过上限自动关掉避免刷屏
                self._can.bus_monitor = False
                self._monitor_chk.blockSignals(True)
                self._monitor_chk.setChecked(False)
                self._monitor_chk.blockSignals(False)
                rendered.append(
                    f"[CAN] 已显示 {self.MONITOR_MAX_FRAMES} 帧，总线监视"
                    "自动关闭（如需继续请重新勾选）")
                break
            self._monitor_count += 1
            # 标出响应 ID 是否与配置一致，ID 配错时一眼能看出
            mark = ""
            if not is_tx:
                mark = ("  <- 响应 ID" if can_id == res_id
                        else "  (非配置的响应 ID 0x%03X)" % res_id)
            rendered.append(
                f"{'TX' if is_tx else 'RX'} 0x{can_id:03X} "
                f"[{data.hex(' ').upper()}]{mark}")
        if rendered:
            self.append_output("\n".join(rendered))

    def _apply_seedkey_path(self, path: str, persist: bool):
        if not path:
            self._test_svc.set_security_provider(None, auto=False)
            return
        if self._seedkey.load(path):
            kind = "DLL" if self._seedkey.kind() == "dll" else "映射表"
            self.append_output(f"[密钥] 已加载{kind}: {path}")
            # 注入执行引擎：27 01/05 取到 seed 后自动算 key 并发送 27 02/06
            self._test_svc.set_security_provider(self._seedkey, auto=True)
        else:
            self.append_output(f"[密钥] 加载失败: {self._seedkey.error}")
            self._test_svc.set_security_provider(None, auto=False)
        if persist:
            self._can_cfg["seedkey_path"] = path
            self._config.set(CAN_CFG_KEY, self._can_cfg)

    def _parse_id(self, text: str, default: int = 0) -> int:
        """解析 '0x725' / '725' / '7DF' 形式的 CAN ID

        与 can_config_dialog._parse_id 同口径：超出 29 位扩展帧范围
        （0x1FFFFFFF）视为无效，回退 default——否则超范围值会一路传到
        驱动层，报一个与真实原因无关的错误码。
        """
        s = (text or "").strip().replace("0x", "").replace("0X", "")
        if not s:
            return default
        try:
            v = int(s, 16)
        except ValueError:
            return default
        if v < 0 or v > 0x1FFFFFFF:
            return default
        return v

    def _load_cases(self):
        self._cases = cases_from_dicts(self._config.get(DIAG_CASES_KEY))
        self._case_by_id = {c.id: c for c in self._cases}
        self._results = {}
        self._refresh_tree()

    def _save_cases(self):
        self._config.set(DIAG_CASES_KEY, cases_to_dicts(self._cases))

    def _filtered_cases(self) -> list:
        g = self._group_filter.currentText()
        p = self._project_filter.currentText()
        out = []
        for c in self._cases:
            if g and g != "全部" and c.group != g:
                continue
            if p and p != "全部" and c.project and c.project != p:
                continue
            if not self._periodic_check.isChecked() and c.send_mode == MODE_PERIODIC:
                continue
            out.append(c)
        return out

    # ------------------------------------------------------------- 树渲染

    def _refresh_tree(self):
        """增量渲染用例树：复用已有 item，只增删变化项

        原实现每次过滤/CRUD 都 clear() 重建整棵树，数百条用例时切换
        过滤器会明显卡顿（每项创建 QTreeWidgetItem + 图标）。改为按
        「分组名 → 用例 id」两层比对，存活项原地更新文本，避免重建。
        整个过程用 setUpdatesEnabled(False) 包裹，抑制中间重绘。
        """
        # 用例列表的所有变更路径（加载/新增/编辑/删除/导入/标准库）
        # 最终都会走到这里，重建 id→用例 索引最省心且不会漏
        self._case_by_id = {c.id: c for c in self._cases}
        groups = {}
        order = []
        for c in self._filtered_cases():
            g = c.group or "未分组"
            if g not in groups:
                groups[g] = []
                order.append(g)
            groups[g].append(c)

        # 标准用例分组按 CANoe 习惯顺序排列，自定义分组保持出现次序排在后面。
        # 不排序时树按用例插入顺序显示，导入/合并后组序会乱。
        # 两套标准库的分组互不重叠（UDS 英文组名 / MCU 中文组名），
        # 合并成一张 rank 表即可；只取 UDS 的会让 MCU 分组被当成自定义组
        # 按出现次序排，插入顺序一变组序就乱。
        try:
            from ...core.models.mcu_standard_cases import GROUP_ORDER as MCU_ORDER
            from ...core.models.uds_standard_cases import GROUP_ORDER as UDS_ORDER
            rank = {g: i for i, g in enumerate(UDS_ORDER)}
            base = len(rank)
            for i, g in enumerate(MCU_ORDER):
                rank.setdefault(g, base + i)
            std = [g for g in order if g in rank]
            std.sort(key=lambda g: rank[g])
            custom = [g for g in order if g not in rank]
            order = std + custom
        except Exception:
            pass

        self._tree.setUpdatesEnabled(False)
        try:
            self._sync_tree_groups(groups, order)
        finally:
            self._tree.setUpdatesEnabled(True)

        # 树结构已变化：组序号可能重排，清空汇总缓存强制重算
        self._summary_cache.clear()
        self._refresh_group_summary()

        # 过滤下拉选项
        for combo, key in ((self._group_filter, "group"),
                           (self._project_filter, "project")):
            cur = combo.currentText()
            vals = sorted({getattr(c, key) for c in self._cases if getattr(c, key)})
            combo.blockSignals(True)
            combo.clear()
            combo.addItem("全部")
            combo.addItems(vals)
            combo.setCurrentText(cur if cur in vals + ["全部"] else "全部")
            combo.blockSignals(False)
        self._refresh_progress()

    def _sync_tree_groups(self, groups: dict, order: list):
        """把树的分组结构同步到 groups/order（原地更新）"""
        # 现有顶层分组名 → item
        existing_tops = {}
        for i in range(self._tree.topLevelItemCount()):
            top = self._tree.topLevelItem(i)
            existing_tops[top.text(0)] = top

        # 1) 删除多余分组（不在本次 order 里）
        for gname, top in list(existing_tops.items()):
            if gname not in groups:
                idx = self._tree.indexOfTopLevelItem(top)
                if idx >= 0:
                    self._tree.takeTopLevelItem(idx)
                existing_tops.pop(gname, None)

        new_item_by_id = {}
        # 2) 按 order 顺序处理每组
        for target_idx, gname in enumerate(order):
            cases = groups[gname]
            top = existing_tops.get(gname)
            if top is None:
                top = QTreeWidgetItem([gname, "", ""])
                top.setFlags(Qt.ItemIsEnabled)
                self._tree.insertTopLevelItem(target_idx, top)
                existing_tops[gname] = top
            else:
                # 分组顺序变化时移动到正确位置
                cur_idx = self._tree.indexOfTopLevelItem(top)
                if cur_idx != target_idx:
                    top = self._tree.takeTopLevelItem(cur_idx)
                    self._tree.insertTopLevelItem(target_idx, top)
                    existing_tops[gname] = top
            # 同步该组下的用例子项
            self._sync_tree_children(top, cases, new_item_by_id)
            # 先入树再展开：未加入视图的 item 上 setExpanded 不生效
            top.setExpanded(True)

        self._item_by_id = new_item_by_id

    def _sync_tree_children(self, top, cases, out_map: dict):
        """同步单个分组下的用例子项（原地更新文本，增删差集）"""
        # 现有子项：用例 id → item
        existing = {}
        for i in range(top.childCount()):
            child = top.child(i)
            cid = child.data(0, Qt.UserRole)
            if cid:
                existing[cid] = child

        wanted_ids = set()
        for target_idx, c in enumerate(cases):
            wanted_ids.add(c.id)
            item = existing.get(c.id)
            if item is None:
                item = QTreeWidgetItem([c.name, c.request, ""])
                item.setData(0, Qt.UserRole, c.id)
                top.insertChild(target_idx, item)
            else:
                # 原地更新（只有内容真的变了才 setText，减少重绘）
                if item.text(0) != c.name:
                    item.setText(0, c.name)
                if item.text(1) != c.request:
                    item.setText(1, c.request)
                cur_idx = top.indexOfChild(item)
                if cur_idx != target_idx:
                    item = top.takeChild(cur_idx)
                    top.insertChild(target_idx, item)
            item.setToolTip(1, f"期望: {c.expect or '不判'}　备注: {c.note}")
            self._apply_item_state(item, self._kind_of(c.id))
            out_map[c.id] = item

        # 删除不在本次结果中的子项
        for cid, item in existing.items():
            if cid not in wanted_ids:
                idx = top.indexOfChild(item)
                if idx >= 0:
                    top.takeChild(idx)

    def _refresh_progress(self):
        # 分子分母必须同口径：total 排除了周期用例，done/ok 也必须排除，
        # 否则周期用例的结果混进分子会出现 done > total 的荒谬进度。
        # 单次遍历同时统计 done 与 ok（原来调两遍 _kind_of，每条用例
        # 两次 startswith + dict 查询，几百条时纯浪费）
        total = 0
        done = 0
        ok = 0
        for c in self._filtered_cases():
            if c.send_mode == MODE_PERIODIC:
                continue
            total += 1
            kind = self._kind_of(c.id)
            if kind != "idle":
                done += 1
            # 手动中止不算通过：与树图标/组汇总同口径
            if kind == "ok":
                ok += 1
        self._progress_label.setText(f"{done}/{total}  通过 {ok}")
        self._progress_bar.setRange(0, max(1, total))
        self._progress_bar.setValue(done)

    # ------------------------------------------------------------- 增量状态更新

    def _kind_of(self, cid: str) -> str:
        """用例当前状态 kind：run > abort > ok/fail > idle。
        集中一处推导，避免树渲染 / 增量更新 / 统计各算一套而口径不一"""
        if cid == self._running_case_id:
            return "run"
        st = self._results.get(cid)
        if st is None:
            return "idle"
        if st[1].startswith(ABORT_PREFIX):
            return "abort"
        return "ok" if st[0] else "fail"

    def _apply_item_state(self, item: QTreeWidgetItem, kind: str):
        """按状态设置用例行第 2 列图标（kind: idle/run/ok/fail/abort）"""
        item.setData(2, Qt.UserRole, kind)
        item.setIcon(2, STATUS_ICONS[kind]())

    def _refresh_group_summary(self):
        """组行显示 通过数/总数 汇总

        执行期每条用例完成都会调一次。保持同步语义（调用后立即可读），
        但缓存上次渲染的文本：值未变化就不 setText，避免执行期无效重绘。
        """
        cache = self._summary_cache
        for i in range(self._tree.topLevelItemCount()):
            top = self._tree.topLevelItem(i)
            total = top.childCount()
            if total == 0:
                text = ""
            else:
                ok = sum(1 for j in range(total)
                         if top.child(j).data(2, Qt.UserRole) == "ok")
                text = f"{ok}/{total}"
            if cache.get(i) != text:
                cache[i] = text
                top.setText(2, text)

    def _update_case_item(self, cid: str):
        """执行期间增量更新单个用例行状态（不重建整树）"""
        item = self._item_by_id.get(cid)
        if item is None:
            return
        kind = self._kind_of(cid)
        self._apply_item_state(item, kind)
        # run 状态不改变「通过数/总数」，跳过全树遍历。执行期每条用例
        # 会走两次（started 的 run、finished 的 ok/fail），省掉一半
        if kind != "run":
            self._refresh_group_summary()

    # ------------------------------------------------------------- 交互

    def _selected_case(self) -> DiagCase:
        item = self._tree.currentItem()
        if item is None or item.parent() is None:
            return None
        cid = item.data(0, Qt.UserRole)
        return self._case_by_id.get(cid)

    def _on_tree_select(self):
        c = self._selected_case()
        if c is None:
            self._detail_label.setText("（未选中用例）")
            return
        st = self._results.get(c.id)
        if st is None:
            st_txt = "未测试"
        elif st[1].startswith(ABORT_PREFIX):
            st_txt = "⏹ 已中止"
        elif st[0]:
            st_txt = "✔ 通过"
        else:
            st_txt = "✘ 失败"
        mode_txt = {"once": "单次", "interval": "间隔发送",
                    "periodic": "周期保活"}[c.send_mode]
        extra = (f"　流控: {c.flow_control}" if c.flow_control else "")
        rx = f"<br>响应: <code>{st[1]}</code>" if st else ""
        self._detail_label.setText(
            f"<b>{c.group} / {c.name}</b>（{st_txt}）<br>"
            f"请求: <code>{c.request or '—'}</code>　"
            f"期望: <code>{c.expect or '不判'}</code><br>"
            f"模式: {mode_txt}　超时: {c.timeout}s{extra}　项目: {c.project or '—'}"
            f"<br>备注: {c.note or '—'}{rx}")

    def _on_tree_menu(self, pos):
        # 右键的行不一定是当前选中行：先把命中的用例行设为当前项，
        # 否则会去编辑/删除上一次选中的用例。点在分组行上则保持原选中。
        item = self._tree.itemAt(pos)
        if item is not None and item.parent() is not None:
            self._tree.setCurrentItem(item)
        c = self._selected_case()
        if c is None:
            return
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        act_run = menu.addAction("执行")
        act_edit = menu.addAction("编辑")
        act_del = menu.addAction("删除")
        action = menu.exec(self._tree.viewport().mapToGlobal(pos))
        if action == act_run:
            self._start([c])
        elif action == act_edit:
            self._on_edit_case(c)
        elif action == act_del:
            self._on_delete_case(c)

    # ---- 执行 ----

    def _transport_open(self) -> bool:
        """当前传输是否已就绪（诊断串口 / CAN）"""
        if self._is_can_mode:
            return self._can.is_open()
        return self._diag_serial is not None and self._diag_serial.is_open()

    def _disconnected_hint(self) -> str:
        if self._is_can_mode:
            return "[提示] CAN 未连接，请先在上方选择设备并点击连接"
        return "[提示] 诊断串口未连接，请在上方选择端口并点击「连接」"

    def _start(self, cases: list):
        if not cases:
            return
        if not self._transport_open():
            self.append_output(self._disconnected_hint())
            return
        if self._test_svc.is_running():
            self.append_output("[提示] 已有诊断测试在执行")
            return
        # 执行前清结果，排除周期用例单独跑
        run_cases = cases
        self._last_run_ids = {c.id for c in run_cases}
        # 只保留「不在本次运行集合内」的结果，再顺手清掉已删除用例的
        # 孤儿结果：用例被删除后其 id 永远不会再出现在 _filtered_cases()
        # 里，若不清理，_results 会随「导入新用例→删除」循环无限增长
        existing_ids = {c.id for c in self._cases}
        self._results = {k: v for k, v in self._results.items()
                         if k not in self._last_run_ids and k in existing_ids}
        self._refresh_tree()   # 重置相关用例状态图标
        self._stop_btn.setVisible(True)
        self._run_all_btn.setEnabled(False)
        self._run_sel_btn.setEnabled(False)
        self._update_can_buttons()     # 执行期间禁用断开/连接设置
        self._test_svc.run(run_cases)

    def _on_run_all(self):
        self._start(self._filtered_cases())

    def _on_run_selected(self):
        c = self._selected_case()
        if c:
            self._start([c])

    def _on_stop(self):
        self._test_svc.stop()

    def _on_case_started(self, cid: str):
        self._running_case_id = cid
        self._update_case_item(cid)

    def _on_case_finished(self, cid: str, ok: bool, rx: str):
        self._running_case_id = None
        self._results[cid] = (ok, rx)
        c = self._case_by_id.get(cid)
        name = c.name if c else cid
        colors = self._colors or {}
        ts = datetime.now().strftime("%H:%M:%S")
        kind = self._kind_of(cid)
        if kind == "ok":
            tag, color = "[OK]", sf.status_color(colors, "ok")
        elif kind == "abort":
            tag, color = "[ABORT]", sf.status_color(colors, "warn")
        else:
            tag, color = "[FAIL]", sf.status_color(colors, "fail")
        # name/rx 都是外部内容：name 来自用户编辑的用例，rx 来自 ECU 原始
        # 响应（可能含 & < > 甚至 <img> 这类标签）。appendHtml 会按富文本
        # 解析，不转义的话 ECU 回一串 0x3C3D 就足以让后面的记录全部错乱
        # （被当成 HTML 吞掉），也构成注入面。
        self._console.appendHtml(
            f'<span style="color:{sf.status_color(colors, "disabled")}">[{ts}]</span> '
            f'<span style="color:{color}">{tag} {html.escape(name)}'
            f'　→　{html.escape(str(rx))}</span>')
        self._update_case_item(cid)
        # 只有详情面板正展示这条用例时才需要重绘：批量执行几百条时，
        # 每完成一条都重设一次 HTML 纯属白做（Qt 会重新排版富文本）
        cur = self._selected_case()
        if cur is not None and cur.id == cid:
            self._on_tree_select()

    def _on_progress(self, done: int, total: int):
        self._refresh_progress()

    def _on_test_stopped(self):
        """用户中止：给一条明确回执（此前 stopped 信号无人接收，
        点停止后界面无任何提示，看不出是停了还是卡住）"""
        self.append_output("[提示] 已中止诊断测试")

    def _on_test_finished(self):
        self._stop_btn.setVisible(False)
        self._run_all_btn.setEnabled(True)
        self._run_sel_btn.setEnabled(True)
        self._running_case_id = None
        self._update_can_buttons()     # 执行结束恢复断开/连接设置
        self._refresh_group_summary()
        self._refresh_progress()
        # 汇总提示：按「当前用例列表」逐项推导，不要用 len(_results) 相减。
        # _results 里可能存在孤儿 key（用例已删但结果残留），
        # 相减会把 fail 算成负数或虚高。以 _cases 为唯一基线。
        ok = abort = fail = 0
        for c in self._cases:
            kind = self._kind_of(c.id)
            if kind == "ok":
                ok += 1
            elif kind == "abort":
                abort += 1
            elif kind == "fail":
                fail += 1
        neutral = (self._colors or {}).get("hint_fg", "#90A4AE")
        color = "#43A047" if fail == 0 and ok > 0 else ("#C62828" if fail else neutral)
        abort_txt = f"，中止 {abort}" if abort else ""
# 本次执行范围内没有期望响应的用例数：这类用例发出去即算通过，
        # 不体现任何判定能力。不提示的话，「全部执行」报告全是 PASS
        # 会让人误以为所有用例都验证通过了（实际有若干条根本没做校验）
        no_expect = sum(
            1 for c in self._cases
            if not c.expect and c.id in self._last_run_ids)
        no_expect_txt = (f"，其中 {no_expect} 条未设期望（只发不判）"
                         if no_expect else "")
        self._console.appendHtml(
            f'<span style="color:{color};font-weight:600">'
            f'—— 测试结束：通过 {ok}，失败 {fail}{abort_txt}{no_expect_txt} ——</span>')

    # ---- 快捷发送 ----

    def _on_hex_send(self):
        text = normalize_hex(self._hex_input.text())
        if not text:
            return
        if is_placeholder_hex(text):
            self.append_output("[提示] 含占位符，请填实际 HEX 值")
            return
        if not self._transport_open():
            self.append_output(
                "[提示] CAN 未连接" if self._is_can_mode
                else "[提示] 诊断串口未连接")
            return
        if self._is_can_mode:
            # CAN 侧 send 是异步入队，耗时极短，可在 UI 线程直接调用
            self._can.send(text, hex_mode=True, append_newline=False)
        else:
            self._diag_serial.send_async(
                text, hex_mode=True, append_newline=False)
        # 历史
        if self._hex_history.findText(text) < 0:
            self._hex_history.insertItem(0, text)

    def _on_history_pick(self, idx: int):
        self._hex_input.setText(self._hex_history.itemText(idx))

    def _on_send_done(self, text: str):
        acc = (self._colors or {}).get("accent_pressed", "#1565C0")
        self._console.appendHtml(
            f'<span style="color:{acc}">TX: {html.escape(str(text))}</span>')

    def _on_diag_rx_text(self, text: str):
        """诊断串口收到的文本（主线程）。

        「接收」未勾选时不显示：MCU 诊断口会主动周期推送
        [DtcFault]/[SYSTEM] 等状态日志，与 UDS 收发无关，默认关闭
        才符合「诊断页只看自己的收发」。
        """
        if not self._rx_show_chk.isChecked():
            return
        if self._rx_hex_chk.isChecked():
            return   # HEX 模式由 _on_diag_rx_bytes 处理，避免双重打印
        if text:
            self.append_output("RX: " + text)

    def _on_diag_rx_bytes(self, data: bytes):
        """诊断串口原始字节（HEX 模式）。未经行切分，能看到真实响应帧"""
        if not self._rx_show_chk.isChecked():
            return
        if not self._rx_hex_chk.isChecked() or not data:
            return
        self.append_output("RX: " + data.hex(" ").upper())

    def _on_rx_show_toggled(self, on: bool):
        """「接收」开关：控制是否把串口收到的内容打到控制台

        HEX 子选项只在接收打开时可用——否则勾了 HEX 却看不到任何东西，
        用户会以为功能坏了。关闭接收时一并关闭 HEX 并释放 rx_bytes。
        """
        self._rx_hex_chk.setEnabled(on)
        if not on and self._rx_hex_chk.isChecked():
            self._rx_hex_chk.setChecked(False)   # 触发 _on_rx_hex_toggled 释放

    def _on_rx_hex_toggled(self, on: bool):
        """HEX 显示开关：向服务端申请/释放 rx_bytes 直通通道

        rx_bytes 是高频信号（每轮 read 一次），无订阅方时服务端根本不
        发射。仅在「接收 + HEX」同时打开时才订阅，平时保持零开销——
        MCU 诊断口的日志流很密，未订阅时连信号构造都省掉。
        """
        svc = self._diag_serial
        if svc is None or not hasattr(svc, "request_raw_bytes"):
            return
        want = bool(on and self._rx_show_chk.isChecked())
        requested = getattr(self, "_diag_raw_requested", False)
        if want and not requested:
            svc.request_raw_bytes()
            self._diag_raw_requested = True
        elif not want and requested:
            with contextlib.suppress(Exception):
                svc.release_raw_bytes()
            self._diag_raw_requested = False

    # ---- 用例 CRUD ----

    def _on_add_case(self):
        result = DiagCaseEditDialog.show_dialog(self, None)
        if result:
            self._cases.append(result)
            self._save_cases()
            self._refresh_tree()

    def _on_edit_case(self, case: DiagCase):
        result = DiagCaseEditDialog.show_dialog(self, case)
        if result:
            for i, c in enumerate(self._cases):
                if c.id == case.id:
                    self._cases[i] = result
                    break
            self._save_cases()
            self._results.pop(case.id, None)
            self._refresh_tree()

    def _on_delete_case(self, case: DiagCase):
        # 用顶层窗口作 parent：本面板嵌在 QStackedWidget 中，
        # 直接以面板作 parent 会让弹窗不能正确模态居中于主窗口
        if ui_helpers.ask_confirm(self, "删除用例",
                                  f"确定删除「{case.name}」？", yes_text="删除"):
            self._cases = [c for c in self._cases if c.id != case.id]
            self._results.pop(case.id, None)
            self._save_cases()
            self._refresh_tree()

    # ---- 导入/导出 ----

    def _clear_btn_menu(self):
        """清空按钮下拉菜单：清 TX/RX 记录 / 清全部用例"""
        from PySide6.QtWidgets import QMenu
        menu = QMenu(self)
        menu.setStyleSheet(sf.menu_style())
        act_log = menu.addAction("清空 TX/RX 记录")
        act_cases = menu.addAction("清空全部用例")
        act = menu.exec(self._clear_btn.mapToGlobal(self._clear_btn.rect().bottomLeft()))
        if act is act_log:
            self._console.clear()
        elif act is act_cases:
            self._clear_all_cases()

    def _clear_all_cases(self):
        """清空全部用例（带确认；测试运行中禁止）"""
        if not self._cases:
            ui_helpers.show_info(self, "提示", "当前没有用例")
            return
        if self._test_svc.is_running():
            ui_helpers.show_warning(self, "提示", "诊断测试执行中，请先停止")
            return
        if ui_helpers.ask_confirm(
                self, "确认清空",
                f"将删除全部 {len(self._cases)} 条用例及测试结果，不可恢复，继续？",
                yes_text="清空"):
            self._cases.clear()
            self._results.clear()
            self._save_cases()
            self._refresh_tree()

    def _on_import(self):
        if self._import_running:
            ui_helpers.show_info(self, "导入中", "已有导入任务在执行，请稍候")
            return
        # 测试执行期间禁止导入：追加/覆盖都会改动 _cases，覆盖分支还会
        # 清空 _results，正在跑的用例结果会被抹掉、树上的状态图标错乱
        if self._test_svc.is_running():
            self.append_output("[提示] 诊断测试执行中，暂不能导入用例，请先停止")
            return
        path, _ = QFileDialog.getOpenFileName(
            self.window(), "选择 PTS Excel", "", "Excel (*.xlsx *.xlsm)")
        if not path:
            return
        # 大文件解析（openpyxl）可能耗时数秒：放后台线程，避免卡死主线程
        self._import_running = True
        self._import_btn.setEnabled(False)
        self._import_btn.setText("导入中…")
        self._import_worker = ExcelImportWorker(path, self)
        self._import_worker.done.connect(self._on_import_done)
        self._import_worker.failed.connect(self._on_import_failed)
        self._import_worker.start()

    def _on_import_failed(self, msg: str):
        self._import_running = False
        self._import_btn.setEnabled(True)
        self._import_btn.setText("导入 Excel")
        ui_helpers.show_warning(self, "导入失败", msg)

    def _on_import_done(self, cases: list, skipped: list):
        """导入线程完成（主线程执行）：先给预览，再写入用例列表"""
        self._import_running = False
        self._import_btn.setEnabled(True)
        self._import_btn.setText("导入 Excel")
        skipped_n = len(skipped or [])
        detail = self._format_skip_details(skipped or [])
        if not cases:
            msg = (f"未识别到有效用例（跳过 {skipped_n} 行）。\n"
                   "请确认表格包含「执行工序/诊断指令应用层/肯定响应应用层」等列")
            if detail:
                msg += "\n\n跳过明细：\n" + detail
            ui_helpers.show_warning(self, "导入失败", msg)
            return
        dlg = ImportPreviewDialog(cases, skipped or [], len(self._cases),
                                   self.window())
        dlg.exec()
        action = dlg.action
        if action == "append":
            self._cases.extend(cases)
        elif action == "replace":
            self._cases.clear()
            self._results.clear()
            self._cases.extend(cases)
        else:
            return
        self._dedupe_case_ids()
        self._save_cases()
        self._refresh_tree()
        if skipped_n:
            self.append_output(
                f"[信息] 导入 {len(cases)} 条用例，跳过 {skipped_n} 行"
                + (f"（{detail.splitlines()[0]}）" if detail else ""))

    @staticmethod
    def _format_skip_details(skipped: list) -> str:
        """跳过明细 → 可读文本（实现见 diag_report）"""
        return diag_report.format_skip_details(skipped)

    def _dedupe_case_ids(self):
        """保证用例 id 唯一，并把 _results 里的旧 id 一并迁移。

        id 是 _results / _item_by_id 的键。重复 id 除了让结果互相覆盖，
        重新分配 id 后若不同步迁移，旧 id 对应的结果会变成孤儿 key：
        它仍被计入完成数，却永远找不到对应用例行——表现为进度条
        「完成数」虚高、失败数被算成负数。
        """
        seen = set()
        remap = {}
        for c in self._cases:
            old = c.id
            if not old or old in seen:
                c.id = uuid.uuid4().hex[:8]
            seen.add(c.id)
            if old and old != c.id:
                remap[old] = c.id
        if remap:
            for old, new in remap.items():
                if old in self._results:
                    self._results[new] = self._results.pop(old)
                if old in self._item_by_id:
                    self._item_by_id.pop(old, None)

    def _on_load_standard(self):
        """加载内置标准用例库（按当前协议选择：MCU 私有 / UDS）

        两套用例语义不同（MCU 用应用层指令+结果码，UDS 用 SID 前缀），
        混在一起执行必然有一半失败，所以按协议分开加载。
        """
        if self._test_svc.protocol() == PROTO_MCU:
            from ...core.models.mcu_standard_cases import mcu_standard_cases
            std = mcu_standard_cases()
            lib_name = "MCU 私有协议"
        else:
            from ...core.models.uds_standard_cases import standard_cases
            std = standard_cases()
            lib_name = "标准 UDS"
        existing = {(c.group, c.request) for c in self._cases}
        added = [c for c in std if (c.group, c.request) not in existing]
        if not added:
            ui_helpers.show_info(
                self, "标准用例",
                f"内置{lib_name}用例（共 {len(std)} 条）已全部存在，"
                f"无需重复加载。")
            return

        box = QMessageBox(self.window())
        box.setIcon(QMessageBox.Question)
        box.setWindowTitle("加载标准用例")
        box.setText(f"内置{lib_name}用例共 {len(std)} 条，其中 {len(added)} 条"
                    f"为新增（{len(std) - len(added)} 条已存在）。\n\n"
                    f"当前已有 {len(self._cases)} 条用例，如何加载？")
        btn_append = box.addButton("追加", QMessageBox.AcceptRole)
        btn_replace = box.addButton("仅保留标准用例", QMessageBox.DestructiveRole)
        box.addButton("取消", QMessageBox.RejectRole)
        box.exec()
        if box.clickedButton() is btn_append:
            self._cases.extend(added)
        elif box.clickedButton() is btn_replace:
            self._cases = list(std)
            self._results.clear()
        else:
            return
        self._save_cases()
        self._refresh_tree()

    def _on_export(self):
        path, _ = QFileDialog.getSaveFileName(
            self.window(), "导出诊断报告", f"diag_report_{datetime.now():%Y%m%d_%H%M%S}.csv",
            "CSV (*.csv)")
        if not path:
            return
        try:
            diag_report.write_report_csv(
                path, self._cases, self._results,
                abort_prefix=ABORT_PREFIX,
                mode_interval=MODE_INTERVAL, mode_periodic=MODE_PERIODIC,
                mode_labels={MODE_ONCE: "单次", MODE_INTERVAL: "间隔",
                             MODE_PERIODIC: "周期"})
            self.append_output(f"[信息] 报告已导出: {path}")
        except Exception as e:
            # 记日志留全栈，界面只给用户能理解的摘要；原始异常串（含
            # 路径/内部类名）对用户无意义，还会暴露实现细节
            logger.exception("导出 CSV 失败")
            ui_helpers.show_error(self, "导出失败",
                                  f"无法写入 CSV 文件：{type(e).__name__}")

    # ------------------------------------------------------------- 其它

    def append_output(self, text: str):
        self._console.appendPlainText(str(text))

    def on_serial_state_changed(self):
        """刷新连接状态标签（主题切换后重绘也走这里）。

        串口诊断用自己的自建连接，不再受串口助手页连接状态影响：
        本轮已解除 controller 侧对串口助手 connected/disconnected 的联动，
        本方法保留为「按当前实际连接状态重绘标签」的幂等入口。
        """
        if self._is_can_mode:
            return   # CAN 模式状态由 CAN 自己的信号维护
        self._update_diag_serial_buttons()

    def shutdown(self):
        # 导入线程收尾：
        # 断开信号是为了避免面板销毁后 done/failed 仍投递到已析构的对象；
        # 但断开后 _import_running 就永远停在 True，若面板未销毁（例如页面
        # 重新激活）会再也点不了导入。因此这里主动复位标记。
        worker = self._import_worker
        if worker is not None:
            try:
                worker.done.disconnect()
                worker.failed.disconnect()
            except (TypeError, RuntimeError):
                pass
            if worker.isRunning():
                # 等不到就放它自己跑完：daemon 线程随进程退出，不会挂死
                if not worker.wait(3000):
                    self.append_output(
                        "[提示] Excel 解析仍在后台进行，未等其结束即退出该页")
            self._import_worker = None
        self._import_running = False
        if self._is_can_mode and self._can is not None:
            try:
                self._can.close()
            except Exception:
                pass
        # 诊断串口是自建实例，必须显式关闭：否则退出后串口句柄残留，
        # 下次启动应用会因端口被占用而连不上（Windows 独占打开）
        if self._diag_serial is not None:
            try:
                self._diag_serial.shutdown()
            except Exception:
                logger.exception("诊断串口清理异常")
        self._test_svc.shutdown()

    # ------------------------------------------------------------- 主题

    def apply_colors(self, colors: dict):
        self._colors = colors
        bg = colors.get("background", "#F5F8FC")

        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        self.setPalette(pal)

        # ---- 按钮：统一样式工厂 ----
        self._run_all_btn.setStyleSheet(sf.primary_button(colors))
        self._run_one_btn.setStyleSheet(sf.primary_button(colors))
        self._stop_btn.setStyleSheet(sf.stop_button())
        for b in (self._run_sel_btn, self._import_btn, self._add_btn,
                  self._export_btn, self._hex_send_btn, self._clear_btn,
                  self._rx_show_chk, self._rx_hex_chk):
            b.setStyleSheet(sf.secondary_button(colors))

        # ---- 按钮：图标 ----
        # primary 按钮为 accent 底+白字，图标须白色：默认蓝色图标在
        # 静谧蓝等蓝色 accent 主题下与底色同色，悬浮（底色变浅）时才可见
        white = QColor("#FFFFFF")
        self._run_all_btn.setIcon(IconLib.play(white))
        self._run_one_btn.setIcon(IconLib.play(white))
        self._stop_btn.setIcon(IconLib.stop())
        self._import_btn.setIcon(IconLib.import_())
        self._export_btn.setIcon(IconLib.export())
        self._add_btn.setIcon(IconLib.plus())
        self._clear_btn.setIcon(IconLib.clear())

        # ---- 数据展示控件 ----
        self._tree.setStyleSheet(sf.tree(colors))
        self._console.setStyleSheet(sf.console(colors))
        self._progress_bar.setStyleSheet(sf.progress_bar(colors))
        send_card = self.findChild(QFrame, "diagSendCard")
        if send_card:
            send_card.setStyleSheet(sf.card(colors, "diagSendCard"))
        self._hex_input.setStyleSheet(sf.line_edit(colors))
        sf.apply_placeholder_color(self._hex_input, colors)
        self._group_filter.setStyleSheet(sf.combo_box(colors))
        self._project_filter.setStyleSheet(sf.combo_box(colors))
        self._hex_history.setStyleSheet(sf.combo_box(colors))
        self._periodic_check.setStyleSheet(sf.check_box(colors))
        # 用例详情 GroupBox
        gb = self._detail_label.parentWidget()
        if isinstance(gb, QGroupBox):
            gb.setStyleSheet(sf.group_box(colors))
        # 进度文本标签（初始硬编码色，需随主题刷新）
        acc = colors.get("accent_pressed", "#1565C0")
        self._progress_label.setStyleSheet(f"font-size:{sf.FONT_BODY}px;color:{acc};")
        # 状态列图标随主题重新着色（浅色/深色语义色不同）
        # 用例量大时逐项 setIcon 会明显卡顿：用 setUpdatesEnabled 抑制中间重绘
        if self._item_by_id:
            self._tree.setUpdatesEnabled(False)
            try:
                for item in self._item_by_id.values():
                    kind = item.data(2, Qt.UserRole)
                    if kind in STATUS_ICONS:
                        item.setIcon(2, STATUS_ICONS[kind](
                            QColor(sf.status_color(colors, kind))))
            finally:
                self._tree.setUpdatesEnabled(True)
        # 快捷发送提示 + 用例详情空状态文字随主题（深色下 #90A4AE 不可见）
        self._send_hint_label.setStyleSheet(sf.hint_label_style(colors))
        if self._detail_label.text().startswith("（"):
            self._detail_label.setStyleSheet(
                f"font-size:{sf.FONT_HINT}px;color:{colors.get('panel_fg', '#37474F')};")

        # ---- CAN 配置行（仅 CAN 模式存在）----
        if self._is_can_mode:
            for btn in (self._cfg_btn, self._can_disconnect_btn):
                btn.setStyleSheet(sf.secondary_button(colors))
            self._can_connect_btn.setStyleSheet(sf.primary_button(colors))
            self._can_connect_btn.setIcon(IconLib.play(QColor("#FFFFFF")))
            self._can_disconnect_btn.setIcon(IconLib.stop())
            self._can_summary.setStyleSheet(
                f"font-size:{sf.FONT_HINT}px;"
                f"color:{sf.hint_text(colors)};")

        self.on_serial_state_changed()
