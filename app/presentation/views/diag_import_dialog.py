"""诊断用例 Excel 导入：解析后台线程 + 预览弹窗

从 diag_panel.py 拆出——预览弹窗只依赖用例模型与样式，与面板主体
状态无关，独立成文件便于单独测试与复用。
"""
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTextEdit,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from ...core.models.diag_case import MODE_INTERVAL, MODE_ONCE, MODE_PERIODIC
from ..widgets import style_factory as sf


class ExcelImportWorker(QThread):
    """Excel 解析后台线程（openpyxl 读大文件耗时数秒，不能阻塞主线程）"""

    done = Signal(list, list)    # (cases, skipped: [(sheet, 行号, 原因)])
    failed = Signal(str)         # 错误说明

    def __init__(self, path: str, parent=None):
        super().__init__(parent)
        self._path = path

    def run(self):
        try:
            from ...core.services.diag_importer import import_pts_excel_detailed
            result = import_pts_excel_detailed(self._path)
            self.done.emit(result.cases, result.skipped)
        except Exception as e:
            self.failed.emit(f"解析 Excel 失败: {e}\n请确认是有效的 .xlsx 文件")


class ImportPreviewDialog(QDialog):
    """导入预览：先看解析结果再决定是否写入用例列表。

    之前的流程是 QMessageBox 三选，用户看不到具体解析出了什么；
    一旦模板写法有偏差（列错位、指令被截断），只能导入后再逐条翻。
    这里用表格展示「分组/工序/请求/期望/模式」，并把跳过的行与原因
    放在下方，确认无误后再点「追加」或「覆盖」。
    """

    MODE_TEXT = {
        MODE_ONCE: "单次",
        MODE_INTERVAL: "间隔",
        MODE_PERIODIC: "周期",
    }

    def __init__(self, cases: list, skipped: list, existing: int, parent=None):
        super().__init__(parent)
        self.setWindowTitle("导入预览")
        self.resize(980, 620)
        self._action = "cancel"     # append / replace / cancel

        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        head = QLabel(
            f"识别到 {len(cases)} 条用例，跳过 {len(skipped)} 行。"
            f"当前已有 {existing} 条用例。")
        head.setStyleSheet(sf.body_label_style() + "font-weight:600;")
        layout.addWidget(head)

        # ---- 用例表格 ----
        self._table = QTreeWidget()
        self._table.setRootIsDecorated(False)
        self._table.setAlternatingRowColors(True)
        self._table.setColumnCount(6)
        self._table.setHeaderLabels(
            ["分组", "工序", "请求", "期望", "模式", "备注"])
        for c in cases:
            if c.send_mode == MODE_INTERVAL:
                mode = f"{self.MODE_TEXT[c.send_mode]} {c.send_interval:g}s"
            elif c.send_mode == MODE_PERIODIC:
                mode = f"{self.MODE_TEXT[c.send_mode]} {c.periodic_period:g}s"
            else:
                mode = self.MODE_TEXT.get(c.send_mode, c.send_mode)
            item = QTreeWidgetItem([
                c.group or "-", c.name, c.request,
                c.expect or "-", mode, c.note or "",
            ])
            for i in range(6):
                item.setToolTip(i, item.text(i))
            self._table.addTopLevelItem(item)
        hdr = self._table.header()
        hdr.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(1, QHeaderView.Stretch)
        hdr.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hdr.setSectionResizeMode(5, QHeaderView.Stretch)
        layout.addWidget(self._table, 3)

        # ---- 跳过明细 ----
        if skipped:
            from ...core.services.diag_importer import SKIP_REASON_TEXT
            agg: dict = {}
            for _, _, reason in skipped:
                agg[reason] = agg.get(reason, 0) + 1
            agg_text = "；".join(
                f"{r}：{n} 行（{SKIP_REASON_TEXT.get(r, '')}）"
                for r, n in sorted(agg.items(), key=lambda kv: -kv[1]))
            skip_label = QLabel(f"跳过的行（{len(skipped)} 行）— {agg_text}")
            skip_label.setWordWrap(True)
            skip_label.setStyleSheet(
                f"font-size:{sf.FONT_HINT}px;color:{sf.hint_text(self._colors_guess())};")
            layout.addWidget(skip_label)

            self._skip_list = QTextEdit()
            self._skip_list.setReadOnly(True)
            self._skip_list.setPlainText("\n".join(
                f"{sheet} 第 {row} 行：{reason}"
                for sheet, row, reason in skipped[:500]))
            self._skip_list.setMaximumHeight(120)
            layout.addWidget(self._skip_list, 1)

        # ---- 按钮 ----
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        self._append_btn = QPushButton(f"追加（共 {existing + len(cases)} 条）")
        self._replace_btn = QPushButton(f"覆盖现有（仅 {len(cases)} 条）")
        self._cancel_btn = QPushButton("取消")
        self._append_btn.setEnabled(bool(cases))
        self._replace_btn.setEnabled(bool(cases))
        for b in (self._append_btn, self._replace_btn, self._cancel_btn):
            b.setFixedHeight(sf.BTN_H)
            b.setCursor(Qt.PointingHandCursor)
        self._append_btn.setDefault(True)
        self._append_btn.clicked.connect(self._on_append)
        self._replace_btn.clicked.connect(self._on_replace)
        self._cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(self._cancel_btn)
        btn_row.addWidget(self._replace_btn)
        btn_row.addWidget(self._append_btn)
        layout.addLayout(btn_row)

    def _colors_guess(self) -> dict:
        return self.parent()._colors if self.parent() is not None and \
            hasattr(self.parent(), "_colors") else {}

    def _on_append(self):
        self._action = "append"
        self.accept()

    def _on_replace(self):
        self._action = "replace"
        self.accept()

    @property
    def action(self) -> str:
        return self._action
