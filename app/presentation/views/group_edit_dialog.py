"""分组编辑弹窗"""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QFormLayout, QHBoxLayout, QLineEdit, QPushButton, QVBoxLayout

from ..widgets.ui_helpers import apply_dialog_theme, styled_primary, styled_secondary


class GroupEditDialog(QDialog):
    def __init__(self, parent, name=""):
        super().__init__(parent)
        self._result = None
        self._init_ui(name)
        apply_dialog_theme(self)

    def _init_ui(self, name):
        self.setWindowTitle("编辑分组")
        self.setMinimumSize(320, 130)
        self.setModal(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        form = QFormLayout()
        self._name_edit = QLineEdit(name)
        self._name_edit.setPlaceholderText("分组名称")
        # 红框提示在用户修改文本时立即清除（恢复主题默认边框）
        self._name_edit.textChanged.connect(
            lambda: self._name_edit.setStyleSheet(""))
        form.addRow("名称：", self._name_edit)
        layout.addLayout(form)
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        ok_btn = styled_primary(QPushButton("确定"))
        ok_btn.setCursor(Qt.PointingHandCursor)
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = styled_secondary(QPushButton("取消"))
        cancel_btn.setCursor(Qt.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        ok_btn.setDefault(True)  # Enter 直接触发确定
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

    def _on_ok(self):
        name = self._name_edit.text().strip()
        if not name:
            # 名称为空不关闭，红框提示
            self._name_edit.setStyleSheet("border: 1px solid #C62828;")
            self._name_edit.setFocus()
            return
        self._result = name
        self.accept()

    @staticmethod
    def show_dialog(parent, name=""):
        dialog = GroupEditDialog(parent, name)
        if dialog.exec() == QDialog.Accepted:
            return dialog._result
        return None
