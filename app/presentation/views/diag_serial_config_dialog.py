"""诊断串口连接设置弹窗

与串口助手页的 SerialConfigDialog 区分：
- 诊断口只需要端口 / 波特率 / 应用层协议，没有数据位/校验/流控等选项
  （MCU 诊断口固定 8N1，多出来的选项反而增加误配面）
- 协议选项直接决定引擎的收发语义（MCU 私有 vs UDS），必须放在显眼位置

为什么单独做弹窗：串口诊断页顶部工具栏已有「执行全部/执行选中/停止/
导入/新增/标准用例/导出」7 个按钮，再塞端口/刷新/协议/波特率/连接/断开
6 个控件就换行拥挤到看不清。CAN 模式已改成弹窗式，两页保持一致。
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from ...core.services.diag_test_service import PROTO_MCU, PROTO_UDS
from ...core.services.serial_service import BAUD_RATES
from ..widgets import style_factory as sf
from ..widgets.styled_combo_box import StyledComboBox
from ..widgets.ui_helpers import (
    apply_dialog_theme,
    styled_primary,
    styled_secondary,
)

# 诊断口默认波特率：实测车机 MCU 诊断口为 115200 8N1
DEFAULT_BAUD = 115200


class DiagSerialConfigDialog(QDialog):
    """诊断串口连接设置：端口 / 波特率 / 协议"""

    def __init__(self, parent, ports, params=None):
        """ports: [(device, description)]；params: 上次保存的参数 dict"""
        super().__init__(parent)
        self._ports = ports or []
        self._params = params or {}
        self._result = None
        self._init_ui()
        self._load_values()
        apply_dialog_theme(self)

    def _init_ui(self):
        self.setWindowTitle("诊断串口连接设置")
        self.setFixedSize(420, 300)
        self.setModal(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        form = QFormLayout()
        form.setSpacing(14)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self._port_combo = StyledComboBox()
        self._port_combo.setMinimumHeight(34)
        form.addRow("诊断串口：", self._port_combo)

        self._baud_combo = StyledComboBox()
        self._baud_combo.setEditable(True)
        self._baud_combo.addItems(BAUD_RATES)
        self._baud_combo.setMinimumHeight(34)
        form.addRow("波特率：", self._baud_combo)

        self._proto_combo = StyledComboBox()
        self._proto_combo.addItem("MCU 私有（[LEN][DATA][XOR]）", PROTO_MCU)
        self._proto_combo.addItem("UDS（ISO-TP）", PROTO_UDS)
        self._proto_combo.setMinimumHeight(34)
        self._proto_combo.setToolTip(
            "MCU 私有：中控 MCU 串口诊断协议，UartAssist 工程模式工具同款。\n"
            "实测该诊断口不认 UDS（裸 HEX 发过去只被原样回显）。\n"
            "UDS：标准 UDS over ISO-TP，需 ECU 侧支持。")
        form.addRow("应用层协议：", self._proto_combo)
        layout.addLayout(form)

        self._hint = QLabel(
            "参数固定 8N1。协议决定收发语义：MCU 私有会自动补帧封装，"
            "并跳过 MCU 周期推送的文本日志。")
        self._hint.setStyleSheet(
            f"font-size:{sf.FONT_HINT}px; color:{sf.hint_text({})};")
        self._hint.setWordWrap(True)
        layout.addWidget(self._hint)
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
            else:
                # 配置的端口已拔掉：仍显示出来，避免静默回落到第一个可用口
                # （连错口排查成本很高）
                self._port_combo.addItem(f"{port}（未检测到）", port)
                self._port_combo.setCurrentIndex(
                    self._port_combo.count() - 1)

        baud = str(p.get("baudrate") or DEFAULT_BAUD)
        i = self._baud_combo.findText(baud)
        if i >= 0:
            self._baud_combo.setCurrentIndex(i)
        else:
            j = self._baud_combo.count() - 1
            while j >= len(BAUD_RATES):
                self._baud_combo.removeItem(j)
                j -= 1
            self._baud_combo.setEditText(baud)

        proto = str(p.get("protocol") or PROTO_MCU)
        idx = self._proto_combo.findData(proto)
        self._proto_combo.setCurrentIndex(max(0, idx))

    def _on_ok(self):
        if not self._port_combo.currentData():
            self._show_error("未检测到可用串口，请检查设备连接后重试")
            return
        try:
            baud = int(self._baud_combo.currentText().strip())
            if baud <= 0:
                raise ValueError(baud)
        except (ValueError, TypeError):
            self._show_error("波特率必须是正整数")
            return
        self._result = {
            "port": self._port_combo.currentData(),
            "baudrate": baud,
            "protocol": self._proto_combo.currentData() or PROTO_MCU,
        }
        self.accept()

    def _show_error(self, msg: str):
        """在提示行显示错误（红字），失败原因必须可见"""
        self._hint.setText(msg)
        self._hint.setStyleSheet(sf.error_label_style())

    def get_values(self):
        return self._result

    @staticmethod
    def show_dialog(parent, ports, params=None):
        dialog = DiagSerialConfigDialog(parent, ports, params)
        if dialog.exec() == QDialog.Accepted:
            return dialog.get_values()
        return None
