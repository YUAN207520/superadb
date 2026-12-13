"""
快捷键数据模型
"""

import uuid
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Shortcut:
    """快捷键 - 可包含多条 ADB 指令，支持间隔执行与循环"""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    name: str = "新快捷键"
    commands: list[str] = field(default_factory=list)  # 每条一行 ADB 指令文本
    interval: float = 0.0   # 相邻指令间隔秒数（0 表示无间隔）
    loop_count: int = 1     # 整个指令序列循环次数（1=只执行一次）
    group_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "commands": self.commands,
            "interval": self.interval,
            "loop_count": self.loop_count,
            "group_id": self.group_id,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Shortcut":
        # 安全类型转换：损坏数据回退默认值而非崩溃
        try:
            interval = float(d.get("interval") or 0.0)
        except (ValueError, TypeError):
            interval = 0.0
        try:
            loop_count = int(d.get("loop_count") or 1)
        except (ValueError, TypeError):
            loop_count = 1
        # 钳制非法数值：负间隔/零循环无意义，回退安全边界值
        interval = max(0.0, interval)
        loop_count = max(1, loop_count)
        # commands 元素强制 str 类型，过滤 None 等非字符串
        raw_cmds = d.get("commands") or []
        if isinstance(raw_cmds, list):
            commands = [str(c) for c in raw_cmds if c is not None]
        else:
            commands = []
        return Shortcut(
            # str() 兜底防非字符串类型；保持 None/空值回退默认的现有行为
            id=str(d.get("id")) if d.get("id") else uuid.uuid4().hex[:8],
            name=str(d.get("name")) if d.get("name") else "新快捷键",
            commands=commands,
            interval=interval,
            loop_count=loop_count,
            group_id=str(d.get("group_id")) if d.get("group_id") else "",
        )

    def total_commands(self) -> int:
        """指令条数"""
        return len(self.commands)

    def total_executions(self) -> int:
        """总执行次数 = 指令条数 * 循环次数"""
        return len(self.commands) * max(1, self.loop_count)
