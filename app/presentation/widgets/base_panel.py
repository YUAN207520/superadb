"""面板基类

各功能面板都需要知道"用户当前选中的设备"，注入方式统一为
set_device_provider(provider)，provider 是无参回调、返回序列号或 None。
此前 6 个 view/widget 各自实现同一段赋值逻辑（仅 docstring 措辞不同），
收敛到此基类，避免新增面板时再抄一遍。

注意：此处只统一注入入口，不提供取值 helper。各面板取设备后的异常
处理并不相同（有的要弹提示、有的静默回退），统一封装会吞掉需要展示
给用户的错误，因此取值仍由各面板显式调用 _device_provider()。
"""

from PySide6.QtWidgets import QWidget


class BasePanel(QWidget):
    """带设备选择回调注入的基础面板"""

    def __init__(self, parent=None):
        super().__init__(parent)
        # 无参回调，返回当前选中设备序列号；None 表示"未注入/未选中"
        self._device_provider = None

    def set_device_provider(self, provider):
        """注入设备选择回调，面板执行操作前调用以取到目标设备"""
        self._device_provider = provider
