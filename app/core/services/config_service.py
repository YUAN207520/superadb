"""
配置服务 - 单例模式
基于 SQLite 嵌入式数据库，无需外部配置文件
复用计时器项目同名类结构，扩展 groups/adb_path/screenshot_dir/record_dir 访问器
"""

import copy
import json
import logging
import os
import queue
import sqlite3
import threading
import time
from typing import Any

from .. import paths as app_paths
from ..constants import DEFAULT_MIRROR_BITRATE as _DEFAULT_MIRROR_BITRATE


def _sanitize_path(path: str | None, allow_absolute: bool = True) -> str | None:
    """校验路径安全性，防止路径遍历攻击。None 或空串原样返回。
    不修改路径格式（保留原始分隔器），仅做安全检查。
    allow_absolute=False 时额外拒绝盘符绝对路径与 UNC 路径（相对路径配置项用）"""
    if not path or not path.strip():
        return path
    cleaned = path.strip()
    # 检查路径中是否包含 .. 组件（防止路径遍历）
    parts = cleaned.replace("\\", "/").split("/")
    if ".." in parts:
        return None
    if not allow_absolute:
        # Windows 盘符（C:/...）与 UNC（//server/share、\\\\server\\share）
        norm = cleaned.replace("\\", "/")
        if len(norm) >= 2 and norm[1] == ":" and norm[0].isalpha():
            return None
        if norm.startswith("//"):
            return None
        if cleaned.startswith("\\\\"):
            return None
    return cleaned


