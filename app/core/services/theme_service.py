"""
主题服务 - 单例模式
内置多套配色方案，供视图统一调用
复用计时器项目同名类结构与配色
"""

import threading


class ThemeService:
    """主题服务 - 单例模式"""

    _instance = None
    _instance_lock = threading.Lock()

    def __new__(cls):
        # 双重检查加锁：多线程首次并发获取单例时防止创建多个实例
        if cls._instance is None:
            with cls._instance_lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        # _initialized 持锁置位（见 __new__ 的 _instance_lock 保护范围外
        # 此处无锁，并发首取的另一线程可能拿到半初始化实例）——
        # 先完成全部属性初始化，最后一步才置 _initialized=True
        if self._initialized:
            return

        self._current_theme = "静谧蓝"
        self._config_service = None

        # 内置主题 - 精致紧凑风格
        self._themes: dict[str, dict[str, str]] = {
            "静谧蓝": {
                "background": "#F5F8FC",
                "foreground": "#1565C0",
                "accent": "#2196F3",
                "accent_hover": "#64B5F6",
                "accent_pressed": "#1565C0",
                "button_bg": "#E8F1FA",
                "button_hover_bg": "#D6E6F5",
                "panel_bg": "#FFFFFF",
                "panel_fg": "#37474F",
                "card_bg": "#FFFFFF",
                "card_border": "#E0E8F0",
                "status_bg": "#E8F1FA",
                "status_fg": "#37474F",
                "tab_active": "#2196F3",
                "tab_active_fg": "#FFFFFF",
                "tab_default": "#E8F1FA",
                "tab_default_fg": "#1565C0",
                "hint_fg": "#90A4AE",
                "disabled_fg": "#B0BEC5",
                "console_bg": "#FFFFFF",
                "console_fg": "#263238",
            },
            "暖橙": {
                "background": "#FFFCF7",
                "foreground": "#E65100",
                "accent": "#FB8C00",
                "accent_hover": "#FFA726",
                "accent_pressed": "#E65100",
                "button_bg": "#FFF0DC",
                "button_hover_bg": "#FFE3C0",
                "panel_bg": "#FFFFFF",
                "panel_fg": "#5D4037",
                "card_bg": "#FFFFFF",
                "card_border": "#F0E0CC",
                "status_bg": "#FFF0DC",
                "status_fg": "#5D4037",
"tab_active": "#FB8C00",
                "tab_active_fg": "#FFFFFF",
                "tab_default": "#FFF0DC",
                "tab_default_fg": "#E65100",
                "hint_fg": "#A1887F",
                "disabled_fg": "#D7CCC8",
                "console_bg": "#FFFDFA",
                "console_fg": "#4E342E",
            },
            "墨绿": {
                "background": "#F5FAF5",
                "foreground": "#2E7D32",
                "accent": "#43A047",
                "accent_hover": "#66BB6A",
                "accent_pressed": "#2E7D32",
                "button_bg": "#E0F0DC",
                "button_hover_bg": "#C8E8C0",
                "panel_bg": "#FFFFFF",
                "panel_fg": "#33691E",
                "card_bg": "#FFFFFF",
                "card_border": "#D0E0CC",
                "status_bg": "#E0F0DC",
                "status_fg": "#33691E",
                "tab_active": "#43A047",
                "tab_active_fg": "#FFFFFF",
                "tab_default": "#E0F0DC",
                "tab_default_fg": "#2E7D32",
                "hint_fg": "#8DAA8D",
                "disabled_fg": "#C5D8C5",
                "console_bg": "#FBFDFB",
                "console_fg": "#2B3A2B",
            },
        }
        # 全部属性初始化完成后才置位：并发首取的另一线程在此之前
        # 只会看到 _initialized=False 并等待/重入，不会拿到缺 _themes 的实例
        self._initialized = True

    def set_config_service(self, config_service):
        """设置配置服务，从配置恢复主题"""
        self._config_service = config_service
        if config_service:
            try:
                saved_theme = config_service.get("current_theme")
            except Exception:
                saved_theme = None  # 配置读取失败保持默认主题
            if saved_theme and saved_theme in self._themes:
                self._current_theme = saved_theme

    def get_current_theme(self) -> str:
        """获取当前主题名称"""
        return self._current_theme

    def set_theme(self, theme_name: str) -> bool:
        """设置主题"""
        if theme_name in self._themes:
            self._current_theme = theme_name
            if self._config_service:
                try:
                    self._config_service.set("current_theme", theme_name)
                except Exception:
                    # 持久化失败不影响本会话主题生效（对齐 set_config_service 的容错写法）
                    pass
            return True
        return False

    def get_current_colors(self) -> dict[str, str]:
        """获取当前主题颜色"""
        return self._themes.get(self._current_theme, self._themes["静谧蓝"]).copy()

    def get_theme_names(self) -> list:
        """获取所有主题名称"""
        return list(self._themes.keys())

    def get_theme_colors(self, theme_name: str) -> dict[str, str]:
        """获取指定主题颜色（未知主题名返回空 dict）"""
        return self._themes.get(theme_name, {}).copy()
