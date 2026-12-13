"""快捷键编辑弹窗"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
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


class ShortcutEditDialog(QDialog):
    def __init__(self, parent, shortcut, group_id):
        super().__init__(parent)
        self._shortcut = shortcut
        self._group_id = group_id
        self._result = None
        self._init_ui()
        self._load_values()
        apply_dialog_theme(self)

    def _init_ui(self):
        self.setWindowTitle("编辑快捷键" if self._shortcut else "添加快捷键")
        self.setFixedSize(520, 520)
        self.setModal(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        layout.setSpacing(14)

        # 表单统一样式由 apply_dialog_theme 提供（主题色，含 focus 态）；
        # QSpinBox/QDoubleSpinBox 不用 QSS，保留 Fusion 原生箭头按钮

        form = QFormLayout()
        form.setSpacing(14)
        form.setLabelAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self._name_edit = QLineEdit()
        self._name_edit.setPlaceholderText("快捷键名称")
        self._name_edit.setFixedHeight(38)
        form.addRow("名称：", self._name_edit)

        self._commands_edit = QTextEdit()
        self._commands_edit.setPlaceholderText("每行一条 ADB 指令\n例如:\nadb root\nadb remount")
        self._commands_edit.setMinimumHeight(140)
        form.addRow("指令：", self._commands_edit)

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

        hint = QLabel("提示：循环次数控制整个指令序列重复执行的次数")
        hint.setStyleSheet(f"font-size:{sf.FONT_HINT}px; color:{sf.hint_text({})};")  # 提示灰固定色，各主题通用
        layout.addWidget(hint)
        layout.addStretch()

        btn_row = QHBoxLayout()
        btn_row.addStretch()
        ok_btn = styled_primary(QPushButton("确定"))
        ok_btn.setCursor(Qt.PointingHandCursor)
        ok_btn.setFixedHeight(sf.BTN_H_LARGE)
        ok_btn.clicked.connect(self._on_ok)
        ok_btn.setDefault(True)  # Enter 直接触发确定
        cancel_btn = styled_secondary(QPushButton("取消"))
        cancel_btn.setCursor(Qt.PointingHandCursor)
        cancel_btn.setFixedHeight(sf.BTN_H_LARGE)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

        # 红框提示在用户修改内容时立即清除（恢复默认边框）
        self._name_edit.textChanged.connect(
            lambda: self._name_edit.setStyleSheet(""))
        self._commands_edit.textChanged.connect(
            lambda: self._commands_edit.setStyleSheet(""))

    def _load_values(self):
        if self._shortcut:
            self._name_edit.setText(self._shortcut.name)
            self._commands_edit.setPlainText("\n".join(self._shortcut.commands))
            self._interval_spin.setValue(self._shortcut.interval)
            self._loop_spin.setValue(self._shortcut.loop_count)

    def _on_ok(self):
        name = self._name_edit.text().strip()
        if not name:
            self._name_edit.setStyleSheet("border: 1px solid #C62828;")
            self._name_edit.setFocus()
            return
        commands_text = self._commands_edit.toPlainText()
        commands = [line.strip() for line in commands_text.splitlines() if line.strip()]
        if not commands:
            self._commands_edit.setStyleSheet("border: 1px solid #C62828;")
            self._commands_edit.setFocus()
            return
        self._result = {"name": name, "commands": commands, "interval": self._interval_spin.value(), "loop_count": self._loop_spin.value()}
        self.accept()

    def get_values(self):
        return self._result

    @staticmethod
    def show_dialog(parent, shortcut, group_id):
        dialog = ShortcutEditDialog(parent, shortcut, group_id)
        if dialog.exec() == QDialog.Accepted:
            return dialog.get_values()
        return None
