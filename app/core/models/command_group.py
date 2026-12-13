"""
分组数据模型
"""

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from .shortcut import Shortcut

logger = logging.getLogger("超级ADB.CommandGroup")


@dataclass
class CommandGroup:
    """指令分组 - 包含多个快捷键"""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    name: str = "新分组"
    shortcuts: list[Shortcut] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "shortcuts": [s.to_dict() for s in self.shortcuts],
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "CommandGroup":
        # 安全加载：单个损坏的 shortcut 不应阻断整个分组
        shortcuts = []
        for s in (d.get("shortcuts") or []):
            if not isinstance(s, dict):
                continue
            try:
                shortcuts.append(Shortcut.from_dict(s))
            except Exception as e:
                logger.warning(f"跳过损坏的快捷键数据: {e}")
        return CommandGroup(
            # str() 兜底防非字符串类型（int id 等）；保持 None/空值回退默认的现有行为
            id=str(d.get("id")) if d.get("id") else uuid.uuid4().hex[:8],
            name=str(d.get("name")) if d.get("name") else "新分组",
            shortcuts=shortcuts,
        )
