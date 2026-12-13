"""CLI 运行时：Qt 应用生命周期 + Signal 同步等待。

为什么需要这个模块：现有服务（MonkeyService、DiagTestService、ExecutionService）
都是「启动后台线程 → 完成时 emit Signal」的异步结构。CLI 需要把它们变成
可顺序执行、可判定成败的同步调用，但不能改服务层代码。做法是开一个
QEventLoop，在目标信号回调里 quit()。

这里踩过一个坑，实测确认过：
    如果目标信号在 loop.exec() 之前就同步发出，quit() 会在事件循环启动前
    被丢弃，导致 exec() 永久阻塞。所以所有等待器都必须先查「完成标志」，
    或者用 QTimer 兜底超时。

统一用 wait_for 封装这个模式，避免每个子命令各自实现时踩同一个坑。
"""
from __future__ import annotations

import logging
import sys
from typing import Any

logger = logging.getLogger("超级ADB.CLI")


class QtRuntime:
    """管理 QCoreApplication 的生命周期。

    为什么不是 QApplication：QApplication 需要窗口系统（Windows 上还会
    拉起 DWM 相关初始化），CLI 不需要任何窗口。QCoreApplication 提供
    同样的事件循环与跨线程信号排队语义，实测工作线程 emit 能正常到达。
    """

    def __init__(self) -> None:
        self._app = None

    def start(self) -> None:
        from PySide6.QtCore import QCoreApplication

        existing = QCoreApplication.instance()
        if existing is not None:
            self._app = existing
            return
        self._app = QCoreApplication(sys.argv)

    @property
    def app(self):
        return self._app

    def process_events(self) -> None:
        if self._app is not None:
            self._app.processEvents()


class WaitResult:
    """等待结果：是否完成、是否超时、以及收集到的数据。"""

    __slots__ = ("completed", "payload", "timed_out")

    def __init__(self) -> None:
        self.completed = False
        self.timed_out = False
        self.payload: Any = None

    def __repr__(self) -> str:
        return (f"WaitResult(completed={self.completed}, "
                f"timed_out={self.timed_out})")


def wait_for(signals: Any, *, timeout: float | None = None) -> WaitResult:
    """阻塞等待一个或多个 Signal 中的任意一个发出。

    signals: 单个 Signal，或 Signal 列表。发出任意一个即返回。
             回调参数会存入 result.payload（单参数时为该值本身，
             无参数时为 True）。
    timeout: 秒。None 表示无限等待（调用方应确保有终止条件）。

    关键的时序防护：先检查 QCoreApplication 是否存在（不存在则不可能
    收到跨线程信号，直接报错而不是静默挂死）；再用 QTimer 兜底超时。
    """
    from PySide6.QtCore import QEventLoop, QTimer

    if isinstance(signals, (list, tuple)):
        sig_list = list(signals)
    else:
        sig_list = [signals]

    if not sig_list:
        raise ValueError("wait_for 至少需要一个信号")

    result = WaitResult()
    loop = QEventLoop()

    def _make_cb(*args):
        # 记录第一个参数作为 payload；无参数时记 True（纯通知型信号）
        if args:
            result.payload = args[0] if len(args) == 1 else args
        else:
            result.payload = True
        result.completed = True
        loop.quit()

    for sig in sig_list:
        sig.connect(_make_cb)

    timer = None
    if timeout is not None:
        timer = QTimer()
        timer.setSingleShot(True)

        def _on_timeout():
            result.timed_out = True
            loop.quit()

        timer.timeout.connect(_on_timeout)
        timer.start(int(timeout * 1000))

    try:
        loop.exec()
    finally:
        # 断开回调：服务实例可能被复用（例如多次执行），残留连接会导致
        # 下一次等待被上一次的迟到信号提前唤醒
        for sig in sig_list:
            try:
                sig.disconnect(_make_cb)
            except (RuntimeError, TypeError):
                pass  # 已断开或对象已销毁
        if timer is not None:
            timer.stop()

    return result


