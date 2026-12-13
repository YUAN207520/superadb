"""
统一样式下拉框
自绘下拉箭头（跨 Qt 版本/原生风格稳定可见）+ 自定义圆角弹窗（无黑角外溢）
供全局复用，替换原生 QComboBox
"""

from PySide6.QtCore import QPoint, QPointF, QRect, QSize, Qt
from PySide6.QtGui import QColor, QPainter, QPalette, QPen, QPolygonF
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QFrame,
    QListView,
    QStyle,
    QStyledItemDelegate,
    QStyleOptionViewItem,
)

# 弹窗与下拉框之间的垂直间距（像素）
POPUP_GAP = 6
# 弹窗圆角半径
POPUP_RADIUS = 8
# 弹窗边框色/背景色（在 apply_popup_palette 时由主题刷新，此为兜底）
POPUP_BG = "#FFFFFF"
POPUP_BORDER = "#E0E8F0"
POPUP_ACCENT = "#2196F3"
POPUP_FG = "#263238"
# 选中/hover 背景与右侧滚动条的间距
ITEM_RIGHT_GAP = 5


class _ComboItemDelegate(QStyledItemDelegate):
    """自绘 item：选中/hover 圆角背景，右侧留间距不贴滚动条"""

    def __init__(self, view):
        super().__init__(view)
        self._view = view
        self._accent = POPUP_ACCENT
        self._fg = POPUP_FG
        self._hover_bg = "#E8F1FA"
        self._hover_fg = "#1565C0"
        self._radius = 6

    def setColors(self, accent, fg, hover_bg=None, hover_fg=None):
        self._accent = accent
        self._fg = fg
        if hover_bg:
            self._hover_bg = hover_bg
        if hover_fg:
            self._hover_fg = hover_fg

    def paint(self, painter, option, index):
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        rect = opt.rect
        # 背景缩窄：右侧留 ITEM_RIGHT_GAP 与滚动条间距，上下留 1px 项间距
        bg_rect = QRect(rect.left() + 1, rect.top() + 1,
                        rect.width() - 2 - ITEM_RIGHT_GAP, rect.height() - 2)
        selected = bool(opt.state & QStyle.State_Selected)
        hovered = bool(opt.state & QStyle.State_MouseOver)
        if selected:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(self._accent))
            painter.drawRoundedRect(bg_rect, self._radius, self._radius)
            text_color = QColor("#FFFFFF")
        elif hovered:
            painter.setPen(Qt.NoPen)
            painter.setBrush(QColor(self._hover_bg))
            painter.drawRoundedRect(bg_rect, self._radius, self._radius)
            text_color = QColor(self._hover_fg)
        else:
            text_color = QColor(self._fg)
        # 文字
        painter.setPen(text_color)
        text_rect = bg_rect.adjusted(10, 0, -8, 0)
        painter.drawText(text_rect, int(Qt.AlignVCenter | Qt.AlignLeft), opt.text)
        painter.restore()

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        return QSize(size.width(), max(size.height(), 30))


