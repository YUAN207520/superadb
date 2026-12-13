"""
左侧导航栏
深色（深灰蓝渐变）侧边导航：软件标题 / 设备识别下拉 / 可折叠功能分组 / 设置入口
- nav_selected(int)：请求切换到堆栈面板索引（与 MainView._stack 对应）
- 设备下拉由 MainView 注入管理（refresh_devices / get_selected_device）
"""

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QFrame, QLabel, QPushButton, QVBoxLayout, QWidget

from .icon_library import IconLib
from .styled_combo_box import StyledComboBox

# 深色导航配色（固定，不随主题切换——设计稿为深灰蓝渐变）
NAV_BG_TOP = "#2B3A4E"
NAV_BG_BOTTOM = "#1E2937"
NAV_FG = "#B8C4D0"
NAV_FG_DIM = "#7A8A9A"
NAV_HOVER_BG = "#3A4C63"
# 悬停提亮色：对 NAV_BG_BOTTOM(#1E2937) 的对比度 3.03:1（NAV_HOVER_BG 仅 1.68:1）。
# 侧栏是竖向渐变，按钮集中在最暗的底端，弱色差在深底上几乎不可见。
NAV_HOVER_BG_STRONG = "#5A7396"
NAV_ITEM_RADIUS = 8


class _NavGroup(QFrame):
    """分组：标题 + 子项按钮列表（固定展开，不可折叠）"""

    def __init__(self, title: str, parent=None):
        super().__init__(parent)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)

        self._header = QPushButton(title)
        self._header.setCursor(Qt.PointingHandCursor)
        self._header._is_header = True
        layout.addWidget(self._header)

        self._body = QWidget()
        body_layout = QVBoxLayout(self._body)
        body_layout.setContentsMargins(10, 0, 0, 0)  # 子项缩进
        body_layout.setSpacing(2)
        self._body_layout = body_layout
        layout.addWidget(self._body)
        # 记录上次应用的 QSS：内容未变时跳过 setStyleSheet，
        # 避免触发 StyleChange→repolish 把正在悬停的高亮刷掉（见 _apply_settings_qss）
        self._applied_item_qss = None

        self.apply_colors({})

    def add_item(self, label: str, index: int, icon=None):
        btn = QPushButton(label)
        if icon is not None:
            btn.setIcon(icon)
            btn.setIconSize(QSize(16, 16))
        btn.setCursor(Qt.PointingHandCursor)
        btn.setCheckable(True)
        btn.setAutoExclusive(False)
        btn._nav_index = index
        self._body_layout.addWidget(btn)
        # 若分组颜色已应用过，新加入的按钮必须补上，否则它是裸默认样式
        if self._applied_item_qss:
            btn.setStyleSheet(self._applied_item_qss)
        return btn

    def apply_colors(self, colors: dict):
        accent = colors.get("accent", "#2196F3")
        header = f"""
            QPushButton {{
                background: transparent;
                color: {NAV_FG};
                border: none;
                border-radius: {NAV_ITEM_RADIUS}px;
                font-size: 12px;
                font-weight: 600;
                padding: 6px 10px;
                text-align: left;
            }}
            QPushButton:hover {{ color: #FFFFFF; }}
        """
        self._header.setStyleSheet(header)

        item = f"""
            QPushButton {{
                background: transparent;
                color: {NAV_FG};
                border: none;
                border-radius: {NAV_ITEM_RADIUS}px;
                font-size: 12px;
                padding: 7px 10px;
                text-align: left;
            }}
            QPushButton:checked {{
                background-color: {accent};
                color: white;
                font-weight: 600;
            }}
            QPushButton:pressed {{
                background-color: {NAV_HOVER_BG_STRONG};
                color: #FFFFFF;
            }}
            /* :hover 必须排在所有伪状态规则的最后。
               QSS 层叠规则：特异性相同时「后定义者胜出」，而 :hover 与
               :checked / :pressed 的特异性完全相同。若 :hover 写在前面，
               按钮一进入选中态，:checked 的 background-color 就会盖掉悬停
               底色 —— 表现为「鼠标停在按钮上却没有悬浮效果」，且切到别的
               页面（不选中）时又恢复正常，即用户反馈的「偶尔失效」。
               放在最后可保证悬停时无条件生效。 */
            QPushButton:hover {{
                background-color: {NAV_HOVER_BG_STRONG};
                color: #FFFFFF;
            }}
        """
        for i in range(self._body_layout.count()):
            w = self._body_layout.itemAt(i).widget()
            if isinstance(w, QPushButton) and w.styleSheet() != item:
                w.setStyleSheet(item)
        self._applied_item_qss = item