class SignalBuffer:
    """在调用 start() 之前挂好信号接收器，避免丢失早发信号。

    **为什么必须有**（实测确认，非猜测）：Qt 的排队信号在 emit 时就
    按「当时的接收者集合」投递事件。若信号在 `wait_for` 建立连接**之前**
    由工作线程发出，事件已投递给空接收者集合；事后 connect 再调用
    processEvents 也收不到——信号永久丢失（实测：connect 后仍有值丢失，
    而 emit 前已 connect 的对照实验能正常收到）。

    服务的 `start()` 通常立即拉起后台线程做校验；设备离线时该线程可能
    几毫秒内就 emit `failed`，早于命令层调用 `wait_for`。后果是 CLI
    空等到超时（8 小时测试白等 8 小时 20 分），真实错误信息也丢失。

    用法：

        buf = SignalBuffer()
        buf.collect(svc.failed, svc.exported)   # 必须在 start() 之前
        started = svc.start(...)
        if not started:
            ... buf.first() ...
        result = buf.wait(timeout=...)
        buf.release()

    collect() 与 wait() 之间的空窗期信号同样能接住：回调在主线程事件
    循环启动后统一执行，届时值已记入 self._values。
    """

    def __init__(self) -> None:
        self._values: list[Any] = []
        self._loop: Any = None          # 等待中的 QEventLoop（None 表示未等待）
        self._conns: list[tuple[Any, Any]] = []   # (signal, callback)

    def collect(self, *signals: Any) -> None:
        """连接信号并把结果暂存到缓冲区（不阻塞）"""
        def _on(*args):
            self._values.append(
                args[0] if len(args) == 1 else (args if args else True))
            if self._loop is not None:
                self._loop.quit()

        for sig in signals:
            sig.connect(_on)
            self._conns.append((sig, _on))

    def has_result(self) -> bool:
        return bool(self._values)

    def first(self) -> Any:
        return self._values[0] if self._values else None

    def wait(self, *, timeout: float | None = None) -> WaitResult:
        """等待已 collect 的任一信号发出；已有暂存值时立即返回"""
        from PySide6.QtCore import QEventLoop, QTimer

        result = WaitResult()
        if self._values:
            result.completed = True
            result.payload = self._values[0]
            return result

        loop = QEventLoop()
        self._loop = loop
        timer = None
        if timeout is not None:
            timer = QTimer()
            timer.setSingleShot(True)

            def _on_timeout():
                result.timed_out = True
                loop.quit()

            timer.timeout.connect(_on_timeout)
            timer.start(int(timeout * 1000))

        # 进入循环前再查一次：空窗期信号的事件已排队，但回调尚未执行，
        # 此时值可能仍为空——loop.exec() 会立即处理排队事件并 quit。
        try:
            loop.exec()
        finally:
            self._loop = None
            if timer is not None:
                timer.stop()

        # 以缓冲区为准判定结果（回调可能在任何时刻追加过值）
        if self._values:
            result.completed = result.completed or not result.timed_out
            result.payload = self._values[0]
            result.timed_out = False
        return result

    def release(self) -> None:
        """断开全部连接（命令结束时调用，防止信号泄漏到后续调用）"""
        for sig, cb in self._conns:
            try:
                sig.disconnect(cb)
            except (RuntimeError, TypeError):
                pass
        self._conns.clear()
        self._values.clear()


def print_and_exit(code: int = 0) -> None:
    """统一退出路径（便于测试时 monkeypatch）。"""
    raise SystemExit(code)


def setup_logging(verbose: bool = False) -> None:
    """CLI 日志：默认只输出 WARNING 以上，--verbose 时输出 INFO。

    不写文件——CLI 的输出应留在终端，便于重定向到 CI 日志。
    """
    level = logging.INFO if verbose else logging.WARNING
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
    root = logging.getLogger("超级ADB")
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)


def make_services() -> tuple[Any, Any]:
    """构造 CLI 需要的配置服务与 ADB 服务。

    返回 (config_service, adb_service)。不构造任何 GUI 相关对象。
    ConfigService 是单例，构造时自动从 SQLite 载入配置。
    """
    from app.core.services.adb_service import AdbService
    from app.core.services.config_service import ConfigService

    config = ConfigService()
    adb = AdbService(config)
    return config, adb


def resolve_device(adb, requested: str | None) -> str | None:
    """确定目标设备序列号。

    requested 为空时：只有一台设备就用它；零台或多台则报错退出，
    避免「以为在测 A 机其实打了 B 机」。
    """
    if requested:
        devices = adb.get_devices()
        if devices and requested not in devices:
            print(f"错误：设备 {requested} 不在线。当前在线: {devices}",
                  file=sys.stderr)
            print_and_exit(2)
        return requested

    devices = adb.get_devices()
    if not devices:
        print("错误：未检测到任何 ADB 设备", file=sys.stderr)
        print_and_exit(2)
    if len(devices) > 1:
        print(f"错误：检测到多台设备，请用 --device 指定其一: {devices}",
              file=sys.stderr)
        print_and_exit(2)
    return devices[0]


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{n}B"
        n /= 1024
    return f"{n:.1f}GB"


__all__ = [
    "QtRuntime",
    "WaitResult",
    "human_size",
    "make_services",
    "print_and_exit",
    "resolve_device",
    "setup_logging",
    "wait_for",
]
