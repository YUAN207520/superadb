"""测试辅助：条件轮询等待，替代固定时长 time.sleep。

为什么需要它：
- 固定 sleep 是「慢机器误报 + 快机器白等」的双输选择。轮询在条件提前
  成立时立刻返回（整个套件更快），超时只是安全网（慢机器不误报）。
- 涉及 Qt 信号的等待必须泵事件循环：工作线程通过 QueuedConnection 投递，
  不处理事件永远不会送达槽函数（真机有事件循环所以正常，测试须显式模拟）。

此前 test_execution_service / test_memory_write_service / test_record_service /
fake_can_service 各自抄了一份几乎相同的实现，参数默认值还不一致
（timeout 2/3/10s、interval 0.02/0.05s）。统一到本模块。
"""
from __future__ import annotations

import time

DEFAULT_TIMEOUT = 3.0
DEFAULT_INTERVAL = 0.01


def _pump_events() -> None:
    """派发 Qt 事件队列。未安装 PySide6 或没有 QApplication 时静默跳过。"""
    try:
        from PySide6.QtWidgets import QApplication
    except ImportError:      # pragma: no cover - 依赖必然存在
        return
    if QApplication.instance() is not None:
        QApplication.processEvents()


def wait_until(predicate, timeout: float = DEFAULT_TIMEOUT,
               interval: float = DEFAULT_INTERVAL, pump_events: bool = True) -> bool:
    """等待 predicate() 返回真值，最多 timeout 秒。

    pump_events=True（默认）时每轮先派发 Qt 事件，供依赖信号投递的场景使用；
    纯后台线程状态（无 Qt 信号）可置 False 省掉 processEvents 开销。
    超时时刻会再判定一次，避免「信号刚入队、差最后一轮」的边界误判。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pump_events:
            _pump_events()
        if predicate():
            return True
        time.sleep(interval)
    if pump_events:
        _pump_events()
    return bool(predicate())