class SideNavBar(QFrame):
    """左侧导航栏"""

    nav_selected = Signal(int)   # 请求切换堆栈面板索引
    settings_clicked = Signal()  # 请求打开设置页

    WIDTH = 172

    def __init__(self, parent=None):
        super().__init__(parent)
        self._colors: dict = {}
        self._nav_buttons = []     # 所有功能项按钮（不含设置）
        self._settings_applied_qss = None   # 设置按钮上次应用的 QSS（去重签名）
        self._applied_nav_qss = None        # 导航栏自身 QSS（去重，避免级联 repolish）

        self.setFixedWidth(self.WIDTH)
        self._init_ui()
        self.apply_colors({})

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(10, 14, 10, 12)
        layout.setSpacing(6)

        # 设备识别（窗口标题已显示软件名，导航栏不再重复）
        self._device_label = QLabel("设备识别")
        self._device_label.setStyleSheet(
            f"color:{NAV_FG_DIM}; font-size:11px; padding:6px 6px 2px 6px;"
        )
        layout.addWidget(self._device_label)

        self._device_combo = StyledComboBox()
        self._device_combo.setFixedHeight(30)
        self._device_combo.setCursor(Qt.PointingHandCursor)
        self._device_combo.setToolTip("选择目标 ADB 设备（截图/录屏/快捷键/Monkey 均生效）")
        layout.addWidget(self._device_combo)

        layout.addSpacing(8)

        # 分组：ADB 工具集（索引对应 MainView._stack：ADB=0 Monkey=1 内存写入=2 投屏=4）
        self._adb_group = _NavGroup("ADB工具集")
        self._nav_buttons.append(self._adb_group.add_item("ADB", 0, IconLib.terminal()))
        self._nav_buttons.append(self._adb_group.add_item("Monkey", 1, IconLib.monkey()))
        self._nav_buttons.append(self._adb_group.add_item("内存写入", 2, IconLib.disk()))
        self._nav_buttons.append(self._adb_group.add_item("投屏", 4, IconLib.cast()))
        layout.addWidget(self._adb_group)

        # 分组：串口（串口助手=3 诊断=5 CAN诊断=6）
        self._serial_group = _NavGroup("串口")
        self._nav_buttons.append(self._serial_group.add_item("串口助手", 3, IconLib.serial()))
        self._nav_buttons.append(self._serial_group.add_item("诊断测试", 5, IconLib.diag()))
        self._nav_buttons.append(self._serial_group.add_item("CAN诊断", 6, IconLib.diag()))
        layout.addWidget(self._serial_group)

        layout.addStretch()

        # 分割线 + 设置（置于串口助手下方）
        self._separator = QWidget()
        self._separator.setFixedHeight(1)
        layout.addWidget(self._separator)

        self._settings_btn = QPushButton("设置")
        self._settings_btn.setIcon(IconLib.settings(QColor(NAV_FG)))
        self._settings_btn.setIconSize(QSize(16, 16))
        self._settings_btn.setCursor(Qt.PointingHandCursor)
        # checkable：设置页在堆栈里同样占一个索引，点进来后要保留选中态
        # （与功能项一致），否则「设置」是唯一没有选中高亮的入口
        self._settings_btn.setCheckable(True)
        self._settings_btn.clicked.connect(self.settings_clicked.emit)
        layout.addWidget(self._settings_btn)

        # 功能项点击 → 发射对应堆栈索引
        for btn in self._nav_buttons:
            btn.clicked.connect(lambda checked=False, b=btn: self.nav_selected.emit(b._nav_index))

    # ---- 对外接口 ----

    def device_combo(self) -> StyledComboBox:
        return self._device_combo

    def _apply_settings_qss(self, force: bool = False):
        """给设置按钮应用 QSS，内容未变时跳过。

        为什么必须去重：QPushButton.setStyleSheet() 每次都会触发
        StyleChange → unpolish/polish。Qt 在 repolish 时不会重算 :hover
        伪状态（它依赖鼠标移动事件），于是「鼠标正停在设置按钮上」时
        任何一个多余的 setStyleSheet 调用都会把悬浮高亮刷掉，
        而且鼠标不动就一直不恢复 —— 这正是「悬浮效果偶尔失效」的成因。
        """
        sheet = self._settings_style()
        if not force and sheet == self._settings_applied_qss:
            return
        self._settings_applied_qss = sheet
        self._settings_btn.setStyleSheet(sheet)

    def set_active(self, index: int, settings_index: int = None):
        """同步导航选中态（MainView 切面板后回写）

        settings_index 为设置页在堆栈里的索引；传入时「设置」按钮也参与
        选中态同步，避免它是唯一没有选中反馈的入口。样式本身不在这里
        重设：setStyleSheet 会触发 StyleChange→repolish，而 repolish
        期间 Qt 不会重新计算 :hover（鼠标没移动），会把正悬停的高亮刷掉。
        """
        for btn in self._nav_buttons:
            btn.setChecked(btn._nav_index == index)
        self._settings_btn.setChecked(
            settings_index is not None and index == settings_index)

    def apply_colors(self, colors: dict):
        """主题联动：仅强调色（accent）高亮随主题，底色保持深色"""
        self._colors = colors
        accent = colors.get("accent", "#2196F3")

        # 深灰蓝渐变背景（QPalette 保证拖动不抖动）
        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(NAV_BG_BOTTOM))
        self.setPalette(pal)
        # 父级 QSS 会级联到整棵子控件树并触发 repolish，
        # 内容恒定就不要重复设置（否则连带刷掉子按钮的悬停高亮）
        nav_qss = (f"SideNavBar{{background-color:qlineargradient("
                   f"x1:0,y1:0,x2:0,y2:1,stop:0 {NAV_BG_TOP},"
                   f"stop:1 {NAV_BG_BOTTOM});}}")
        if nav_qss != self._applied_nav_qss:
            self._applied_nav_qss = nav_qss
            super().setStyleSheet(nav_qss)

        # 设备下拉（深色风格，弹窗白底）
        border = colors.get("card_border", "#E0E8F0")
        panel_bg = colors.get("panel_bg", "#FFFFFF")
        self._device_combo.setStyleSheet(
            f"""
            QComboBox {{
                background-color: {NAV_HOVER_BG};
                color: #E8EEF4;
                border: 1px solid #46586F;
                border-radius: 6px;
                font-size: 12px;
                padding: 0px 28px 0px 10px;
                min-width: 100px;
            }}
            QComboBox:hover {{ border: 1px solid {accent}; }}
            QComboBox:on {{ border: 1px solid {accent}; }}
            QComboBox:disabled {{ background-color: #2A3648; color: #7A8CA0;
                border: 1px solid #3A4A60; }}
            QComboBox::drop-down {{ width: 20px; border: none; background: transparent; }}
            QComboBox::arrow {{ image: none; width: 0px; height: 0px; }}
        """
        )
        self._device_combo.setPopupColors(panel_bg, border, accent, "#263238")

        # 分组分隔线
        self._separator.setStyleSheet("background-color:#46586F;")

        # 设置按钮（弱化样式，浅色小字）。
        # 不带 force：颜色未变时不重设，避免 repolish 刷掉悬停高亮
        self._apply_settings_qss()

        self._adb_group.apply_colors(colors)
        self._serial_group.apply_colors(colors)

    def _settings_style(self) -> str:
        accent = self._colors.get("accent", "#2196F3")
        # 为什么悬停只动边框/文字、选中只动底色：
        # :hover 与 :checked 特异性相同，同特异性下后定义的规则胜出。原先两者
        # 都写 background-color，于是按钮一旦选中（停在设置页），:checked 就整体
        # 盖掉 :hover 的底色，悬停看起来"失效"；切走不选中时又正常 —— 这就是
        # 「悬浮效果偶尔失效」的真相。改成不同属性后，选中与悬停可同时可见。
        # 不用单侧 border-left 做强调条：圆角(8px)与单侧直边框相交会画出半截弧。
        return f"""
            QPushButton {{
background: transparent;
                color: {NAV_FG};
                border: none;
                border-radius: {NAV_ITEM_RADIUS}px;
                font-size: 12px;
                padding: 7px 10px;
                text-align: left;
            }}
            QPushButton:checked {{
                background-color: {accent};
                color: white;
                font-weight: 600;
            }}
            QPushButton:pressed {{
                background-color: {NAV_HOVER_BG_STRONG};
                color: #FFFFFF;
            }}
            /* 必须最后定义：特异性相同时后定义者胜出，:hover 与 :checked
               特异性相同。若写在 :checked 之前，进入设置页后按钮选中
               （:checked）就会盖掉悬停底色，只有切到别的页面才正常 ——
               即「悬浮效果偶尔失效」。详见 _NavGroup.apply_colors。 */
            QPushButton:hover {{
                background-color: {NAV_HOVER_BG_STRONG};
                color: #FFFFFF;
            }}
        """
