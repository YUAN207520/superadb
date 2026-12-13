"""内置矢量图标库 - QPainter 绘制，零外部资源依赖

替代散落的 emoji/Unicode 符号图标（⚡○⏳✔✘ 等），跨机器渲染一致。
全部单色线性风格，颜色运行时可换（跟随主题 accent / 语义色）。

用法：
    from ..widgets.icon_library import IconLib
    btn.setIcon(IconLib.play(QColor("#2196F3")))
    或取灰色：IconLib.stop(IconLib.RED)
"""

import math
import threading
from collections import OrderedDict

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPixmap, QPolygonF

# 语义色常量（与业务配色对齐）
GREEN = QColor("#43A047")
RED = QColor("#C62828")
ORANGE = QColor("#FB8C00")
GRAY = QColor("#90A4AE")

_SIZE = 32   # 绘制画布（16px 使用时自动平滑缩放）


def _pixmap(draw_fn, color: QColor) -> QPixmap:
    pm = QPixmap(_SIZE, _SIZE)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    pen = p.pen()
    pen.setWidthF(2.4)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    pen.setColor(color)
    p.setPen(pen)
    draw_fn(p)
    p.end()
    return pm


# 缓存上限：图标数（几十）× 主题色（当前 3 套）远小于此值，
# 只有将来支持任意自定义颜色时才可能触顶。设上限是为了防「无界增长」，
# 一旦触顶按 LRU 淘汰最久未用的条目，而不是无限吃内存。
_ICON_CACHE_MAX = 512
_ICON_CACHE = OrderedDict()
# 当前图标全在 UI 线程生成，本不需要锁；但缓存是模块级全局状态，
# 一旦将来有工作线程（如日志导出线程）取图标，OrderedDict 的
# get/move_to_end/popitem 组合会在无锁下抛 RuntimeError 或破坏 LRU 顺序。
# 命中路径只多一次非竞争锁开销，代价可忽略。
_ICON_CACHE_LOCK = threading.Lock()


def _make(draw_fn, color):
    """生成图标（带 LRU 缓存）

    执行期每条用例都会刷新状态图标：几百条用例 × 每次至少 2 次
    （started/finished）× 每次都要新建 QPixmap + QPainter 重绘，
    纯属重复劳动。按「绘制函数 + 颜色」缓存，同一图标只画一次。
    key 用 draw_fn 的限定名：每个静态方法内部定义的 d() 名字都叫
    "d"，限定名才能区分不同图标。
    """
    key = (getattr(draw_fn, "__qualname__", repr(draw_fn)),
           color.rgba() if isinstance(color, QColor) else id(color))
    with _ICON_CACHE_LOCK:
        icon = _ICON_CACHE.get(key)
        if icon is not None:
            _ICON_CACHE.move_to_end(key)   # 命中即刷新，维持 LRU 顺序
            return icon
    # 绘制在锁外：QPainter 绘制可能耗时，持锁会让并发取图标串行化
    icon = QIcon(_pixmap(draw_fn, color))
    with _ICON_CACHE_LOCK:
        # 双检：绘制期间别的线程可能已缓存同一图标，直接复用避免重复插入
        existing = _ICON_CACHE.get(key)
        if existing is not None:
            _ICON_CACHE.move_to_end(key)
            return existing
        _ICON_CACHE[key] = icon
        if len(_ICON_CACHE) > _ICON_CACHE_MAX:
            _ICON_CACHE.popitem(last=False)   # 淘汰最久未使用的
    return icon


