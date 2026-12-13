"""测试模块选择弹窗
应用列表 + 搜索 + 全选/反选 + 导入黑/白名单 + 确定"""
import os
import re

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
)

from ..widgets import style_factory as sf
from ..widgets.ui_helpers import apply_dialog_theme, styled_primary, styled_secondary


class ModuleSelectDialog(QDialog):
    """测试模块选择弹窗"""

    # Android 包名格式：字母/下划线开头，含字母数字下划线点，至少一段
    _PKG_RE = re.compile(r'^[a-zA-Z_][\w]*(?:\.[a-zA-Z_][\w]*)+$', re.ASCII)

    def __init__(self, parent, packages: list[tuple[str, str]], selected: list[str] | None = None):
        """
        packages: [(包名, 类型标记)]
        selected: 已选中的包名列表（用于回显）
        """
        super().__init__(parent)
        self._packages = packages
        self._selected_set = set(selected or [])
        self._result: list[str] | None = None
        # 搜索防抖：连续按键合并为一次过滤，避免千级列表逐键全量扫描
        self._filter_timer = QTimer(self)
        self._filter_timer.setSingleShot(True)
        self._filter_timer.setInterval(150)
        self._filter_timer.timeout.connect(self._on_filter)
        self._init_ui()
        self._populate()
        apply_dialog_theme(self)
        # 可缩放窗口的最小尺寸，防止拖得过小列表不可用
        self.setMinimumSize(420, 360)

    def _init_ui(self):
        self.setWindowTitle("选择测试模块")
        self.resize(560, 520)
        self.setModal(True)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)

        # 顶部：搜索 + 全选/反选
        top = QHBoxLayout()
        top.setSpacing(8)
        self._search = QLineEdit()
        self._search.setPlaceholderText("搜索应用包名...")
        self._search.setFixedHeight(30)
        self._search.textChanged.connect(lambda _t: self._filter_timer.start())
        top.addWidget(self._search, 1)

        self._sys_check = QCheckBox("含系统应用")
        self._sys_check.setChecked(True)
        self._sys_check.toggled.connect(self._on_filter)
        top.addWidget(self._sys_check)

        self._all_btn = QPushButton("全选")
        self._all_btn.setFixedHeight(30)
        self._all_btn.setCursor(Qt.PointingHandCursor)
        self._all_btn.clicked.connect(lambda: self._set_all_visible(True))
        top.addWidget(self._all_btn)

        self._none_btn = QPushButton("全不选")
        self._none_btn.setFixedHeight(30)
        self._none_btn.setCursor(Qt.PointingHandCursor)
        self._none_btn.clicked.connect(lambda: self._set_all_visible(False))
        top.addWidget(self._none_btn)
        layout.addLayout(top)

        # 列表
        self._list = QListWidget()
        self._list.setSelectionMode(QListWidget.NoSelection)
        # 增量维护选中计数：单点勾选时 O(1) 更新，避免 itemChanged 触发 O(n) 全量重数
        self._checked_count = 0
        self._list.itemChanged.connect(self._on_item_changed)
        layout.addWidget(self._list, 1)

        # 选中计数
        self._count_label = QLabel("已选 0 个")
        self._count_label.setStyleSheet(sf.hint_label_style({}))
        layout.addWidget(self._count_label)

        # 名单导入行
        list_row = QHBoxLayout()
        list_row.setSpacing(8)
        self._white_btn = QPushButton("导入白名单")
        self._white_btn.setFixedHeight(30)
        self._white_btn.setCursor(Qt.PointingHandCursor)
        self._white_btn.clicked.connect(lambda: self._import_list(True))
        list_row.addWidget(self._white_btn)

        self._black_btn = QPushButton("导入黑名单")
        self._black_btn.setFixedHeight(30)
        self._black_btn.setCursor(Qt.PointingHandCursor)
        self._black_btn.clicked.connect(lambda: self._import_list(False))
        list_row.addWidget(self._black_btn)

        self._export_btn = QPushButton("导出当前选中")
        self._export_btn.setFixedHeight(30)
        self._export_btn.setCursor(Qt.PointingHandCursor)
        self._export_btn.clicked.connect(self._export_selected)
        list_row.addWidget(self._export_btn)
        list_row.addStretch()
        layout.addLayout(list_row)

        # 底部按钮
        btn_row = QHBoxLayout()
        btn_row.addStretch()
        ok_btn = styled_primary(QPushButton("确定"))
        ok_btn.setFixedHeight(34)
        ok_btn.setCursor(Qt.PointingHandCursor)
        ok_btn.clicked.connect(self._on_ok)
        ok_btn.setDefault(True)  # Enter 直接触发确定
        cancel_btn = styled_secondary(QPushButton("取消"))
        cancel_btn.setFixedHeight(34)
        cancel_btn.setCursor(Qt.PointingHandCursor)
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(ok_btn)
        btn_row.addWidget(cancel_btn)
        layout.addLayout(btn_row)

    def _populate(self):
        """填充列表"""
        self._list.blockSignals(True)
        self._list.setUpdatesEnabled(False)  # 批量构建期间禁重绘，1000+ 项时显著提速
        self._list.clear()
        checked = 0
        for name, ptype in self._packages:
            item = QListWidgetItem(f"[{ptype}] {name}")
            item.setData(Qt.UserRole, name)
            item.setData(Qt.UserRole + 1, ptype)
            is_checked = name in self._selected_set
            item.setCheckState(Qt.Checked if is_checked else Qt.Unchecked)
            if is_checked:
                checked += 1
            self._list.addItem(item)
        self._checked_count = checked
        self._list.setUpdatesEnabled(True)
        self._list.blockSignals(False)
        if not self._packages:
            # 空态提示：扫描到 0 个应用时避免用户面对空白列表不知原因
            tip = QListWidgetItem("未扫描到任何应用，请先在 Monkey 面板扫描设备")
            tip.setFlags(Qt.NoItemFlags)  # 不可选不可勾
            self._list.addItem(tip)
        self._update_count()

    def _on_item_changed(self, item):
        """单点勾选变化：O(1) 增量更新计数"""
        if item.checkState() == Qt.Checked:
            self._checked_count += 1
        else:
            self._checked_count = max(0, self._checked_count - 1)
        self._count_label.setText(f"已选 {self._checked_count} 个")

    def _on_filter(self):
        """按搜索文本与系统应用开关过滤显示"""
        text = self._search.text().strip().lower()
        show_sys = self._sys_check.isChecked()
        # 批量隐藏/显示期间禁重绘：逐项 setHidden 各触发一次 relayout，
        # 1000+ 项时每键全量重绘造成输入卡顿
        self._list.setUpdatesEnabled(False)
        for i in range(self._list.count()):
            item = self._list.item(i)
            name = item.data(Qt.UserRole) or ""
            ptype = item.data(Qt.UserRole + 1) or ""
            match_text = (not text) or (text in name.lower())
            match_sys = show_sys or (ptype != "system")
            item.setHidden(not (match_text and match_sys))
        self._list.setUpdatesEnabled(True)

    def _set_all_visible(self, checked: bool):
        """全选/全不选当前可见项"""
        state = Qt.Checked if checked else Qt.Unchecked
        # 批量操作前屏蔽 itemChanged 信号，避免逐项触发计数
        self._list.blockSignals(True)
        self._list.setUpdatesEnabled(False)
        checked = 0
        for i in range(self._list.count()):
            item = self._list.item(i)
            # 跳过无数据项（空态提示项 NoItemFlags 不可交互，但程序化
            # setCheckState 仍会生效，导致 _on_ok 把 None 放进结果列表）
            if item.data(Qt.UserRole) is None:
                continue
            if not item.isHidden():
                item.setCheckState(state)
            if item.checkState() == Qt.Checked:
                checked += 1
        self._checked_count = checked
        self._list.setUpdatesEnabled(True)
        self._list.blockSignals(False)
        self._update_count()

    def _update_count(self):
        self._count_label.setText(f"已选 {self._checked_count} 个")

    def _import_list(self, is_white: bool):
        """导入名单文件：白名单=只勾选名单内；黑名单=取消勾选名单内"""
        title = "导入白名单" if is_white else "导入黑名单"
        path, _ = QFileDialog.getOpenFileName(self, title, os.path.expanduser("~"), "文本文件 (*.txt);;所有文件 (*)")
        if not path:
            return
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                raw_lines = [line.strip() for line in f if line.strip()]
        except Exception as e:
            self._count_label.setText(f"读取失败: {e}")
            return

        # 限制行数，防止超大文件内存溢出
        trunc_hint = ""
        if len(raw_lines) > 50000:
            raw_lines = raw_lines[:50000]
            trunc_hint = "，文件超 50000 行仅导入前 50000 行"

        # 校验包名格式，过滤非法行（防注入）
        names = set()
        invalid = 0
        for ln in raw_lines:
            if self._PKG_RE.match(ln):
                names.add(ln)
            else:
                invalid += 1

        # 批量改勾选前屏蔽信号，避免逐项触发计数
        kind = "白名单" if is_white else "黑名单"
        skip_hint = f"，跳过非法行 {invalid}" if invalid else ""
        self._list.blockSignals(True)
        self._list.setUpdatesEnabled(False)
        checked = 0
        for i in range(self._list.count()):
            item = self._list.item(i)
            pkg = item.data(Qt.UserRole) or ""
            if is_white:
                # 白名单：仅名单内勾选，其余取消
                item.setCheckState(Qt.Checked if pkg in names else Qt.Unchecked)
            else:
                # 黑名单：名单内取消勾选
                if pkg in names:
                    item.setCheckState(Qt.Unchecked)
            if item.checkState() == Qt.Checked:
                checked += 1
        self._checked_count = checked
        self._list.setUpdatesEnabled(True)
        self._list.blockSignals(False)
        self._count_label.setText(f"已应用{kind}（{len(names)} 项{skip_hint}{trunc_hint}），已选 {checked} 个")

    def _export_selected(self):
        """把当前勾选的包名导出为 txt"""
        path, _ = QFileDialog.getSaveFileName(self, "导出选中模块", os.path.expanduser("~/monkey_modules.txt"), "文本文件 (*.txt)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                for i in range(self._list.count()):
                    item = self._list.item(i)
                    if item.checkState() == Qt.Checked:
                        f.write((item.data(Qt.UserRole) or "") + "\n")
            self._count_label.setText(f"已导出到: {path}")
        except Exception as e:
            self._count_label.setText(f"导出失败: {e}")

    def _on_ok(self):
        # 跳过无 UserRole 数据的项（空态提示项），防止 None 混入结果
        self._result = [
            self._list.item(i).data(Qt.UserRole)
            for i in range(self._list.count())
            if self._list.item(i).data(Qt.UserRole) is not None
            and self._list.item(i).checkState() == Qt.Checked
        ]
        self.accept()

    def get_selected(self) -> list[str] | None:
        return self._result

    @staticmethod
    def show_dialog(parent, packages: list[tuple[str, str]], selected: list[str] | None = None) -> list[str] | None:
        """弹出模块选择对话框，返回选中包名列表或 None"""
        dlg = ModuleSelectDialog(parent, packages, selected)
        if dlg.exec() == QDialog.Accepted:
            return dlg.get_selected()
        return None
