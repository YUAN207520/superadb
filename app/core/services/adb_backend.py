"""ADB 执行后端协议

AdbService 只依赖这组接口，不依赖具体实现（当前为
infrastructure.system.adb_executor.AdbExecutor）。把契约显式化后：

- 新增后端（如网络 ADB、模拟器专用通道）只需满足协议
- 单测可注入轻量 fake，不必启动真实 adb 子进程
- 接口变更处有单一定义点

注意：Protocol 只描述运行时契约，不做 isinstance 检查（结构化类型）。
"""
from typing import Protocol, runtime_checkable

from ...infrastructure.system.adb_executor import CompletedResult, RawResult


@runtime_checkable
class AdbBackend(Protocol):
    """AdbService 依赖的最小执行后端接口"""

    def find_adb(self, custom_path: str | None = None) -> str | None:
        """查找 adb 可执行文件（优先 custom_path，其次 PATH/常见位置）"""
        ...

    def validate_path(self, path: str) -> str | None:
        """校验给定 adb 路径可用，返回错误消息（可用时返回 None）"""
        ...

    def run(self, args: list[str], timeout: int | None = 30,
            tag: str | None = None) -> CompletedResult:
        """执行命令并等待完成"""
        ...

    def run_raw(self, args: list[str], timeout: int | None = 30) -> RawResult:
        """执行命令并返回未解码输出（供调用方自行选择解码策略）"""
        ...

    def popen(self, args: list[str], drain: bool = True):
        """异步启动子进程，返回 Popen 对象"""
        ...

    def terminate_all(self, timeout: float = 1.0):
        """终止所有已登记的 adb 子进程"""
        ...

    def terminate_tag(self, tag: str, timeout: float = 1.0):
        """终止指定 tag 的 adb 子进程"""
        ...

    def register(self, proc, tag: str | None = None):
        """登记子进程（供 terminate_all/terminate_tag 终止）"""
        ...

    def unregister(self, proc):
        """注销子进程"""
        ...
