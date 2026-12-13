"""
系统托盘管理器
复用计时器项目同名类结构
"""

import logging

from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication, QMenu, QSystemTrayIcon

logger = logging.getLogger("超级ADB.TrayManager")


class TrayManager:
    """系统托盘管理器"""

    def __init__(self):
        self._tray: QSystemTrayIcon | None = None
        self._menu: QMenu | None = None
        self._show_action: QAction | None = None
        self._quit_action: QAction | None = None
        self._window = None  # 主窗口引用，setup 时设置
        self._restore_hook = None  # 窗口恢复回调，setup 时设置

    def is_available(self) -> bool:
        """检查系统托盘是否可用"""
        return QSystemTrayIcon.isSystemTrayAvailable()

    def setup(self, window, icon: QIcon, title: str, restore_hook=None):
        """设置托盘
        restore_hook: 可选回调 hook(window)，托盘恢复窗口时调用
        （固定尺寸窗口的尺寸校正等恢复细节由上层注入，避免反向依赖）"""
        """设置托盘"""
        # 销毁旧托盘以防幽灵图标（多次调用 setup 时）
        if self._tray:
            try:
                self._tray.hide()
                self._tray.deleteLater()
            except Exception:
                pass
            self._tray = None

        # 销毁旧菜单（多次 setup 时防泄漏）
        if self._menu:
            try:
                self._menu.deleteLater()
            except Exception:
                pass
            self._menu = None

        self._tray = QSystemTrayIcon(icon)
        self._tray.setToolTip(title)

        self._menu = QMenu()
        self._show_action = QAction("显示主窗口", self._menu)
        self._show_action.triggered.connect(self._on_show_action)
        self._menu.addAction(self._show_action)

        self._menu.addSeparator()

        self._quit_action = QAction("退出", self._menu)
        self._quit_action.triggered.connect(QApplication.quit)
        self._menu.addAction(self._quit_action)

        self._tray.setContextMenu(self._menu)
        self._window = window
        self._restore_hook = restore_hook

        # 单击/双击托盘图标恢复窗口（独立槽函数，避免 lambda 条件表达式的脆弱性）
        self._tray.activated.connect(self._on_activated)

    def _on_activated(self, reason):
        """托盘图标激活回调"""
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            if self._window is not None:
                self._restore_window(self._window)

    def _on_show_action(self):
        """菜单"显示主窗口"动作回调"""
        if self._window is not None:
            self._restore_window(self._window)

    def _restore_window(self, window):
        """恢复窗口：先 showNormal 再回调窗口自身的恢复逻辑（如有），
        防止 hide/show 后固定尺寸窗口漂移。
        infrastructure 层不 import presentation 层——恢复细节由窗口
        通过 setup() 时传入的 restore_hook 决定（依赖注入）"""
        try:
            window.showNormal()
        except Exception as e:
            logger.warning(f"恢复窗口失败: {e}")
            return
        hook = self._restore_hook
        if hook is not None:
            try:
                hook(window)
            except Exception as e:
                logger.warning(f"恢复回调失败: {e}")

    def show(self):
        """显示托盘"""
        if self._tray:
            self._tray.show()

    def hide(self):
        """隐藏托盘"""
        if self._tray:
            self._tray.hide()

    def show_message(self, title: str, msg: str, ms: int = 2000):
        """显示托盘通知"""
        if self._tray:
            self._tray.showMessage(title, msg, QSystemTrayIcon.Information, ms)
