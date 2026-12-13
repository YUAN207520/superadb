"""
启动过渡动画
与主窗口同尺寸同位置，淡入展示后交叉淡出，衔接自然
复用计时器项目同名类结构，应用名改为"超级ADB"
"""

import warnings

from PySide6.QtCore import QEasingCurve, QPoint, QPropertyAnimation, QRect, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import QWidget


class SplashScreen(QWidget):
    """启动动画窗口 - 同主窗口尺寸/位置"""

    def __init__(self, geometry: QRect, colors: dict[str, str], icon_path: str | None = None):
        super().__init__()
        self._colors = colors if colors else {}  # 防御 None
        self._icon_path = icon_path
        self._progress = 0.0
        self._ring_phase = 0.0

        self.setWindowFlags(
            Qt.FramelessWindowHint |
            Qt.WindowStaysOnTopHint |
            Qt.SplashScreen
        )
        self.setAttribute(Qt.WA_TranslucentBackground)
        self.setGeometry(geometry)

        self._opacity_anim = QPropertyAnimation(self, b"windowOpacity")
        self._opacity_anim.setDuration(400)
        self._opacity_anim.setEasingCurve(QEasingCurve.OutCubic)

        self._frame_timer = QTimer(self)
        self._frame_timer.timeout.connect(self._on_frame)

        self._finished_callback = None
        self._phase = "fade_in"

        # 图标只加载一次缓存，避免 paintEvent 每帧读磁盘；路径为 None/加载失败时保持 None 走回退绘制
        self._icon_pix = None
        if icon_path:
            pix = QPixmap(icon_path)
            if not pix.isNull():
                self._icon_pix = pix

    def start(self, finished_callback=None):
        """启动动画"""
        self._finished_callback = finished_callback
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self.activateWindow()

        self._phase = "fade_in"
        self._opacity_anim.setStartValue(0.0)
        self._opacity_anim.setEndValue(1.0)
        self._safe_connect(self._opacity_anim.finished, self._on_fade_in_done)
        self._opacity_anim.start()
        self._frame_timer.start(16)

    def _safe_connect(self, signal, slot):
        """UniqueConnection 防重复连接，避免槽被多次调用"""
        signal.connect(slot, Qt.UniqueConnection)

    def set_finished_callback(self, callback):
        """公开设置动画结束回调（替代外部直接写 _finished_callback 私有属性）"""
        self._finished_callback = callback

    def get_finished_callback(self):
        """公开读取动画结束回调"""
        return self._finished_callback

    @property
    def phase(self) -> str:
        """公开只读动画阶段（fade_in/hold/fade_out/done）"""
        return self._phase

    @property
    def progress(self) -> float:
        """公开只读进度（0.0~1.0）"""
        return self._progress

    def _on_fade_in_done(self):
        self._phase = "hold"
        # 淡入完成必须断开自身：fade_out 会复用心跳同一条 finished 信号，
        # 不摘除会再次触发本槽把 phase 拉回 hold。
        # 该槽由 start() 的 _safe_connect 连入，正常路径下必然已连接；
        # 但若 start() 未被调用（如被外部直接驱动），disconnect 未连接
        # 只打印 RuntimeWarning 而不抛异常，try/except 拦不住，故用
        # 局部 warnings 抑制这一已知无害场景。
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", RuntimeWarning)
                self._opacity_anim.finished.disconnect(self._on_fade_in_done)
        except (TypeError, RuntimeError):
            pass

    def fade_out(self):
        # 守卫：已进入收尾阶段不再重复启动淡出（防止外部再次调用 fade_out 造成双重 close）
        if self._phase in ("fade_out", "done"):
            return
        self._phase = "fade_out"
        self._opacity_anim.setStartValue(1.0)
        self._opacity_anim.setEndValue(0.0)
        self._safe_connect(self._opacity_anim.finished, self._on_fade_out_done)
        self._opacity_anim.start()

    def _on_fade_out_done(self):
        self._phase = "done"
        self._frame_timer.stop()
        cb = self._finished_callback
        self._finished_callback = None
        # 先回调再关闭/删除：cb 内部可能访问 splash 的属性/方法，
        # 若先 close+deleteLater，回调会撞已删对象。cb 未重入 fade_out
        #（_phase 已置 done，fade_out 有守卫），无重入风险
        if cb:
            cb()
        self.close()
        self.deleteLater()

    def _on_frame(self):
        if self._phase == "hold":
            self._progress = min(1.0, self._progress + 0.016 / 0.8)
            if self._progress >= 1.0:
                self.fade_out()
                return
        self._ring_phase = (self._ring_phase + 0.016 / 1.5) % 1.0
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.Antialiasing)

            w = self.width()
            h = self.height()

            bg_color = QColor(self._colors.get("background", "#F5F8FC"))
            accent = QColor(self._colors.get("accent", "#2196F3"))

            gradient = QLinearGradient(0, 0, 0, h)
            gradient.setColorAt(0, bg_color.lighter(105))
            gradient.setColorAt(1, bg_color)

            path = QPainterPath()
            path.addRoundedRect(0, 0, w, h, 10, 10)
            painter.fillPath(path, gradient)
            painter.setClipPath(path)

            cx = w / 2
            cy = h / 2 - 10

            for i in range(3):
                phase = (self._ring_phase + i / 3.0) % 1.0
                radius = int(18 + phase * 55)
                alpha = int(180 * (1.0 - phase))
                if alpha > 0 and radius > 0:
                    ring_color = QColor(accent)
                    ring_color.setAlpha(alpha)
                    painter.setPen(QPen(ring_color, 2.0))
                    painter.setBrush(Qt.NoBrush)
                    painter.drawEllipse(QPoint(int(cx), int(cy)), radius, radius)

            painter.setPen(Qt.NoPen)
            circle_color = QColor(accent)
            circle_color.setAlpha(230)
            painter.setBrush(circle_color)
            painter.drawEllipse(QPoint(int(cx), int(cy)), 22, 22)

            if self._icon_pix is not None:
                pix = self._icon_pix.scaled(28, 28, Qt.KeepAspectRatio, Qt.SmoothTransformation)
                painter.drawPixmap(int(cx - pix.width() / 2), int(cy - pix.height() / 2), pix)
            else:
                sym_color = QColor(255, 255, 255, 220)
                painter.setPen(QPen(sym_color, 2.5))
                painter.setBrush(Qt.NoBrush)
                s = 9
                painter.drawLine(int(cx - s), int(cy - s), int(cx + s), int(cy - s))
                painter.drawLine(int(cx - s), int(cy + s), int(cx + s), int(cy + s))
                painter.drawLine(int(cx - s), int(cy - s), int(cx), int(cy))
                painter.drawLine(int(cx), int(cy), int(cx + s), int(cy + s))

            font = QFont()
            font.setPointSize(12)
            font.setWeight(QFont.DemiBold)
            painter.setFont(font)

            text_color = QColor(self._colors.get("foreground", "#1565C0"))
            painter.setPen(text_color)
            painter.drawText(0, int(cy + 45), w, 30, Qt.AlignHCenter | Qt.AlignVCenter, "车机测试工具箱")

            font.setPointSize(7)
            font.setWeight(QFont.Normal)
            painter.setFont(font)
            sub_color = QColor(text_color)
            sub_color.setAlpha(140)
            painter.setPen(sub_color)
            painter.drawText(0, int(cy + 68), w, 20, Qt.AlignHCenter | Qt.AlignVCenter, "ADB COMMAND CENTER")
        finally:
            painter.end()