class ConfigService:
    """配置服务 - 单例模式，SQLite 存储"""

    _instance = None
    _instance_lock = threading.Lock()

    def __new__(cls):
        with cls._instance_lock:
            if cls._instance is None:
                cls._instance = super().__new__(cls)
                cls._instance._initialized = False
            return cls._instance

    def __init__(self):
        with ConfigService._instance_lock:
            if self._initialized:
                return

            self._initialized = True
            self._shutting_down = False  # shutdown 后标记不可用
            self._db_path = self._get_db_path()
            self._lock = threading.Lock()
            # 队列满时暂存的脏键：写入线程每轮补写，防内存/磁盘不一致
            self._dirty_keys: dict[str, Any] = {}

            # 初始化数据库并加载配置到内存
            self._config: dict[str, Any] = {}
            # SQLite 不可用（文件被锁/磁盘只读/删除失败等）时降级纯内存模式
            self._memory_only = False
            try:
                self._init_db()
                self._load_from_db()
            except sqlite3.Error as e:
                # 数据库损坏：备份后重建。
                # 绝不 os.remove —— 损坏的库往往还能读出部分表（用户的分组
                # 和设备别名都在里面），直接删除等于无声数据丢失，且现场
                # 证据消失后无法诊断损坏原因。改名保留，让用户/支持能取回。
                logging.getLogger("超级ADB").error(f"数据库损坏，备份后重建: {e}")
                try:
                    self._backup_broken_db()
                    self._init_db()
                    self._load_from_db()
                except Exception as e2:
                    # 恢复仍失败（文件被占用/权限/磁盘问题）：降级纯内存模式，
                    # 保证 __init__ 绝不抛出、应用可启动；配置仅本会话有效
                    logging.getLogger("超级ADB").error(
                        f"数据库恢复失败，降级纯内存模式: {e2}")
                    self._memory_only = True
                    self._config = self._get_default_config()

            # 异步写入队列（限制大小防止内存泄漏）
            self._write_queue: queue.Queue = queue.Queue(maxsize=1000)
            # 退出信号：独立于队列，防止队列满时哨兵无法入队
            self._exit_event = threading.Event()
            self._writer_thread = threading.Thread(target=self._write_loop, daemon=True)
            self._writer_thread.start()

    def _backup_broken_db(self) -> str:
        """把损坏的数据库（含 WAL/SHM）改名成带时间戳的 .bak，返回备份前缀

        用改名而非删除：损坏库仍可能被 sqlite3 部分读取（用户配置价值高），
        且保留现场便于定位损坏原因（断电? 多实例并发写?）。备份失败不阻断
        重建——此时只剩原路径可复用，直接覆盖更符合"恢复到可用状态"的目标。
        """
        if not os.path.exists(self._db_path):
            return ""
        stamp = time.strftime("%Y%m%d_%H%M%S")
        target = f"{self._db_path}.broken-{stamp}"
        try:
            os.replace(self._db_path, target)
        except OSError as e:
            logging.getLogger("超级ADB").error(f"备份损坏数据库失败: {e}")
            return ""
        for suffix in ("-wal", "-shm"):
            side = self._db_path + suffix
            if os.path.exists(side):
                try:
                    os.replace(side, target + suffix)
                except OSError:
                    pass
        logging.getLogger("超级ADB").warning(f"损坏的数据库已备份到: {target}")
        return target

    def _get_db_path(self) -> str:
        """获取数据库路径——统一走便携优先的数据目录解析

        不再直接写 %APPDATA%：绿色版换机后配置与用例库必须跟着程序走，
        详见 app/core/paths.py 的优先级说明。
        """
        return app_paths.db_path()

    def _get_default_config(self) -> dict[str, Any]:
        """默认配置"""
        return {
            "current_theme": "静谧蓝",
            "always_on_top": False,
            "autostart": False,
            "window_position": None,
            "adb_path": None,
            "screenshot_dir": None,
            "record_dir": None,
            "monkey_dir": None,
            "monkey_events": 2000,
            "monkey_duration": 60,
            "monkey_throttle": 1000,
            "monkey_seed": "",
            "monkey_capture_window": 30,
            "monkey_mode": "random",
            "close_to_tray": False,
            "adb_timeout": 60,
            "poll_interval_active": 3000,
            "poll_interval_idle": 15000,
            "console_max_lines": 5000,
            "mirror_idle_timeout": 5,
            "groups": self._get_default_groups(),
        }

    @staticmethod
    def _get_default_groups() -> list[dict[str, Any]]:
        """默认分组数据"""
        return [
            {
                "id": "default",
                "name": "默认分组",
                "shortcuts": [
                    {
                        "id": "sc_home",
                        "name": "返回主页",
                        "commands": ["adb shell input keyevent KEYCODE_HOME"],
                        "interval": 0.0,
                        "loop_count": 1,
                        "group_id": "default",
                    },
                    {
                        "id": "sc_back",
                        "name": "返回上一级",
                        "commands": ["adb shell input keyevent KEYCODE_BACK"],
                        "interval": 0.0,
                        "loop_count": 1,
                        "group_id": "default",
                    },
                    {
                        "id": "sc_engmode",
                        "name": "进入工程模式",
                        "commands": ["adb shell am start -n com.desaysv.engmode/.MainActivity"],
                        "interval": 0.0,
                        "loop_count": 1,
                        "group_id": "default",
                    },
                    {
                        "id": "sc_root",
                        "name": "进入root",
                        "commands": ["adb root"],
                        "interval": 0.0,
                        "loop_count": 1,
                        "group_id": "default",
                    },
                    {
                        "id": "sc_remount",
                        "name": "remount",
                        "commands": ["adb root", "adb remount"],
                        "interval": 1.0,
                        "loop_count": 1,
                        "group_id": "default",
                    },
                    {
                        "id": "sc_bugreport",
                        "name": "导出安卓LOG",
                        "commands": ["adb bugreport"],
                        "interval": 0.0,
                        "loop_count": 1,
                        "group_id": "default",
                    },
                ],
            }
        ]

    def _init_db(self):
        """初始化数据库表"""
        with self._lock:
            conn = sqlite3.connect(self._db_path)
            try:
                conn.execute('PRAGMA journal_mode=WAL')
                conn.execute('PRAGMA synchronous=NORMAL')
                conn.execute('''
                    CREATE TABLE IF NOT EXISTS config (
                        key   TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                ''')
                conn.commit()
            finally:
                conn.close()

    def _load_from_db(self):
        """从数据库加载全部配置到内存"""
        with self._lock:
            # 先填默认值
            self._config = self._get_default_config()

            conn = sqlite3.connect(self._db_path)
            try:
                cursor = conn.execute('SELECT key, value FROM config')
                for key, value in cursor:
                    try:
                        self._config[key] = json.loads(value)
                    except (json.JSONDecodeError, TypeError) as e:
                        logging.getLogger("超级ADB").warning(
                            f"配置项 '{key}' JSON 解码失败，使用默认值: {e}")
            finally:
                conn.close()

    def _write_loop(self):
        """后台写入线程，从队列取任务执行，通过 _exit_event 退出"""
        while not self._exit_event.is_set():
            try:
                task = self._write_queue.get(timeout=0.5)
                if task is None:  # 兼容旧哨兵
                    self._write_queue.task_done()
                    # 此处 break 跳过主循环但不会丢任务：末尾的 drain
                    # 循环会继续消费队列中剩余任务（含 None 哨兵），
                    # 保持现状（低风险），见循环尾 drain
                    break
                key, value = task
                try:
                    self._execute_write(key, value)
                except Exception as e:
                    # 写盘失败（磁盘满/SMB 不可写）：不能只记日志丢弃，
                    # 否则内存与磁盘永久不一致，重启后该键回退旧值。
                    # 转入脏键集合，由 _flush_dirty_keys 周期性重试
                    logging.getLogger("超级ADB").error(
                        f"配置写入失败，标记脏键待重试 key={key}: {e}")
                    with self._lock:
                        self._dirty_keys[key] = value
                finally:
                    self._write_queue.task_done()
            except queue.Empty:
                # 每轮空转时补写脏键（队列满被拒的写入），成功后清除
                self._flush_dirty_keys()
                continue
        # 退出前排空队列中剩余任务
        # 用 get_nowait 循环代替 empty() 判断（empty() 与并发 put 有竞态，
        # 会漏掉最后入队的任务）
        while True:
            try:
                task = self._write_queue.get_nowait()
            except queue.Empty:
                break
            if task is None:
                self._write_queue.task_done()
                continue
            key, value = task
            try:
                self._execute_write(key, value)
            except Exception as e:
                # 退出前最后一次补写仍失败：此时线程即将结束，脏键重试
                # 已无机会执行，但必须留痕——否则用户会以为配置已保存
                logging.getLogger("超级ADB").error(
                    f"退出前配置写入失败，该键本次修改将丢失 key={key}: {e}")
            finally:
                self._write_queue.task_done()

    def _flush_dirty_keys(self):
        """补写队列满时暂存的脏键（成功即清除，失败下轮重试）"""
        while True:
            with self._lock:
                if not self._dirty_keys:
                    return
                key, value = next(iter(self._dirty_keys.items()))
            try:
                self._execute_write(key, value)
                with self._lock:
                    self._dirty_keys.pop(key, None)
            except Exception as e:
                logging.getLogger("超级ADB").error(f"脏键补写失败 key={key}: {e}")
                return

    def _execute_write(self, key: str, value: Any):
        """将单个配置项写入 sqlite（调用方负责 task_done 与异常处理）"""
        with self._lock:
            conn = sqlite3.connect(self._db_path)
            try:
                conn.execute(
                    'INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)',
                    (key, json.dumps(value, ensure_ascii=False))
                )
                conn.commit()
            finally:
                conn.close()

    def _save_to_db(self, key: str, value: Any):
        """将写入任务放入异步队列（纯内存模式下为空操作）"""
        if self._memory_only:
            return
        try:
            json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError) as e:
            logging.getLogger("超级ADB").error(f"配置值不可序列化，丢弃写入 key={key}: {e}")
            return
        try:
            self._write_queue.put((key, value), timeout=5)
        except queue.Full:
            # 不静默丢写：记入脏键集合，写入线程每轮循环后补写，
            # 否则内存与磁盘永久不一致，重启后配置回退
            logging.getLogger("超级ADB").error(f"配置写入队列已满，标记脏键待补写: key={key}")
            with self._lock:
                self._dirty_keys[key] = value

    def get(self, key: str, default: Any = None) -> Any:
        """获取配置项（返回深拷贝，防止调用方修改内层 dict 污染内存配置）"""
        with self._lock:
            return copy.deepcopy(self._config.get(key, default))

    def set(self, key: str, value: Any):
        """设置配置项（入库前深拷贝，与 get 返回深拷贝对称，
        防止调用方后续修改原对象污染内存配置）"""
        value = copy.deepcopy(value)
        with self._lock:
            if self._shutting_down:
                return  # 关闭中不再写入
            self._config[key] = value
        # 入队在锁外执行：队列满时 put(timeout=5) 最长阻塞 5s，
        # 持锁等代会卡住所有 get/set 调用方。锁内已更新内存 dict，
        # 持久化顺序由单队列 FIFO 保证，与原行为一致
        self._save_to_db(key, value)

    def get_all(self) -> dict[str, Any]:
        """获取所有配置"""
        with self._lock:
            return copy.deepcopy(self._config or {})

    def _get_str(self, key: str, default: str | None = None) -> str | None:
        """读取字符串配置（缺失或类型不符时返回 default）"""
        with self._lock:
            v = self._config.get(key, default)
        return v if isinstance(v, str) else default

    def _get_int(self, key: str, default: int, lo: int | None = None,
                 hi: int | None = None) -> int:
        """读取整数配置：类型错误回落默认值，lo/hi 给定时夹取区间。

        越界值（手改配置文件、旧版本遗留）会让相关功能要么瞬间超时、
        要么长期卡死，统一在读取侧夹取一次，各调用点不必重复防御。
        """
        with self._lock:
            try:
                v = int(self._config.get(key, default))
            except (TypeError, ValueError):
                return default
        if lo is not None:
            v = max(lo, v)
        if hi is not None:
            v = min(hi, v)
        return v

    def _get_bool(self, key: str, default: bool) -> bool:
        """读取布尔配置（真值转换，与既有 bool(...) 语义一致）"""
        with self._lock:
            return bool(self._config.get(key, default))

    # ---- 分组与快捷键 ----
    def get_groups(self) -> list[dict]:
        """获取分组列表（返回深拷贝，内层 dict/shortcut 与内存配置隔离）"""
        with self._lock:
            groups = self._config.get("groups", [])
            # 防御：JSON 损坏导致 groups 为 None
            if groups is None:
                return []
            return copy.deepcopy(groups)

    def set_groups(self, groups: list[dict]):
        """设置分组列表（深拷贝入库，防调用方后续修改污染内存配置）"""
        groups = copy.deepcopy(groups)
        with self._lock:
            self._config["groups"] = groups
        self._save_to_db("groups", groups)

    # ---- ADB 路径 ----
    def get_adb_path(self) -> str | None:
        """获取 ADB 可执行文件路径"""
        return self._get_str("adb_path")

    def set_adb_path(self, path: str | None):
        """设置 ADB 可执行文件路径（绝对路径合法，仅拦 .. 遍历）"""
        path = _sanitize_path(path, allow_absolute=True)
        if path is None:
            return
        with self._lock:
            self._config["adb_path"] = path
        self._save_to_db("adb_path", path)

    # ---- 截图目录 ----
    def get_screenshot_dir(self) -> str | None:
        """获取截图保存目录"""
        return self._get_str("screenshot_dir")

    def set_screenshot_dir(self, path: str | None):
        """设置截图保存目录"""
        path = _sanitize_path(path)
        with self._lock:
            self._config["screenshot_dir"] = path
        self._save_to_db("screenshot_dir", path)

    # ---- 录屏目录 ----
    def get_record_dir(self) -> str | None:
        """获取录屏保存目录"""
        return self._get_str("record_dir")

    def set_record_dir(self, path: str | None):
        """设置录屏保存目录"""
        path = _sanitize_path(path)
        with self._lock:
            self._config["record_dir"] = path
        self._save_to_db("record_dir", path)

    # ---- Monkey 测试配置 ----
    def get_monkey_dir(self) -> str | None:
        """获取 Monkey 报告保存目录"""
        return self._get_str("monkey_dir")

    def set_monkey_dir(self, path: str | None):
        """设置 Monkey 报告保存目录"""
        path = _sanitize_path(path)
        with self._lock:
            self._config["monkey_dir"] = path
        self._save_to_db("monkey_dir", path)

    def get_monkey_events(self) -> int:
        """获取 Monkey 测试默认事件数"""
        return self._get_int("monkey_events", 2000)

    def set_monkey_events(self, events: int):
        """设置 Monkey 测试默认事件数"""
        with self._lock:
            self._config["monkey_events"] = events
        self._save_to_db("monkey_events", events)

    def get_monkey_duration(self) -> int:
        """获取 Monkey 测试默认时长（分钟）"""
        return self._get_int("monkey_duration", 60)

    def set_monkey_duration(self, minutes: int):
        """设置 Monkey 测试默认时长（分钟）"""
        with self._lock:
            self._config["monkey_duration"] = minutes
        self._save_to_db("monkey_duration", minutes)

    def get_monkey_throttle(self) -> int:
        """获取 Monkey 事件固定间隔（毫秒）"""
        return self._get_int("monkey_throttle", 1000)

    def set_monkey_throttle(self, throttle_ms: int):
        """设置 Monkey 事件间隔（毫秒）"""
        with self._lock:
            self._config["monkey_throttle"] = throttle_ms
        self._save_to_db("monkey_throttle", throttle_ms)

    def get_monkey_seed(self) -> str:
        """获取 Monkey 随机种子（空串=不固定）"""
        return self._get_str("monkey_seed", "")

    def set_monkey_seed(self, seed: str):
        """设置 Monkey 随机种子"""
        with self._lock:
            self._config["monkey_seed"] = seed
        self._save_to_db("monkey_seed", seed)

    def get_monkey_capture_window(self) -> int:
        """获取崩溃现场日志窗口秒数（前后各 N 秒，默认 30）"""
        return self._get_int("monkey_capture_window", 30, 5, 300)

    def set_monkey_capture_window(self, seconds: int):
        """设置崩溃现场日志窗口秒数"""
        seconds = max(5, min(int(seconds), 300))
        with self._lock:
            self._config["monkey_capture_window"] = seconds
        self._save_to_db("monkey_capture_window", seconds)

    def get_monkey_mode(self) -> str:
        """获取 monkey 事件模式：random=经典盲发 / smart=界面感知。默认 random。"""
        mode = (self._config.get("monkey_mode") or "random").strip().lower()
        return mode if mode in ("random", "smart") else "random"

    def set_monkey_mode(self, mode: str):
        """设置 monkey 事件模式（random / smart）"""
        mode = (mode or "random").strip().lower()
        if mode not in ("random", "smart"):
            mode = "random"
        with self._lock:
            self._config["monkey_mode"] = mode
        self._save_to_db("monkey_mode", mode)

    # ---- 投屏 ----
    # 码率默认 32M：2560x1440@30 H.264 高动态（快速滑动/动画）下涂抹感
    # 明显减少的档位。实测带宽 4MB/s 仅占 USB2.0 ~11%，帧率与 16M 档无差
    # （编码器按内容动态出帧，静止时实际码率远低于上限），不会卡顿
    DEFAULT_MIRROR_BITRATE = _DEFAULT_MIRROR_BITRATE

    def get_mirror_bitrate(self) -> int:
        """获取投屏码率（bps，默认 32M）"""
        return self._get_int("mirror_bitrate", self.DEFAULT_MIRROR_BITRATE)

    def set_mirror_bitrate(self, bitrate: int):
        """设置投屏码率（bps）"""
        with self._lock:
            self._config["mirror_bitrate"] = int(bitrate)
        self._save_to_db("mirror_bitrate", int(bitrate))

    def get_mirror_max_fps(self) -> int:
        """获取投屏最大帧率（默认 30）

        帧率已在 UI 与 ScrcpyService 双层固定为 30（60 帧实测点击
        响应更差）。此方法仅保留读取能力：数据库里可能残留历史写入
        的 60，ScrcpyService._resolve_start_params 会把它夹回 30。
        """
        return self._get_int("mirror_max_fps", 30)

    def get_mirror_max_size(self) -> int:
        """获取投屏分辨率上限（0=原始分辨率，默认 0）"""
        return self._get_int("mirror_max_size", 0)

    def set_mirror_max_size(self, max_size: int):
        """设置投屏分辨率上限（0=原始）"""
        with self._lock:
            self._config["mirror_max_size"] = int(max_size)
        self._save_to_db("mirror_max_size", int(max_size))

    def get_mirror_video_codec(self) -> str:
        """获取投屏视频编码（h264=兼容性好，h265=同码率更清晰，默认 h264）"""
        with self._lock:
            v = self._config.get("mirror_video_codec", "h264")
            return v if v in ("h264", "h265") else "h264"

    def get_mirror_enhanced(self) -> bool:
        """画质增强是否开启（默认关闭）。

        开启时：码率 16→32Mbps（动态场景涂抹感减少）+ 缩放算法
        bilinear→lanczos（窗口缩放显示时文字更锐）。静止画面两者
        均无肉眼差异；带宽占用 4MB/s，USB2.0 也仅 ~11%，不卡顿。
        """
        return self._get_bool("mirror_enhanced", False)

    def set_mirror_enhanced(self, enabled: bool):
        """设置画质增强开关"""
        with self._lock:
            self._config["mirror_enhanced"] = bool(enabled)
        self._save_to_db("mirror_enhanced", bool(enabled))

    def set_mirror_video_codec(self, codec: str):
        """设置投屏视频编码（h264/h265）"""
        codec = str(codec).lower()
        if codec not in ("h264", "h265"):
            return
        with self._lock:
            self._config["mirror_video_codec"] = codec
        self._save_to_db("mirror_video_codec", codec)

    # ---- 窗口位置 ----
    def get_window_position(self) -> dict | None:
        """获取窗口位置（深拷贝，与 get() 防护策略一致，
        防调用方改写返回的 dict 污染内存配置）"""
        with self._lock:
            return copy.deepcopy(self._config.get("window_position"))

    def set_window_position(self, x: int, y: int):
        """设置窗口位置（x/y 必须是有限数值，None/NaN 拒绝）"""
        try:
            xi, yi = int(x), int(y)
        except (TypeError, ValueError):
            return  # None/NaN/非数值输入（int(NaN) 抛 ValueError）不落库
        with self._lock:
            pos = {"x": xi, "y": yi}
            self._config["window_position"] = pos
        self._save_to_db("window_position", pos)

    # ---- 行为 / 性能 ----
    def get_close_to_tray(self) -> bool:
        """关闭主窗口时是否最小化到托盘（默认否，直接退出）"""
        return self._get_bool("close_to_tray", False)

    def set_close_to_tray(self, enabled: bool):
        """设置关闭时最小化到托盘"""
        with self._lock:
            self._config["close_to_tray"] = bool(enabled)
        self._save_to_db("close_to_tray", bool(enabled))

    def get_adb_timeout(self) -> int:
        """获取 ADB 单条命令默认超时秒数（合法区间 5~300）"""
        # 越界值会让命令要么瞬间超时、要么卡死界面，统一夹到合理区间
        return self._get_int("adb_timeout", 60, 5, 300)

    def set_adb_timeout(self, seconds: int):
        """设置 ADB 命令默认超时（秒）"""
        try:
            v = max(5, min(300, int(seconds)))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._config["adb_timeout"] = v
        self._save_to_db("adb_timeout", v)

    def get_poll_interval_active(self) -> int:
        """获取设备轮询的高频间隔毫秒数（设备敏感页面，默认 3000）"""
        return self._get_int("poll_interval_active", 3000, 1000, 60000)

    def set_poll_interval_active(self, ms: int):
        """设置设备轮询高频间隔（毫秒）"""
        try:
            v = max(1000, min(60000, int(ms)))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._config["poll_interval_active"] = v
        self._save_to_db("poll_interval_active", v)

    def get_poll_interval_idle(self) -> int:
        """获取设备轮询的低频间隔毫秒数（其他页面，默认 15000）"""
        return self._get_int("poll_interval_idle", 15000, 1000, 300000)

    def set_poll_interval_idle(self, ms: int):
        """设置设备轮询低频间隔（毫秒）"""
        try:
            v = max(1000, min(300000, int(ms)))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._config["poll_interval_idle"] = v
        self._save_to_db("poll_interval_idle", v)

    def get_console_max_lines(self) -> int:
        """获取 ADB 控制台保留的最大行数（默认 5000，区间 200~100000）"""
        return self._get_int("console_max_lines", 5000, 200, 100000)

    def set_console_max_lines(self, lines: int):
        """设置控制台最大保留行数"""
        try:
            v = max(200, min(100000, int(lines)))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._config["console_max_lines"] = v
        self._save_to_db("console_max_lines", v)

    def get_db_path(self) -> str:
        """配置文件（SQLite）所在绝对路径，供设置页「打开配置目录」使用"""
        return self._db_path

    def get_mirror_idle_timeout(self) -> int:
        """获取投屏空闲自动停止的超时分钟数（离开投屏页后计时，默认 5）

        该值需在「切走看一眼就回来」与「后台空转浪费 USB/CPU」之间
        平衡：太小会打断正常操作，太大则投屏长时间无人看仍在耗资源。
        """
        return self._get_int("mirror_idle_timeout", 5, 1, 60)

    def set_mirror_idle_timeout(self, minutes: int):
        """设置投屏空闲自动停止超时（分钟）"""
        try:
            v = max(1, min(60, int(minutes)))
        except (TypeError, ValueError):
            return
        with self._lock:
            self._config["mirror_idle_timeout"] = v
        self._save_to_db("mirror_idle_timeout", v)

    def reset_to_defaults(self, keep_keys=("groups",)):
        """恢复默认设置：遍历默认字典逐项写回。

        跳过 keep_keys 中的键——快捷键分组是用户长期积累的数据，
        「恢复默认设置」不应连带删除。
        """
        defaults = self._get_default_config()
        for key, value in defaults.items():
            if key in keep_keys:
                continue
            # 直接覆盖内存 + 入队，避免逐键写专用 setter（部分 setter
            # 会做路径校验/夹取，对默认值无需重复处理）
            with self._lock:
                self._config[key] = copy.deepcopy(value)
            self._save_to_db(key, value)

    def flush(self):
        """等待异步写入队列全部完成（动态超时，防大量积压时过早放弃）"""
        if self._shutting_down:
            # shutdown 后写入线程已停且队列已清空，join 会永久卡住
            return
        done = threading.Event()

        def _join():
            try:
                self._write_queue.join()
            finally:
                done.set()

        t = threading.Thread(target=_join, daemon=True, name="ConfigFlush")
        t.start()
        # 根据队列积压量动态计算超时：每 100 个任务给 1 秒，最少 3 秒最多 15 秒
        qsize = self._write_queue.qsize()
        timeout = max(3.0, min(15.0, 3.0 + qsize * 0.01))
        done.wait(timeout=timeout)

    def shutdown(self):
        """关闭写入线程（与 set() 持同一把 _lock 串行化，保证关闭窗口无写入被静默丢弃）
        顺序：先置 _shutting_down 阻止新写入入队 → 停线程 → 排空消费剩余任务 → 清空队列
        注：shutdown 后 ConfigService() 会创建全新实例对象（新 _lock/队列/线程），
        残留旧线程（join 超时未退）引用的是旧实例属性，与新实例互不干扰；
        其唯一副作用是与新 writer 并发写同一 db 文件——WAL 模式下并发写由
        SQLite 串行化，冲突报错已被 _write_loop 的 except 吞掉，无数据损坏"""
        with self._lock:
            self._shutting_down = True
        # 先落盘脏键（队列满时被拒的写入）：停线程后 _flush_dirty_keys
        # 不会再被调用，此处不补写会在退出时静默丢失这些配置
        try:
            self._flush_dirty_keys()
        except Exception:
            logging.getLogger("超级ADB").error("退出前补写脏键失败", exc_info=True)
        if self._writer_thread is None or not self._writer_thread.is_alive():
            self._writer_thread = None
        else:
            # 用 Event 信号退出，不依赖哨兵入队（避免队列满时哨兵无法放入）
            self._exit_event.set()
            self._writer_thread.join(timeout=5.0)
            if self._writer_thread.is_alive():
                logging.getLogger("超级ADB").warning(
                    "配置写入线程未在超时内退出，其 drain 可能与新实例并发写库"
                    "（WAL 下安全，仅日志噪音）")
            else:
                # 线程正常退出前排空了队列（_write_loop 末尾的 drain 循环），此时队列已空
                pass
            self._writer_thread = None
        # 清空可能残留的队列，防止 shutdown 后写入任务永久排队无人消费
        # （_shutting_down 已置 True，后续 set() 不会在入队后被丢弃——它们在 set() 内就被拒绝了）
        # 用 get_nowait 循环代替 empty() 判断：empty() 与并发 put 有竞态，
        # 循环 + except Empty 天然收敛（get 阻塞在空队列上才需判断）
        while True:
            try:
                self._write_queue.get_nowait()
            except queue.Empty:
                break
            try:
                # 残留旧 writer 线程（join 超时未退）可能已对同一任务调过
                # task_done，超额调用会抛 ValueError("task_done() called too
                # many times")——吞掉即可，队列最终会归零
                self._write_queue.task_done()
            except ValueError:
                pass
        # 重置初始化标志，允许单例重建后重新启动写入线程
        self._initialized = False
        # 清空单例引用，使下次 ConfigService() 走全新初始化路径
        with ConfigService._instance_lock:
            ConfigService._instance = None
