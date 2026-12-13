"""Monkey 测试页面"""
import os
import re
from datetime import datetime

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QIntValidator, QPalette
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from app.presentation.views.module_select_dialog import ModuleSelectDialog
from app.presentation.widgets.styled_combo_box import StyledComboBox

from ..widgets import style_factory as sf
from ..widgets import ui_helpers
from ..widgets.base_panel import BasePanel
from ..widgets.ui_helpers import open_in_explorer, reveal_in_explorer


class MonkeyPanel(BasePanel):
    """Monkey 测试页面：应用识别、多选、配置、执行、报告导出"""

    def __init__(self, monkey_service, config_service=None, parent=None):
        super().__init__(parent)
        self._svc = monkey_service
        self._config = config_service or monkey_service._config
        self._colors: dict[str, str] = {}
        self._all_packages = []  # [(name, type)]
        self._selected_packages = []  # 弹窗确定的测试模块包名
        # 扫描进行中标志：_on_failed 据此判断失败来源是否为扫描。
        # 不可用 scan_btn.isEnabled() 推断——测试运行中扫描按钮同样被禁用，
        # 运行中任何 failed 信号（单包失败/秒退/断连）都会被误判为"扫描失败"
        self._scanning = False
        self._init_ui()
        self._connect_signals()
        self._load_defaults()

    def _init_ui(self):
        """面板骨架：顶栏 / 进度行 / 中部（左列表+右配置）/ 底部摘要

        各段由独立 _build_* 方法构建，改一段不影响其余。
        """
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)
        layout.setSpacing(8)  # sf.PANEL_SPACING 基准

        layout.addLayout(self._build_top_row())
        layout.addLayout(self._build_progress_row())
        layout.addLayout(self._build_mid_row(), 1)
        layout.addWidget(self._build_result_label())

    def _build_result_label(self) -> QLabel:
        """底部结果摘要（长文本换行，颜色由 apply_colors 刷新）"""
        self._result_label = QLabel("")
        self._result_label.setStyleSheet(sf.body_label_style())
        self._result_label.setWordWrap(True)
        return self._result_label

    def _build_top_row(self) -> QHBoxLayout:
        """顶部工具行：扫描 / 开始 / 停止 / 快速启动"""
        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        self._scan_btn = QPushButton("扫描应用")
        self._scan_btn.setFixedHeight(sf.BTN_H)
        self._scan_btn.setCursor(Qt.PointingHandCursor)
        self._scan_btn.clicked.connect(self._on_scan)
        top_row.addWidget(self._scan_btn)

        self._scan_status = QLabel("未扫描")
        self._scan_status.setStyleSheet(sf.body_label_style())  # 颜色由 apply_colors 刷新
        self._scan_status.setMinimumWidth(120)  # 预留扫描结果文本显示空间
        top_row.addWidget(self._scan_status)

        top_row.addStretch()

        self._start_btn = QPushButton("开始测试")
        self._start_btn.setFixedHeight(sf.BTN_H)
        self._start_btn.setFixedWidth(110)
        self._start_btn.setCursor(Qt.PointingHandCursor)
        self._start_btn.clicked.connect(self._on_start)
        top_row.addWidget(self._start_btn)

        self._stop_btn = QPushButton("停止")
        self._stop_btn.setFixedHeight(sf.BTN_H)
        self._stop_btn.setFixedWidth(90)
        self._stop_btn.setEnabled(False)
        self._stop_btn.setCursor(Qt.PointingHandCursor)
        self._stop_btn.clicked.connect(self._on_stop)
        top_row.addWidget(self._stop_btn)

        # 快速启动：自动选中所有应用，用预设参数直接开跑
        self._quick_start_btn = QPushButton("快速启动")
        self._quick_start_btn.setFixedHeight(sf.BTN_H)
        self._quick_start_btn.setFixedWidth(100)
        self._quick_start_btn.setCursor(Qt.PointingHandCursor)
        self._quick_start_btn.setToolTip("自动选中全部应用，测试深度5000/总时长24h/事件间隔800ms/种子1000，一键开跑")
        self._quick_start_btn.clicked.connect(self._on_quick_start)
        top_row.addWidget(self._quick_start_btn)
        return top_row

    def _build_progress_row(self) -> QHBoxLayout:
        """进度文字 + 计时器"""
        prog_row = QHBoxLayout()
        self._progress_label = QLabel("就绪")
        self._progress_label.setStyleSheet(sf.body_label_style())  # 颜色由 apply_colors 统一设置
        prog_row.addWidget(self._progress_label)
        prog_row.addStretch()
        self._timer_label = QLabel("00:00 / 00:00")
        self._timer_label.setStyleSheet(f"font-size:{sf.FONT_TITLE}px; font-weight:bold;")
        prog_row.addWidget(self._timer_label)
        return prog_row

    def _build_mid_row(self) -> QHBoxLayout:
        """中部左右分栏：左=模块选择+运行日志，右=测试配置卡片"""
        mid_row = QHBoxLayout()
        mid_row.setSpacing(12)
        mid_row.addLayout(self._build_left_column(), 3)
        mid_row.addWidget(self._build_right_config_card(), 2)
        return mid_row

    def _build_left_column(self) -> QVBoxLayout:
        """左列：选择测试模块按钮 + 日志窗口"""
        left_box = QVBoxLayout()
        left_box.setSpacing(6)

        sel_row = QHBoxLayout()
        sel_row.setSpacing(8)
        self._select_modules_btn = QPushButton("选择测试模块")
        self._select_modules_btn.setFixedHeight(sf.BTN_H)
        self._select_modules_btn.setCursor(Qt.PointingHandCursor)
        self._select_modules_btn.clicked.connect(self._on_select_modules)
        sel_row.addWidget(self._select_modules_btn)

        self._selected_label = QLabel("未选择模块")
        self._selected_label.setStyleSheet(sf.body_label_style(sf.FONT_HINT))  # 颜色由 apply_colors 刷新
        sel_row.addWidget(self._selected_label, 1)
        left_box.addLayout(sel_row)

        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setPlaceholderText("Monkey 运行日志将在此显示...")
        # 限制最大行数，防止长时运行（如15天）日志无限累积导致内存溢出
        self._log_view.setMaximumBlockCount(2000)
        left_box.addWidget(self._log_view, 1)
        return left_box

    def _build_right_config_card(self) -> QFrame:
        """右列：测试配置卡片（事件数/时长/模式/间隔/种子/取证窗口/目录）"""
        right_frame = QFrame()
        right_frame.setObjectName("cfgCard")
        right_layout = QVBoxLayout(right_frame)
        right_layout.setContentsMargins(12, 10, 12, 10)  # sf.CARD_MARGIN 基准
        right_layout.setSpacing(10)

        cfg_title = QLabel("测试配置")
        cfg_title.setStyleSheet(sf.section_title(self._colors))
        right_layout.addWidget(cfg_title)

        # 事件数
        ev_row = QHBoxLayout()
        ev_label = QLabel("测试深度(事件数):")
        ev_label.setMinimumWidth(110)
        ev_row.addWidget(ev_label)
        self._events_combo = StyledComboBox()
        self._events_combo.addItems(["500", "1000", "2000", "5000", "10000"])
        self._events_combo.setEditable(True)
        # 可编辑时加输入校验：仅允许 1-1000万 的整数（服务层仍有上限校验兜底）
        self._events_combo.setValidator(QIntValidator(1, 10_000_000, self))
        ev_row.addWidget(self._events_combo, 1)
        right_layout.addLayout(ev_row)

        # 时长
        dur_row = QHBoxLayout()
        dur_label = QLabel("总时长:")
        dur_label.setMinimumWidth(110)
        dur_row.addWidget(dur_label)
        self._duration_combo = StyledComboBox()
        self._duration_combo.setEditable(True)
        self._duration_combo.setMinimumWidth(90)
        self._duration_combo.addItems(["1h", "2h", "4h", "8h", "12h", "24h", "48h", "72h"])
        self._duration_combo.setCurrentText("1h")
        dur_row.addWidget(self._duration_combo)
        dur_hint = QLabel("可自定义输入分钟数")
        dur_hint.setObjectName("hintLabel")
        dur_hint.setStyleSheet(sf.hint_label_style(self._colors))  # 颜色由 apply_colors 刷新
        dur_row.addWidget(dur_hint)
        right_layout.addLayout(dur_row)

        # 事件模式：经典盲发 / 界面感知
        mode_row = QHBoxLayout()
        mode_label = QLabel("事件模式:")
        mode_label.setMinimumWidth(110)
        mode_row.addWidget(mode_label)
        self._mode_combo = StyledComboBox()
        self._mode_combo.addItem("经典盲发（随机）", "random")
        self._mode_combo.addItem("界面感知（智能）", "smart")
        self._mode_combo.setMinimumWidth(140)
        mode_row.addWidget(self._mode_combo)
        mode_hint = QLabel("智能模式需 uiautomator2，失败自动回退")
        mode_hint.setObjectName("hintLabel")
        mode_hint.setStyleSheet(sf.hint_label_style(self._colors))
        mode_row.addWidget(mode_hint)
        right_layout.addLayout(mode_row)

        # 事件间隔 throttle
        th_row = QHBoxLayout()
        th_label = QLabel("事件间隔(ms):")
        th_label.setMinimumWidth(110)
        th_row.addWidget(th_label)
        self._throttle_edit = QLineEdit()
        self._throttle_edit.setPlaceholderText("0=不延时，推荐1000")
        self._throttle_edit.setFixedWidth(90)
        th_row.addWidget(self._throttle_edit)
        th_hint = QLabel("固定间隔毫秒")
        th_hint.setObjectName("hintLabel")
        th_hint.setStyleSheet(sf.hint_label_style(self._colors))  # 颜色由 apply_colors 刷新
        th_row.addWidget(th_hint)
        right_layout.addLayout(th_row)

        # 随机种子 seed
        seed_row = QHBoxLayout()
        seed_label = QLabel("随机种子:")
        seed_label.setMinimumWidth(110)
        seed_row.addWidget(seed_label)
        self._seed_edit = QLineEdit()
        self._seed_edit.setPlaceholderText("留空=随机，填数字=可复现")
        self._seed_edit.setFixedWidth(90)
        seed_row.addWidget(self._seed_edit)
        right_layout.addLayout(seed_row)

        # 崩溃取证窗口：崩溃前后各抓多少秒日志
        win_row = QHBoxLayout()
        win_label = QLabel("取证窗口(s):")
        win_label.setMinimumWidth(110)
        win_row.addWidget(win_label)
        self._window_edit = QLineEdit()
        self._window_edit.setPlaceholderText("默认30，崩溃前后各N秒")
        self._window_edit.setFixedWidth(90)
        win_row.addWidget(self._window_edit)
        win_hint = QLabel("崩溃现场日志时间窗")
        win_hint.setObjectName("hintLabel")
        win_hint.setStyleSheet(sf.hint_label_style(self._colors))
        win_row.addWidget(win_hint)
        right_layout.addLayout(win_row)

        # 导出目录
        dir_row = QHBoxLayout()
        dir_label = QLabel("报告目录:")
        dir_label.setMinimumWidth(110)
        dir_row.addWidget(dir_label)
        self._dir_edit = QLineEdit()
        self._dir_edit.setPlaceholderText("留空则 D:/超级ADB/Monkey/")
        dir_row.addWidget(self._dir_edit, 1)
        self._dir_btn = QPushButton("...")
        # 40px：secondary 样式左右 padding 14×2 + 省略号宽度，32px 会裁切
        self._dir_btn.setFixedWidth(40)
        self._dir_btn.setCursor(Qt.PointingHandCursor)
        self._dir_btn.clicked.connect(self._on_browse_dir)
        dir_row.addWidget(self._dir_btn)
        right_layout.addLayout(dir_row)

        # 打开目录按钮
        self._open_dir_btn = QPushButton("打开报告目录")
        self._open_dir_btn.setFixedHeight(28)
        self._open_dir_btn.setCursor(Qt.PointingHandCursor)
        self._open_dir_btn.clicked.connect(self._on_open_dir)
        right_layout.addWidget(self._open_dir_btn)

        right_layout.addStretch()
        return right_frame

    def _connect_signals(self):
        for signal, slot in [
            (self._svc.started, self._on_started),
            (self._svc.tick, self._on_tick),
            (self._svc.progress, self._on_progress),
            (self._svc.package_done, self._on_package_done),
            (self._svc.finished, self._on_finished),
            (self._svc.exported, self._on_exported),
            (self._svc.stopped, self._on_stopped),
            (self._svc.failed, self._on_failed),
            (self._svc.log_output, self._on_log_output),
            (self._svc.packages_ready, self._on_packages_ready),
        ]:
            signal.connect(slot, Qt.UniqueConnection)

    def _load_defaults(self):
        ev = self._config.get_monkey_events()
        idx = self._events_combo.findText(str(ev))
        if idx >= 0:
            self._events_combo.setCurrentIndex(idx)
        else:
            self._events_combo.setEditText(str(ev))
        # 时长：配置存分钟，优先匹配预设 h 档位，否则填自定义分钟
        dur_min = self._config.get_monkey_duration()
        dur_h = dur_min / 60
        if dur_h == int(dur_h) and int(dur_h) >= 1:
            txt = f"{int(dur_h)}h"
            idx = self._duration_combo.findText(txt)
            if idx >= 0:
                self._duration_combo.setCurrentIndex(idx)
            else:
                self._duration_combo.setEditText(txt)
        else:
            self._duration_combo.setEditText(str(dur_min))
        d = self._config.get_monkey_dir()
        if d:
            self._dir_edit.setText(d)
        # throttle 与 seed 回填
        th = self._config.get_monkey_throttle()
        self._throttle_edit.setText(str(th) if th else "")
        sd = self._config.get_monkey_seed()
        self._seed_edit.setText(sd or "")
        self._window_edit.setText(str(self._config.get_monkey_capture_window()))
        mode = self._config.get_monkey_mode()
        idx = self._mode_combo.findData(mode)
        self._mode_combo.setCurrentIndex(idx if idx >= 0 else 0)

    # ---- 操作 ----
    def _on_scan(self):
        """触发异步扫描应用列表（不阻塞UI）"""
        if not self._scan_btn.isEnabled():
            # 上一次扫描仍在进行中（快速启动/选模块等入口也会触发扫描），
            # 防止并发扫描线程与重复 packages_ready 回调
            return
        self._scan_btn.setEnabled(False)
        self._scanning = True
        self._scan_status.setText("扫描中...")
        self._svc.fetch_packages_async()

    def _on_packages_ready(self, pkgs):
        """异步扫描完成回调"""
        self._scanning = False
        self._all_packages = pkgs
        # 测试运行中不解禁扫描按钮（启动时已按运行态禁用各输入控件，
        # 此处恢复要对照 is_running，否则运行中被解禁可触发并发扫描）
        self._scan_btn.setEnabled(not self._svc.is_running())
        self._scan_status.setText(f"共 {len(pkgs)} 个应用")
        # 快速启动等待扫描完成后自动触发
        if getattr(self, '_quick_start_pending', False):
            self._quick_start_pending = False
            self._quick_start_btn.setEnabled(True)
            if pkgs:
                self._on_quick_start()
            else:
                self._result_label.setText("未扫描到应用，无法快速启动")
        # 模块选择等待扫描完成后自动重开弹窗（与快速启动对称，
        # 用户点"选择测试模块"触发的扫描不再需要手动重按）
        if getattr(self, '_select_modules_pending', False):
            self._select_modules_pending = False
            if pkgs:
                self._on_select_modules()
            else:
                self._result_label.setText("未扫描到应用，无法选择模块")

    def _on_select_modules(self):
        """打开测试模块选择弹窗；若未扫描则先触发扫描，完成后自动重开"""
        if not self._all_packages:
            # 扫描已在进行中：标记等待，完成回调自动重开弹窗，不重复触发扫描
            if self._scanning:
                self._select_modules_pending = True
                self._result_label.setText("正在扫描应用列表，完成后将自动打开选择窗口...")
                return
            # 测试运行中扫描按钮被禁用且无扫描在途：_on_scan 会静默早退，
            # 设 pending 只会残留成 stale 标志，直接提示用户
            if not self._scan_btn.isEnabled():
                self._result_label.setText("测试进行中，请停止后再选择测试模块")
                return
            self._select_modules_pending = True
            self._result_label.setText("正在扫描应用列表，完成后将自动打开选择窗口...")
            self._on_scan()
            return
        selected = ModuleSelectDialog.show_dialog(self, self._all_packages, self._selected_packages)
        if selected is not None:
            self._selected_packages = selected
            self._selected_label.setText(f"已选 {len(selected)} 个模块")

    def _on_log_output(self, text):
        ts = datetime.now().strftime("%H:%M:%S")
        # 批量信号可能含多行，按行加时间戳，合并为一次追加减少 UI 更新开销
        lines = text.split("\n")
        formatted = "\n".join(f"[{ts}] {ln}" for ln in lines if ln)
        if formatted:
            # 仅当用户已在底部附近时才跟随滚动：翻阅历史日志时不被拽回底部，
            # 同时避免每次追加都触发全文重排+滚动
            sb = self._log_view.verticalScrollBar()
            at_bottom = sb.value() >= sb.maximum() - sb.singleStep() * 2
            self._log_view.appendPlainText(formatted)
            if at_bottom:
                sb.setValue(sb.maximum())

    def _on_browse_dir(self):
        path = QFileDialog.getExistingDirectory(self, "选择报告保存目录", os.path.expanduser("~"))
        if path:
            self._dir_edit.setText(path)

    def _on_quick_start(self):
        """快速启动：自动选中全部应用，用预设参数直接开跑
        若尚未扫描则先触发扫描，完成后再自动启动"""
        # 测试运行中直接拒绝
        if self._svc.is_running():
            return
        # 尚未扫描：先扫描，完成后由 _on_packages_ready 自动启动
        if not self._all_packages:
            self._quick_start_btn.setEnabled(False)
            self._quick_start_pending = True
            self._result_label.setText("正在扫描应用列表，完成后将自动快速启动...")
            self._on_scan()
            return
        # 选中全部应用
        self._selected_packages = [pkg for pkg, _ in self._all_packages]
        self._selected_label.setText(f"快速启动: 已选 {len(self._selected_packages)} 个模块")
        # 填入预设参数到 UI（同时持久化）
        self._events_combo.setEditText("5000")
        self._duration_combo.setEditText("24h")
        self._throttle_edit.setText("800")
        self._seed_edit.setText("1000")
        self._window_edit.setText("30")
        # 复用 _on_start 走完整校验+持久化+启动流程
        self._on_start()

    def _on_start(self):
        selected = list(self._selected_packages)
        if not selected:
            self._result_label.setText("请先选择至少一个应用")
            return
        # 启动前同步顶部选中的设备到 service（多设备场景）
        if self._device_provider:
            try:
                dev = self._device_provider()
                self._svc.set_device(dev if dev else None)
            except Exception as e:
                import logging
                logging.getLogger("超级ADB.MonkeyPanel").warning(f"同步选中设备失败: {e}")
        try:
            events = int(self._events_combo.currentText())
        except ValueError:
            self._result_label.setText("事件数必须是数字")
            return
        if events < 1:
            self._result_label.setText("事件数必须大于0")
            return
        if events > 10000000:
            self._result_label.setText("事件数过大（上限1000万），请减少事件数")
            return
        duration = self._parse_duration(self._duration_combo.currentText())
        if duration is None:
            self._result_label.setText("总时长格式无效（如 2h 或 120）")
            return
        export_dir = self._dir_edit.text().strip() or None
        # throttle：非法输入提示用户并拒绝启动（不静默归零，
        # 否则用户以为设置了限速实际全速跑）
        try:
            throttle = int(self._throttle_edit.text().strip() or "0")
        except ValueError:
            self._result_label.setText("事件间隔(throttle)必须是整数（毫秒）")
            return
        if throttle < 0:
            self._result_label.setText("事件间隔(throttle)不能为负数")
            return
        # seed：仅允许 ASCII 非负整数，防设备端 shell 注入；非法或空=不固定
        # 注意：str.isdigit() 对 Unicode 数字（如 ²٣）也返回 True，需用正则限定 ASCII
        seed_raw = self._seed_edit.text().strip()
        if seed_raw:
            if not re.fullmatch(r'[0-9]+', seed_raw):
                self._result_label.setText("随机种子必须为非负整数")
                return
            seed = str(int(seed_raw))  # 归一化，去掉前导零
        else:
            seed = ""
        # 崩溃取证窗口：留空用默认 30s；非法值提示并拒绝启动
        win_raw = self._window_edit.text().strip()
        if win_raw:
            if not re.fullmatch(r'[0-9]+', win_raw):
                self._result_label.setText("取证窗口必须为正整数（秒）")
                return
            capture_window = int(win_raw)
            if not (5 <= capture_window <= 300):
                self._result_label.setText("取证窗口需在 5~300 秒之间")
                return
        else:
            capture_window = 30
        # 持久化配置
        self._config.set_monkey_events(events)
        self._config.set_monkey_duration(duration)
        self._config.set_monkey_throttle(throttle)
        self._config.set_monkey_seed(seed)
        self._config.set_monkey_capture_window(capture_window)
        self._config.set_monkey_mode(self._mode_combo.currentData() or "random")
        # 留空显式传 None：清掉旧值，否则 config 残留上轮目录，
        # 下次启动 _load_defaults 回填与用户"清空=用默认"意图不符
        self._config.set_monkey_dir(export_dir)
        # 二次确认：Monkey 是持续压力注入，长跑期间车机会持续高负载。
        # 「快速启动」更是一键对全部已装应用开跑（预设 5000 事件/24h），
        # 可能触发应用反复崩溃、ANR、看门狗重启，属破坏性测试，
        # 与 memory_write_panel 的高危确认保持一致
        hours = duration / 3600.0
        mode_text = ("界面感知（智能）" if self._mode_combo.currentData() == "smart"
                     else "经典盲发（随机）")
        if not ui_helpers.ask_confirm(
            self, "Monkey 测试确认",
            f"即将对 {len(selected)} 个应用执行 Monkey 压力测试。\n\n"
            f"· 事件模式：{mode_text}\n"
            f"· 事件数：{events}\n"
            f"· 总时长：约 {hours:.1f} 小时\n"
            f"· 事件间隔：{throttle} ms\n\n"
            "压测期间车机会持续高负载，可能造成应用崩溃、ANR、"
            "界面卡死，部分车型可能触发看门狗重启。\n"
            "建议先确认设备已连接稳定电源，并避开正式测试时段。\n\n"
            "确认开始？", yes_text="开始压测"):
            # 用户取消：不写配置遗留、不启动；快速启动等待标志也清掉，
            # 否则下次扫描完成会再次自动弹确认
            self._quick_start_pending = False
            self._result_label.setText("已取消")
            return
        self._result_label.setText("")
        self._svc.start(selected, events, duration, export_dir=export_dir)
        # start() 成功提交：清除快速启动等待标志（扫描完成后的自动启动
        # 已消费，防止残留误触发）
        self._quick_start_pending = False
        # 注：throttle/seed 不显式传参 —— MonkeyService.start 签名无此参数，
        # 服务内部在 _start_worker 前从 config 读取（上面 set_monkey_throttle/
        # set_monkey_seed 已持久化最新值），启动参数已生效
        # start() 失败时内部 emit failed → _on_failed 恢复按钮，无需在此处理

    def _on_stop(self):
        self._svc.stop()

    def _on_open_dir(self):
        target = self._dir_edit.text().strip() or self._svc.get_default_export_dir()
        # 优先选中最近一次导出的报告文件（导出目录里通常堆积着历史报告，
        # 只打开目录用户还得自己找最新的那个）
        last = getattr(self, "_last_export_path", "")
        try:
            if last and os.path.isfile(last):
                reveal_in_explorer(last)
            else:
                open_in_explorer(target)
        except Exception as e:
            self._result_label.setText(f"打开目录失败: {e}")

    # ---- 信号回调 ----
    def _on_started(self):
        self._start_btn.setEnabled(False)
        self._quick_start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._scan_btn.setEnabled(False)
        self._select_modules_btn.setEnabled(False)
        self._log_view.clear()
        self._progress_label.setText("测试进行中...")

    def _on_tick(self, elapsed, total):
        self._timer_label.setText(f"{self._fmt(elapsed)} / {self._fmt(total)}")

    def _on_progress(self, idx, total, pkg):
        self._progress_label.setText(f"测试中 ({idx}/{total}): {pkg}")

    def _on_package_done(self, pkg):
        self._result_label.setText(f"完成: {pkg}")

    def _on_finished(self):
        self._start_btn.setEnabled(True)
        self._quick_start_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)
        self._scan_btn.setEnabled(True)
        self._select_modules_btn.setEnabled(True)
        self._progress_label.setText("测试完成，正在生成报告...")
        self._timer_label.setText("00:00 / 00:00")

    def _on_exported(self, path):
        self._progress_label.setText("报告生成完成")
        if path:
            self._result_label.setText(f"报告已导出: {path}")
            # 完整路径常超出标签宽度且会被换行折断，鼠标悬停给完整路径，
            # 方便用户复制或定位文件
            self._result_label.setToolTip(path)
            # 记录最近报告，供「打开报告目录」直接选中该文件
            self._last_export_path = path
        else:
            self._result_label.setText("报告导出失败，请检查导出目录权限或磁盘空间")
            self._result_label.setToolTip("")

    def _on_stopped(self):
        self._start_btn.setEnabled(True)
        self._quick_start_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)
        self._scan_btn.setEnabled(True)
        self._select_modules_btn.setEnabled(True)
        self._progress_label.setText("已停止")
        self._timer_label.setText("00:00 / 00:00")

    def _on_failed(self, msg):
        self._result_label.setText(f"错误: {msg}")
        # 用面板自持的 _scanning 标志判断失败来源是否为扫描（而非按钮状态：
        # 测试运行中扫描按钮同样被禁用，运行中的单包失败/秒退/断连信号
        # 若按按钮状态判断会被误标"扫描失败"）
        if self._scanning:
            self._scanning = False
            # 清除等待标志：扫描失败时 pending 残留 True 会导致
            # 下次扫描成功被误触发自动启动/自动弹窗
            self._quick_start_pending = False
            self._select_modules_pending = False
            self._scan_btn.setEnabled(not self._svc.is_running())
            self._scan_status.setText("扫描失败")
        # 运行中的单包失败/秒退不恢复按钮（整体测试仍在继续），仅启动前失败才恢复
        if not self._svc.is_running():
            self._start_btn.setEnabled(True)
            self._quick_start_btn.setEnabled(True)
            self._stop_btn.setEnabled(False)
            self._scan_btn.setEnabled(True)
            self._select_modules_btn.setEnabled(True)

    def _fmt(self, seconds):
        seconds = max(0, int(seconds))
        h = seconds // 3600
        m = (seconds % 3600) // 60
        s = seconds % 60
        return "%02d:%02d:%02d" % (h, m, s)

    @staticmethod
    def _parse_duration(text: str):
        """解析时长文本为分钟。支持 '2h'/'2 h'（小时）或纯数字（分钟）。无效返回 None"""
        text = text.strip().lower()
        if not text:
            return None
        m = re.match(r'^(\d+(?:\.\d+)?)\s*h$', text)
        if m:
            return round(float(m.group(1)) * 60)
        m = re.match(r'^(\d+(?:\.\d+)?)\s*m?$', text)
        if m:
            val = float(m.group(1))
            return int(val) if val >= 1 else None
        return None

    # ---- 主题 ----
    def apply_colors(self, colors: dict[str, str]):
        self._colors = colors
        bg = colors.get("background", "#F5F8FC")
        card_bg = colors.get("card_bg", "#FFFFFF")
        card_border = colors.get("card_border", "#E0E8F0")
        panel_fg = colors.get("panel_fg", "#37474F")
        accent = colors.get("accent", "#2196F3")

        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        self.setPalette(pal)

        # 按钮统一走样式工厂：主按钮 / 次按钮 / 停止按钮
        self._scan_btn.setStyleSheet(sf.secondary_button(colors))
        self._select_modules_btn.setStyleSheet(sf.secondary_button(colors))
        self._start_btn.setStyleSheet(sf.primary_button(colors))
        self._stop_btn.setStyleSheet(sf.stop_button())
        # 快速启动按钮：绿色突出，一键式入口（success_button 模板）
        self._quick_start_btn.setStyleSheet(sf.success_button(colors))
        self._open_dir_btn.setStyleSheet(sf.secondary_button(colors))
        self._dir_btn.setStyleSheet(sf.secondary_button(colors))

        # 输入控件
        line_style = sf.line_edit(colors)
        combo_style = sf.combo_box(colors)
        # StyledComboBox 自绘箭头：外部 QSS 会覆盖其兜底样式，
        # 需保留隐藏原生箭头的规则（见 styled_combo_box.py 说明）
        combo_style += (
            "QComboBox{padding-right:24px;}"
            "QComboBox::drop-down{width:20px;border:none;background:transparent;}"
            "QComboBox::arrow{image:none;width:0px;height:0px;}"
        )
        self._dir_edit.setStyleSheet(line_style)
        self._events_combo.setStyleSheet(combo_style)
        self._duration_combo.setStyleSheet(combo_style)
        self._throttle_edit.setStyleSheet(line_style)
        self._seed_edit.setStyleSheet(line_style)
        # 给下拉框弹窗注入主题配色（自定义圆角弹窗）
        for cb in (self._events_combo, self._duration_combo):
            cb.setPopupColors(card_bg, card_border, accent, panel_fg)

        # 配置卡片（QFrame#cfgCard 定向样式，含子 QLabel 前景色，保留手写）
        cfg = self.findChild(QFrame, "cfgCard")
        if cfg:
            cfg.setAutoFillBackground(True)
            cpal = cfg.palette()
            cpal.setColor(QPalette.Window, QColor(card_bg))
            cfg.setPalette(cpal)
            cfg.setStyleSheet(
                "QFrame#cfgCard{border:1px solid " + card_border +
                f";border-radius:{sf.RADIUS_CARD}px;}}"
                "QLabel{color:" + panel_fg + ";}"
            )

        # 日志输出窗口（终端类）
        self._log_view.setStyleSheet(sf.console(colors))
        # 占位符文字色随主题（QSS 不作用于 placeholder）
        for w in (self._log_view, self._throttle_edit, self._seed_edit,
                  self._dir_edit):
            sf.apply_placeholder_color(w, colors)

        # 主题化的小标签（原硬编码浅色系，改用 colors 取值适配深色）
        self._scan_status.setStyleSheet(sf.status_label(colors, ok=False))
        self._selected_label.setStyleSheet(sf.hint_label_style(colors))
        self._result_label.setStyleSheet(f"font-size:{sf.FONT_BODY}px; color:{panel_fg};")
        accent_fg = colors.get("accent_pressed", "#1565C0")
        self._progress_label.setStyleSheet(f"font-size:{sf.FONT_BODY}px; color:{accent_fg};")
        self._timer_label.setStyleSheet(
            f"font-size:{sf.FONT_TITLE}px; font-weight:bold; color:{accent};")
        # 配置区小提示标签：按 objectName 精确识别（原按字号前缀匹配，
        # 改字号即失效；objectName 与样式值解耦）
        for lbl in self.findChildren(QLabel, "hintLabel"):
            lbl.setStyleSheet(sf.hint_label_style(colors))
