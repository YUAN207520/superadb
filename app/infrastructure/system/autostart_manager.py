"""
开机自启动管理器
Windows 注册表方式，复用计时器项目同名类结构
"""

import logging
import os
import shlex
import sys


class AutostartManager:
    """开机自启动管理器（Windows 注册表）"""

    APP_NAME = '超级ADB'
    _RUN_KEY = r'Software\Microsoft\Windows\CurrentVersion\Run'

    def _get_raw_exe_path(self) -> str:
        """获取当前可执行文件路径（不含引号，用于 is_enabled 比对）"""
        if getattr(sys, 'frozen', False):
            return sys.executable
        return os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
            "main.py")

    @staticmethod
    def _quote_path(path: str) -> str:
        """给命令行路径参数加引号，并拒绝会破坏引号闭合的字符。

        Windows 路径不允许包含双引号（文件名非法字符），一旦出现只可能
        来自异常来源（环境变量注入等）。此时注册表值会被解析成错误的
        命令，开机后启动失败且不报错——宁可抛错让 enable() 记录失败。
        """
        if '"' in path:
            raise ValueError(f"路径含双引号，无法作为命令行参数: {path!r}")
        return f'"{path}"'

    def _get_exe_path(self) -> str:
        """获取当前可执行文件路径（含引号，防路径带空格时注册表命令解析断裂）"""
        raw = self._get_raw_exe_path()
        if getattr(sys, 'frozen', False):
            # 冻结模式：路径可能含空格（如 C:\Program Files\...），必须整体加引号，
            # 否则注册表 Run 键的命令 "--autostart" 参数会被解析到错误的路径上
            return self._quote_path(raw)
        # 开发模式：pythonw.exe + main.py。
        # 必须用 pythonw 而不是 sys.executable —— 后者通常是带控制台的
        # 解释器（python.exe/py.exe），开机自启时会在桌面弹出一个常驻的
        # 黑色控制台窗口（且关掉它等于杀掉程序）。
        #
        # 判定不用「文件名必须等于 python.exe」：用户可能通过 py.exe
        # 启动器、conda/venv 的自定义解释器名、或重命名过的 python 副本
        # 运行，这些同样带控制台。改为「同目录存在 pythonw.exe 就用它」，
        # 覆盖面更全且不会误伤（pythonw 存在即说明是标准 Windows 发行版
        # 布局，两者 ABI 一致）。
        exe_dir, exe_name = os.path.split(sys.executable)
        interpreter = sys.executable
        if not exe_name.lower().startswith("pythonw"):
            candidate = os.path.join(exe_dir, "pythonw.exe")
            if os.path.isfile(candidate):
                interpreter = candidate
        # 两个参数各自独立加引号：路径含空格时前者不加引号会把后半截
        # 当成独立参数（pythonw 收到错误的脚本路径，开机静默失败）
        return f"{self._quote_path(interpreter)} {self._quote_path(raw)}"

    def _read_registry_value(self) -> str:
        """读取注册表 Run 键中本程序的值，未注册返回空串"""
        if sys.platform != 'win32':
            return ''
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._RUN_KEY, 0, winreg.KEY_READ) as key:
                value, _ = winreg.QueryValueEx(key, self.APP_NAME)
                return str(value)
        except Exception:
            return ''

    @staticmethod
    def _split_command_line(value: str) -> list[str]:
        """按 Windows 命令行规则切分注册表值，保留引号段作为整体

        注册表值形如 '"C:\\App\\App.exe" --autostart' 或
        '"C:\\Python\\pythonw.exe" "D:\\proj\\main.py"'。
        """
        try:
            return shlex.split(value, posix=False)
        except ValueError:
            # 引号不配对等畸形值：整串当作单个 token 交给调用方规范化比较
            return [value]

    def _is_our_value(self, value: str) -> bool:
        """校验注册表值是否指向本程序（不误判/不误删用户自定义同名项）

        精确比对路径片段而非子串包含：后者的 "C:\\x\\main.py" in "C:\\x\\main.py.bak"
        会成立，导致 disable() 误删指向其他程序的同名自启项。
        """
        if not value:
            return False
        try:
            raw = os.path.normcase(os.path.normpath(self._get_raw_exe_path()))
        except (OSError, ValueError):
            return False
        for token in self._split_command_line(value):
            token = token.strip('"')
            if not token:
                continue
            try:
                if os.path.normcase(os.path.normpath(token)) == raw:
                    return True
            except (OSError, ValueError):
                continue
        return False

    def is_enabled(self) -> bool:
        """检查是否已启用自启（值须指向本程序才视为已启用）"""
        if sys.platform != 'win32':
            return True
        return self._is_our_value(self._read_registry_value())

    def enable(self) -> bool:
        """启用自启，返回是否成功"""
        if sys.platform != 'win32':
            logging.getLogger("超级ADB").warning("非 Windows 平台，开机自启不可用")
            return False
        # 开发模式：注册前校验 main.py 存在，避免写入无效命令
        if not getattr(sys, 'frozen', False) and not os.path.isfile(self._get_raw_exe_path()):
            logging.getLogger("超级ADB").error(
                f"自启注册失败：main.py 不存在: {self._get_raw_exe_path()}")
            return False
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.SetValueEx(key, self.APP_NAME, 0, winreg.REG_SZ, f'{self._get_exe_path()} --autostart')
            return True
        except ValueError as e:
            # _get_exe_path 拒绝含双引号的路径（会破坏命令行引号闭合）
            logging.getLogger("超级ADB").error(f"启用自启失败: {e}")
            return False
        except Exception as e:
            logging.getLogger("超级ADB").error(f"启用自启失败: {e}")
            return False

    def disable(self) -> bool:
        """禁用自启，返回是否成功（本来就未启用返回 True）"""
        if sys.platform != 'win32':
            # 与 is_enabled 一致：非 Windows 视为"未启用"，禁用视为成功
            logging.getLogger("超级ADB").warning("非 Windows 平台，跳过禁用自启")
            return True
        # 值不指向本程序（用户自定义同名项/未注册）时不删除
        if not self._is_our_value(self._read_registry_value()):
            return True
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, self._RUN_KEY, 0, winreg.KEY_SET_VALUE) as key:
                winreg.DeleteValue(key, self.APP_NAME)
            return True
        except FileNotFoundError:
            return True  # 本来就没注册，视为成功
        except PermissionError:
            logging.getLogger("超级ADB").error("禁用自启失败：权限不足")
            return False
        except Exception as e:
            logging.getLogger("超级ADB").error(f"禁用自启失败: {e}")
            return False

    def toggle(self):
        """切换自启状态"""
        if self.is_enabled():
            self.disable()
        else:
            self.enable()
