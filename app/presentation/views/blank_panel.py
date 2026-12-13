"""
空白功能页面
占位卡片显示"功能开发中"文字与图标
"""


from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import QFrame, QLabel, QVBoxLayout, QWidget

from ..widgets import style_factory as sf


class BlankPanel(QWidget):
    """空白功能页占位"""

    def __init__(self, title: str = "功能", parent=None):
        super().__init__(parent)
        self._title = title
        self._colors: dict[str, str] = {}
        self.setAutoFillBackground(True)
        self._init_ui()

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 24, 24, 24)
        layout.addStretch()

        # 占位卡片
        card = QFrame()
        card.setFrameShape(QFrame.NoFrame)
        card_layout = QVBoxLayout(card)
        card_layout.setAlignment(Qt.AlignCenter)
        card_layout.setSpacing(12)

        # 占位图标（用文字符号代替）
        # 字号与 apply_colors 保持一致，避免主题切换瞬间字号跳变
        icon_label = QLabel("●")
        icon_label.setAlignment(Qt.AlignCenter)
        icon_label.setStyleSheet(sf.big_icon_label_style(self._colors))
        card_layout.addWidget(icon_label)

        # 标题
        title_label = QLabel(self._title)
        title_label.setAlignment(Qt.AlignCenter)
        title_label.setStyleSheet(
            f"font-size: 20px; font-weight: bold; color: "
            f"{self._colors.get('panel_fg', '#37474F')};")
        card_layout.addWidget(title_label)

        # 提示
        hint_label = QLabel("功能开发中")
        hint_label.setAlignment(Qt.AlignCenter)
        hint_label.setStyleSheet(f"font-size: {sf.FONT_TITLE}px; color: {sf.hint_text(self._colors)};")
        card_layout.addWidget(hint_label)

        # 保存控件引用，避免 apply_colors 用 findChild+序号定位（脆弱）
        self._card = card
        self._icon_label = icon_label
        self._title_label = title_label
        self._hint_label = hint_label

        layout.addWidget(card)
        layout.addStretch()

    def apply_colors(self, colors: dict[str, str]):
        """应用主题颜色"""
        bg = colors.get("background", "#F5F8FC")
        card_bg = colors.get("card_bg", "#FFFFFF")

        # 面板背景用 QPalette（避免拖动抖动）
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        self.setPalette(pal)

        # 卡片样式 - 更精致的圆角
        self._card.setAutoFillBackground(True)
        cpal = self._card.palette()
        cpal.setColor(QPalette.Window, QColor(card_bg))
        self._card.setPalette(cpal)
        self._card.setStyleSheet(sf.card_frame_style(colors))

        # 标题颜色 - 用主题色点缀
        self._icon_label.setStyleSheet(sf.big_icon_label_style(colors, "accent"))
        self._title_label.setStyleSheet(sf.bold_label_style(colors, 20))
        self._hint_label.setStyleSheet(f"font-size: {sf.FONT_TITLE}px; color: {sf.hint_text(colors)};")
