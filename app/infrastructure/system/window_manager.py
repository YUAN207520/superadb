"""
窗口管理器
负责置顶标志切换与窗口位置保存/恢复
复用计时器项目同名类结构（Win32 API 置顶，避免重建窗口闪烁）
"""

import logging
import sys

from PySide6.QtCore import QRect, Qt
from PySide6.QtWidgets import QApplication


class WindowManager:
    """窗口管理器"""

    DEFAULT_WIDTH = 800
    DEFAULT_HEIGHT = 560

    def __init__(self, config_service=None):
        self._config_service = config_service
        self._on_top = False  # 内部追踪置顶状态，避免依赖 Qt flags
        self.pending_on_top = False  # 窗口显示前延迟的置顶状态

    def set_pending_on_top(self, on_top: bool):
        """设置延迟的置顶状态，等待窗口显示后应用
        注意：不立即修改 _on_top，因为置顶尚未真正应用"""
        self.pending_on_top = on_top

    def apply_always_on_top(self, window, on_top: bool):
        """切换窗口置顶标志 - Windows 用 Win32 API（避免重建窗口闪烁），
        其他平台回退 Qt flags"""
        self._on_top = on_top
        self.pending_on_top = False

        if sys.platform == 'win32':
            # 使用 Win32 API 避免重建窗口导致的闪烁和按钮异常
            import ctypes
            user32 = ctypes.windll.user32
            # 必须设置 argtypes，否则 64 位下 -1/-2 无法正确作为 HWND 传递
            user32.SetWindowPos.argtypes = [
                ctypes.c_void_p, ctypes.c_void_p,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                ctypes.c_uint
            ]
            user32.SetWindowPos.restype = ctypes.c_bool
            hwnd = int(window.winId())
            # HWND_TOPMOST / HWND_NOTOPMOST 作为 c_void_p 传递
            hwnd_after = ctypes.c_void_p(-1) if on_top else ctypes.c_void_p(-2)
            SWP_NOMOVE = 0x0002
            SWP_NOSIZE = 0x0001
            SWP_NOACTIVATE = 0x0010
            flags = SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE
            ok = user32.SetWindowPos(hwnd, hwnd_after, 0, 0, 0, 0, flags)
            if not ok:
                logging.getLogger("超级ADB.WindowManager").warning(
                    f"SetWindowPos 置顶({on_top})失败（句柄 {hwnd}）")
        else:
            # 非 Windows 平台回退
            if on_top:
                window.setWindowFlags(window.windowFlags() | Qt.WindowStaysOnTopHint)
            else:
                window.setWindowFlags(window.windowFlags() & ~Qt.WindowStaysOnTopHint)
            # setWindowFlags 后必须调用 show 才能生效，即使窗口当前不可见也需调用
            # （Qt 会内部处理可见性状态，不调用则标志不会应用）
            try:
                window.show()
            except Exception:
                pass

    def is_on_top(self, window) -> bool:
        """检查窗口是否置顶"""
        return self._on_top

    def save_position(self, window):
        """保存窗口位置（最小化时跳过：最小化后 pos() 返回错误坐标，保存会导致窗口丢失）"""
        if self._config_service:
            if window.isMinimized() or not window.isVisible():
                return
            pos = window.pos()
            self._config_service.set_window_position(pos.x(), pos.y())

    def restore_position(self, window, width: int = None, height: int = None):
        """恢复窗口位置
        - 水平方向：始终相对主屏左右居中
        - 垂直方向：有保存位置且有效则恢复，否则上下居中
        """
        w = width or self.DEFAULT_WIDTH
        h = height or self.DEFAULT_HEIGHT

        # 定位基准屏：优先用窗口当前所在屏，多显示器下才能恢复到用户
        # 实际使用的屏幕；拿不到（窗口尚未显示/已销毁）时回退主屏。
        # 用 primaryScreen 硬算会在「副屏为主工作区」或主副屏 DPI 不同时
        # 把窗口丢到用户看不到的位置。
        screen = None
        try:
            screen = window.screen()
        except Exception:
            screen = None
        if screen is None:
            screen = QApplication.primaryScreen()
        geo = screen.availableGeometry() if screen else QRect(0, 0, 1920, 1080)

        # 左右居中（相对基准屏）
        x = geo.x() + max(0, (geo.width() - w) // 2)

        # 垂直：恢复保存的 y（校验在可用区域内），否则居中
        y = geo.y() + max(0, (geo.height() - h) // 2)
        if self._config_service:
            saved = self._config_service.get_window_position()
            if saved:
                sy = saved.get("y")
                if (sy is not None
                        and geo.y() <= sy
                        and sy + h <= geo.y() + geo.height()):
                    y = sy

        window.move(x, y)
