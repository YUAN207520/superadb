"""
快捷键分组管理服务
CRUD + 持久化 + 默认分组加载
"""

import copy
import logging
import threading

from PySide6.QtCore import QObject, Signal

from ..models.command_group import CommandGroup
from ..models.shortcut import Shortcut
from .config_service import ConfigService

logger = logging.getLogger("超级ADB.ShortcutService")


class ShortcutService(QObject):
    """快捷键分组管理服务"""

    # 分组或快捷键数据变更时发此信号，视图据此刷新
    changed = Signal()

    def __init__(self, config_service: ConfigService, parent=None):
        super().__init__(parent)
        self._config_service = config_service
        self._groups: list[CommandGroup] = []
        self._lock = threading.Lock()  # 保护 _groups 并发 CRUD
        self._load()

    def _load(self):
        """从配置加载分组。配置损坏（get_groups 抛错/条目缺字段）时
        回退默认分组而非令构造失败（服务构造失败=应用启动崩溃）"""
        try:
            raw = self._config_service.get_groups()
        except Exception:
            logger.exception("读取分组配置失败，回退默认分组")
            raw = None
        if not raw:
            # 首次启动：写入默认分组
            raw = ConfigService._get_default_groups()
            self._config_service.set_groups(raw)
        try:
            self._groups = [CommandGroup.from_dict(g) for g in raw]
        except Exception:
            logger.exception("分组数据损坏（部分条目缺字段），回退默认分组")
            self._groups = []
            raw = ConfigService._get_default_groups()
            try:
                self._groups = [CommandGroup.from_dict(g) for g in raw]
                self._config_service.set_groups(raw)
            except Exception:
                logger.exception("默认分组加载也失败，以空分组启动")
                self._groups = []
        # 确保 shortcut 的 group_id 与所在 group 一致
        for g in self._groups:
            for sc in g.shortcuts:
                sc.group_id = g.id
        logger.info(f"已加载 {len(self._groups)} 个分组")

    def _save(self):
        """写回配置。失败时记日志（内存已改、持久化缺失，下次成功
        保存会覆盖，至少可追溯而非静默不一致）"""
        try:
            self._config_service.set_groups([g.to_dict() for g in self._groups])
        except Exception:
            logger.exception("分组配置写回失败（内存状态已更新，下次保存将重试覆盖）")

    # ---- 分组 CRUD ----
    def get_groups(self) -> list[CommandGroup]:
        """获取所有分组（返回拷贝，避免外部遍历与后台 CRUD 竞态）。
        元素为浅拷贝实例：外部改其字段不会回写内部状态（shortcut 列表
        仍共享引用，调用方不应原地修改其中的 Shortcut 对象）"""
        with self._lock:
            return [copy.copy(g) for g in self._groups]

    def get_group(self, group_id: str) -> CommandGroup | None:
        """获取指定分组（返回浅拷贝实例，修改不会影响内部数据）"""
        with self._lock:
            for g in self._groups:
                if g.id == group_id:
                    return copy.copy(g)
            return None

    def _get_group_locked(self, group_id: str) -> CommandGroup | None:
        """已持锁时使用的内部查找（避免与 get_group 的锁重入死锁）"""
        for g in self._groups:
            if g.id == group_id:
                return g
        return None

    def add_group(self, name: str) -> str:
        """添加分组，返回新 id"""
        with self._lock:
            group = CommandGroup(name=name)
            self._groups.append(group)
            self._save()
        self.changed.emit()
        return group.id

    def update_group(self, group_id: str, name: str) -> bool:
        """更新分组名称。分组不存在时返回 False（此前静默无反馈）"""
        with self._lock:
            g = self._get_group_locked(group_id)
            if g:
                g.name = name
                self._save()
        if g:
            self.changed.emit()
        return g is not None

    def remove_group(self, group_id: str) -> bool:
        """删除分组。默认分组（id='default'）受保护不可删除，返回 False。"""
        if group_id == "default":
            logger.warning("默认分组不可删除")
            return False
        removed = False
        with self._lock:
            before = len(self._groups)
            self._groups = [g for g in self._groups if g.id != group_id]
            removed = len(self._groups) < before
            if removed:
                self._save()
        if removed:
            self.changed.emit()
        else:
            logger.warning(f"删除分组失败：分组不存在 {group_id}")
        return removed

    # ---- 快捷键 CRUD ----
    def add_shortcut(self, group_id: str, shortcut: Shortcut) -> str:
        """添加快捷键到分组，返回快捷键 id"""
        with self._lock:
            g = self._get_group_locked(group_id)
            if g:
                shortcut.group_id = group_id
                g.shortcuts.append(shortcut)
                self._save()
        if g:
            self.changed.emit()
            return shortcut.id
        logger.warning(f"添加快捷键失败：分组不存在 {group_id}")
        return ""

    def update_shortcut(self, shortcut: Shortcut):
        """更新快捷键"""
        found = False
        with self._lock:
            for g in self._groups:
                for i, sc in enumerate(g.shortcuts):
                    if sc.id == shortcut.id:
                        shortcut.group_id = g.id
                        g.shortcuts[i] = shortcut
                        self._save()
                        found = True
                        break
                if found:
                    break
        if found:
            self.changed.emit()

    def remove_shortcut(self, shortcut_id: str):
        """删除快捷键"""
        removed = False
        with self._lock:
            for g in self._groups:
                original_len = len(g.shortcuts)
                g.shortcuts = [sc for sc in g.shortcuts if sc.id != shortcut_id]
                if len(g.shortcuts) < original_len:
                    removed = True
            if removed:
                self._save()
        if removed:
            self.changed.emit()

    def get_shortcut(self, shortcut_id: str) -> Shortcut | None:
        """获取指定快捷键（返回浅拷贝实例，修改不会影响内部数据）"""
        with self._lock:
            sc = self._get_shortcut_locked(shortcut_id)
            return copy.copy(sc) if sc is not None else None

    def _get_shortcut_locked(self, shortcut_id: str) -> Shortcut | None:
        """已持锁时使用的内部查找（避免与 get_shortcut 的锁重入死锁）"""
        for g in self._groups:
            for sc in g.shortcuts:
                if sc.id == shortcut_id:
                    return sc
        return None

    def move_shortcut(self, shortcut_id: str, to_group_id: str) -> bool:
        """移动快捷键到其他分组。目标分组不存在时不动原分组、返回 False"""
        with self._lock:
            target = self._get_group_locked(to_group_id)
            if not target:
                logger.warning(f"move_shortcut: 目标分组不存在: {to_group_id}")
                return False
            sc = self._get_shortcut_locked(shortcut_id)
            if not sc:
                return False
            # 从原分组移除（不走 remove_shortcut 避免重复 emit changed）
            for g in self._groups:
                g.shortcuts = [s for s in g.shortcuts if s.id != shortcut_id]
            # 添加到目标分组
            sc.group_id = to_group_id
            target.shortcuts.append(sc)
            self._save()
        self.changed.emit()
        return True
