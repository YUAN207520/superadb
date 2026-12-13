"""诊断用例编辑弹窗

从 diag_panel.py 拆出。原先通过 DiagPanel._mono_font() 取等宽字体，
拆出后自带同名工具函数，避免弹窗反向依赖面板类。
"""
import uuid

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from ...core.models.diag_case import (
    MODE_INTERVAL,
    MODE_ONCE,
    MODE_PERIODIC,
    DiagCase,
    normalize_hex,
)
from ..widgets import style_factory as sf


def mono_font():
    """等宽字体（HEX 输入框用）"""
    from PySide6.QtGui import QFont
    f = QFont("Consolas")
    f.setStyleHint(QFont.Monospace)
    f.setPointSize(10)
    return f


class DiagCaseEditDialog(QDialog):
    """诊断用例编辑弹窗"""

    def __init__(self, parent, case=None):
        super().__init__(parent)
        self._case = case
        self._result = None
        # 取主窗口当前主题色；父级不可用时退化为空字典（hint_text 有默认值）
        self._colors = getattr(parent, "_colors", None) or {}
        self._init_ui()
        self._load_values()
        from ..widgets.ui_helpers import apply_dialog_theme
        apply_dialog_theme(self)

    def _init_ui(self):
        self.setWindowTitle("编辑诊断用例" if self._case else "新增诊断用例")
        self.setFixedSize(560, 560)
        self.setModal(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 20)
        form = QFormLayout()
        form.setSpacing(12)

        self._group_edit = QLineEdit()
        self._group_edit.setPlaceholderText("执行项分组，如：流程准备")
        form.addRow("分组：", self._group_edit)

        self._name_edit = QLineEdit()
        self._name_edit.setMaxLength(48)
        self._name_edit.setPlaceholderText("工序名，如：切换扩展会话")
        form.addRow("名称：", self._name_edit)

        self._req_edit = QLineEdit()
        self._req_edit.setFont(mono_font())
        self._req_edit.setPlaceholderText("如 10 03（支持 XX/YY 占位符）")
        form.addRow("请求 HEX：", self._req_edit)

        self._expect_edit = QLineEdit()
        self._expect_edit.setFont(mono_font())
        self._expect_edit.setPlaceholderText("正响应前缀，如 50 03；留空=只发不判")
        form.addRow("期望响应：", self._expect_edit)

        self._mode_combo = QComboBox()
        self._mode_combo.addItem("单次", MODE_ONCE)
        self._mode_combo.addItem("间隔发送", MODE_INTERVAL)
        self._mode_combo.addItem("周期保活（如 3E 80）", MODE_PERIODIC)
        form.addRow("发送模式：", self._mode_combo)

        self._interval_spin = QDoubleSpinBox()
        self._interval_spin.setRange(0.0, 60.0)
        self._interval_spin.setDecimals(1)
        self._interval_spin.setSuffix(" 秒")
        form.addRow("帧间隔：", self._interval_spin)

        self._period_spin = QDoubleSpinBox()
        self._period_spin.setRange(0.1, 3600.0)
        self._period_spin.setDecimals(1)
        self._period_spin.setValue(2.0)
        self._period_spin.setSuffix(" 秒")
        form.addRow("保活周期：", self._period_spin)

        self._fc_edit = QLineEdit()
        self._fc_edit.setFont(mono_font())
        self._fc_edit.setPlaceholderText("收到首帧后补发，如 30 00 32；留空=无")
        form.addRow("流控帧：", self._fc_edit)

        self._timeout_spin = QDoubleSpinBox()
        self._timeout_spin.setRange(0.1, 60.0)
        self._timeout_spin.setDecimals(1)
        self._timeout_spin.setValue(2.0)
        self._timeout_spin.setSuffix(" 秒")
        form.addRow("响应超时：", self._timeout_spin)

        self._project_edit = QLineEdit()
        self._project_edit.setPlaceholderText("项目标记，如 C281 / 国内（可选）")
        form.addRow("项目：", self._project_edit)

        self._note_edit = QLineEdit()
        self._note_edit.setPlaceholderText("备注（可选）")
        form.addRow("备注：", self._note_edit)
        layout.addLayout(form)

        hint = QLabel("请求支持 XX/YY 占位符（运行前需填实际值）；期望响应按前缀匹配")
        hint.setStyleSheet(sf.hint_label_style(self._colors or {}))
        layout.addWidget(hint)
        layout.addStretch()

        from ..widgets.ui_helpers import styled_primary, styled_secondary
        row = QHBoxLayout()
        row.addStretch()
        ok_btn = styled_primary(QPushButton("确定"))
        ok_btn.setFixedHeight(sf.BTN_H_LARGE)
        ok_btn.clicked.connect(self._on_ok)
        cancel_btn = styled_secondary(QPushButton("取消"))
        cancel_btn.setFixedHeight(sf.BTN_H_LARGE)
        cancel_btn.clicked.connect(self.reject)
        row.addWidget(ok_btn)
        row.addWidget(cancel_btn)
        layout.addLayout(row)

    def _load_values(self):
        if not self._case:
            return
        c = self._case
        self._group_edit.setText(c.group)
        self._name_edit.setText(c.name)
        self._req_edit.setText(c.request)
        self._expect_edit.setText(c.expect)
        idx = self._mode_combo.findData(c.send_mode)
        self._mode_combo.setCurrentIndex(max(0, idx))
        self._interval_spin.setValue(c.send_interval)
        self._period_spin.setValue(c.periodic_period)
        self._fc_edit.setText(c.flow_control)
        self._timeout_spin.setValue(c.timeout)
        self._project_edit.setText(c.project)
        self._note_edit.setText(c.note)

    def _on_ok(self):
        name = self._name_edit.text().strip()
        req = normalize_hex(self._req_edit.text().strip())
        if not name:
            self._name_edit.setStyleSheet("border:1px solid #C62828;")
            self._name_edit.setFocus()
            return
        if not req:
            self._req_edit.setStyleSheet("border:1px solid #C62828;")
            self._req_edit.setFocus()
            return
        keep_id = self._case.id if self._case else uuid.uuid4().hex[:8]
        self._result = DiagCase(
            id=keep_id,
            group=self._group_edit.text().strip(),
            name=name,
            request=req,
            expect=normalize_hex(self._expect_edit.text().strip()),
            send_mode=self._mode_combo.currentData(),
            send_interval=self._interval_spin.value(),
            periodic_period=self._period_spin.value(),
            flow_control=normalize_hex(self._fc_edit.text().strip()),
            note=self._note_edit.text().strip(),
            project=self._project_edit.text().strip(),
            timeout=self._timeout_spin.value(),
        )
        self.accept()

    def get_result(self):
        return self._result

    @staticmethod
    def show_dialog(parent, case=None):
        dlg = DiagCaseEditDialog(parent, case)
        if dlg.exec() == QDialog.Accepted:
            return dlg.get_result()
        return None
