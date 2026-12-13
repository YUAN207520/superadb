"""串口连接参数设置弹窗"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QFormLayout, QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from ...core.services.serial_service import (
    BAUD_RATES,
    DATABIT_OPTIONS,
    ENCODING_OPTIONS,
    FLOW_OPTIONS,
    PARITY_OPTIONS,
    SEND_ENCODING_OPTIONS,
    STOPBIT_OPTIONS,
)
from ..widgets import style_factory as sf
from ..widgets.styled_combo_box import StyledComboBox
from ..widgets.ui_helpers import apply_dialog_theme, styled_primary, styled_secondary


class SerialConfigDialog(QDialog):
    """串口连接参数弹窗：端口/波特率/数据位/校验/停止位/接收编码"""

    def __init__(self, parent, ports, params=None):
        """ports: [(device, description)]；params: 上次保存的参数 dict"""
        super().__init__(parent)
        self._ports = ports
        self._params = params or {}
        self._result = None
        self._init_ui()
        self._load_values()
        apply_dialog_theme(self)

    def _init_ui(self):
        self.setWindowTitle("串口连接设置")
        self.setFixedSize(400, 520)
        self.setModal(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        form = QFormLayout()
        form.setSpacing(14)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self._port_combo = StyledComboBox()
        self._port_combo.setMinimumHeight(34)
        form.addRow("串口端口：", self._port_combo)

        self._baud_combo = StyledComboBox()
        self._baud_combo.setEditable(True)
        self._baud_combo.addItems(BAUD_RATES)
        self._baud_combo.setMinimumHeight(34)
        form.addRow("波特率：", self._baud_combo)

        self._databits_combo = StyledComboBox()
        self._databits_combo.addItems(list(DATABIT_OPTIONS.keys()))
        self._databits_combo.setMinimumHeight(34)
        form.addRow("数据位：", self._databits_combo)

        self._parity_combo = StyledComboBox()
        self._parity_combo.addItems(list(PARITY_OPTIONS.keys()))
        self._parity_combo.setMinimumHeight(34)
        form.addRow("校验位：", self._parity_combo)

        self._stopbits_combo = StyledComboBox()
        self._stopbits_combo.addItems(list(STOPBIT_OPTIONS.keys()))
        self._stopbits_combo.setMinimumHeight(34)
        form.addRow("停止位：", self._stopbits_combo)

        self._encoding_combo = StyledComboBox()
        self._encoding_combo.addItems(ENCODING_OPTIONS)
        self._encoding_combo.setMinimumHeight(34)
        form.addRow("接收编码：", self._encoding_combo)

        self._send_encoding_combo = StyledComboBox()
        self._send_encoding_combo.addItems(SEND_ENCODING_OPTIONS)
        self._send_encoding_combo.setMinimumHeight(34)
        self._send_encoding_combo.setToolTip(
            "发送文本指令用的编码。国产设备/ECU 常按 GBK 解析，发中文时需选 gbk")
        form.addRow("发送编码：", self._send_encoding_combo)

        self._flow_combo = StyledComboBox()
        self._flow_combo.addItems(list(FLOW_OPTIONS.keys()))
        self._flow_combo.setMinimumHeight(34)
        self._flow_combo.setToolTip(
            "高速率下丢字节时开启硬件流控 RTS/CTS")
        form.addRow("流控：", self._flow_combo)

        self._dtr_combo = StyledComboBox()
        self._dtr_combo.addItems(["高（默认）", "低"])
        self._dtr_combo.setMinimumHeight(34)
        self._dtr_combo.setToolTip(
            "DTR 引脚电平。部分开发板以 DTR 边沿触发硬复位，需置低")
        form.addRow("DTR 电平：", self._dtr_combo)

        self._rts_combo = StyledComboBox()
        self._rts_combo.addItems(["高（默认）", "低"])
        self._rts_combo.setMinimumHeight(34)
        self._rts_combo.setToolTip("RTS 引脚电平（未启用 RTS/CTS 流控时生效）")
        form.addRow("RTS 电平：", self._rts_combo)
        layout.addLayout(form)

        hint = QLabel("接收编码 auto：自动按 UTF-8/GBK 解码，异常字节转 \\xNN 显示。")
        hint.setStyleSheet(f"font-size:{sf.FONT_HINT}px; color:{sf.hint_text({})};")
        hint.setWordWrap(True)
        self._hint = hint
        layout.addWidget(hint)
        layout.addStretch()

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        ok_btn = styled_primary(QPushButton("确定"))
        ok_btn.setCursor(Qt.PointingHandCursor)
        ok_btn.setFixedHeight(sf.BTN_H_LARGE)
        ok_btn.clicked.connect(self._on_ok)
        ok_btn.setDefault(True)
        cancel_btn = styled_secondary(QPushButton("取消"))
        cancel_btn.setCursor(Qt.PointingHandCursor)
        cancel_btn.setFixedHeight(sf.BTN_H_LARGE)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

    @staticmethod
    def _select_text(combo, text: str, fallback: str):
        """按显示文本选中下拉项，找不到时回退 fallback。

        Qt 的 setCurrentText 在无匹配项时**静默失败**（不选中任何项），
        之后 currentText() 返回空或首项，用户会看到与保存值不符的参数，
        点确定后把错误值写回配置。必须先 findText 校验再选中。

        典型触发：stopbits 存的是 float 1.0，str() 得到 "1.0"，
        而选项里是 "1"——不校验就会丢配置。
        """
        text = "" if text is None else str(text)
        i = combo.findText(text)
        if i < 0:
            i = combo.findText(fallback)
        if i >= 0:
            combo.setCurrentIndex(i)

    def _load_values(self):
        if not self._ports:
            self._port_combo.addItem("未检测到串口", "")
        else:
            for dev, desc in self._ports:
                self._port_combo.addItem(
                    f"{dev} - {desc}" if desc else dev, dev)
        p = self._params
        port = p.get("port")
        if port:
            i = self._port_combo.findData(port)
            if i >= 0:
                self._port_combo.setCurrentIndex(i)
        # 首次使用（无保存值）默认 115200
        baud = str(p.get("baudrate", 115200))
        i = self._baud_combo.findText(baud)
        if i >= 0:
            self._baud_combo.setCurrentIndex(i)
        else:
            # 去掉可编辑下拉可能残留的自定义条目再填入，避免重复项
            j = self._baud_combo.count() - 1
            while j >= len(BAUD_RATES):
                self._baud_combo.removeItem(j)
                j -= 1
            self._baud_combo.setEditText(baud)
# 全部走 _select_text：setCurrentText 找不到匹配项时静默失败，
        # 会让保存值凭空丢失且无提示（如 stopbits 存 1.0 → "1.0" 匹配不到 "1"）
        self._select_text(self._databits_combo, p.get("bytesize", 8), "8")
        self._select_text(
            self._parity_combo,
            {v: k for k, v in PARITY_OPTIONS.items()}.get(
                p.get("parity", "N"), "无"), "无")
        self._select_text(self._stopbits_combo, p.get("stopbits", 1), "1")
        self._select_text(self._encoding_combo, p.get("encoding", "auto"), "auto")
        self._select_text(
            self._send_encoding_combo, p.get("send_encoding", "utf-8"), "utf-8")
        # 流控/电平按 value 反查显示名，避免保存值被手改成非法项时崩
        flow = p.get("flow", "none")
        flow_label = next((k for k, v in FLOW_OPTIONS.items() if v == flow), "无")
        self._select_text(self._flow_combo, flow_label, "无")
        self._select_text(
            self._dtr_combo,
            "高（默认）" if p.get("dtr", True) else "低", "高（默认）")
        self._select_text(
            self._rts_combo,
            "高（默认）" if p.get("rts", True) else "低", "高（默认）")

    def _on_ok(self):
        if not self._port_combo.currentData():
            # 无端口可选时静默 return 会让"确定"看起来失效（对话框既不关
            # 也不提示），用户只能强杀。给出可见反馈并保持对话框打开
            self._show_error("未检测到可用串口，请检查设备连接后重试")
            return
        try:
            baud = int(self._baud_combo.currentText().strip())
            if baud <= 0:
                raise ValueError(baud)
        except ValueError:
            self._show_error("波特率必须是正整数")
            return
        self._result = {
            "port": self._port_combo.currentData(),
            "baudrate": baud,
            "bytesize": DATABIT_OPTIONS.get(self._databits_combo.currentText(), 8),
            "parity": PARITY_OPTIONS.get(self._parity_combo.currentText(), "N"),
            "stopbits": STOPBIT_OPTIONS.get(self._stopbits_combo.currentText(), 1),
            "encoding": self._encoding_combo.currentText(),
            "send_encoding": self._send_encoding_combo.currentText(),
            "flow": FLOW_OPTIONS.get(self._flow_combo.currentText(), "none"),
            "dtr": self._dtr_combo.currentText() == "高（默认）",
            "rts": self._rts_combo.currentText() == "高（默认）",
        }
        self.accept()

    def _show_error(self, msg: str):
        """在提示行显示错误（红字），失败原因必须可见"""
        self._hint.setText(msg)
        self._hint.setStyleSheet("font-size:11px; color:#C62828;")

    def get_values(self):
        return self._result

    @staticmethod
    def show_dialog(parent, ports, params=None):
        dialog = SerialConfigDialog(parent, ports, params)
        if dialog.exec() == QDialog.Accepted:
            return dialog.get_values()
        return None
