"""单个分组控件"""
from PySide6.QtCore import Qt
from PySide6.QtGui import QAction, QColor, QPalette
from PySide6.QtWidgets import (
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMenu,
    QPushButton,
    QVBoxLayout,
    QWidget,
)


class _HoverButton(QPushButton):
    """自定义按钮：用 enterEvent/leaveEvent 控制 hover 样式
    避免 QSS :hover 在右键菜单阻塞期间无法清除的问题"""

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self._normal_style = ""
        self._hover_style = ""

    def set_styles(self, normal_style, hover_style):
        self._normal_style = normal_style
        self._hover_style = hover_style
        self.setStyleSheet(self._normal_style)

    def enterEvent(self, event):
        if self.isEnabled() and self._hover_style:
            self.setStyleSheet(self._hover_style)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.setStyleSheet(self._normal_style)
        super().leaveEvent(event)

    def force_clear_hover(self):
        """强制恢复普通样式（右键菜单弹出前后调用）"""
        self.setStyleSheet(self._normal_style)


class ShortcutGroupWidget(QWidget):
    def __init__(self, group, execution_svc, on_run, on_edit, on_add, on_delete, on_edit_group, on_delete_group, parent=None, on_busy=None):
        super().__init__(parent)
        self._group = group
        self._execution_svc = execution_svc
        self._on_run = on_run
        self._on_edit = on_edit
        self._on_add = on_add
        self._on_delete = on_delete
        self._on_edit_group = on_edit_group
        self._on_delete_group = on_delete_group
        self._on_busy = on_busy  # 执行进行中点击快捷键时的提示回调（可选）
        self._buttons = []
        self._colors = {}
        self._is_default = (group.id == "default")
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 8, 10, 8)
        layout.setSpacing(6)
        header = QHBoxLayout()
        self._title_label = QLabel(self._group.name)
        self._title_label.setStyleSheet("font-size:12px; font-weight:bold;")
        header.addWidget(self._title_label)
        header.addStretch()
        self._edit_group_btn = QPushButton("编辑分组")
        self._edit_group_btn.setFixedHeight(22)
        self._edit_group_btn.setCursor(Qt.PointingHandCursor)
        self._edit_group_btn.clicked.connect(lambda: self._on_edit_group(self._group.id, self._group.name))
        header.addWidget(self._edit_group_btn)
        self._del_group_btn = QPushButton("删除分组")
        self._del_group_btn.setFixedHeight(22)
        self._del_group_btn.setCursor(Qt.PointingHandCursor)
        self._del_group_btn.clicked.connect(lambda: self._on_delete_group(self._group.id))
        # 默认分组不显示删除按钮
        if self._is_default:
            self._del_group_btn.setVisible(False)
        header.addWidget(self._del_group_btn)
        layout.addLayout(header)
        self._grid_container = QWidget()
        # 固定网格容器宽度（3列×110px + 2×6px间距），紧凑布局避免拖动时列重算
        self._grid_container.setFixedWidth(3 * 110 + 2 * 6)
        self._grid_layout = QGridLayout(self._grid_container)
        self._grid_layout.setContentsMargins(0, 0, 0, 0)
        self._grid_layout.setSpacing(6)
        # 禁止网格吸收多余空间，防止拖动时列单元间隙变化
        self._grid_layout.setSizeConstraint(QLayout.SetFixedSize)
        layout.addWidget(self._grid_container)
        self._refresh_buttons()
        self._add_btn = QPushButton("+ 添加快捷键")
        self._add_btn.setFixedHeight(26)
        self._add_btn.setCursor(Qt.PointingHandCursor)
        self._add_btn.clicked.connect(lambda: self._on_add(self._group.id))
        layout.addWidget(self._add_btn)

    def _refresh_buttons(self):
        for btn in self._buttons:
            btn.setParent(None)
            btn.deleteLater()
        self._buttons.clear()
        cols = 3
        for i, sc in enumerate(self._group.shortcuts):
            btn = _HoverButton(sc.name)
            btn.setFixedHeight(32)
            btn.setFixedWidth(110)
            btn.setCursor(Qt.PointingHandCursor)
            btn.clicked.connect(lambda checked, s=sc: self._on_click(s))
            btn.setContextMenuPolicy(Qt.CustomContextMenu)
            btn.customContextMenuRequested.connect(lambda pos, s=sc, b=btn: self._show_context_menu(b, s))
            self._grid_layout.addWidget(btn, i // cols, i % cols)
            self._buttons.append(btn)
        if self._colors:
            self._apply_button_colors()

    @property
    def group(self):
        """当前分组数据（供外部做增量比对）"""
        return self._group

    def update_group(self, group):
        """原地更新分组内容，不销毁控件（避免整页重建的闪烁与滚动跳变）"""
        self._group = group
        self._title_label.setText(group.name)
        self._refresh_buttons()

    def _on_click(self, shortcut):
        if self._execution_svc.is_running():
            # 静默 return 用户会以为按钮失灵——改为回调上抛提示，
            # 由 AdbPanel 输出到控制台可见
            if self._on_busy:
                self._on_busy(shortcut)
            return
        self._on_run(shortcut)

    def _show_context_menu(self, btn, shortcut):
        # 弹出前强制恢复普通样式，清除 hover 高亮
        btn.force_clear_hover()

        menu = QMenu(self)
        edit_action = QAction("编辑", self)
        edit_action.triggered.connect(lambda: self._on_edit(self._group.id, shortcut))
        menu.addAction(edit_action)
        del_action = QAction("删除", self)
        del_action.triggered.connect(lambda: self._on_delete(shortcut.id))
        menu.addAction(del_action)
        # 弹在鼠标当前位置，避免菜单覆盖按钮
        from PySide6.QtGui import QCursor
        menu.exec(QCursor.pos())
        menu.deleteLater()
        # 菜单关闭后再次清除 hover
        btn.force_clear_hover()

    def _apply_button_colors(self):
        accent = self._colors.get("accent", "#2196F3")
        accent_hover = self._colors.get("accent_hover", "#64B5F6")
        accent_pressed = self._colors.get("accent_pressed", "#1565C0")
        button_bg = self._colors.get("button_bg", "#E8F1FA")
        panel_fg = self._colors.get("panel_fg", "#37474F")
        normal_style = (
            "QPushButton{background-color:" + button_bg + ";color:" + panel_fg + ";border:2px solid " + accent + ";border-radius:6px;font-size:11px;font-weight:600;padding:0px 4px;}"
        )
        hover_style = (
            "QPushButton{background-color:" + accent_hover + ";color:" + panel_fg + ";border:2px solid " + accent_pressed + ";border-radius:6px;font-size:11px;font-weight:600;padding:0px 4px;}"
        )
        for btn in self._buttons:
            btn.set_styles(normal_style, hover_style)

    def apply_colors(self, colors):
        self._colors = colors
        card_bg = colors.get("card_bg", "#FFFFFF")
        card_border = colors.get("card_border", "#E0E8F0")
        panel_fg = colors.get("panel_fg", "#37474F")
        accent = colors.get("accent", "#2196F3")
        button_bg = colors.get("button_bg", "#E8F1FA")
        # 卡片背景用 QPalette（避免拖动抖动），边框用 QSS
        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(card_bg))
        self.setPalette(pal)
        self.setObjectName("groupCard")
        self.setStyleSheet("QWidget#groupCard{border:1px solid " + card_border + ";border-radius:10px;}")
        self._title_label.setStyleSheet("font-size:12px; font-weight:bold; color:" + panel_fg + ";")
        small = "QPushButton{background-color:" + button_bg + ";color:" + panel_fg + ";border:none;border-radius:4px;font-size:10px;padding:2px 8px;}QPushButton:hover{background-color:" + accent + ";color:white;}"
        self._edit_group_btn.setStyleSheet(small)
        self._del_group_btn.setStyleSheet(small)
        self._add_btn.setStyleSheet("QPushButton{background-color:" + button_bg + ";color:" + accent + ";border:1px dashed " + accent + ";border-radius:6px;font-size:11px;font-weight:600;}QPushButton:hover{background-color:" + accent + ";color:white;}")
        self._apply_button_colors()