class IconLib:
    """按需生成常用操作图标（有 4px 缓存由 QIcon 自身管理）"""

    # ---- 播放/停止/暂停 ----

    @staticmethod
    def play(color=None):
        def d(p):
            poly = QPolygonF([QPointF(12, 8), QPointF(24, 16), QPointF(12, 24)])
            p.drawPolygon(poly)
            p.setBrush(p.pen().color())
            p.drawPolygon(poly)
        return _make(d, color or QColor("#2196F3"))

    @staticmethod
    def stop(color=None):
        def d(p):
            p.setBrush(p.pen().color())
            p.drawRect(QRectF(9, 9, 14, 14))
        return _make(d, color or RED)

    # ---- 编辑操作 ----

    @staticmethod
    def plus(color=None):
        def d(p):
            p.drawLine(QPointF(16, 9), QPointF(16, 23))
            p.drawLine(QPointF(9, 16), QPointF(23, 16))
        return _make(d, color or GRAY)

    @staticmethod
    def edit(color=None):
        def d(p):
            p.drawLine(QPointF(20, 6), QPointF(26, 12))
            p.drawLine(QPointF(8, 24), QPointF(10, 26))
            p.drawLine(QPointF(22, 8), QPointF(9, 21))
            p.drawLine(QPointF(10, 26), QPointF(26, 10))
        return _make(d, color or GRAY)

    @staticmethod
    def trash(color=None):
        def d(p):
            p.drawLine(QPointF(10, 11), QPointF(22, 11))
            p.drawLine(QPointF(12, 11), QPointF(13, 26))
            p.drawLine(QPointF(20, 11), QPointF(19, 26))
            p.drawLine(QPointF(13, 26), QPointF(19, 26))
            p.drawLine(QPointF(14, 7), QPointF(18, 7))
            p.drawLine(QPointF(14, 7), QPointF(14, 11))
            p.drawLine(QPointF(18, 7), QPointF(18, 11))
        return _make(d, color or GRAY)

    # ---- 文件/传输 ----

    @staticmethod
    def import_(color=None):
        def d(p):
            p.drawLine(QPointF(16, 6), QPointF(16, 20))
            p.drawLine(QPointF(11, 15), QPointF(16, 20))
            p.drawLine(QPointF(21, 15), QPointF(16, 20))
            p.drawLine(QPointF(7, 25), QPointF(25, 25))
        return _make(d, color or GRAY)

    @staticmethod
    def export(color=None):
        def d(p):
            p.drawLine(QPointF(16, 20), QPointF(16, 6))
            p.drawLine(QPointF(11, 11), QPointF(16, 6))
            p.drawLine(QPointF(21, 11), QPointF(16, 6))
            p.drawLine(QPointF(7, 25), QPointF(25, 25))
        return _make(d, color or GRAY)

    @staticmethod
    def clear(color=None):
        """清空（圆形斜杠）"""
        def d(p):
            p.drawEllipse(QRectF(7, 7, 18, 18))
            p.drawLine(QPointF(10.6, 10.6), QPointF(21.4, 21.4))
        return _make(d, color or GRAY)

    # ---- 状态 ----

    @staticmethod
    def ok(color=None):
        def d(p):
            p.drawLine(QPointF(8, 17), QPointF(14, 23))
            p.drawLine(QPointF(14, 23), QPointF(24, 10))
        return _make(d, color or GREEN)

    @staticmethod
    def fail(color=None):
        def d(p):
            p.drawLine(QPointF(10, 10), QPointF(22, 22))
            p.drawLine(QPointF(22, 10), QPointF(10, 22))
        return _make(d, color or RED)

    @staticmethod
    def running(color=None):
        """执行中（时钟）"""
        def d(p):
            p.drawEllipse(QRectF(7, 7, 18, 18))
            p.drawLine(QPointF(16, 11), QPointF(16, 16))
            p.drawLine(QPointF(16, 16), QPointF(20, 18))
        return _make(d, color or ORANGE)

    @staticmethod
    def idle(color=None):
        """待测（空心圆）"""
        def d(p):
            p.drawEllipse(QRectF(9, 9, 14, 14))
        return _make(d, color or GRAY)

    # ---- 连接 ----

    @staticmethod
    def plug(color=None):
        """连接（插头）"""
        def d(p):
            p.drawLine(QPointF(10, 10), QPointF(14, 14))
            p.drawLine(QPointF(10, 22), QPointF(14, 18))
            p.drawLine(QPointF(14, 14), QPointF(19, 19))
            p.drawLine(QPointF(14, 18), QPointF(19, 13))
            p.drawLine(QPointF(19, 19), QPointF(24, 14))
            p.drawLine(QPointF(19, 13), QPointF(24, 18))
            p.drawLine(QPointF(22, 22), QPointF(25, 25))
        return _make(d, color or GREEN)

    @staticmethod
    def layers(color=None):
        """分组/图层（堆叠矩形）"""
        def d(p):
            p.drawRect(QRectF(8, 8, 16, 10))
            p.drawLine(QPointF(6, 22), QPointF(26, 22))
            p.drawLine(QPointF(10, 26), QPointF(22, 26))
        return _make(d, color or GRAY)

    @staticmethod
    def folder(color=None):
        """文件夹"""
        def d(p):
            p.drawRoundedRect(QRectF(6, 9, 20, 15), 2, 2)
            p.drawLine(QPointF(6, 13), QPointF(13, 13))
            p.drawLine(QPointF(6, 9), QPointF(6, 7))
            p.drawLine(QPointF(6, 7), QPointF(11, 7))
            p.drawLine(QPointF(13, 9), QPointF(13, 7))
            p.drawLine(QPointF(11, 7), QPointF(13, 9))
        return _make(d, color or GRAY)

    @staticmethod
    def settings(color=None):
        """设置（齿轮简化：圆+齿）"""
        def d(p):
            p.drawEllipse(QRectF(11, 11, 10, 10))
            path = QPainterPath()
            for i in range(8):
                a = i * math.pi / 4
                x1, y1 = 16 + 8 * math.cos(a), 16 + 8 * math.sin(a)
                x2, y2 = 16 + 11 * math.cos(a), 16 + 11 * math.sin(a)
                path.moveTo(QPointF(x1, y1))
                path.lineTo(QPointF(x2, y2))
            p.drawPath(path)
        return _make(d, color or GRAY)

    # ---- 导航 ----

    @staticmethod
    def terminal(color=None):
        """ADB/终端（> _ 提示符）"""
        def d(p):
            p.drawLine(QPointF(8, 10), QPointF(14, 16))
            p.drawLine(QPointF(14, 16), QPointF(8, 22))
            p.drawLine(QPointF(16, 22), QPointF(24, 22))
        return _make(d, color or QColor("#90CAF9"))

    @staticmethod
    def monkey(color=None):
        """Monkey（闪电=快速压力）"""
        def d(p):
            poly = QPolygonF([QPointF(18, 5), QPointF(9, 18), QPointF(15, 18),
                              QPointF(13, 27), QPointF(23, 14), QPointF(16, 14),
                              QPointF(18, 5)])
            p.drawPolygon(poly)
        return _make(d, color or QColor("#FFB74D"))

    @staticmethod
    def disk(color=None):
        """内存写入（磁盘）"""
        def d(p):
            p.drawEllipse(QRectF(6, 6, 20, 20))
            p.drawEllipse(QRectF(13, 13, 6, 6))
        return _make(d, color or QColor("#A5D6A7"))

    @staticmethod
    def cast(color=None):
        """投屏（显示器+波纹）"""
        def d(p):
            p.drawRect(QRectF(6, 8, 20, 13))
            p.drawLine(QPointF(11, 26), QPointF(21, 26))
            p.drawLine(QPointF(16, 21), QPointF(16, 26))
        return _make(d, color or QColor("#CE93D8"))

    @staticmethod
    def serial(color=None):
        """串口（电缆弧线）"""
        def d(p):
            p.drawArc(QRectF(6, 10, 10, 12), 30 * 16, 120 * 16)
            p.drawArc(QRectF(16, 10, 10, 12), 30 * 16, 120 * 16)
            p.drawLine(QPointF(8, 25), QPointF(24, 25))
        return _make(d, color or QColor("#80DEEA"))

    @staticmethod
    def diag(color=None):
        """诊断（心跳波形）"""
        def d(p):
            p.drawLine(QPointF(5, 16), QPointF(10, 16))
            p.drawLine(QPointF(10, 16), QPointF(13, 8))
            p.drawLine(QPointF(13, 8), QPointF(17, 24))
            p.drawLine(QPointF(17, 24), QPointF(20, 16))
            p.drawLine(QPointF(20, 16), QPointF(27, 16))
        return _make(d, color or QColor("#EF9A9A"))