class _PopupList(QFrame):
    """自定义弹出列表容器：透明背景 + 自绘圆角白底，彻底消除黑角外溢"""

    def __init__(self, combo, parent=None):
        super().__init__(parent)
        self._combo = combo
        self.setWindowFlags(Qt.Popup | Qt.FramelessWindowHint | Qt.NoDropShadowWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_NoSystemBackground, True)
        self.setAutoFillBackground(False)
        self.setFocusPolicy(Qt.StrongFocus)
        self._radius = POPUP_RADIUS
        self._bg = POPUP_BG
        self._border = POPUP_BORDER
        self._accent = POPUP_ACCENT
        self._fg = POPUP_FG

        self._view = QListView(self)
        self._view.setFrameShape(QFrame.NoFrame)
        self._view.setSelectionMode(QAbstractItemView.SingleSelection)
        self._view.setSelectionBehavior(QAbstractItemView.SelectRows)
        self._view.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._view.setUniformItemSizes(True)
        self._view.setMouseTracking(True)
        self._view.viewport().setAutoFillBackground(False)
        self._view.clicked.connect(self._on_clicked)
        # 自定义 item delegate：选中/hover 圆角背景，右侧留间距不贴滚动条
        self._delegate = _ComboItemDelegate(self._view)
        self._view.setItemDelegate(self._delegate)

    def setPaletteColors(self, bg, border, accent, fg):
        self._bg = bg
        self._border = border
        self._accent = accent
        self._fg = fg
        # 深浅色自适应 hover 配色（按弹窗背景亮度判断）
        if QColor(bg).lightness() < 128:
            self._delegate.setColors(accent, fg, hover_bg="#31435E", hover_fg="#CFE3F5")
        else:
            self._delegate.setColors(accent, fg, hover_bg="#E8F1FA", hover_fg="#1565C0")
        pal = self._view.palette()
        pal.setColor(QPalette.Base, QColor(Qt.transparent))
        pal.setColor(QPalette.Text, QColor(fg))
        pal.setColor(QPalette.Highlight, QColor(accent))
        pal.setColor(QPalette.HighlightedText, QColor("#FFFFFF"))
        self._view.setPalette(pal)
        # item 背景由 delegate 绘制，QSS 不再设 item background；项间距用 spacing
        # 滚动条颜色随弹窗深浅自适应
        if QColor(bg).lightness() < 128:
            handle_bg, handle_hover = "#3A4A66", "#5A6A80"
        else:
            handle_bg, handle_hover = "#C0CCD6", "#90A4AE"
        self._view.setStyleSheet(
            "QListView{background:transparent;border:none;outline:none;padding:0px 6px 0px 6px;}"
            "QListView::item{padding:0px;min-height:30px;}"
            # 细滚动条，贴近右侧
            "QScrollBar:vertical{background:transparent;width:6px;margin:0;}"
            f"QScrollBar::handle:vertical{{background:{handle_bg};border:none;border-radius:3px;min-height:24px;}}"
            f"QScrollBar::handle:vertical:hover{{background:{handle_hover};}}"
            "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
            "QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{background:transparent;}"
        )

    def setModel(self, model):
        self._view.setModel(model)

    def setCurrentIndex(self, index):
        self._view.setCurrentIndex(index)

    def _on_clicked(self, index):
        self._combo.setCurrentIndex(index.row())
        self.hide()
        # setCurrentIndex 不会发射 activated 信号，需手动发射以通知监听者
        self._combo.activated.emit(index.row())

    def paintEvent(self, event):
        # 自绘圆角白色背景 + 边框，容器透明，圆角外无任何像素
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = QRect(0, 0, self.width(), self.height())
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(self._bg))
        p.drawRoundedRect(rect, self._radius, self._radius)
        # 细边框（沿圆角描边，不会产生方角）
        p.setPen(QPen(QColor(self._border), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(rect.adjusted(0, 0, -1, -1), self._radius, self._radius)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        # view 紧贴容器，减少左右空白；右侧留 8px 给滚动条
        left = 0
        right = 0
        top = 3
        bottom = 3
        self._view.setGeometry(left, top,
                               self.width() - left - right,
                               self.height() - top - bottom)

    def keyPressEvent(self, event):
        # 把键盘导航委托给 view，并同步 combo 当前索引
        if event.key() in (Qt.Key_Up, Qt.Key_Down, Qt.Key_PageUp, Qt.Key_PageDown,
                           Qt.Key_Home, Qt.Key_End):
            self._view.keyPressEvent(event)
            cur = self._view.currentIndex()
            if cur.isValid():
                self._combo.setCurrentIndex(cur.row())
            return
        if event.key() in (Qt.Key_Return, Qt.Key_Enter):
            idx = self._view.currentIndex()
            if idx.isValid():
                self._on_clicked(idx)
            return
        if event.key() == Qt.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)


class StyledComboBox(QComboBox):
    """统一样式下拉框：自绘箭头 + 自定义圆角弹窗"""

    def __init__(self, parent=None):
        super().__init__(parent)
        # 兜底样式：原生箭头隐藏（用自绘替代），但保留 drop-down 可点击区域
        # 外部 setStyleSheet 会覆盖此项，故外部样式也需包含同样规则
        self.setStyleSheet(
            "QComboBox{padding-right:24px;}"
            "QComboBox::drop-down{width:20px;border:none;background:transparent;}"
            "QComboBox::arrow{image:none;width:0px;height:0px;}"
        )
        self._popup: _PopupList = None
        self._popup_colors = None
        self._popup_min_width = 160
        self._popup_max_height = 320

    def setPopupMinWidth(self, width):
        """设置弹窗最小宽度"""
        self._popup_min_width = width

    def setPopupMaxHeight(self, height):
        """设置弹窗最大高度"""
        self._popup_max_height = height

    def setPopupColors(self, bg, border, accent, fg):
        """由外部主题注入弹窗配色"""
        self._popup_colors = (bg, border, accent, fg)

    def paintEvent(self, event):
        super().paintEvent(event)
        # 自绘下拉箭头：定位到右侧 drop-down 区域中心
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = self.rect()
        size = 7
        # drop-down 区宽20px，箭头中心在其中心
        ax = rect.right() - 10 - size / 2
        ay = rect.center().y()
        p.setPen(Qt.NoPen)
        p.setBrush(self._arrow_color())
        tri = QPolygonF()
        tri.append(QPointF(ax, ay - size / 2))
        tri.append(QPointF(ax + size, ay - size / 2))
        tri.append(QPointF(ax + size / 2, ay + size / 2))
        p.drawPolygon(tri)

    def _arrow_color(self):
        if not self.isEnabled():
            return QColor("#B0BEC5")
        # 悬浮或弹窗展开时高亮为主题强调色
        under_mouse = self.underMouse()
        on_popup = self._popup is not None and self._popup.isVisible()
        if under_mouse or on_popup:
            accent = POPUP_ACCENT
            if self._popup_colors:
                accent = self._popup_colors[2]
            return QColor(accent)
        return QColor("#546E7A")

    def enterEvent(self, event):
        super().enterEvent(event)
        self.update()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self.update()

    def showPopup(self):
        # 禁用时不弹窗（无设备占位态不可展开）
        if not self.isEnabled():
            return
        # 清理上一次的弹窗，避免重入时旧顶层窗口残留
        if self._popup is not None:
            try:
                self._popup.close()
                self._popup.deleteLater()
            except Exception:
                pass
            self._popup = None
        try:
            # 用自定义透明圆角弹窗替代默认 popup，消除黑角外溢
            self._popup = _PopupList(self)
            # combo 销毁时同步清理弹窗（popup 无 parent，否则悬挂）。
            # deleteLater 槽的接收者是 popup 自身，popup 销毁后 Qt 自动断开，不会累积
            self.destroyed.connect(self._popup.deleteLater)
            self._popup.setModel(self.model())
            idx = self.model().index(self.currentIndex(), 0)
            if idx.isValid():
                self._popup.setCurrentIndex(idx)
            if self._popup_colors:
                bg, border, accent, fg = self._popup_colors
                self._popup.setPaletteColors(bg, border, accent, fg)
            else:
                self._popup.setPaletteColors(POPUP_BG, POPUP_BORDER, POPUP_ACCENT, POPUP_FG)

            # 计算尺寸：用 delegate sizeHint 直接算行高，不调 processEvents 防重入
            n = self.count()
            width = max(self.width(), self._popup_min_width)
            view = self._popup._view
            opt = QStyleOptionViewItem()
            opt.rect = QRect(0, 0, width, 0)
            delegate = view.itemDelegate()
            row_h = 26
            if n > 0 and delegate is not None:
                try:
                    sh = delegate.sizeHint(opt, self.model().index(0, 0))
                    row_h = max(sh.height(), 26)
                except Exception:
                    row_h = 26
            # 高度 = 上下边距(3+3) + n*行高，上限防过多项
            height = min(n * row_h + 6, self._popup_max_height) if n > 0 else 36
            self._popup.resize(width, height)
            # 定位到下拉框正下方并留间距
            gp = self.mapToGlobal(QPoint(0, self.height() + POPUP_GAP))
            self._popup.move(gp)
            self._popup.show()
        except Exception:
            # 弹窗创建失败时回退到默认 popup
            self._popup = None
            try:
                super().showPopup()
            except Exception:
                pass
