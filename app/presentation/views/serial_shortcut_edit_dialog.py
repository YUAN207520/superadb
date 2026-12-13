"""串口快捷指令编辑弹窗（复用 ShortcutEditDialog 风格）"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
)

from ..widgets import style_factory as sf
from ..widgets.ui_helpers import apply_dialog_theme, styled_primary, styled_secondary


class SerialShortcutEditDialog(QDialog):
    """串口快捷指令编辑弹窗：名称/指令序列(每行一条)/间隔/循环/HEX模式"""

    def __init__(self, parent, shortcut=None):
        super().__init__(parent)
        self._shortcut = shortcut
        self._result = None
        self._init_ui()
        self._load_values()
        apply_dialog_theme(self)

    def _init_ui(self):
        self.setWindowTitle("编辑串口指令" if self._shortcut else "添加串口指令")
        self.setFixedSize(520, 540)
        self.setModal(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        form = QFormLayout()
        form.setSpacing(14)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self._name_edit = QLineEdit()
        self._name_edit.setMaxLength(32)
        self._name_edit.setPlaceholderText("指令名称")
        self._name_edit.setFixedHeight(38)
        form.addRow("名称：", self._name_edit)

        self._group_edit = QLineEdit()
        self._group_edit.setPlaceholderText("分组名称（留空为「默认分组」）")
        self._group_edit.setFixedHeight(38)
        form.addRow("分组：", self._group_edit)

        self._commands_edit = QTextEdit()
        self._commands_edit.setPlaceholderText(
            "每行一条串口指令\n例如:\nAT\nAT+GMR")
        self._commands_edit.setMinimumHeight(150)
        form.addRow("指令：", self._commands_edit)

        self._hex_check = QCheckBox("HEX 模式（按十六进制字节发送，如: 01 A2 FF）")
        form.addRow("", self._hex_check)

        self._interval_spin = QDoubleSpinBox()
        self._interval_spin.setRange(0.0, 60.0)
        self._interval_spin.setSingleStep(0.1)
        self._interval_spin.setDecimals(1)
        self._interval_spin.setSuffix(" 秒")
        self._interval_spin.setFixedHeight(40)
        form.addRow("指令间隔：", self._interval_spin)

        self._loop_spin = QSpinBox()
        self._loop_spin.setRange(1, 999)
        self._loop_spin.setValue(1)
        self._loop_spin.setSuffix(" 次")
        self._loop_spin.setFixedHeight(40)
        form.addRow("循环次数：", self._loop_spin)
        layout.addLayout(form)

        hint = QLabel("提示：多条指令将按顺序依次发送，间隔控制两条指令间等待时间")
        hint.setStyleSheet(f"font-size:{sf.FONT_HINT}px; color:{sf.hint_text({})};")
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

        self._name_edit.textChanged.connect(lambda: self._name_edit.setStyleSheet(""))
        self._commands_edit.textChanged.connect(lambda: self._commands_edit.setStyleSheet(""))

    def _load_values(self):
        if not self._shortcut:
            return
        self._name_edit.setText(self._shortcut.get("name", ""))
        self._group_edit.setText(self._shortcut.get("group", ""))
        self._commands_edit.setPlainText(
            "\n".join(self._shortcut.get("commands", [])))
        self._hex_check.setChecked(bool(self._shortcut.get("hex_mode", False)))
        # 持久化数据可能被手改成非法值：转换失败时回退默认，不让对话框初始化崩溃
        try:
            interval = float(self._shortcut.get("interval", 0.0))
        except (TypeError, ValueError):
            interval = 0.0
        try:
            loop_count = int(self._shortcut.get("loop_count", 1))
        except (TypeError, ValueError):
            loop_count = 1
        self._interval_spin.setValue(interval)
        self._loop_spin.setValue(loop_count)

    def _on_ok(self):
        name = self._name_edit.text().strip()
        if not name:
            self._name_edit.setStyleSheet("border: 1px solid #C62828;")
            self._name_edit.setFocus()
            return
        commands = [ln.strip() for ln in
                    self._commands_edit.toPlainText().splitlines() if ln.strip()]
        if not commands:
            self._commands_edit.setStyleSheet("border: 1px solid #C62828;")
            self._commands_edit.setFocus()
            return
        if self._hex_check.isChecked():
            # HEX 模式逐 token 校验（不再整体 replace 后 fromhex：
            # 那样 "A,,B" 会被静默合并成字节 AB，掩盖用户误输入）
            for cmd in commands:
                tokens = [t for t in cmd.replace(",", " ").split()]
                if not tokens or not all(self._is_valid_hex(t) for t in tokens):
                    self._commands_edit.setStyleSheet("border: 1px solid #C62828;")
                    self._commands_edit.setFocus()
                    return
        self._result = {
            "name": name,
            "group": self._group_edit.text().strip(),
            "commands": commands,
            "hex_mode": self._hex_check.isChecked(),
            "interval": self._interval_spin.value(),
            "loop_count": self._loop_spin.value(),
        }
        self.accept()

    @staticmethod
    def _is_valid_hex(token: str) -> bool:
        """单个 HEX token 合法性：偶数位、仅十六进制字符（支持 0x 前缀）"""
        t = token[2:] if token[:2] in ("0x", "0X") else token
        return len(t) > 0 and len(t) % 2 == 0 and all(
            c in "0123456789abcdefABCDEF" for c in t)

    def get_values(self):
        return self._result

    @staticmethod
    def show_dialog(parent, shortcut=None):
        dialog = SerialShortcutEditDialog(parent, shortcut)
        if dialog.exec() == QDialog.Accepted:
            return dialog.get_values()
        return None
