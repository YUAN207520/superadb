"""CAN 连接参数设置弹窗

布局要点（避免任何折叠/遮挡）：
- 用 QFormLayout + 固定行高，标签右对齐
- 不给弹窗设 FixedSize，改用最小尺寸 + 自适应，避免内容被裁
- 分组用 QGroupBox 明确边界，每组内部再放 Form
- 底部按钮行固定高度，与内容区留足间距
"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from ..widgets import style_factory as sf
from ..widgets.styled_combo_box import StyledComboBox
from ..widgets.ui_helpers import (
    apply_dialog_theme,
    styled_primary,
    styled_secondary,
)


class CanConfigDialog(QDialog):
    """CAN 连接参数弹窗：厂商/设备/通道/波特率/诊断 ID/CAN FD/密钥文件"""

    def __init__(self, parent, devices, channels, params=None,
                 seedkey_path="", vendor=None, vendors=None):
        """devices: List[CanDevice]；channels: List[int] 可用硬件通道索引

        channels 为空表示尚未探测完成，此时通道下拉只显示「未探测」。
        vendor: 当前厂商（"tosun"/"zlg"），None 时取配置值或默认厂商。
        vendors: 可选厂商列表，None 时用工厂注册表。
        """
        super().__init__(parent)
        self._devices = devices or []
        self._channels = channels or []
        self._params = params or {}
        self._seedkey_path = seedkey_path or ""
        self._result = None
        # 切换厂商时若新厂商需要真实硬件枚举（TOSUN），放到后台扫描；
        # 扫描结果回来前禁用"确定"。_scanning_vendor 用于丢弃过期结果。
        self._needs_rescan = False
        self._scanning_vendor = ""
        self._pending_svc = None
        # 厂商列表与当前值：都走工厂的归一化，避免拼写错误导致空下拉
        from ...core.services import can_service_factory as factory
        self._vendors = list(vendors) if vendors else factory.available_vendors()
        self._vendor = factory.normalize_vendor(
            vendor if vendor is not None else self._params.get("vendor"))
        self._init_ui()
        self._load_values()
        apply_dialog_theme(self)

    def _init_ui(self):
        self.setWindowTitle("CAN 连接设置")
        self.setModal(True)
        # 最小尺寸而非固定尺寸：内容变化（如提示行换行）不会被裁切
        self.setMinimumWidth(520)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        # ---- 分组 1：硬件 ----
        hw_group = QGroupBox("硬件")
        hw_form = QFormLayout(hw_group)
        hw_form.setContentsMargins(16, 16, 16, 14)
        hw_form.setSpacing(12)
        hw_form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        # 标签列固定宽度，避免不同标签长度导致控件错位
        hw_form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        self._vendor_combo = StyledComboBox()
        self._vendor_combo.setMinimumHeight(32)
        hw_form.addRow("厂商：", self._vendor_combo)

        self._device_combo = StyledComboBox()
        self._device_combo.setMinimumHeight(32)
        # ZLG 的通道数由型号决定，换型号要重填通道下拉
        self._device_combo.currentIndexChanged.connect(
            self._on_device_changed)
        hw_form.addRow("设备：", self._device_combo)

        self._channel_combo = StyledComboBox()
        self._channel_combo.setMinimumHeight(32)
        hw_form.addRow("通道：", self._channel_combo)

        self._baud_combo = StyledComboBox()
        self._baud_combo.setMinimumHeight(32)
        hw_form.addRow("波特率：", self._baud_combo)

        self._fd_check = QCheckBox("启用 CAN FD（数据域 = 仲裁域 × 4）")
        hw_form.addRow("", self._fd_check)

        layout.addWidget(hw_group)

        # ---- 分组 2：诊断 ID ----
        id_group = QGroupBox("诊断 ID（十六进制）")
        id_form = QFormLayout(id_group)
        id_form.setContentsMargins(16, 16, 16, 14)
        id_form.setSpacing(12)
        id_form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)
        id_form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)

        self._req_edit = QLineEdit()
        self._req_edit.setMinimumHeight(32)
        self._req_edit.setPlaceholderText("物理寻址请求 ID，如 0x725")
        id_form.addRow("请求 ID：", self._req_edit)

        self._res_edit = QLineEdit()
        self._res_edit.setMinimumHeight(32)
        self._res_edit.setPlaceholderText("ECU 响应 ID，如 0x7A5")
        id_form.addRow("响应 ID：", self._res_edit)

        self._func_edit = QLineEdit()
        self._func_edit.setMinimumHeight(32)
        self._func_edit.setPlaceholderText("功能寻址 ID（广播），可留空")
        id_form.addRow("功能 ID：", self._func_edit)

        layout.addWidget(id_group)

        # ---- 分组 3：密钥文件 ----
        key_group = QGroupBox("密钥文件（0x27 安全访问）")
        key_layout = QVBoxLayout(key_group)
        key_layout.setContentsMargins(16, 16, 16, 14)
        key_layout.setSpacing(10)

        path_row = QHBoxLayout()
        path_row.setSpacing(8)
        self._key_edit = QLineEdit(self._seedkey_path)
        self._key_edit.setReadOnly(True)
        self._key_edit.setMinimumHeight(32)
        self._key_edit.setPlaceholderText(
            "可选：SeedKey DLL / seed=key 映射表")
        path_row.addWidget(self._key_edit, 1)

        self._browse_btn = styled_secondary(QPushButton("浏览…"))
        self._browse_btn.setMinimumWidth(84)
        self._browse_btn.setFixedHeight(sf.BTN_H)
        self._browse_btn.setCursor(Qt.PointingHandCursor)
        self._browse_btn.clicked.connect(self._on_browse)
        path_row.addWidget(self._browse_btn)

        self._clear_btn = styled_secondary(QPushButton("清除"))
        self._clear_btn.setMinimumWidth(76)
        self._clear_btn.setFixedHeight(sf.BTN_H)
        self._clear_btn.setCursor(Qt.PointingHandCursor)
        self._clear_btn.clicked.connect(self._on_clear)
        path_row.addWidget(self._clear_btn)
        key_layout.addLayout(path_row)

        self._hint = QLabel(
            "32 位 SeedKey DLL 会自动经内置的 32 位辅助程序调用，无需额外配置。")
        self._hint.setWordWrap(True)
        self._hint.setStyleSheet(
            f"font-size:{sf.FONT_HINT}px; color:{sf.hint_text({})};")
        key_layout.addWidget(self._hint)

        layout.addWidget(key_group)

        # ---- 底部按钮 ----
        btn_row = QHBoxLayout()
        btn_row.setSpacing(10)
        btn_row.addStretch()
        self._ok_btn = styled_primary(QPushButton("确定"))
        self._ok_btn.setCursor(Qt.PointingHandCursor)
        self._ok_btn.setFixedHeight(sf.BTN_H_LARGE)
        self._ok_btn.setMinimumWidth(88)
        self._ok_btn.clicked.connect(self._on_ok)
        self._ok_btn.setDefault(True)
        cancel_btn = styled_secondary(QPushButton("取消"))
        cancel_btn.setCursor(Qt.PointingHandCursor)
        cancel_btn.setFixedHeight(sf.BTN_H_LARGE)
        cancel_btn.setMinimumWidth(88)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self._ok_btn)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

    # ---- 数据填充 ----

    def _load_values(self):
        p = self._params

        # 厂商（切换时重填设备与通道）
        from ...core.services.can_service_factory import vendor_label
        self._vendor_combo.clear()
        for key in self._vendors:
            self._vendor_combo.addItem(vendor_label(key), key)
        idx = self._vendor_combo.findData(self._vendor)
        if idx >= 0:
            self._vendor_combo.setCurrentIndex(idx)
        self._vendor_combo.currentIndexChanged.connect(
            self._on_vendor_changed)

        self._load_devices()
        self._load_channels()
        self._load_baudrates()

        self._fd_check.setChecked(bool(p.get("use_fd", False)))
        self._req_edit.setText(str(p.get("req_id", "0x725")))
        self._res_edit.setText(str(p.get("res_id", "0x7A5")))
        self._func_edit.setText(str(p.get("func_id", "0x7DF")))

        # 打开弹窗就刷新一次真实硬件列表：调用方传进来的是上次缓存的
        # 快照，期间可能已插拔设备。ZLG 是静态型号表，无需扫描。
        if self._vendor == "tosun":
            self._start_scan(self._vendor)

    def _current_vendor(self) -> str:
        return self._vendor_combo.currentData() or self._vendor

    def _on_vendor_changed(self, _index):
        """切换厂商：设备与通道都作废，按新厂商重新填充

        不能保留上一个厂商的选择：TOSUN 的 CanDevice.hw_index 是硬件
        通道号，ZLG 的是设备索引，语义不同，混用会打开错误设备。

        ZLG 的设备来自静态型号表，可直接在 UI 线程重建；TOSUN 必须
        枚举真实硬件（会初始化驱动、可能阻塞数秒），故放到后台线程，
        结果回来后再填充下拉（见 _on_devices_enumerated）。
        """
        new_vendor = self._current_vendor()
        if new_vendor == self._vendor:
            return
        self._vendor = new_vendor
        self._params = {}      # 丢弃旧厂商的选择，避免串味
        self._devices = []
        self._channels = []
        # 调用方（diag_panel）持有的旧厂商设备/通道列表已作废
        self._needs_rescan = True
        if new_vendor == "zlg":
            from ...core.services.zlg_can_service import model_devices
            # 上一轮 TOSUN 扫描可能还在跑：摘掉信号，其结果已无意义
            self._disconnect_scan_signal()
            self._scanning_vendor = ""
            self._devices = model_devices()
            self._hint.setText(
                "请选择型号（如 USBCANFD-200U）与通道。驱动库目录可用"
                "环境变量 SUPERADB_ZLGCAN_LIBRARY 指定。")
            self._load_devices()
            self._load_channels()
            # 列表是同步填好的，立刻可提交（否则会卡在"禁用"状态）
            self._set_ok_enabled(True)
        else:
            # 真实枚举会初始化 SDK，放后台线程，避免切厂商时界面卡住
            self._hint.setText("正在扫描同星设备…")
            self._load_devices()
            self._load_channels()
            self._start_scan(new_vendor)

    def _start_scan(self, vendor: str):
        """后台枚举指定厂商的设备，完成后刷新下拉

        扫描期间禁用"确定"：此时设备列表还是空的，点确定只会弹
        "未检测到设备"，用户会误以为硬件坏了。
        """
        from ...core.services import can_service_factory as factory
        # 先摘掉上一轮扫描的信号，再绑定新的一轮，避免重复触发
        self._disconnect_scan_signal()
        svc = factory.get_shared(vendor)
        self._scanning_vendor = vendor
        self._pending_svc = svc
        svc.devices_enumerated.connect(
            self._on_devices_enumerated, Qt.UniqueConnection)
        self._set_ok_enabled(False)
        svc.list_devices_async()

    def _disconnect_scan_signal(self):
        svc = getattr(self, "_pending_svc", None)
        if svc is None:
            return
        try:
            svc.devices_enumerated.disconnect(self._on_devices_enumerated)
        except (RuntimeError, TypeError):
            # 未连接过 / C++ 对象已销毁：都无需处理
            pass
        self._pending_svc = None

    def _on_devices_enumerated(self, devices: list):
        """后台枚举结果：仅在厂商未被再次切换时填充

        用户可能在扫描期间又切走，此时结果已过期，直接丢弃。
        """
        vendor = getattr(self, "_scanning_vendor", "")
        if vendor != self._vendor:
            return
        self._devices = list(devices or [])
        self._device_combo.blockSignals(True)
        self._load_devices()
        self._device_combo.blockSignals(False)
        self._load_channels()
        self._set_ok_enabled(True)
        if self._devices:
            self._hint.setText(
                f"检测到 {len(self._devices)} 个同星设备，请选择设备与通道。")
        else:
            self._hint.setText(
                "未检测到同星设备，请确认硬件已连接、驱动已安装。")

    def _set_ok_enabled(self, enabled: bool):
        btn = getattr(self, "_ok_btn", None)
        if btn is not None:
            btn.setEnabled(enabled)

    def _load_devices(self):
        """填充设备下拉

        TOSUN：真实枚举到的硬件（可能 0 个）
        ZLG：按型号表给出的虚拟条目，需用户选型号
        """
        # 先清空：本方法会在扫描完成/切换厂商时被重复调用，
        # 不清空会把新列表追加到旧条目后面
        self._device_combo.clear()
        if not self._devices:
            label = ("未检测到 TOSUN 设备，请确认硬件已连接"
                     if self._vendor == "tosun"
                     else "未找到周立功型号表（zlgcan 未安装？）")
            self._device_combo.addItem(label, None)
            return
        for dev in self._devices:
            self._device_combo.addItem(dev.label(), dev)
        saved_serial = self._params.get("device_serial", "")
        saved_name = self._params.get("device_name", "")
        if saved_serial:
            for i in range(self._device_combo.count()):
                dev = self._device_combo.itemData(i)
                if dev is not None and dev.serial == saved_serial:
                    self._device_combo.setCurrentIndex(i)
                    return
        # ZLG 无序列号，靠型号名恢复上次选择
        if saved_name:
            for i in range(self._device_combo.count()):
                dev = self._device_combo.itemData(i)
                if dev is not None and dev.name == saved_name:
                    self._device_combo.setCurrentIndex(i)
                    return

    def _load_channels(self):
        """填充通道下拉

        ZLG 的通道数由型号决定（选型号后才知道），因此未探测时也能填。
        TOSUN 需真实探测结果。
        """
        self._channel_combo.clear()
        channels = self._channels
        if not channels and self._vendor == "zlg":
            dev = self._device_combo.currentData()
            n = dev.channel_count() if dev is not None else 0
            channels = list(range(n))
        if not channels:
            self._channel_combo.addItem("未探测到可用 CAN 通道", None)
            return
        for i in channels:
            self._channel_combo.addItem(f"CAN{i + 1}", i)
        saved_ch = self._params.get("channel", 0)
        idx = self._channel_combo.findData(saved_ch)
        if idx >= 0:
            self._channel_combo.setCurrentIndex(idx)

    def _on_device_changed(self, _index):
        """换设备/型号：ZLG 需按新型号通道数重填通道下拉

        TOSUN 的通道列表来自真实探测，与具体设备无关，不用重填。
        """
        if self._vendor != "zlg":
            return
        self._channel_combo.blockSignals(True)
        self._load_channels()
        self._channel_combo.blockSignals(False)

    def _load_baudrates(self):
        # 从 can_models 导入：原先从 tosun_can_service 导入只是历史的
        # re-export，UI 不应依赖具体厂商模块
        from ...core.services.can_models import CANDIDATE_BAUDRATES
        self._baud_combo.clear()
        for b in CANDIDATE_BAUDRATES:
            self._baud_combo.addItem(f"{b}k", b)
        saved_baud = self._params.get("baudrate", 500)
        idx = self._baud_combo.findData(saved_baud)
        if idx >= 0:
            self._baud_combo.setCurrentIndex(idx)

    # ---- 密钥文件 ----

    def _on_browse(self):
        from PySide6.QtWidgets import QFileDialog

        from ...core.services.seedkey_provider import describe_file_types
        path, _ = QFileDialog.getOpenFileName(
            self, "选择密钥文件", "", describe_file_types())
        if path:
            self._key_edit.setText(path)

    def _on_clear(self):
        self._key_edit.setText("")

    # ---- 校验与提交 ----

    @staticmethod
    def _parse_id(text: str, allow_empty: bool = False):
        """解析十六进制 ID。返回 (值, 错误消息)

        不用「非法就回退默认值」：填错（如 "7E8 " 之外的 "7G8"、"0x7E8x"）
        会被静默当成 0，然后上层报"不能为空或 0"，用户根本不知道是自己
        打错了字。区分"空"与"非法"，两种都给出可定位的提示。

        allow_empty=True（功能 ID）时空串合法，返回 (0, "")。
        """
        s = (text or "").strip().replace("0x", "").replace("0X", "")
        if not s:
            return (0, "") if allow_empty else (None, "不能为空")
        try:
            v = int(s, 16)
        except ValueError:
            return None, f"「{text.strip()}」不是合法的十六进制数"
        if v < 0:
            return None, f"「{text.strip()}」不能为负数"
        # CAN 扩展帧 ID 为 29 位，上限 0x1FFFFFFF。超范围的值对驱动是
        # 无效参数（多数驱动静默丢弃或报"未知错误"），在这里拦住更可诊断
        if v > 0x1FFFFFFF:
            return None, (f"「{text.strip()}」超出 CAN ID 范围"
                          "（最大 0x1FFFFFFF）")
        return v, ""

    def _on_ok(self):
        dev = self._device_combo.currentData()
        if dev is None:
            from ...core.services.can_service_factory import vendor_label
            self._show_error(
                f"未检测到可用的{vendor_label(self._current_vendor())}设备，"
                "请确认硬件已连接")
            return
        channel = self._channel_combo.currentData()
        if channel is None:
            hint = ("未探测到可用的 CAN 通道（FlexRay 通道不可用）"
                    if self._current_vendor() == "tosun"
                    else "请选择该型号的可用通道")
            self._show_error(hint)
            return

        req_id, err = self._parse_id(self._req_edit.text())
        if req_id is None:
            self._show_error(f"请求 ID {err}")
            self._req_edit.setFocus()
            return
        res_id, err = self._parse_id(self._res_edit.text())
        if res_id is None:
            self._show_error(f"响应 ID {err}")
            self._res_edit.setFocus()
            return
        func_id, err = self._parse_id(self._func_edit.text(), allow_empty=True)
        if func_id is None:
            self._show_error(f"功能 ID {err}")
            self._func_edit.setFocus()
            return
        if req_id <= 0:
            self._show_error("请求 ID 不能为 0")
            self._req_edit.setFocus()
            return
        if res_id <= 0:
            self._show_error("响应 ID 不能为 0")
            self._res_edit.setFocus()
            return

        self._result = {
            "vendor": self._current_vendor(),
            "device": dev,
            "device_name": dev.name,
            "device_serial": dev.serial,
            "channel": channel,
            "baudrate": self._baud_combo.currentData(),
            "use_fd": self._fd_check.isChecked(),
            "req_id": self._req_edit.text().strip(),
            "res_id": self._res_edit.text().strip(),
            "func_id": self._func_edit.text().strip(),
            "seedkey_path": self._key_edit.text().strip(),
            "resolved": {
                "req_id": req_id,
                "res_id": res_id,
                "func_id": func_id,
            },
        }
        self.accept()

    def _show_error(self, msg: str):
        """错误显示在提示行（红字），不使用会被裁切的弹窗"""
        self._hint.setText(msg)
        self._hint.setStyleSheet("font-size:11px; color:#C62828;")

    def get_values(self):
        return self._result

    def needs_rescan(self) -> bool:
        """弹窗内切换过厂商时为 True

        切厂商后调用方持有的设备/通道列表已作废：即使用户按了取消，
        也要让调用方按新厂商重新枚举一次，否则下次打开看到的仍是
        旧厂商的设备。
        """
        return self._needs_rescan

    def done(self, result):
        """弹窗关闭（确定/取消都走这里）：摘掉后台扫描的信号连接

        扫描线程可能还没结束，此时弹窗已被销毁。虽然 Qt 会在 QObject
        析构时自动断开，但共享 service 实例是常驻的，显式断开更稳妥，
        也避免把结果投递到已关闭的弹窗上。
        """
        self._disconnect_scan_signal()
        super().done(result)

    @staticmethod
    def show_dialog(parent, devices, channels, params=None, seedkey_path="",
                    vendor=None, vendors=None):
        dialog = CanConfigDialog(parent, devices, channels, params,
                                 seedkey_path, vendor=vendor, vendors=vendors)
        if dialog.exec() == QDialog.Accepted:
            result = dialog.get_values()
            if result is not None:
                result["_needs_rescan"] = dialog.needs_rescan()
            return result
        # 用户取消但期间切换过厂商：设备列表已作废，仍需让调用方重扫
        if dialog.needs_rescan():
            return {"_needs_rescan": True,
                    "vendor": dialog._current_vendor()}
        return None
