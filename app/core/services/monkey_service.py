"""
Monkey 测试服务
识别设备应用、顺序对选中包执行 monkey 测试、到时收尾并抓取 logcat 崩溃日志导出 Excel
后台模型仿 RecordService：Popen 异步 + QTimer 倒计时 + 进程退出检测推进下一包
"""
import collections
import json
import logging
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from ...infrastructure.system.process_utils import terminate_and_wait
from ..constants import (
    DEVICE_PROBE_TIMEOUT,
    HEAVY_SHELL_TIMEOUT,
    PROC_KILL_TIMEOUT,
    PROC_TERMINATE_TIMEOUT,
    QUICK_SHELL_TIMEOUT,
    SHELL_QUERY_TIMEOUT,
)
from . import monkey_excel_export as _excel
from . import monkey_report as _report
from .adb_service import AdbService
from .config_service import ConfigService
from .crash_monitor import (
    CrashMonitor,
    EventTimeline,
    extract_window,
    parse_ts,
)
from .logcat_parser import parse_to_rows
from .monkey_overlay import OverlayController
from .smart_monkey import CoverageTracker, SmartMonkeyDriver

logger = logging.getLogger("超级ADB.MonkeyService")


class MonkeyService(QObject):
    """Monkey 测试服务"""

    # 测试开始
    started = Signal()
    # 每秒 tick：(已用秒, 总秒)
    tick = Signal(int, int)
    # 进度更新：(当前包序号1基, 总包数, 当前包名)
    progress = Signal(int, int, str)
    # 单包完成
    package_done = Signal(str)
    # monkey 运行日志逐行输出
    log_output = Signal(str)
    # 全部完成
    finished = Signal()
    # 报告已导出（路径）
    exported = Signal(str)
    # 手动停止
    stopped = Signal()
    # 失败/错误信息
    failed = Signal(str)
    # 应用列表扫描完成（异步）：(包名,类型) 元组列表
    packages_ready = Signal(list)
    # 定时器停止代理：QTimer 只能在所属线程启停，_finish/stop 可能
    # 在后台线程被调（退出清理路径），经 queued 信号回主线程执行
    _timer_stop_requested = Signal()

    SUBDIR = "Monkey"

    PROC_TAG = "monkey"

    def __init__(self, adb_service: AdbService, config_service: ConfigService, parent=None):
        super().__init__(parent)
        self._adb = adb_service
        self._config = config_service
        self._process: subprocess.Popen | None = None
        self._queue: list[str] = []          # 待测包名队列
        self._orig_packages: list[str] = []  # 原始包列表，队列耗尽后循环重填
        self._current_pkg: str | None = None
        self._current_index = 0              # 当前包序号(1基)
        self._total_packages = 0
        self._event_count = 2000
        self._duration_sec = 0               # 总时长秒
        self._elapsed_sec = 0                # 已用秒
        self._per_pkg_timeout = 0            # 单包超时秒（均分总时长）
        self._pkg_start_sec = 0              # 当前包已运行秒（tick计数）
        self._pkg_start_time = 0.0           # 当前包启动的 monotonic 时刻，用于检测秒退
        self._start_monotonic = 0.0          # 本轮测试启动的 monotonic 时刻（真实墙钟计时）
        self._throttle_ms = 300              # 事件间隔毫秒
        self._seed = ""                      # 随机种子（空=随机）
        self._device: str | None = None
        self._export_dir: str | None = None
        self._running = False
        self._log_thread: threading.Thread | None = None
        self._log_stop = threading.Event()
        self._crash_rows: list[list[str]] = []  # 累积所有包的崩溃日志行（即时抓取，防缓冲区覆盖）
        self._crash_keys: set = set()            # 持久化去重键集合，避免每次重建 O(n) 遍历
        self._crash_keys_max = 200000             # 去重集合上限，防长期测试内存膨胀
        self._crash_key_order = collections.deque()  # 去重 key 插入顺序（满时淘汰最旧）
        self._crash_rows_max = 200000            # 崩溃行数上限（此前无上限，重度压测可累积数百 MB；保新弃旧）
        self._raw_logs: list[str] = []           # 累积各包完整原始 logcat 文本（供开发者分析）
        self._raw_logs_max = 50                   # 原始日志条数上限（每条为单包完整文本，防长期测试内存膨胀）
        self._crash_lock = threading.Lock()       # 保护 _crash_rows 跨线程写
        self._run_log_lines: list[str] = []       # monkey 自身 stdout 运行日志（落盘用）
        self._run_log_lock = threading.Lock()     # 保护 _run_log_lines 跨线程写
        self._run_log_max = 200000                # 运行日志行数上限（防长期测试内存膨胀）
        self._crash_threads: list[threading.Thread] = []  # 跟踪异步抓取线程，导出前等待完成
        self._crash_semaphore = threading.Semaphore(5)    # 限制并发 crash log 抓取线程数，防 ADB 过载
        self._workers: list[threading.Thread] = []        # 通用工作线程登记（_spawn 创建）
        self._workers_lock = threading.Lock()             # 保护 _workers 列表跨线程读写
        self._pkg_logcat_start: str | None = None  # 当前包运行期间的 logcat 起点时间戳
        # ---- 问题现场取证 ----
        # 实时崩溃监控（每包一个 CrashMonitor）+ 操作时间线（环形缓冲）
        self._monitor: CrashMonitor | None = None
        self._monitor_snapshot: list[str] = []   # 停止监控前保留的全量日志快照
        self._timeline = EventTimeline(max_events=500)
        # 已固化的崩溃现场：每项含崩溃事件、前序操作、窗口日志路径、
        # 截图路径、复现命令等，导出阶段统一落盘
        self._incidents: list[dict] = []
        self._incidents_lock = threading.Lock()
        # 崩溃瞬间截图：直接落盘而非驻留内存。一次长测可能上百个崩溃，
        # 单张 PNG 1080p 约 1-3MB，全存内存会到几百 MB。
        # 结构：[(detected_at, temp_path, type)]，finalize 时匹配使用后删除。
        self._crash_shots: list[dict] = []
        self._crash_shots_lock = threading.Lock()
        self._shot_tmp_dir: Path | None = None
        # 截图代次：每次换包 +1。旧包的回调线程晚到时据此丢弃，防图归错包
        self._shot_generation = 0
        # 崩溃窗口前后秒数（配置键 monkey_capture_window，默认 30）
        self._capture_window = 30.0
        # ---- 智能模式（界面感知）----
        # random=经典盲发 adb shell monkey / smart=uiautomator2 界面感知
        self._mode = "random"
        # 跨包共享的界面覆盖统计（同一应用多界面在包间复用）
        self._coverage = CoverageTracker()
        # 当前运行中的智能驱动实例（None 表示走盲发或未运行）
        self._smart_driver: SmartMonkeyDriver | None = None
        # 车机屏幕悬浮统计层（不可点击，失败不影响测试）
        self._overlay: OverlayController | None = None
        self._overlay_enabled = False
        # 设备端 watchdog 补录记录（断连/重启期间设备侧自采，重连后合并）
        self._watchdog_snapshots: list[dict] = []
        self._watchdog_lock = threading.Lock()
        self._exported = False  # 本轮是否已导出报告（幂等防重复导出）
        self._run_id = ""  # 本轮唯一标识（start() 生成，设备端 watchdog 据此重置）
        self._export_wait_mode = False  # 退出场景同步导出标志：降低各环节超时避免长时间阻塞
        self._waiting_reconnect = False  # 设备断连等待重连标志
        self._reconnect_warned = False   # 断连告警是否已提示（避免每秒刷屏）
        self._consecutive_fast_exit = 0  # 连续秒退计数（非断连），超阈值停止避免无效空转
        # 包切换并发控制：后台切包线程运行时置 True，阻止 tick 重复触发切包
        self._switching = False
        self._switch_lock = threading.Lock()
        # _finish/stop 竞态保护：确保两者不会同时执行导出逻辑
        self._finish_lock = threading.Lock()
        # 共享状态锁：保护 _queue/_current_index/_current_pkg 等跨线程读写
        self._state_lock = threading.Lock()
        # 进程启动/终止互斥锁：_run_next 的"检查运行→启动→赋值 _process"块与
        # stop/_finish 的"捕获 _process→置 None"块互斥，防止新启动进程成孤儿
        self._launch_lock = threading.Lock()

        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._on_tick)
        self._timer_stop_requested.connect(self._timer.stop)
        self._sleep_guard = False  # 是否已设置阻止系统睡眠

    def set_device(self, serial: str | None):
        """设置当前测试使用的设备序列号（由 UI 选择，多设备场景）"""
        self._device = serial

    def _run(self, command: str, timeout: int = 30):
        """统一的 adb 执行入口：所有命令带 tag，stop() 时
        terminate_tag 可立即中断阻塞中的 dumpsys/logcat（否则最坏等满 timeout）"""
        return self._adb.run_command(command, device=self._device, timeout=timeout,
                                     tag=self.PROC_TAG)

    def _prevent_sleep(self):
        """阻止系统睡眠/息屏（仅 Windows），测试期间保持运行以避免 QTimer 暂停导致漏抓日志"""
        if sys.platform != 'win32' or self._sleep_guard:
            return
        try:
            import ctypes
            # ES_CONTINUOUS | ES_SYSTEM_REQUIRED | ES_DISPLAY_REQUIRED = 0x80000003
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000003)
            self._sleep_guard = True
            logger.info("已阻止系统睡眠/息屏（测试期间）")
        except Exception as e:
            logger.warning(f"阻止系统睡眠失败: {e}")

    def _allow_sleep(self):
        """恢复系统睡眠策略"""
        if sys.platform != 'win32' or not self._sleep_guard:
            return
        try:
            import ctypes
            # ES_CONTINUOUS = 0x80000000
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000)
            self._sleep_guard = False
            logger.info("已恢复系统睡眠策略")
        except Exception as e:
            # 恢复失败不阻断测试结束，但系统可能仍处于禁止休眠状态
            logger.warning(f"恢复系统睡眠策略失败: {e}")

    # ---- 应用列表 ----
    def fetch_packages(self) -> list[tuple[str, str]]:
        """
        获取设备全部已安装应用
        返回 [(包名, 类型标记)]，类型标记: "system" / "third-party"
        执行 adb shell pm list packages -s（系统）与 -3（第三方）分别获取并标记
        """
        err = self._adb.ensure_ready()
        if err:
            self.failed.emit(err)
            return []
        return self._fetch_packages_inner()

    def fetch_packages_async(self):
        """异步扫描应用列表（后台线程），完成后 emit packages_ready，失败 emit failed"""
        def _worker():
            try:
                # 先校验 ADB/设备，不通过则 emit failed（复用 fetch_packages 的校验逻辑）
                err = self._adb.ensure_ready()
                if err:
                    self.failed.emit(err)
                    return
                pkgs = self._fetch_packages_inner()
                self.packages_ready.emit(pkgs)
            except Exception as e:
                self._report_error(f"扫描应用列表失败: {e}", e)
        self._spawn(_worker, name="MonkeyFetchPkgs")

    def _fetch_packages_inner(self) -> list[tuple[str, str]]:
        """取全部已安装包去重，过滤掉没有 Activity（无可操作页面）的包，按 -s 判断系统/第三方标记"""
        # 先取系统包集合，用于标记类型
        out = self._run("adb shell pm list packages -s", timeout=SHELL_QUERY_TIMEOUT)
        system_pkgs = set()
        if out.returncode == 0:
            for line in out.stdout.splitlines():
                line = line.strip()
                if line.startswith("package:"):
                    system_pkgs.add(line[len("package:"):])
        # 查询有 MAIN action（可操作入口页面）的包集合，过滤纯服务/库包
        actionable_pkgs = self._query_actionable_packages()
        # 取全部已安装包（无过滤），去重且过滤无 Activity 的
        out = self._run("adb shell pm list packages", timeout=SHELL_QUERY_TIMEOUT)
        result: list[tuple[str, str]] = []
        seen = set()
        if out.returncode == 0:
            for line in out.stdout.splitlines():
                line = line.strip()
                if line.startswith("package:"):
                    pkg = line[len("package:"):]
                    # 校验包名合法性：Android 包名仅允许字母/数字/下划线/点，防注入
                    if not re.match(r'^[a-zA-Z][a-zA-Z0-9_.]*$', pkg):
                        continue
                    if pkg in seen:
                        continue
                    seen.add(pkg)
                    # 过滤掉没有可操作页面的包
                    if actionable_pkgs and pkg not in actionable_pkgs:
                        continue
                    ptype = "system" if pkg in system_pkgs else "third-party"
                    result.append((pkg, ptype))
        return result

    def _query_actionable_packages(self) -> set:
        """从 dumpsys package 的 Activity Resolver Table 解析有 Activity 的包集合
        过滤掉纯后台服务、内容提供者、库包等无可操作页面的包
        一次 dumpsys 调用即可获取全部，避免逐包查询"""
        pkgs = set()
        try:
            r = self._run("adb shell dumpsys package", timeout=HEAVY_SHELL_TIMEOUT)
            if r.returncode != 0 or not r.stdout:
                return pkgs
            text = r.stdout
            # adb 在部分车机(如DesaySV Android14)输出 UTF-16 LE：
            # executor 已按 UTF-8 解码，ASCII 字符变为 "H\x00" 形式。
            # 需先经 latin-1 无损还原原始字节（字符码位==字节值），
            # 再按 UTF-16 LE 正确配对解码。注意不能先按 UTF-8 编码——
            # null 字符会被丢弃，破坏 UTF-16 的双字节配对导致乱码。
            if '\x00' in text:
                try:
                    text = text.encode('latin-1', errors='replace').decode('utf-16-le', errors='replace')
                except Exception as e:
                    logger.debug(f"UTF-16 转码失败，保留原始文本: {e}")
            # 定位 Activity Resolver Table 段（到 Service Resolver Table 为止）
            idx = text.find("Activity Resolver Table")
            if idx < 0:
                return pkgs
            end = text.find("Service Resolver Table", idx)
            if end < 0:
                end = len(text)
            sect = text[idx:end]
            # 匹配 com.pkg/.Activity 格式条目，提取包名
            for m in re.finditer(r'([\w\.]+)/[\w\.]+', sect):
                pkg = m.group(1)
                if '.' in pkg:
                    pkgs.add(pkg)
        except Exception as e:
            logger.warning(f"查询可操作包列表失败，将返回空集合(不过滤): {e}")
        return pkgs

    # ---- 测试控制 ----
    def start(self, packages: list[str], event_count: int, duration_minutes: int,
              export_dir: str | None = None, device: str | None = None) -> bool:
        """
        启动 Monkey 测试队列
        packages: 待测包名列表（顺序执行）
        event_count: 每包 monkey 事件数
        duration_minutes: 总时长（分钟），到时强制停止并抓取日志
        """
        if self._running:
            self.failed.emit("Monkey 测试已在进行中")
            return False
        if not packages:
            self.failed.emit("未选择任何应用")
            return False
        # 入口校验（纵深防御）：包名拼进 monkey/pm 命令行，当前 UI 只传
        # 扫描结果（已校验），但防止未来调用路径传入任意字符串注入
        bad = [p for p in packages
               if not isinstance(p, str)
               or not re.match(r'^[a-zA-Z][a-zA-Z0-9_.]*$', p)]
        if bad:
            self.failed.emit(f"包含非法包名，已拒绝启动: {bad[:3]}")
            logger.warning(f"拒绝启动：非法包名 {bad}")
            return False
        # ADB/设备校验移入 _start_worker（后台线程）：get_devices 同步执行 adb，
        # adb server 卡死时在 UI 线程调用会冻结界面
        self._queue = list(packages)
        self._orig_packages = list(packages)  # 保存原始包列表，队列耗尽后循环重填直到总时长到
        self._total_packages = len(packages)
        self._current_index = 0
        self._event_count = max(1, event_count)
        self._duration_sec = max(1, duration_minutes) * 60
        self._elapsed_sec = 0
        self._pkg_start_sec = 0
        # 重置单包计时基点：否则上轮残留的旧值会让首个 tick 算出巨大
        # int(now - _pkg_start_time)，触发伪单包超时误杀刚启动的 monkey
        self._pkg_start_time = time.monotonic()
        # 总时长按包均分为单包超时，避免一个包独占全部时长
        self._per_pkg_timeout = self._duration_sec // max(1, self._total_packages)
        self._refill_count = 0            # 队列重填轮数，用于检测全秒退空转
        self._refill_fast_exit_count = 0  # 连续快速耗尽轮数（全秒退检测）
        # 仅在显式传入 device 时覆盖；否则保留 set_device() 预先注入的值
        if device is not None:
            self._device = device
        self._export_dir = export_dir or str(self._default_export_dir())
        self._running = True
        self._warned_instant_exit = False   # 秒退告警（每轮测试仅提示一次）
        # 停止上一轮残留的日志读线程
        self._log_stop.set()
        self._stop_log_thread()
        # 清空上一轮累积的崩溃日志行
        # 持 _crash_lock 重置：与上一轮尚未退出的 crash 抓取线程互斥，
        # 防止旧线程向新列表写入上轮数据，或 _crash_keys/_crash_key_order 失配
        with self._crash_lock:
            self._crash_rows = []
            self._crash_keys = set()
            self._crash_key_order.clear()
            self._raw_logs = []
            self._crash_threads = []
        with self._run_log_lock:
            self._run_log_lines = []
        self._exported = False
        self._export_wait_mode = False
        self._waiting_reconnect = False
        self._reconnect_warned = False
        self._consecutive_fast_exit = 0
        # 本轮唯一标识：设备端 watchdog 据此清零计数与事件（跨重启去重）
        self._run_id = uuid.uuid4().hex[:12]
        with self._watchdog_lock:
            self._watchdog_snapshots = []
        # 读取 throttle 与 seed 配置（从 config_service）
        self._throttle_ms = max(0, self._config.get_monkey_throttle())
        self._seed = (self._config.get_monkey_seed() or "").strip()
        # 崩溃现场窗口秒数（前后各 N 秒）
        self._capture_window = float(
            self._config.get_monkey_capture_window() or 30)
        # 事件模式：random（盲发）/ smart（界面感知）
        self._mode = self._config.get_monkey_mode()
        self._coverage.clear()
        self._smart_driver = None
        # 悬浮统计层：默认开启，失败静默降级（可视化是辅助，不阻塞测试）
        self._overlay = None
        self._overlay_enabled = True
        self._timeline.clear()
        with self._incidents_lock:
            self._incidents = []

        # 计时基点：monotonic 不受系统挂起影响，息屏唤醒后真实墙钟对齐
        self._start_monotonic = time.monotonic()
        # 清空切换标志（防上一轮残留）
        self._switching = False

        self.started.emit()
        logger.info(f"Monkey 测试启动: {self._total_packages} 个包，每包 {self._event_count} 事件，"
                    f"时长 {duration_minutes} 分钟，单包超时 {self._per_pkg_timeout}s，throttle {self._throttle_ms}ms")

        # 导出目录创建失败不应让整个启动失败：_resolve_export_dir 在
        # 导出时会回退到默认目录，这里提前建目录只是让用户尽早看到产物位置
        try:
            Path(self._export_dir).mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(f"创建导出目录失败（导出时将回退默认目录）: {e}")

        # 阻止系统睡眠/息屏，保证 QTimer 持续运行不漏抓崩溃日志
        self._prevent_sleep()

        # 启动前清理设备端残留数据 + 首包启动全部在后台线程执行，避免主线程阻塞
        self._spawn(self._start_worker, name="MonkeyStart")
        self._timer.start()
        return True

    def _start_worker(self):
        """后台线程：校验 ADB/设备、清理设备残留数据并启动首个包（不阻塞 UI 线程）"""
        try:
            err = self._adb.ensure_ready()
            if err:
                self.failed.emit(err)
                self._abort_start()
                return
            self.cleanup_device_monkey_data()
            self._run_next()
        except Exception as e:
            self._abort_start()
            self._report_error(f"启动失败: {e}", e)

    def _abort_start(self):
        """启动前校验失败时复位状态：start() 已置 _running=True 并启动
        timer，若不复位，tick 空转、is_running() 恒为 True，UI 停留在
        "测试进行中" 无法自动恢复"""
        self._running = False
        # QTimer 跨线程 stop 是未定义行为（_start_worker 在后台线程），
        # 经信号回主线程；_running 已 False，_on_tick 直接跳过
        self._timer_stop_requested.emit()
        self._allow_sleep()

    def _launch_current_package(self) -> str:
        """启动当前包的 monkey 进程

        返回 'started'（已启动）/ 'skip'（跳过本包，继续下一个）/
        'stop'（用户停止或设备断连，退出整个循环）。
        """
        # 记录本包 logcat 起点，结束时抓取该包运行期间的崩溃日志
        # （ADB 阻塞调用必须在锁外执行，避免持 _state_lock 阻塞 tick/stop 等
        # 路径；单引用赋值在 GIL 下原子，tick/stop 读取时最多拿到旧值）
        self._pkg_logcat_start = self._capture_logcat_start()
        # 预授权运行时权限 + 启动应用并尝试自动点击协议/授权弹窗
        self._pre_launch_and_grant(self._current_pkg)
        if not self._running:
            return 'stop'  # prep 期间用户停止，不启动新进程
        # 持 _launch_lock 启动：与 stop/_finish 的"捕获进程→置 None"块互斥，
        # 防止检查 _running 与赋值 _process 之间被终止逻辑穿过，导致新进程成孤儿。
        # 锁内只做进程引用操作（Popen 赋值），设备可达性检查（get_devices
        # 同步 adb 最长 3s）移到锁外执行——否则 stop() 持锁等待会卡 UI 数秒
        launch_exc = None
        with self._launch_lock:
            if not self._running:
                return 'stop'  # 等锁期间用户停止，双检避免竞态
            try:
                if self._mode == "smart":
                    self._process = self._launch_smart(pkg=self._current_pkg)
                else:
                    cmd_text = self._build_monkey_cmd(self._current_pkg)
                    self._process = self._adb.run_command_popen(
                        cmd_text, device=self._device, drain=False)
            except Exception as e:
                launch_exc = e
                self._process = None
        if launch_exc is not None:
            return self._handle_launch_failure(launch_exc)
        self.progress.emit(self._current_index, self._total_packages,
                           self._current_pkg)
        logger.info(f"开始测试: {self._current_pkg} "
                    f"({self._current_index}/{self._total_packages})")
        # 启动本包的实时崩溃监控（流式 logcat，带断流重连）。
        # 必须在 monkey 进程起来之后启动，确保覆盖全部运行期。
        self._start_crash_monitor()
        self._start_log_thread()
        # 车机屏幕悬浮统计层（不可点击，不影响事件注入）
        self._ensure_overlay()
        return 'started'

    def _ensure_overlay(self):
        """确保悬浮统计层在运行（幂等）。失败静默，不阻塞测试。"""
        if not self._overlay_enabled:
            return
        try:
            if self._overlay is None:
                self._overlay = OverlayController(self._adb, self._device)
            if not self._overlay.start():
                # 启动失败后不再重试，避免每包都触发一次安装/授权开销
                self._overlay_enabled = False
                return
            # 新一轮的 run_id：设备端据此清零 watchdog 计数与事件
            self._overlay.set_run_id(self._run_id)
            self._push_overlay_state(force=True)
        except Exception as e:
            logger.debug(f"悬浮层初始化失败: {e}")
            self._overlay_enabled = False

    def _push_overlay_state(self, latest_action: str = "",
                            force: bool = False):
        """把当前统计推到悬浮层（内部限流 1s）"""
        if self._overlay is None:
            return
        try:
            driver = self._smart_driver
            state = {
                "pkg": self._current_pkg or "-",
                "mode": "智能" if self._mode == "smart" else "盲发",
                "events": driver.events_sent if driver else "-",
                "screens": driver.screens_visited if driver else "-",
                "new_screens": driver.new_screens if driver else "-",
                "coverage": self._coverage.explored,
                "elapsed": f"{self._elapsed_sec}s / {self._duration_sec}s",
                "last": latest_action,
                "crashes": self._crash_count(),
            }
            self._overlay.update(state, force=force)
        except Exception as e:
            logger.debug(f"推送悬浮层状态失败: {e}")

    def _crash_count(self) -> int:
        """已累积的崩溃条数（供悬浮层显示）"""
        try:
            with self._crash_lock:
                return len(self._crash_rows)
        except Exception:
            return 0

    def _fetch_watchdog_snapshot(self, reason: str, overlay=None):
        """拉取设备端 watchdog 存档并留痕。

        在重连恢复与测试收尾时调用：USB 断开期间 PC 看不到的字段
        （设备是否重启过、monkey 进程在设备端是否存活、PC 断连时刻）
        都在这里补齐，最终随报告落盘。
        overlay 参数用于收尾路径——此时 self._overlay 可能已置空。
        """
        target = overlay if overlay is not None else self._overlay
        if target is None:
            return
        try:
            snapshot = target.fetch_watchdog()
        except Exception as e:
            logger.debug(f"取 watchdog 快照失败: {e}")
            return
        if not snapshot:
            return
        snapshot["reason"] = reason
        snapshot["collected_at"] = datetime.now().strftime(
            "%Y-%m-%d %H:%M:%S")
        with self._watchdog_lock:
            self._watchdog_snapshots.append(snapshot)
        events = snapshot.get("events") or []
        notable = [e.get("ev") for e in events
                   if isinstance(e, dict) and e.get("ev") != "svc_start"]
        if notable:
            self._emit_status(
                f"[设备端记录] 采样 {snapshot.get('samples', 0)} 次，"
                f"monkey 存活 {snapshot.get('alive_samples', 0)} 次，"
                f"事件: {', '.join(str(x) for x in notable[-5:])}")
            logger.info(f"设备端 watchdog 事件（{reason}）: {notable}")

    def _start_crash_monitor(self):
        """为当前包拉起实时崩溃监控（替换掉上一包的实例）"""
        self._stop_crash_monitor()
        with self._crash_shots_lock:
            # 换包时上一包未被认领的截图文件要删掉，否则临时目录无限增长
            for s in self._crash_shots:
                p = s.get("path")
                if p:
                    try:
                        Path(p).unlink()
                    except Exception:
                        pass
            self._crash_shots.clear()
        # generation 用于隔离跨包脏数据：换包后旧回调线程晚到写入的截图
        # 带的是旧代次，_finalize 时会被丢弃，避免图归错包。
        self._shot_generation += 1
        generation = self._shot_generation
        pkg = self._current_pkg
        try:
            mon = CrashMonitor(
                self._adb, self._device,
                on_crash=lambda ev: self._on_crash_detected(ev, pkg, generation))
            mon.start()
            self._monitor = mon
            logger.debug("实时崩溃监控已启动")
        except Exception as e:
            # 监控失败不能影响 monkey 主流程，退化为原有的整段扫描
            logger.warning(f"实时崩溃监控启动失败（退化为事后扫描）: {e}")
            self._monitor = None

    def _on_crash_detected(self, ev: dict, pkg: str | None,
                           generation: int) -> None:
        """崩溃瞬间回调（在 CrashMonitor 的常驻 worker 里串行执行）：立刻抓屏缓存。

        这是「证据完整」的关键一环——崩溃后应用会被系统迅速清理，
        包结束再截图往往只剩桌面。此处尽力一次抓屏，失败静默，
        finalize 阶段会退回包结束截图。

        pkg/generation 由 `_start_crash_monitor` 启动时快照后作为参数传入，
        不在本线程读 `self._current_pkg`——那样在包切换窗口期会读到下一个包。

        截图写系统临时目录而非留内存：长测下上百个崩溃的 PNG 会吃掉几百 MB。
        """
        try:
            shot = self._capture_screenshot(pkg or "")
        except Exception as e:
            logger.debug(f"崩溃瞬间截图失败: {e}")
            return
        if not shot:
            return
        with self._crash_shots_lock:
            # 迟到的旧代次结果直接丢弃（可能已换包或已 finalize）
            if generation != self._shot_generation:
                logger.debug("丢弃跨代次的崩溃截图（已换包）")
                return
            path = None
            try:
                if self._shot_tmp_dir is None:
                    import tempfile
                    self._shot_tmp_dir = Path(
                        tempfile.mkdtemp(prefix="superadb_shots_"))
                path = self._shot_tmp_dir / (
                    f"shot_{generation}_{int(time.time() * 1000)}.png")
                path.write_bytes(shot)
            except Exception as e:
                logger.debug(f"崩溃截图落盘失败，退回内存保存: {e}")
                path = None
            self._crash_shots.append({
                "detected_at": float(ev.get("detected_at") or time.time()),
                "png": shot if path is None else None,
                "path": path,
                "type": ev.get("type", ""),
                "generation": generation,
            })
        logger.info(f"已抓取崩溃瞬间截图（{len(shot)//1024} KB）")

    def _stop_crash_monitor(self) -> list[dict]:
        """停止监控并返回本包捕获到的崩溃事件（不固化现场）"""
        mon = self._monitor
        self._monitor = None
        if mon is None:
            self._monitor_snapshot = []
            return []
        try:
            # 先取日志快照（stop 会终止读取线程），再取崩溃事件
            self._monitor_snapshot = mon.snapshot()
            mon.stop(timeout=2.0)
            return mon.crash_events()
        except Exception as e:
            logger.debug(f"停止崩溃监控异常: {e}")
            return []

    def _launch_smart(self, pkg: str):
        """启动智能 monkey 驱动（Popen 兼容），失败自动回退到盲发 monkey。

        回退策略：智能驱动构造/启动抛异常（uiautomator2 未安装、车机 ROM
        禁用 Accessibility、jar 推送失败等）时，打印可见告警并改用
        adb shell monkey，保证测试不中断。
        """
        try:
            driver = SmartMonkeyDriver(
                self._adb, self._device, pkg,
                max_events=self._event_count,
                throttle_ms=self._throttle_ms or 500,
                tracker=self._coverage,
                seed=self._seed,
            )
            driver.start()
            self._smart_driver = driver
            self._emit_status(
                f"[{pkg}] 智能模式：界面感知事件注入已启动"
                f"（目标 {self._event_count} 事件，throttle {self._throttle_ms or 500}ms）")
            logger.info(f"{pkg}: 智能 monkey 驱动已启动")
            return driver
        except Exception as e:
            logger.warning(f"{pkg}: 智能驱动启动失败，回退盲发 monkey: {e}")
            self._emit_status(
                f"[{pkg}] 智能模式不可用（{e}），已回退到经典 monkey")
            self._smart_driver = None
            cmd_text = self._build_monkey_cmd(pkg)
            return self._adb.run_command_popen(
                cmd_text, device=self._device, drain=False)

    def _stop_smart_driver(self):
        """停止智能驱动（若有）并取回统计信息"""
        driver = self._smart_driver
        self._smart_driver = None
        if driver is None:
            return
        try:
            driver.terminate()
            driver.kill()
            self._emit_status(
                f"[智能模式] 共注入 {driver.events_sent} 个事件，"
                f"访问 {driver.screens_visited} 个界面"
                f"（新 {driver.new_screens}），"
                f"覆盖率累计 {self._coverage.explored} 个界面")
            if driver.last_error:
                self._emit_status(f"[智能模式] 驱动错误: {driver.last_error}")
        except Exception as e:
            logger.debug(f"停止智能驱动异常: {e}")

    def _handle_launch_failure(self, launch_exc: Exception) -> str:
        """启动失败处理：断连则回队等待重连，否则跳过本包

        返回 'stop' 或 'skip'。
        """
        # 锁外检测设备是否还在（启动失败可能是设备断连）
        devices = self._adb.get_devices(timeout=DEVICE_PROBE_TIMEOUT)
        target_ok = (self._device in devices) if self._device else bool(devices)
        if not target_ok:
            # 设备断连：把当前包放回队列头部，进入等待重连模式
            self._waiting_reconnect = True
            with self._state_lock:
                self._queue.insert(0, self._current_pkg)
                self._current_index -= 1
            self._emit_status(
                f"[断连] {self._current_pkg} 启动失败，设备不可达，等待重连")
            logger.warning(
                f"设备断连（启动 {self._current_pkg} 失败），进入等待重连模式")
            return 'stop'
        self._report_error(
            f"启动 monkey 失败({self._current_pkg}): {launch_exc}", launch_exc)
        # 修正进度计数：跳过此包，回退 _current_index 避免进度虚高
        with self._state_lock:
            self._current_index -= 1
        return 'skip'

    def _maybe_refill_queue(self) -> str:
        """队列耗尽时判断是否重填，返回 'refilled' / 'finish' / 'stop'

        检测连续快速耗尽：本轮所有包秒退（运行时间几乎为 0），说明设备
        monkey 不可用；连续 3 轮全秒退则停止，避免忙循环空转浪费 CPU。
        """
        if not self._running:
            return 'stop'  # 用户停止后不重填
        if not (self._elapsed_sec < self._duration_sec and self._orig_packages):
            return 'finish'  # 队列空且总时长已到（或无原始包）
        self._refill_count += 1
        # 只有"本轮所有包均秒退"才计入快速耗尽：_consecutive_fast_exit
        # 每次秒退 +1，任一包运行≥3s 或单包超时即清零。到达重填点时
        # 计数 >= 本轮包数，说明整轮无任何正常运行的包（真正秒退）。
        # 不用绝对时长阈值：包数少/事件数小的正常快速完成会被误停。
        n_pkg = len(self._orig_packages)
        if n_pkg > 0 and self._consecutive_fast_exit >= n_pkg:
            self._refill_fast_exit_count += 1
        else:
            self._refill_fast_exit_count = 0
        # 新一轮重新累计秒退
        self._consecutive_fast_exit = 0
        if self._refill_fast_exit_count >= 3:
            self._finish()
            self.failed.emit("连续多轮所有包秒退，设备 monkey 不可用，已停止避免空转")
            logger.warning("连续3轮全秒退，停止测试避免空转")
            return 'stop'
        logger.info(f"队列耗尽但总时长未到（{self._elapsed_sec}s/"
                    f"{self._duration_sec}s），重新填充 "
                    f"{len(self._orig_packages)} 个包继续测试"
                    f"（第{self._refill_count}轮）")
        with self._state_lock:
            self._queue = list(self._orig_packages)
            self._current_index = 0  # 重新计数进度
        return 'refilled'

    def _run_next(self):
        """启动队列中下一个包的 monkey（while 循环 + 外层重填循环，防递归栈溢出）"""
        while True:
            while True:
                if not self._running:
                    return  # 用户停止后快速退出，不启动新包
                # 队列检查与 pop 同在 _state_lock 内：防止 stop() 持锁清空队列后
                # 此处仍按旧快照 pop(0) 抛 IndexError
                with self._state_lock:
                    if not self._queue:
                        break
                    self._current_pkg = self._queue.pop(0)
                    self._current_index += 1
                    self._pkg_start_sec = 0
                    self._pkg_start_time = time.monotonic()
                result = self._launch_current_package()
                if result == 'started':
                    return
                if result == 'stop':
                    return
                # 'skip'：循环跳过此包继续下一个，不递归
            action = self._maybe_refill_queue()
            if action == 'refilled':
                continue
            if action == 'finish':
                self._finish()
            return


    # 常见运行时权限列表（Android 6.0+ dangerous permissions）
    _RUNTIME_PERMISSIONS = [
        "android.permission.ACCESS_FINE_LOCATION",
        "android.permission.ACCESS_COARSE_LOCATION",
        "android.permission.READ_EXTERNAL_STORAGE",
        "android.permission.WRITE_EXTERNAL_STORAGE",
        "android.permission.CAMERA",
        "android.permission.RECORD_AUDIO",
        "android.permission.READ_CONTACTS",
        "android.permission.WRITE_CONTACTS",
        "android.permission.READ_PHONE_STATE",
        "android.permission.CALL_PHONE",
        "android.permission.READ_SMS",
        "android.permission.SEND_SMS",
        "android.permission.READ_CALENDAR",
        "android.permission.WRITE_CALENDAR",
        "android.permission.READ_CALL_LOG",
        "android.permission.WRITE_CALL_LOG",
        "android.permission.BLUETOOTH_CONNECT",
        "android.permission.BLUETOOTH_SCAN",
    ]

    def _pre_launch_and_grant(self, pkg: str):
        """每包 monkey 启动前的准备：
        1. 授予所有运行时权限（消除系统权限弹窗）
        2. 启动应用主 Activity（触发协议/免责声明弹窗）
        3. 尝试用 uiautomator 自动点击常见弹窗按钮（同意/允许/确定）
        确保应用进入可操作界面后 monkey 才开始测试
        注意：此方法在后台线程执行（_start_worker/_switch_package_worker
        经 _run_next 调用），不阻塞 UI"""
        # 1. 预授权所有运行时权限，避免系统权限弹窗阻塞
        # 合并为单条 shell（; 分隔）：18 次权限逐条 spawn adb 子进程每次
        # ~50-100ms，合并后单次 spawn，每包启动提速 ~1-2s
        # 部分权限部分设备不支持会失败，忽略即可（; 不中断后续命令）
        if self._running:
            try:
                grants = "; ".join(
                    f"pm grant {pkg} {perm}" for perm in self._RUNTIME_PERMISSIONS
                )
                self._run(f"adb shell \"{grants}\"", timeout=SHELL_QUERY_TIMEOUT)
            except Exception as e:
                logger.debug(f"运行时权限授予失败（继续后续步骤）: {e}")

        if not self._running:
            return
        # 2. 启动应用主 Activity，触发应用内协议/授权弹窗
        try:
            # 用 monkey 启动（只发1个事件就停，等价于 launch）
            self._run(f"adb shell monkey -p {pkg} -c android.intent.category.LAUNCHER 1", timeout=QUICK_SHELL_TIMEOUT)
            # 等待应用启动和弹窗渲染（缩短到1.5s，平衡渲染等待和 UI 阻塞）
            time.sleep(1.5)
        except Exception as e:
            logger.debug(f"启动应用 {pkg} 失败（可能未安装主 Activity）: {e}")

        if not self._running:
            return
        # 3. 用 uiautomator dump 界面，自动点击常见弹窗确认按钮
        self._auto_dismiss_dialogs(pkg)

    def _auto_dismiss_dialogs(self, pkg: str):
        """用 uiautomator dump UI 树，查找并点击常见弹窗按钮（同意/允许/确定/我知道了/继续）"""
        try:
            r = self._run("adb shell uiautomator dump /sdcard/ui_dump.xml", timeout=QUICK_SHELL_TIMEOUT)
            if r.returncode != 0:
                return
            # 拉取 UI dump
            r2 = self._run("adb shell cat /sdcard/ui_dump.xml", timeout=QUICK_SHELL_TIMEOUT)
            if r2.returncode != 0 or not r2.stdout:
                return
            ui_xml = r2.stdout

            # 查找常见弹窗按钮文本，按优先级匹配
            # 单字关键词用精确匹配（==），多字用包含匹配（in），避免"好的取消"误匹配"好"
            confirm_exact = {"好", "是", "OK", "Yes", "Sure"}
            confirm_contains = [
                "允许", "同意", "确定", "我知道了", "我知道啦", "继续",
                "下一步", "开始", "确认", "AGREE",
                "Accept", "Allow", "Continue", "Got it",
                "始终允许", "仅在使用中允许",
            ]
            clicked_count = 0
            import xml.etree.ElementTree as ET
            try:
                root = ET.fromstring(ui_xml)
            except Exception:
                return

            # 遍历所有可点击节点，匹配确认按钮
            for node in root.iter("node"):
                # 按钮文本可能在 text 或 content-desc 属性中
                text = (node.get("text") or node.get("content-desc") or "").strip()
                if not text:
                    continue
                # 匹配：精确匹配单字关键词，或包含匹配多字关键词
                matched = (text in confirm_exact) or any(kw in text for kw in confirm_contains)
                if not matched:
                    continue
                clickable = node.get("clickable") == "true"
                bounds_str = node.get("bounds")
                if not clickable or not bounds_str:
                    continue
                # 解析 bounds="[x1,y1][x2,y2]"，点击中心
                m = re.search(r'\[(\d+),(\d+)\]\[(\d+),(\d+)\]', bounds_str)
                if not m:
                    continue
                cx = (int(m.group(1)) + int(m.group(3))) // 2
                cy = (int(m.group(2)) + int(m.group(4))) // 2
                # 过滤零尺寸/无效节点，避免点击 (0,0) 误触状态栏
                if cx == 0 and cy == 0:
                    continue
                # 范围校验：防止恶意 XML 构造异常坐标触发系统操作
                if cx < 0 or cy < 0 or cx > 9999 or cy > 9999:
                    continue
                # 执行点击
                try:
                    self._run(f"adb shell input tap {cx} {cy}", timeout=QUICK_SHELL_TIMEOUT)
                    clicked_count += 1
                    logger.debug(f"[{pkg}] 自动点击弹窗按钮: '{text}' ({cx},{cy})")
                    time.sleep(0.5)  # 等待界面响应
                except Exception as e:
                    logger.debug(f"[{pkg}] 弹窗点击失败: {e}")

            if clicked_count:
                self._emit_status(f"[{pkg}] 自动处理了 {clicked_count} 个弹窗")
            # 清理 dump 文件
            try:
                self._run("adb shell rm -f /sdcard/ui_dump.xml", timeout=QUICK_SHELL_TIMEOUT)
            except Exception as e:
                logger.debug(f"[{pkg}] 清理 ui_dump.xml 失败: {e}")
        except Exception as e:
            logger.debug(f"[{pkg}] 弹窗自动处理跳过: {e}")

    def _build_monkey_cmd(self, pkg: str) -> str:
        """构造完整 monkey 命令，含稳定性测试关键参数
        安全约束：pkg 已由 _fetch_packages_inner 正则校验（^[a-zA-Z][a-zA-Z0-9_.]*$），
        seed 已由 isdigit() 校验，throttle_ms/event_count 为 int 类型"""
        # 防御性校验：确保 pkg 符合 Android 包名规范
        if not re.match(r'^[a-zA-Z][a-zA-Z0-9_.]*$', pkg):
            raise ValueError(f"非法包名: {pkg}")
        parts = ["adb shell monkey"]
        parts.append(f"-p {pkg}")
        # 固定 seed（可复现），仅允许 ASCII 非负整数，防设备端注入；非法则忽略
        if self._seed and re.fullmatch(r'[0-9]+', self._seed):
            parts.append(f"-s {self._seed}")
        # 事件间隔：固定1秒，接近真实用户点击节奏
        if self._throttle_ms > 0:
            parts.append(f"--throttle {self._throttle_ms}")
        # 遇崩溃/超时/安全异常不中断，持续跑完事件数，最大化暴露问题
        parts.append("--ignore-crashes")
        parts.append("--ignore-timeouts")
        parts.append("--ignore-security-exceptions")
        # 监控 native 层崩溃（车机常见）
        parts.append("--monitor-native-crashes")
        # 事件比例：车机触屏为主，去掉车机不存在的 trackball/nav 和高频 appswitch
        parts.append("--pct-touch 50")
        parts.append("--pct-motion 30")
        parts.append("--pct-majornav 5")
        parts.append("--pct-syskeys 5")
        parts.append("--pct-anyevent 10")
        # 详细日志（三个 -v，最高级别，产出更多日志加速 stdout 缓冲到达）
        parts.append("-v -v -v")
        parts.append(str(self._event_count))
        return " ".join(parts)

    def _emit_status(self, line: str):
        """输出状态行到 UI 并同时累积到运行日志缓冲（供导出）
        service 自身产生的状态信息（断连/恢复/秒退/弹窗/超时等）统一走此方法，
        确保导出的 monkey 运行日志完整可追溯"""
        self.log_output.emit(line)
        with self._run_log_lock:
            self._run_log_lines.append(line)
            if len(self._run_log_lines) > self._run_log_max:
                # 一次性批量淘汰到低于上限（留 10% 余量），避免"每 append 一行
                # 就 del 一行"——list 头部删除是 O(len) memmove，20 万行上限
                # 下每次 160µs+，高频状态行会累积成可观 CPU 开销
                self._run_log_lines = self._run_log_lines[-(self._run_log_max * 9 // 10):]

    def _start_log_thread(self):
        """启动后台线程读取当前 monkey 进程 stdout，批量 emit 到 UI 并累积落盘
        批量 emit（最多20行合并一条信号）防止 throttle=0 时信号洪泛导致内存膨胀
        同时累积到 _run_log_lines 供导出 monkey 运行日志（含事件序列/秒退/异常退出记录）"""
        # 确认旧 reader 已退出再 clear：否则旧线程卡在 read1 时被 clear"复活"，
        # 新旧两个 reader 并发读同一管道，日志串扰
        old = self._log_thread
        if old is not None and old.is_alive():
            self._log_stop.set()
            old.join(timeout=2.0)
            if old.is_alive():
                # 旧线程卡在 read1（阻塞读，Event 唤不醒）说明它读的管道仍未 EOF。
                # 可以放弃日志显示，但绝不能停止消费新进程的 stdout：管道缓冲
                # 只有几十 KB，写满后 monkey 的 write 会永久阻塞，表现为界面
                # 一直"运行中"而实际假死。静默排空即可。
                logger.warning(
                    "旧 log 读线程 2s 内未退出，本轮改为静默排空 stdout（不显示日志）")
                proc = self._process
                stdout = getattr(proc, "stdout", None) if proc is not None else None
                if stdout is not None:
                    self._spawn(self._drain_stdout_only, stdout, name="MonkeyLogDrain")
                return
        self._log_stop.clear()
        proc = self._process
        stdout = getattr(proc, "stdout", None) if proc is not None else None
        if stdout is None:
            return

        BATCH_MAX = 20          # 每20行合并一条信号
        BATCH_INTERVAL = 0.1    # 或超过100ms也flush，保证实时性

        def _emit_batch(batch):
            if not batch:
                return
            self.log_output.emit("\n".join(batch))
            # 喂给操作时间线：给每行打本地时间戳并解析 Sending 事件，
            # 崩溃时可反查「崩之前 monkey 做了什么」
            for ln in batch:
                try:
                    self._timeline.feed(ln)
                except Exception:
                    pass
            # 累积到运行日志缓冲（带上限防长期测试内存膨胀）
            with self._run_log_lock:
                self._run_log_lines.extend(batch)
                # 超上限则批量截断保留末尾（近期记录更有价值），批量淘汰
                # 避免逐行 del 的 O(len) memmove 开销
                if len(self._run_log_lines) > self._run_log_max:
                    self._run_log_lines = self._run_log_lines[-(self._run_log_max * 9 // 10):]

        def _reader():
            try:
                buf = b""
                batch = []
                last_flush = time.monotonic()
                while not self._log_stop.is_set():
                    # 用 read1 按块读取：有数据即返回，不等换行，缓解 adb 块缓冲延迟
                    chunk = stdout.read1(4096) if hasattr(stdout, "read1") else stdout.read(4096)
                    if not chunk:
                        # EOF：刷出残留
                        if buf:
                            line = buf.decode('utf-8', errors='replace').rstrip('\r')
                            batch.append(line)
                        _emit_batch(batch)
                        break
                    buf += chunk
                    # 按行切分，逐行加入 batch
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        batch.append(line.decode('utf-8', errors='replace').rstrip('\r'))
                        if len(batch) >= BATCH_MAX:
                            _emit_batch(batch)
                            batch.clear()
                            last_flush = time.monotonic()
                    # 超时 flush：保证低频输出时也有实时性
                    if batch and time.monotonic() - last_flush > BATCH_INTERVAL:
                        _emit_batch(batch)
                        batch.clear()
                        last_flush = time.monotonic()
                # 收尾残留
                if buf:
                    batch.append(buf.decode('utf-8', errors='replace').rstrip('\r'))
                _emit_batch(batch)
            except Exception as e:
                # reader 线程意外退出（管道 EIO/编码异常等）必须可见，
                # 否则 log 中途停止无任何线索，长跑排障盲区
                logger.warning(f"log 读线程异常退出: {e}")

        self._log_thread = threading.Thread(target=_reader, daemon=True, name="MonkeyLog")
        self._log_thread.start()

    @staticmethod
    def _drain_stdout_only(stdout):
        """只排空字节流，不解析不 emit（日志线程无法接管时的兜底）

        目的只有一个：保证管道不被写满，monkey 进程不会因 write 阻塞而假死。
        不检查任何停止标志——必须读到 EOF，否则等于没排空。
        """
        try:
            while True:
                chunk = stdout.read1(4096) if hasattr(stdout, "read1") else stdout.read(4096)
                if not chunk:
                    break
        except (OSError, ValueError):
            pass          # 进程退出/管道关闭，正常收尾
        except Exception as e:
            logger.warning(f"stdout 排空线程异常退出: {e}")

    def _stop_log_thread(self):
        """停止日志读线程并等待退出（带超时）"""
        self._log_stop.set()
        t = self._log_thread
        self._log_thread = None
        if t is not None and t.is_alive():
            t.join(timeout=1.0)

    def _on_tick(self):
        """每秒回调：仅做 monotonic 计时和 emit tick 信号（轻量，不阻塞 UI）
        总时长到/单包超时/进程退出/断连检测等涉及 ADB 调用的逻辑全部转后台线程执行"""
        if not self._running:
            return
        try:
            now = time.monotonic()
            self._elapsed_sec = int(now - self._start_monotonic)
            self._pkg_start_sec = int(now - self._pkg_start_time)
            self.tick.emit(self._elapsed_sec, self._duration_sec)
            # 悬浮层每秒刷新一次（内部还有 1s 限流，最多相当于每秒 1 次 push）
            if self._overlay is not None:
                self._push_overlay_state()

            # 总时长到 → 后台收尾
            if self._elapsed_sec >= self._duration_sec:
                with self._state_lock:
                    self._queue.clear()
                self._finish()
                return

            # 正在切包/等待重连时跳过后续检测，避免并发触发
            if self._switching or self._waiting_reconnect:
                # 等待重连时仍需检测设备恢复（后台检测）
                if self._waiting_reconnect:
                    self._check_reconnect_async()
                return

            # 单包超时检测（纯内存比较，不阻塞）
            if self._per_pkg_timeout > 0 and self._pkg_start_sec >= self._per_pkg_timeout:
                with self._state_lock:
                    pkg = self._current_pkg
                    start_ts = self._pkg_logcat_start
                logger.info(f"单包超时切换: {pkg}（{self._pkg_start_sec}s/{self._per_pkg_timeout}s）")
                self._consecutive_fast_exit = 0
                # package_done 统一由 _switch_package_worker 末尾 emit，此处不发（避免双发计数重复）
                self._switch_package_async(pkg, start_ts, elapsed=None)
                return

            # 进程退出检测（poll() 是非阻塞的系统调用，不阻塞 UI）
            # 快照到局部变量：两次读 _process 之间可能被 stop/_close_process
            # 置 None，链式访问会 AttributeError
            proc = self._process
            if proc is not None and proc.poll() is not None:
                with self._state_lock:
                    pkg = self._current_pkg
                    start_ts = self._pkg_logcat_start
                elapsed = time.monotonic() - self._pkg_start_time
                self._switch_package_async(pkg, start_ts, elapsed=elapsed)
                return
        except Exception as e:
            logger.exception(f"_on_tick 异常（已兜底，不影响后续 tick）: {e}")

    def _switch_package_async(self, pkg: str | None, start_ts: str | None, elapsed: float | None):
        """后台线程执行包切换：关闭旧进程 + 抓取崩溃日志 + 启动下一包
        所有 ADB 调用在此线程执行，主线程不阻塞"""
        with self._switch_lock:
            if self._switching:
                return
            self._switching = True
        self._spawn(self._switch_package_worker, pkg, start_ts, elapsed,
                    name="MonkeySwitch")

    def _switch_package_worker(self, pkg: str | None, start_ts: str | None, elapsed: float | None):
        """包切换工作线程： kill → 抓崩溃日志 → 秒退检测 → _run_next"""
        try:
            # 关闭旧进程（含设备端 pkill，阻塞操作在此线程）
            if elapsed is None:
                # 单包超时：需要 kill 设备端 monkey（悬浮层跨包常驻，不随包停）
                self._kill_current(stop_overlay=False)
            else:
                # 进程已退出：仅需关闭管道清理引用，无需 pkill
                self._close_process()
            # 后台异步抓取本包崩溃日志（整段兜底扫描）
            self._collect_pkg_crash_log_async(pkg, start_ts)
            # 固化本包的实时崩溃现场（窗口日志/操作序列/截图/证据）
            self._finalize_crash_incidents(pkg)

            if elapsed is not None and elapsed < 3.0:
                # 秒退检测：运行不足3秒即退出，判断是否设备断连
                devices = self._adb.get_devices(timeout=DEVICE_PROBE_TIMEOUT)
                target_ok = (self._device in devices) if self._device else bool(devices)
                if not target_ok:
                    self._waiting_reconnect = True
                    with self._state_lock:
                        # pkg 可能为 None（无当前包时进程退出）：放回队列前判空
                        if pkg is not None:
                            self._queue.insert(0, pkg)
                            self._current_index -= 1
                    self._emit_status(f"[断连] {pkg} 启动即退出，设备不可达，等待重连")
                    logger.warning(f"设备断连（{pkg} 秒退），进入等待重连模式")
                    return
                self._emit_status(f"[异常] {pkg} 仅运行 {elapsed:.1f}s 即退出，monkey 可能未真正执行（设备禁用/异常）")
                logger.warning(f"monkey 秒退: {pkg} 运行 {elapsed:.1f}s")
                self._consecutive_fast_exit += 1
                if self._consecutive_fast_exit >= 30:
                    self._finish()
                    self.failed.emit(f"连续 {self._consecutive_fast_exit} 个包秒退，设备 monkey 不可用，已停止")
                    logger.warning("连续秒退超阈值，停止测试")
                    return
                if not getattr(self, "_warned_instant_exit", False):
                    self._warned_instant_exit = True
                    self.failed.emit(f"Monkey 进程秒退（{pkg} 仅 {elapsed:.1f}s），设备可能禁用了 monkey 测试，请检查设备")
            elif elapsed is not None:
                self._consecutive_fast_exit = 0

            if pkg:
                self.package_done.emit(pkg)
            self._run_next()
        except Exception as e:
            logger.exception(f"包切换线程异常: {e}")
        finally:
            with self._switch_lock:
                self._switching = False

    def _finalize_crash_incidents(self, pkg: str | None):
        """收集本包崩溃现场并固化为一条 incident 记录。

        做四件事（全部容错，任何一步失败都不影响主流程）：
        1. 停止实时监控，取出崩溃事件
        2. 对每个崩溃按时间窗截取日志（前后各 N 秒）
        3. 取崩溃时刻之前的操作序列（复盘用）
        4. 截图 + 复现命令

        现场信息只存内存，导出阶段统一落盘，避免运行中大量写文件。
        """
        if not pkg:
            self._stop_crash_monitor()
            return
        events = self._stop_crash_monitor()
        timeline = self._timeline
        window = self._capture_window

        incidents = []
        for ev in events:
            incident = {
                "pkg": pkg,
                "type": ev.get("type", ""),
                "ts": ev.get("ts", ""),
                "pid": ev.get("pid", ""),
                "msg": ev.get("msg", "")[:300],
                "raw": ev.get("raw", ""),
                "detected_at": float(ev.get("detected_at") or time.time()),
                "window_before": window,
                "window_after": window,
                "ops": [],
                "window_log": [],
                "screenshot": None,
                "repro_cmd": self._build_repro_cmd(pkg),
            }
            # 时间窗日志
            try:
                mon_lines = self._monitor_snapshot
                center = parse_ts(ev.get("ts", ""))
                if center is not None and mon_lines:
                    incident["window_log"] = extract_window(
                        mon_lines, center, window, window)
            except Exception as e:
                logger.debug(f"截取崩溃时间窗失败: {e}")
            # 崩溃前操作序列（按设备时间粗略对齐：本地时间戳近似）
            try:
                local_ts = ev.get("detected_at", time.time())
                incident["ops"] = timeline.snapshot_before(local_ts, limit=30)
            except Exception as e:
                logger.debug(f"取崩溃前操作序列失败: {e}")
            incidents.append(incident)

        if not incidents:
            self._monitor_snapshot = []
            return

        # 截图：优先用崩溃瞬间抓到的画面；缺失时才在包结束时补抓。
        # 匹配规则：取时间最近的未使用截图（±60s 容差），命中后从候选池
        # 移除——同一张图不能被两个崩溃复用，否则后一个崩溃会拿到别人的现场。
        with self._crash_shots_lock:
            # 只取本代次的图（换成代次前遗留的旧包截图一律作废）
            shots = [s for s in self._crash_shots
                     if s.get("generation") == self._shot_generation]
            self._crash_shots.clear()
        for incident in incidents:
            try:
                base_ts = float(incident.get("detected_at") or 0.0)
                best_idx, best_delta = -1, None
                for i, s in enumerate(shots):
                    delta = abs(float(s.get("detected_at") or 0.0) - base_ts)
                    if delta <= 60 and (best_delta is None or delta < best_delta):
                        best_idx, best_delta = i, delta
                if best_idx >= 0:
                    shot = shots.pop(best_idx)
                    png = shot.get("png")
                    path = shot.get("path")
                    if png is None and path is not None:
                        try:
                            png = Path(path).read_bytes()
                        except Exception as e:
                            logger.debug(f"读取崩溃截图失败: {e}")
                        finally:
                            try:
                                Path(path).unlink()
                            except Exception:
                                pass
                    if png:
                        incident["screenshot"] = png
                        incident["screenshot_source"] = "crash_moment"
                        incident["screenshot_delta"] = round(best_delta, 2)
                        continue
                incident["screenshot"] = self._capture_screenshot(pkg)
                incident["screenshot_source"] = "run_end" \
                    if incident["screenshot"] else ""
            except Exception as e:
                logger.debug(f"崩溃截图失败: {e}")
        # 未被任何崩溃认领的截图（时间对不上的孤儿）也要清理，防临时目录堆积
        for s in shots:
            p = s.get("path")
            if p:
                try:
                    Path(p).unlink()
                except Exception:
                    pass

        with self._incidents_lock:
            self._incidents.extend(incidents)
        logger.info(f"{pkg}: 固化 {len(incidents)} 个崩溃现场")
        self._monitor_snapshot = []

    def _capture_screenshot(self, pkg: str) -> bytes | None:
        """抓当前屏幕（PNG 字节）。失败返回 None，不抛异常。"""
        try:
            r = self._adb.run_args_raw(
                ["shell", "screencap", "-p"], device=self._device,
                timeout=SHELL_QUERY_TIMEOUT)
            if r is not None and getattr(r, "returncode", 1) == 0:
                data = getattr(r, "stdout", b"") or b""
                # PNG 魔数校验，避免把 adb 报错文本当图片保存
                if data[:8] == b"\x89PNG\r\n\x1a\n":
                    return data
        except Exception as e:
            logger.debug(f"screencap 失败: {e}")
        return None

    def _build_repro_cmd(self, pkg: str) -> str:
        """生成可复现的 monkey 命令（含 seed/throttle/事件数）。"""
        seed = self._seed or "<随机>"
        parts = [f"adb shell monkey -p {pkg}", f"-s {seed}",
                 f"--throttle {self._throttle_ms}"]
        parts += ["--ignore-crashes", "--ignore-timeouts",
                  "--monitor-native-crashes", "-v -v -v",
                  str(self._event_count)]
        return " ".join(parts)

    def _check_reconnect_async(self):
        """后台线程检测设备是否重连，恢复后继续测试"""
        with self._switch_lock:
            if self._switching:
                return
            self._switching = True
        self._spawn(self._check_reconnect_worker, name="MonkeyReconnect")

    def _check_reconnect_worker(self):
        """设备重连检测工作线程"""
        try:
            devices = self._adb.get_devices(timeout=DEVICE_PROBE_TIMEOUT) if self._adb.is_available() else []
            target_ok = (self._device in devices) if self._device else bool(devices)
            if target_ok:
                self._waiting_reconnect = False
                self._reconnect_warned = False
                self._emit_status("[恢复] 设备已重连，继续测试")
                logger.info("设备重连，恢复测试")
                # 断连盲区补录：设备端 overlay 服务若未随连断被回收，
                # 其 watchdog.json 记录了断连期间的存活与重启信息
                self._fetch_watchdog_snapshot("设备重连")
                self._pkg_start_time = time.monotonic()
                self._run_next()
            else:
                if not self._reconnect_warned:
                    self._reconnect_warned = True
                    self._emit_status("[警告] 设备断连，等待重连中...")
                    self.failed.emit("设备断连，等待重连（测试不中断，重连后自动继续）")
                    logger.warning("设备断连，进入等待重连模式")
        except Exception as e:
            logger.exception(f"重连检测线程异常: {e}")
        finally:
            with self._switch_lock:
                self._switching = False

    def _begin_shutdown(self, clear_queue: bool = False) -> tuple | None:
        """在 _finish_lock 内核销毁运行状态，返回 (proc, pkg, start_ts)。

        调用方必须已持有 _finish_lock；未运行返回 None（幂等早退）。
        clear_queue=True 为手动停止语义：连待测队列一起清空（用户已明确
        不要继续）；自然结束时保留原样供报告记录。

        为什么状态置位和执行体分离：kill/join/pull 等长耗时操作（最坏
        数十秒）不能在 _finish_lock 内同步执行——否则并发的 stop/_finish
        会持锁等待数十秒。本方法只做快速状态切换，执行体交给
        _shutdown_worker 在锁外的后台线程跑。
        """
        if not self._running:
            return None
        # QTimer 跨线程 stop 是未定义行为（本方法可能由后台切包/重连线程
        # 触发），经信号回主线程；_running 随后置 False，_on_tick 见 False
        # 即跳过，一致性不依赖定时器立即停
        self._timer_stop_requested.emit()
        self._allow_sleep()
        # 持 _state_lock 读当前包并（手动停止时）清队列：与 _run_next 的
        # pop/insert 块互斥（裸 list.clear 与后台线程 pop 并发会竞态）
        with self._state_lock:
            pkg = self._current_pkg
            start_ts = self._pkg_logcat_start
            if clear_queue:
                self._queue.clear()
                self._current_pkg = None
        self._running = False
        # 持 _launch_lock 捕获进程引用后再置 None：与 _run_next 的启动块
        # 互斥，防止捕获后、启动线程赋值新 _process 导致新进程无人终止成孤儿
        with self._launch_lock:
            proc = self._process
            self._process = None
        return proc, pkg, start_ts

    def _shutdown_worker(self, proc, pkg, start_ts, *, interrupt_adb: bool,
                         wait_export: bool = False):
        """后台清理：kill 进程 → 收崩溃日志 → 固化崩溃现场 → 导出报告。

        interrupt_adb: 手动停止时定向中断本服务阻塞中的同步 adb（dumpsys
            30s / logcat 20s），否则停止后要等满 timeout 才能继续导出；
            自然结束时无阻塞命令，无需中断。
        wait_export: 应用退出场景由 stop() 同步调用——daemon 线程会在进程
            退出时被杀导致报告丢失，需标记为同步等待模式。
        """
        try:
            self._kill_current(proc)
            if interrupt_adb:
                try:
                    self._adb.terminate_tag(self.PROC_TAG)
                except Exception:
                    logger.exception("终止 monkey adb 进程失败")
            if pkg:
                self._collect_pkg_crash_log_async(pkg, start_ts)
            # 固化本包实时捕获的崩溃现场（窗口/操作/截图）
            self._finalize_crash_incidents(pkg)
        except Exception as e:
            logger.exception(f"停止线程 kill 异常: {e}")
        if wait_export:
            self._export_wait_mode = True
        self._collect_and_export()

    def stop(self, wait_export: bool = False):
        """手动停止测试（幂等）：停止运行并导出已累积的崩溃日志报告
        wait_export=True 时同步等待导出完（用于应用退出场景，防止 daemon 线程被杀导致报告丢失）
        kill 操作转后台线程，主线程仅 emit stopped 不阻塞 UI"""
        with self._finish_lock:
            state = self._begin_shutdown(clear_queue=True)
        if state is None:
            return
        proc, pkg, start_ts = state

        # emit 在 _finish_lock 外（与 _finish() 一致）：stopped 槽里若
        # 同步调用本服务任何持 _finish_lock 的方法（stop/_finish/start 的
        # 早退检查）会自死锁。目前 UI 槽暂不回调，但这是可避免的脆弱点
        self.stopped.emit()
        logger.info("Monkey 测试已手动停止，导出已累积的崩溃日志")

        def _stop_worker():
            self._shutdown_worker(proc, pkg, start_ts,
                                  interrupt_adb=True, wait_export=wait_export)

        if wait_export:
            # 退出场景必须同步等待，保证报告写入完成（此时已不持锁）
            _stop_worker()
            # 进程即将退出：daemon 工作线程会被强杀，给它们一个短暂收尾窗口
            self._join_workers()
        else:
            self._spawn(_stop_worker, name="MonkeyStop")

    def _report_error(self, msg: str, exc: Exception | None = None):
        """统一错误上报：记日志（带栈）+ emit failed

        异常场景传 exc 走 logger.exception 保留完整栈；纯业务错误
        （参数校验失败等）不传 exc，只记 warning 不污染错误日志。
        """
        if exc is None:
            logger.warning(msg)
        else:
            logger.exception(msg)
        self.failed.emit(msg)

    def _spawn(self, target, *args, name: str = "MonkeyWorker") -> threading.Thread:
        """创建并登记工作线程（统一入口）

        登记表用于退出场景 join，避免报告导出后仍有线程写文件；
        创建前清理已退出的句柄，防止长期测试中列表无限增长。
        """
        t = threading.Thread(target=target, args=args, daemon=True, name=name)
        with self._workers_lock:
            self._workers = [x for x in self._workers if x.is_alive()]
            self._workers.append(t)
        t.start()
        return t

    def _join_workers(self, timeout: float = 3.0):
        """等待已登记工作线程收尾（仅退出场景调用）

        timeout 是单个线程的上限而非总上限，与 crash 抓取线程的 join 语义一致：
        卡住的线程不应拖住整个退出流程。
        """
        with self._workers_lock:
            threads = list(self._workers)
            self._workers = [x for x in self._workers if x.is_alive()]
        for t in threads:
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=timeout)
        alive = [t.name for t in threads if t.is_alive()]
        if alive:
            logger.warning(f"退出时工作线程未在 {timeout}s 内结束: {alive}")

    def _kill_current(self, proc=None, stop_overlay: bool = True):
        """终止当前 monkey 子进程（含设备端残留进程）
        proc 参数用于 stop() 场景：此方法调用时 _process 已被置 None，
        需传入保存的进程引用才能终止本地子进程。
        stop_overlay=False 用于包切换：悬浮层跨包常驻，避免每包重启
        导致设备端 watchdog 事件历史丢失。"""
        target = proc if proc is not None else self._process
        if target is not None:
            terminate_and_wait(
                target, timeout=PROC_TERMINATE_TIMEOUT,
                kill_timeout=PROC_KILL_TIMEOUT)
            self._close_process(target)
        # 终止智能驱动线程（若有）
        self._stop_smart_driver()
        # 停止车机悬浮统计层（清显示后停服务）
        if stop_overlay:
            self._stop_overlay()
        # 清理设备端残留 monkey 进程
        self._ensure_device_monkey_killed()

    def _stop_overlay(self):
        """停止悬浮统计层（保留实例引用，供收尾时卸载 APK）。

        停止前先拉取设备端 watchdog：这是本轮最后一次读取机会。
        注意：这里**不**置空 _overlay——_uninstall_overlay 需要该实例
        才能执行 pm uninstall。停服务后 overlay._running=False，
        后续 _push_overlay_state 自然变成空操作。
        """
        overlay = self._overlay
        self._overlay_enabled = False
        if overlay is None:
            return
        self._fetch_watchdog_snapshot("测试结束", overlay=overlay)
        try:
            overlay.stop()
        except Exception as e:
            logger.debug(f"停止悬浮层失败: {e}")

    def _ensure_device_monkey_killed(self):
        """确保设备端无残留 monkey 进程，包切换前调用避免冲突

        注意：monkey 进程命令行无唯一标识（同包名可能有其他工具启动的
        monkey，且本服务的包名序列与其他实例可能重叠），无法定向杀，
        只能 pkill 全杀——若设备上有并行 monkey 任务会被一并终止"""
        try:
            self._run("adb shell pkill monkey", timeout=QUICK_SHELL_TIMEOUT)
            # 短暂等待设备端进程退出，避免下一包立即启动时冲突
            time.sleep(0.3)
        except Exception as e:
            logger.debug(f"pkill monkey 失败（设备端可能已无进程）: {e}")

    def cleanup_device_monkey_data(self):
        """清理设备端上一次 monkey 残留数据：进程、日志文件、缓存
        在测试启动前和软件退出时调用，避免旧崩溃日志污染本轮抓取"""
        # 1. 终止残留 monkey 进程
        try:
            self._run("adb shell pkill monkey", timeout=QUICK_SHELL_TIMEOUT)
        except Exception as e:
            logger.debug(f"清理残留 monkey 进程失败: {e}")
        # 2. 清理 monkey 产生的日志/临时文件
        cleanup_paths = [
            "/data/local/tmp/monkey.log",
            "/data/local/tmp/monkey.txt",
            "/sdcard/monkey.log",
            "/sdcard/monkey.txt",
        ]
        for p in cleanup_paths:
            try:
                self._run(f"adb shell rm -f {p}", timeout=QUICK_SHELL_TIMEOUT)
            except Exception as e:
                logger.debug(f"清理残留文件 {p} 失败: {e}")
        # 3. 增大 logcat 缓冲区到 16MB，防止长时单包测试中早期崩溃日志被环形覆盖
        try:
            self._run("adb logcat -G 16M", timeout=QUICK_SHELL_TIMEOUT)
        except Exception as e:
            logger.debug(f"调整 logcat 缓冲区失败: {e}")
        # 4. 清空 logcat 缓冲区，确保本轮抓到的崩溃日志都是本次测试产生的
        try:
            self._run("adb logcat -c", timeout=QUICK_SHELL_TIMEOUT)
            self._run("adb logcat -b crash -c", timeout=QUICK_SHELL_TIMEOUT)
        except Exception as e:
            logger.debug(f"清空 logcat 缓冲区失败: {e}")
        logger.info("已清理设备端上一次 monkey 残留数据（进程/日志/缓冲区/缓存）")

    def _close_process(self, proc=None):
        """关闭管道并清空进程引用
        proc 参数用于 _kill_current 传入外部进程引用的场景"""
        target = proc if proc is not None else self._process
        if target is None:
            return
        proc = target
        # 先设停止标志
        self._log_stop.set()
        # 先关 stdout 管道：触发 reader 的 read1 返回 EOF/异常使其退出循环
        # reader 的 except 会吞掉关闭 fd 的异常并 break
        for attr in ("stdout", "stderr", "stdin"):
            pipe = getattr(proc, attr, None)
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass
        # 再 join reader（此时应已因 EOF/异常退出）
        self._stop_log_thread()
        # 从执行器进程注册表移除，防长期累积泄漏
        try:
            self._adb.unregister_process(proc)
        except Exception:
            pass
        self._process = None

    def _finish(self):
        """全部完成或到时：停止计时、导出累积的崩溃日志报告
        kill 操作转后台线程，主线程仅 emit finished 不阻塞 UI"""
        with self._finish_lock:
            # 自然结束不清队列：报告要记录原定的包列表
            state = self._begin_shutdown(clear_queue=False)
            if state is None:
                return
            proc, pkg, start_ts = state

            def _finish_worker():
                self._shutdown_worker(proc, pkg, start_ts, interrupt_adb=False)

            # 后台线程执行 kill + 导出，避免阻塞 UI
            self._spawn(_finish_worker, name="MonkeyFinish")

        # emit 在 _finish_lock 外：若 UI 的 finished 槽内同步调用 stop()
        # （stop 也持 _finish_lock），持锁 emit 会死锁
        self.finished.emit()

    # ---- 日志抓取与导出 ----
    def _capture_logcat_start(self) -> str | None:
        """获取 logcat 起点时间戳（取 logcat -v time -T 1 -d 首行的时间）"""
        try:
            r = self._run("adb shell logcat -v time -T 1 -d", timeout=QUICK_SHELL_TIMEOUT)
            if r.returncode == 0 and r.stdout:
                first = r.stdout.splitlines()[0].strip()
                # 提取形如 "08-19 10:23:45.123" 的时间
                m = re.search(r'(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)', first)
                if m:
                    return m.group(1)
        except Exception as e:
            # 取不到起点时间戳时崩溃日志过滤会退化为全量抓取
            logger.debug(f"获取 logcat 起始时间戳失败: {e}")
        return None

    def _collect_pkg_crash_log_async(self, pkg: str | None, start_ts: str | None):
        """后台异步抓取本包崩溃日志，不阻塞 QTimer tick 计时"""
        if not pkg:
            return
        t = threading.Thread(
            target=self._collect_pkg_crash_log, args=(pkg, start_ts),
            daemon=True, name="MonkeyCrashLog"
        )
        with self._crash_lock:
            # 清理已完成的旧线程引用，防列表长期运行无限增长
            self._crash_threads = [x for x in self._crash_threads if x.is_alive()]
            self._crash_threads.append(t)
        t.start()

    def _collect_pkg_crash_log(self, pkg: str | None, start_ts: str | None = None):
        """抓取指定包运行期间的 logcat 日志并累积到 _crash_rows / _raw_logs
        抓 W 以上级别（含 ANR/W 级别上下文）+ crash 缓冲区全量
        每包结束后即时抓取，避免 logcat 环形缓冲区在长时测试中覆盖早期崩溃"""
        if not pkg:
            return
        if start_ts is None:
            start_ts = self._pkg_logcat_start
        # 严格校验时间戳格式，防止设备端篡改导致 shell 注入
        if start_ts is not None:
            if not re.match(r'^\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+$', start_ts):
                logger.warning(f"logcat 时间戳格式异常，改用全量抓取: {start_ts!r}")
                start_ts = None
        # 限制并发 crash log 线程数，防止秒退场景下大量线程同时争抢 ADB
        if not self._crash_semaphore.acquire(timeout=30):
            logger.warning(f"crash log 抓取并发上限已达，跳过 {pkg}")
            return
        try:
            now_month = datetime.now().strftime("%m")
            if start_ts:
                start_month = start_ts[:2]
                # 跨月时 logcat -T 的 MM-DD 格式匹配可能歧义，用全量抓取兜底
                if start_month != now_month:
                    logcat_cmd = "adb logcat -d *:W -b main -b crash"
                else:
                    # start_ts 含空格（如 "08-19 10:23:45.123"），需在设备端 shell 层保持完整参数。
                    # 此命令文本经 build_command→shlex.split 后，外层单引号被剥掉，
                    # 内层单引号（'...'）保留为字面量传递到设备端 shell，使设备端看到 -T '08-19 10:23:45.123'
                    logcat_cmd = f"adb logcat -d -T '{start_ts}' *:W -b main -b crash"
            else:
                logcat_cmd = "adb logcat -d *:W -b main -b crash"
            r = self._run(logcat_cmd, timeout=HEAVY_SHELL_TIMEOUT)
            log_text = r.stdout if r.returncode == 0 else ""
        except Exception as e:
            logger.warning(f"抓取 {pkg} 崩溃日志失败: {e}")
            return
        finally:
            self._crash_semaphore.release()
        # 只在有崩溃/异常时才保存原始日志，避免无崩溃包占用内存（100包×200KB=20MB）
        rows = parse_to_rows(log_text)
        new_rows = []
        if rows:
            # 合并到单个锁块：避免导出线程在两个锁块间隙拿到不一致快照
            with self._crash_lock:
                # 累积完整原始日志文本（仅崩溃包），导出时写入独立文件供开发者分析
                # 上限保护：超限丢最旧的一条并告警（保留近期崩溃，防长期测试内存膨胀）
                self._raw_logs.append(f"{'=' * 60}\n[{pkg}] 完整 logcat (W+):\n{'=' * 60}\n{log_text}")
                if len(self._raw_logs) > self._raw_logs_max:
                    dropped = len(self._raw_logs) - self._raw_logs_max
                    del self._raw_logs[:dropped]
                    logger.warning(f"原始日志条数超上限({self._raw_logs_max})，丢弃最旧 {dropped} 条")
                # 给每行附上来源包名，便于报告中定位是哪个模块出的问题
                # 去重：相邻包秒退时起点时间戳可能相同导致重复抓取，用时间+PID+类型+摘要去重
                # 用持久化 _crash_keys 集合 O(1) 查找，避免每次重建全量 set
                new_rows = []
                for row in rows:
                    # row = [time, pid, type, summary, stack]，去重用前4列（不含堆栈）
                    key = (row[0], row[1], row[2], row[3][:80])
                    if key not in self._crash_keys:
                        if len(self._crash_keys) >= self._crash_keys_max:
                            # 集合已满：保新弃旧——淘汰最旧的 key，后续同 key 的
                            # 重复崩溃可能重新记录一次，比满后丢掉全部新崩溃合理
                            # （极端长期压测下新崩溃才是排障重点）
                            oldest = self._crash_key_order.popleft()
                            self._crash_keys.discard(oldest)
                            logger.warning(
                                f"崩溃去重集合已满({self._crash_keys_max})，淘汰最旧 key: {oldest}")
                        self._crash_keys.add(key)
                        self._crash_key_order.append(key)
                        new_rows.append([pkg] + row)
                if new_rows:
                    self._crash_rows.extend(new_rows)
                    # 上限保护：保新弃旧（丢弃最旧记录），重度压测下防内存膨胀。
                    # 批量淘汰到 90% 水位而非逐条 del：崩溃记录单条含完整堆栈
                    # 较大，list 头部删除是 O(len) memmove，满水位逐条删开销高
                    if len(self._crash_rows) > self._crash_rows_max:
                        dropped = len(self._crash_rows) - self._crash_rows_max * 9 // 10
                        self._crash_rows = self._crash_rows[dropped:]
                        logger.warning(
                            f"崩溃记录条数超上限({self._crash_rows_max})，"
                            f"丢弃最旧 {dropped} 条（Excel 导出保留近期记录）")
            # emit 和 logger 移到锁外，避免持锁时跨线程信号投递
            if new_rows:
                self._emit_status(f"[{pkg}] 检测到 {len(new_rows)} 条崩溃/异常记录")
                logger.debug(f"{pkg} 检测到 {len(new_rows)} 条崩溃记录")

    def _collect_and_export(self):
        """导出测试报告：崩溃总结 Excel + 完整原始日志 txt + 运行日志 + tombstone + bugreport
        日志已在各包结束时即时抓取，这里统一导出
        即使无崩溃，也导出 monkey 运行日志和（空的）full_log，确保每次测试都有可追溯产出
        全程 try/except 兜底：除"已导出过（幂等命中）"外，任何失败都 emit
        exported 信号通知 UI，避免 UI 永久卡在"生成报告中" """
        export_path = ""
        try:
            export_path = self._collect_and_export_inner()
        except Exception as e:
            logger.exception(f"导出报告异常（已兜底）: {e}")
            # 失败要允许重试：_exported 提前置位是为了防止并发重复导出，
            # 但若不回滚，异常结束后用户点「导出」永远提示已导出过，
            # 明明什么都没拿到。并发安全性由 try/finally 的置位时机保证。
            with self._crash_lock:
                self._exported = False
        # 已导出过（幂等命中），不再重复通知 UI
        if export_path is None:
            return
        # 无论成功失败都通知 UI：导出流程结束
        if export_path:
            self.exported.emit(export_path)
        else:
            self.exported.emit("")
            logger.warning("导出报告失败，未生成任何文件")

    def _collect_and_export_inner(self) -> str | None:
        """导出报告核心逻辑：返回最终导出文件路径（空字符串表示失败）；
        幂等命中（已导出过）返回 None，调用方据此跳过重复通知 UI"""
        # 幂等防重复导出（_finish 与 stop 可能并发触发），用锁保护读-写
        with self._crash_lock:
            if self._exported:
                # 已导出过：不重复 emit，返回特殊值让外层跳过通知
                return None
            self._exported = True
        self._wait_crash_threads()
        # join 完成后重新获取最新数据：异步线程在 join 期间已往
        # _crash_rows/_raw_logs 追加数据
        with self._crash_lock:
            rows = list(self._crash_rows)
            raw_logs = list(self._raw_logs)
        with self._run_log_lock:
            run_log = list(self._run_log_lines)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        target_dir = self._resolve_export_dir()
        base = f"monkey_report_{timestamp}_{uuid.uuid4().hex[:8]}"
        # 所有产物先写到临时目录，最后压成一个 zip，用户只需提交一个附件。
        # 临时目录在打包后删除；打包失败时才保留它，避免白跑一趟。
        staging = target_dir / f".{base}_tmp"
        try:
            staging.mkdir(parents=True, exist_ok=True)
        except Exception as e:
            logger.warning(f"创建临时目录失败，退化为直接写导出目录: {e}")
            staging = target_dir

        # pack_attempted 区分两种收尾语义：
        #   False = 上面任一导出步骤抛异常，临时目录半成品没有价值，清掉
        #   True  = 正常走到打包，成功则已删、失败则有意保留供用户抢救数据
        pack_attempted = False
        try:
            written, xlsx_path, csv_path = self._export_excel(
                staging, base, rows)
            log_path = self._export_logs(staging, base, raw_logs, run_log)
            # 崩溃现场落盘：每个崩溃一个子目录（截图/窗口日志/操作序列/复现命令）
            attachments = self._export_incidents(staging, base)
            if attachments:
                # 现场信息补充进 Excel（主 sheet 追加附件/复现列 + 操作序列 sheet）
                self._rewrite_excel_with_incidents(
                    xlsx_path, rows, attachments)
            # tombstone 是 Native Crash 的完整 backtrace
            self._pull_tombstones(staging, base)
            # 设备端 watchdog 存档：断连/重启盲区的设备侧时间线（无数据则跳过）
            self._export_watchdog(staging, base)
            # 报告已落盘，现在可以安全卸载车机端监控 APK 了。
            # 必须在 _export_watchdog 之后：卸载会删除应用数据目录，
            # watchdog.json 会随之消失
            self._uninstall_overlay()
            # bugreport 是系统状态快照（分析 ANR/资源问题），仅在有崩溃时抓
            self._pull_bugreport(staging, base, has_crash=bool(rows))
            # 环境信息 + 可读的 BUG 正文（放最后，确保能引用前面所有产物）
            device_info = self._export_device_info(staging, base)
            self._write_bug_report(
                staging, base, rows, attachments, device_info)

            result = self._pick_export_result(
                written, staging, xlsx_path, csv_path, log_path, len(rows))
            # 打包：成功则删临时目录，返回 zip 路径
            pack_attempted = True
            zip_path = self._pack_export_zip(staging, target_dir, base)
            if zip_path:
                return str(zip_path).replace("\\", "/")
            return result
        finally:
            if not pack_attempted and staging != target_dir:
                # 中途异常：已写的 Excel/日志/现场仍有价值，不能删。
                # 但隐藏的 .xxx_tmp 用户找不到，重命名为 _partial 便于抢救。
                try:
                    has_content = any(staging.iterdir())
                    if has_content:
                        partial = target_dir / f"{base}_partial"
                        staging.rename(partial)
                        logger.warning(
                            f"导出中途失败，已保留部分产物: {partial}")
                    else:
                        shutil.rmtree(str(staging), ignore_errors=True)
                except Exception as e:
                    logger.debug(f"处理半成品临时目录失败: {e}")
            # 无论成败都清理截图临时目录：截图已被读入 _incidents 或已作废
            self._cleanup_shot_tmp_dir()

    def _cleanup_shot_tmp_dir(self):
        """删除崩溃截图临时目录（整轮结束/重置时调用，忽略错误）"""
        d = self._shot_tmp_dir
        self._shot_tmp_dir = None
        if d is None:
            return
        try:
            shutil.rmtree(str(d), ignore_errors=True)
            logger.debug(f"已清理截图临时目录: {d}")
        except Exception as e:
            logger.debug(f"清理截图临时目录失败: {e}")

    def _pack_export_zip(self, staging: Path, target_dir: Path,
                         base: str) -> Path | None:
        """把临时目录打成单个 zip 并清理临时目录。

        用户诉求是「一个文件作为附件提交」，因此成功打包后删除散落文件；
        打包失败时保留临时目录，返回 None 让调用方回退到原路径。
        """
        if staging == target_dir:
            return None  # 临时目录创建失败，没有可打包的独立目录
        zip_path = target_dir / f"{base}.zip"
        try:
            with zipfile.ZipFile(str(zip_path), "w",
                                 compression=zipfile.ZIP_DEFLATED,
                                 compresslevel=6) as zf:
                for path in sorted(staging.rglob("*")):
                    if path.is_file():
                        zf.write(str(path),
                                 path.relative_to(staging).as_posix())
            size_mb = zip_path.stat().st_size / (1024 * 1024)
            logger.info(f"已打包报告: {zip_path}（{size_mb:.1f} MB）")
            try:
                shutil.rmtree(str(staging), ignore_errors=True)
            except Exception as e:
                logger.debug(f"清理临时目录失败: {e}")
            return zip_path
        except Exception as e:
            logger.warning(f"打包 zip 失败（保留临时目录 {staging}）: {e}")
            try:
                zip_path.unlink()
            except Exception:
                pass
            # 隐藏的 .xxx_tmp 用户找不到，改名成 _partial 并明确告知，
            # 否则「打包失败」后用户以为报告全丢了
            try:
                partial = target_dir / f"{base}_partial"
                staging.rename(partial)
                logger.warning(f"已保留未打包的报告文件: {partial}")
            except Exception as e2:
                logger.debug(f"重命名临时目录失败: {e2}")
            return None

    def _export_watchdog(self, target_dir: Path, base: str):
        """把设备端 watchdog 存档落盘为 watchdog.json + 可读的 watchdog.txt。

        两个来源：
        1. 运行中/重连/收尾时拉取的快照（_watchdog_snapshots）
        2. 若一次都没拉到（如启动阶段失败、overlay 从未创建），
           这里兜底拉一次

        断连期间 monkey 本身也随之终止，因此这里记录的意义是「断连发生
        在何时、设备是否重启过、设备端最后一次观测到的 monkey 存活情况」。
        """
        if not self._watchdog_snapshots:
            try:
                ctl = self._overlay or OverlayController(
                    self._adb, self._device)
                self._fetch_watchdog_snapshot("导出前", overlay=ctl)
            except Exception as e:
                logger.debug(f"导出前补拉 watchdog 失败: {e}")
        with self._watchdog_lock:
            snapshots = list(self._watchdog_snapshots)
        if not snapshots:
            return
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            json_path = target_dir / f"{base}_watchdog.json"
            json_path.write_text(
                json.dumps(snapshots, ensure_ascii=False, indent=2),
                encoding="utf-8")

            lines = ["设备端 watchdog 记录（断连/重启盲区补录）", "=" * 60, ""]
            for idx, snap in enumerate(snapshots, 1):
                lines.append(
                    f"--- 快照 {idx}（{snap.get('reason', '?')} / "
                    f"{snap.get('collected_at', '?')}）---")
                lines.append(
                    f"设备: {snap.get('device', '?')} (SDK {snap.get('sdk', '?')})")
                lines.append(
                    f"测试运行中: {snap.get('running')}   "
                    f"PC 连接: {snap.get('pc_connected')}")
                lines.append(
                    f"monkey 存活: {snap.get('monkey_alive')} "
                    f"(pids={snap.get('monkey_pids')}, "
                    f"探活支持={not snap.get('probe_unsupported')})")
                lines.append(
                    f"采样 {snap.get('samples', 0)} 次，"
                    f"存活 {snap.get('alive_samples', 0)} 次，"
                    f"设备重启次数 {snap.get('restarts', 0)}，"
                    f"最后存活于 {snap.get('last_alive_at', '-')}s")
                boot = snap.get("boot_id")
                if boot:
                    lines.append(f"boot_id: {boot}")
                events = snap.get("events") or []
                if events:
                    lines.append("事件:")
                    for e in events:
                        if isinstance(e, dict):
                            lines.append(
                                f"  {e.get('t_sec', '?')}s  {e.get('ev', '?')}")
                lines.append("")
            txt_path = target_dir / f"{base}_watchdog.txt"
            txt_path.write_text("\n".join(lines), encoding="utf-8")
            logger.info(f"已导出设备端 watchdog 记录: {json_path.name}")
        except Exception as e:
            logger.debug(f"导出 watchdog 记录失败: {e}")

    def _uninstall_overlay(self):
        """卸载车机端监控 APK（测试收尾，幂等）。

        **必须在 watchdog 快照拉取并落盘之后调用**：卸载会删除应用的
        外部数据目录（watchdog.json 在其中），顺序颠倒会丢数据。
        失败静默：卸载是清理动作，不影响已完成的报告导出。
        """
        overlay = self._overlay
        self._overlay = None
        self._overlay_enabled = False
        # 启动阶段失败时 _overlay 可能从未创建，但 APK 可能是上一轮留下的
        if overlay is None:
            try:
                overlay = OverlayController(self._adb, self._device)
            except Exception:
                return
        try:
            overlay.cleanup_device()
        except Exception as e:
            logger.debug(f"卸载车机端监控 APK 失败: {e}")

    # -- 环境信息采集

    def _collect_device_info(self) -> dict:
        """采集设备与应用环境信息。

        提 bug 时开发者首先要的就是这些：不采集的话报告里只有崩溃堆栈，
        无法判断是特定机型/特定版本才复现。全部容错——任何一项取不到
        就留空，绝不因为采集失败而中断导出。
        """
        info: dict = {"collected_at": datetime.now().strftime(
            "%Y-%m-%d %H:%M:%S")}

        def sh(cmd: str, timeout: float = QUICK_SHELL_TIMEOUT) -> str:
            try:
                r = self._run(f"adb shell {cmd}", timeout=timeout)
                # 默认 1：与文件其它处一致，避免缺 returncode 属性时误判成功
                if r is not None and getattr(r, "returncode", 1) == 0:
                    return (r.stdout or "").strip()
            except Exception:
                pass
            return ""

        # 一次性取全部 getprop，避免多次 adb 往返
        props = {}
        for line in sh("getprop").splitlines():
            m = re.match(r'\[([^\]]+)\]:\s*\[(.*)\]', line)
            if m:
                props[m.group(1)] = m.group(2)

        def prop(*names: str) -> str:
            for n in names:
                v = props.get(n, "")
                if v:
                    return v
            return ""

        info["device"] = {
            "model": prop("ro.product.model", "ro.product.device"),
            "brand": prop("ro.product.brand"),
            "device": prop("ro.product.device"),
            "manufacturer": prop("ro.product.manufacturer"),
            "android_version": prop("ro.build.version.release"),
            "sdk": prop("ro.build.version.sdk"),
            "build_id": prop("ro.build.display.id", "ro.build.id"),
            "build_type": prop("ro.build.type"),
            "build_fingerprint": prop("ro.build.fingerprint"),
            "hardware": prop("ro.hardware"),
            "abi": prop("ro.product.cpu.abi"),
        }

        # 分辨率（wm size 输出形如 "Physical size: 1920x1080"）
        wm = sh("wm size")
        m = re.search(r'(\d+x\d+)', wm)
        if m:
            # 同时记录 override size（若有人手动改过）
            override = re.search(r'Override size:\s*(\d+x\d+)', wm)
            info["display"] = {
                "size": override.group(1) if override else m.group(1),
                "physical": m.group(1),
                "density": sh("wm density").replace("\n", " ")[:80],
            }

        # 内存：/proc/meminfo 首行 MemTotal
        mem = sh("cat /proc/meminfo | head -1")
        m = re.search(r'(\d+)\s*kB', mem)
        if m:
            info["memory_total_mb"] = round(int(m.group(1)) / 1024)

        # 电量与温度：dumpsys battery 里 level/temperature（温度单位 0.1℃）
        bat = sh("dumpsys battery")
        level = re.search(r'level:\s*(\d+)', bat)
        temp = re.search(r'temperature:\s*(-?\d+)', bat)
        if level or temp:
            info["battery"] = {
                "level": int(level.group(1)) if level else None,
                "temperature_c": round(int(temp.group(1)) / 10, 1) if temp else None,
            }

        # 被测应用版本：dumpsys package <pkg> 的 versionName/versionCode
        apps = []
        with self._state_lock:
            pkgs = list(self._orig_packages)
        for pkg in pkgs:
            entry = {"package": pkg}
            try:
                out = sh(f"dumpsys package {pkg}", timeout=SHELL_QUERY_TIMEOUT)
                if out:
                    vn = re.search(r'versionName=(\S+)', out)
                    vc = re.search(r'versionCode=(\d+)', out)
                    fl = re.search(r'firstInstallTime=(.+)', out)
                    lu = re.search(r'lastUpdateTime=(.+)', out)
                    entry.update({
                        "version_name": vn.group(1) if vn else "",
                        "version_code": vc.group(1) if vc else "",
                        "first_install": fl.group(1).strip() if fl else "",
                        "last_update": lu.group(1).strip() if lu else "",
                    })
            except Exception as e:
                logger.debug(f"采集 {pkg} 版本信息失败: {e}")
            apps.append(entry)
        if apps:
            info["apps"] = apps

        # 本轮测试参数：复现 bug 的关键上下文
        info["run_config"] = {
            "mode": "smart" if self._mode == "smart" else "random",
            "event_count": self._event_count,
            "duration_sec": self._duration_sec,
            "throttle_ms": self._throttle_ms,
            "seed": self._seed or "<随机>",
            "per_pkg_timeout_sec": self._per_pkg_timeout,
            "capture_window_sec": self._capture_window,
            "packages": pkgs,
        }
        return info

    def _export_device_info(self, target_dir: Path, base: str) -> dict:
        """采集并落盘 device_info.json，同时返回 dict 供 bug 正文引用"""
        try:
            info = self._collect_device_info()
            path = target_dir / f"{base}_device_info.json"
            path.write_text(
                json.dumps(info, ensure_ascii=False, indent=2),
                encoding="utf-8")
            dev = info.get("device") or {}
            logger.info(
                f"环境信息已采集: {dev.get('model', '?')} / "
                f"Android {dev.get('android_version', '?')}")
            return info
        except Exception as e:
            logger.debug(f"采集环境信息失败: {e}")
            return {}

    def _export_incidents(self, target_dir: Path, base: str) -> list[dict]:
        """把崩溃现场按「一个崩溃一个子目录」落盘。

        目录结构：
            {target_dir}/{base}_incidents/
                crash_001_{类型}_{时分秒}/
                    scene.txt          崩溃事件 + 复现命令
                    window.log         崩溃前后 N 秒全 buffer 日志
                    operations.txt     崩溃前 monkey 操作序列
                    screenshot.png     崩溃瞬间屏幕
                    anr_traces.txt     ANR 时抓取的 /data/anr/traces.txt
                    dropbox.txt        dropbox 崩溃摘要

        返回带相对路径的附件列表，供 Excel 报告引用。
        """
        with self._incidents_lock:
            incidents = list(self._incidents)
        if not incidents:
            return []

        root = target_dir / f"{base}_incidents"
        results: list[dict] = []
        # 同一次导出内复用设备端快照：dropbox 和 anr traces 对每个崩溃
        # 内容相同，没必要拉 N 遍（每个 ANR 至少省两次 adb 往返）
        dev_cache: dict = {}
        for idx, inc in enumerate(incidents, 1):
            safe_ts = re.sub(r'[^\d]', '', inc.get("ts", ""))[-6:] or "000000"
            # type 来自崩溃事件，理论上安全，但仍净化 Windows 非法字符，
            # 否则 mkdir 失败会让整个崩溃现场被丢弃。空格是合法的，保留
            # （如「Java 崩溃」这样的可读目录名）
            safe_type = re.sub(r'[<>:"/\\|?*\x00-\x1f]', '_',
                               str(inc.get('type') or 'unknown'))[:32]
            sub = root / f"crash_{idx:03d}_{safe_type}_{safe_ts}"
            try:
                sub.mkdir(parents=True, exist_ok=True)
            except Exception as e:
                logger.warning(f"创建崩溃子目录失败: {sub} ({e})")
                continue

            rec = {"dir": f"{root.name}/{sub.name}", "index": idx,
                   "type": inc.get("type", ""), "ts": inc.get("ts", ""),
                   "pkg": inc.get("pkg", ""), "pid": inc.get("pid", ""),
                   "msg": inc.get("msg", ""),
                   "repro_cmd": inc.get("repro_cmd", ""), "files": []}

            # 1) 现场说明 + 复现命令
            try:
                text = (
                    f"崩溃类型: {inc.get('type')}\n"
                    f"崩溃时刻: {inc.get('ts')}（设备时间）\n"
                    f"进程 PID: {inc.get('pid')}\n"
                    f"应用包名: {inc.get('pkg')}\n"
                    f"日志窗口: 前后各 {inc.get('window_before')}s\n\n"
                    f"崩溃摘要: {inc.get('msg')}\n\n"
                    f"原始行:\n{inc.get('raw')}\n\n"
                    f"复现命令（seed 为 <随机> 时不可精确复现）:\n"
                    f"{inc.get('repro_cmd')}\n"
                )
                (sub / "scene.txt").write_text(text, encoding="utf-8")
                rec["files"].append("scene.txt")
            except Exception as e:
                logger.debug(f"写 scene.txt 失败: {e}")

            # 2) 时间窗日志
            window_log = inc.get("window_log") or []
            if window_log:
                try:
                    (sub / "window.log").write_text(
                        "\n".join(window_log), encoding="utf-8",
                        errors="replace")
                    rec["files"].append("window.log")
                except Exception as e:
                    logger.debug(f"写 window.log 失败: {e}")

            # 3) 操作序列
            ops = inc.get("ops") or []
            if ops:
                try:
                    lines = []
                    for op in ops:
                        dt = datetime.fromtimestamp(op["local_time"])
                        lines.append(
                            f"{dt.strftime('%H:%M:%S.%f')[:-3]}  "
                            f"{op['kind']:<8} {op['action']:<6} {op['detail']}")
                    (sub / "operations.txt").write_text(
                        "崩溃前操作序列（本地时间，秒级精度受 adb 缓冲影响）\n"
                        + "=" * 60 + "\n" + "\n".join(lines),
                        encoding="utf-8")
                    rec["files"].append("operations.txt")
                except Exception as e:
                    logger.debug(f"写 operations.txt 失败: {e}")

            # 4) 截图
            shot = inc.get("screenshot")
            if shot:
                try:
                    (sub / "screenshot.png").write_bytes(shot)
                    rec["files"].append("screenshot.png")
                except Exception as e:
                    logger.debug(f"写 screenshot.png 失败: {e}")

            # 5) ANR traces / dropbox（仅崩溃类型相关时抓，避免无谓 adb 调用）
            if inc.get("type") == "ANR":
                self._dump_anr_traces(sub, rec, dev_cache)
            self._dump_dropbox(sub, rec, inc, dev_cache)

            results.append(rec)
        logger.info(f"已导出 {len(results)} 个崩溃现场到 {root}")
        return results

    def _dump_anr_traces(self, sub: Path, rec: dict, _cache: dict | None = None):
        """抓取设备端 ANR traces（/data/anr/ 下的 traces 文件）

        traces 文件在一次测试内通常不变化，多个 ANR 崩溃时复用首次结果，
        避免重复两次 adb 往返（ls + cat，后者可能几 MB）。
        """
        try:
            if _cache is not None and "anr" in _cache:
                data = _cache["anr"]
            else:
                r = self._adb.run_args_raw(
                    ["shell", "ls", "/data/anr/"], device=self._device,
                    timeout=SHELL_QUERY_TIMEOUT)
                names = []
                if r is not None and getattr(r, "returncode", 1) == 0:
                    names = [n.strip() for n in
                             (getattr(r, "stdout", b"") or b"").decode(
                                 "utf-8", "replace").splitlines() if n.strip()]
                names = [n for n in names if "traces" in n or "anr" in n.lower()][:5]
                data = b""
                if names:
                    r2 = self._adb.run_args_raw(
                        ["shell", f"cat /data/anr/{names[-1]}"],
                        device=self._device, timeout=HEAVY_SHELL_TIMEOUT)
                    if r2 is not None and getattr(r2, "returncode", 1) == 0:
                        data = getattr(r2, "stdout", b"") or b""
                if _cache is not None:
                    _cache["anr"] = data
            if data.strip():
                (sub / "anr_traces.txt").write_bytes(data)
                rec["files"].append("anr_traces.txt")
        except Exception as e:
            logger.debug(f"抓取 ANR traces 失败: {e}")

    def _dump_dropbox(self, sub: Path, rec: dict, inc: dict,
                      _cache: dict | None = None):
        """抓取 dropbox 中与本崩溃时间相近的条目（系统级崩溃留痕）

        `dumpsys dropbox` 一次输出包含全部历史条目（可能数百 KB），
        多个崩溃时没必要各拉一遍——同一轮导出内用 `_cache` 复用首次结果。
        """
        try:
            if _cache is not None and "dropbox" in _cache:
                text = _cache["dropbox"]
            else:
                r = self._adb.run_args_raw(
                    ["shell", "dumpsys", "dropbox", "--print", "data_app_crash"],
                    device=self._device, timeout=HEAVY_SHELL_TIMEOUT)
                text = ""
                if r is not None and getattr(r, "returncode", 1) == 0:
                    text = (getattr(r, "stdout", b"") or b"").decode(
                        "utf-8", "replace")
                if _cache is not None:
                    _cache["dropbox"] = text
            if not text.strip():
                return
            # 只保留最近一段（dropbox 可能很长），足够开发定位
            snippet = text[-20000:]
            (sub / "dropbox.txt").write_text(
                f"dumpsys dropbox data_app_crash（尾部 20KB）\n"
                f"崩溃类型: {inc.get('type')} / {inc.get('ts')}\n"
                + "=" * 60 + "\n" + snippet, encoding="utf-8")
            rec["files"].append("dropbox.txt")
        except Exception as e:
            logger.debug(f"抓取 dropbox 失败: {e}")

    def _rewrite_excel_with_incidents(self, xlsx_path: Path, rows,
                                      attachments: list[dict]):
        """把崩溃现场信息补进 Excel：主 sheet 加列 + 新增操作序列 sheet。

        保持原有崩溃行不变，仅追加三列（崩溃时刻/现场目录/复现命令），
        并新增第二个 sheet 汇总每个崩溃前的操作序列。写失败只告警，
        不破坏已生成的报告。
        """
        try:
            from openpyxl import load_workbook
        except Exception:
            logger.debug("openpyxl 不可用，跳过现场信息补写")
            return
        if not attachments:
            return
        if not xlsx_path.exists():
            return
        try:
            wb = load_workbook(str(xlsx_path))
            ws = wb.active
            header = [c.value for c in ws[1]] or []
            base_cols = len(header)
            extra = ["崩溃时刻", "现场目录", "复现命令"]
            for j, title in enumerate(extra, start=base_cols + 1):
                ws.cell(row=1, column=j, value=title)
            ws.column_dimensions[
                self._col_letter(base_cols + 1)].width = 20
            ws.column_dimensions[
                self._col_letter(base_cols + 2)].width = 46
            ws.column_dimensions[
                self._col_letter(base_cols + 3)].width = 60

            # 按崩溃时间精确匹配崩溃行，而非依赖「行序与采集顺序一致」。
            # 后者在个别崩溃现场创建失败（mkdir 失败被 continue）时会错位，
            # 把 A 崩溃的截图目录填到 B 崩溃的行上——证据张冠李戴比缺失更糟。
            ts_col = header.index("时间") + 1 if "时间" in header else 3
            row_by_ts = {}
            for r in range(2, ws.max_row + 1):
                cell_ts = ws.cell(row=r, column=ts_col).value
                if cell_ts:
                    row_by_ts.setdefault(str(cell_ts).strip(), []).append(r)

            used_rows = set()
            for att in attachments:
                ts_key = str(att.get("ts", "")).strip()
                candidates = [r for r in row_by_ts.get(ts_key, [])
                              if r not in used_rows]
                target_row = candidates[0] if candidates else None
                if target_row is None:
                    # 时间对不上（日志时间戳与 Excel 列格式差异）时退回顺序填充，
                    # 但只占用尚未被占用的行，保证不会覆盖别人的数据
                    for r in range(2, ws.max_row + 1):
                        if r not in used_rows:
                            target_row = r
                            break
                if target_row is None:
                    break
                used_rows.add(target_row)
                ws.cell(row=target_row, column=base_cols + 1,
                        value=att.get("ts", ""))
                ws.cell(row=target_row, column=base_cols + 2,
                        value=att.get("dir", ""))
                ws.cell(row=target_row, column=base_cols + 3,
                        value=att.get("repro_cmd", ""))

            # 新增「操作序列」sheet
            ws2 = wb.create_sheet("操作序列")
            ws2.append(["崩溃序号", "崩溃类型", "崩溃时刻",
                        "相对时间(s)", "操作类型", "动作", "详情"])
            for att in attachments:
                inc = self._incident_by_index(att["index"])
                if not inc:
                    continue
                center = None
                for op in (inc.get("ops") or []):
                    try:
                        if center is None:
                            center = op["local_time"]
                        rel = op["local_time"] - center
                        ws2.append([
                            att["index"], att.get("type", ""),
                            att.get("ts", ""), round(rel, 3),
                            op.get("kind", ""), op.get("action", ""),
                            op.get("detail", "")])
                    except Exception:
                        continue
            ws2.freeze_panes = "A2"
            for col, w in zip("ABCDEFG", [10, 12, 20, 14, 12, 10, 50]):
                ws2.column_dimensions[col].width = w
            if ws2.max_row == 1:
                ws2.append(["-", "-", "-", "-", "-", "-",
                            "本次未捕获到崩溃前操作序列"])
            wb.save(str(xlsx_path))
            logger.info(f"报告已补充崩溃现场信息: {xlsx_path}")
        except Exception as e:
            logger.warning(f"补写崩溃现场信息失败（原报告仍可用）: {e}")

    def _incident_by_index(self, index: int) -> dict | None:
        with self._incidents_lock:
            if 1 <= index <= len(self._incidents):
                return self._incidents[index - 1]
        return None

    @staticmethod
    def _col_letter(n: int) -> str:
        """1→A, 27→AA（列字母换算，实现见 monkey_excel_export）"""
        return _excel.col_letter(n)

    @classmethod
    def _apply_xlsx_layout(cls, path: Path, widths: dict[int, float],
                           freeze_row: int = 1) -> bool:
        """向 write_only 生成的 xlsx 注入列宽与冻结窗格（实现见 monkey_excel_export）"""
        return _excel.apply_xlsx_layout(path, widths, freeze_row)

    def _wait_crash_threads(self):
        """等待异步崩溃日志抓取线程完成，避免导出时漏掉最后一包的日志

        退出场景（wait_export=True）用较短超时，避免用户等待太久以为卡死。
        """
        with self._crash_lock:
            threads = list(self._crash_threads)
            self._crash_threads = [x for x in self._crash_threads if x.is_alive()]
        join_timeout = 5 if self._export_wait_mode else 20
        for t in threads:
            if t.is_alive():
                t.join(timeout=join_timeout)
        alive = [t.name for t in threads if t.is_alive()]
        if alive:
            logger.warning(
                f"崩溃日志抓取线程超时未完成，导出可能遗漏部分日志: {alive}")

    @staticmethod
    def _row_field(row, idx: int) -> str:
        """崩溃行既可能是 list 也可能是 dict（实现见 monkey_report）"""
        return _report.row_field(row, idx)

    @staticmethod
    def _report_section_conclusion(L: list[str], rows: list,
                                   crash_kinds: list[str], has_crash: bool) -> None:
        """「结论」段（实现见 monkey_report）"""
        _report.section_conclusion(L, rows, crash_kinds, has_crash)

    @staticmethod
    def _report_section_environment(L: list[str], device_info: dict,
                                    dev: dict, display: dict,
                                    battery: dict, apps: list) -> None:
        """「环境信息」段（实现见 monkey_report）"""
        _report.section_environment(L, device_info, dev, display, battery, apps)

    def _report_section_steps(self, L: list[str], cfg: dict,
                              apps: list, pkg_text: str) -> None:
        """「复现步骤」段（实现见 monkey_report）"""
        _report.section_steps(L, cfg, apps, pkg_text, self._build_repro_cmd)

    @staticmethod
    def _report_section_actual(L: list[str], rows: list,
                               attachments: list[dict], has_crash: bool) -> None:
        """「实际结果」+「预期结果」段（实现见 monkey_report）"""
        _report.section_actual(L, rows, attachments, has_crash)

    @staticmethod
    def _report_section_attachments(L: list[str], target_dir: Path,
                                    base: str, has_crash: bool,
                                    device_info: dict) -> None:
        """「附件清单」段（实现见 monkey_report）"""
        _report.section_attachments(L, target_dir, base, has_crash, device_info)

    def _write_bug_report(self, target_dir: Path, base: str,
                          rows: list, attachments: list[dict],
                          device_info: dict) -> Path | None:
        """生成 Markdown BUG 报告（实现见 monkey_report）"""
        return _report.write_bug_report(
            target_dir, base, rows, attachments, device_info,
            build_repro_cmd=self._build_repro_cmd)

    def _resolve_export_dir(self) -> Path:
        """解析导出目录，创建失败时回退默认目录（保证报告一定写得出来）"""
        target_dir = Path(self._export_dir)
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
            return target_dir
        except Exception:
            logger.warning(f"导出目录创建失败: {target_dir}，回退到默认目录")
        target_dir = self._default_export_dir()
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass  # 最终兜底：写文件时各自 try/except 会处理
        return target_dir

    def _export_excel(self, target_dir: Path, base: str, rows):
        """写崩溃总结 Excel（失败退 CSV），返回 (是否写到 Excel, xlsx, csv)

        无崩溃时写一行占位说明而非只留表头，便于用户确认导出成功。
        """
        xlsx_path = target_dir / f"{base}.xlsx"
        csv_path = target_dir / f"{base}.csv"
        export_rows = rows or [
            ["-", "-", "-", "无崩溃", "本次测试未检测到崩溃/异常记录", "-"]]
        written = self._write_xlsx(xlsx_path, export_rows)
        if not written:
            self._write_csv(csv_path, export_rows)
        return written, xlsx_path, csv_path

    def _export_logs(self, target_dir: Path, base: str,
                     raw_logs: list[str], run_log: list[str]) -> Path:
        """写完整原始日志与 monkey 运行日志（两者始终生成），返回 full_log 路径"""
        log_path = target_dir / f"{base}_full_log.txt"
        try:
            # 流式逐条写入：raw_logs 最多 50 条、每条可能数百 KB，
            # 一次性 join 会在内存里再复制一份完整文本，纯属浪费
            with open(str(log_path), "w", encoding="utf-8", errors="replace") as f:
                if raw_logs:
                    for i, chunk in enumerate(raw_logs):
                        if i:
                            f.write("\n\n")
                        f.write(chunk)
                else:
                    f.write("本次测试未检测到崩溃/异常，无 W+ 级别 logcat 记录。\n"
                            "monkey 运行日志见同目录 *_run_log.txt。")
            logger.info(f"已导出完整日志: {log_path}")
        except Exception as e:
            logger.warning(f"导出完整日志失败: {e}")

        run_log_path = target_dir / f"{base}_run_log.txt"
        try:
            with open(str(run_log_path), "w", encoding="utf-8", errors="replace") as f:
                f.write(f"Monkey 运行日志（共 {len(run_log)} 行）\n")
                f.write("=" * 60 + "\n")
                f.write("\n".join(run_log) if run_log else "(无运行日志)")
            logger.info(f"已导出运行日志: {run_log_path}（{len(run_log)} 行）")
        except Exception as e:
            logger.warning(f"导出运行日志失败: {e}")
        return log_path

    def _pick_export_result(self, written: bool, target_dir: Path,
                            xlsx_path: Path, csv_path: Path, log_path: Path,
                            row_count: int) -> str:
        """挑选最终返回路径：优先 Excel，其次 CSV，最后兜底 full_log

        必须返回一个实际存在的文件路径，避免 exported 信号指向不存在的文件。
        """
        if written and xlsx_path.exists():
            logger.info(f"已导出 Excel: {xlsx_path}（{row_count} 条崩溃记录）")
            return str(xlsx_path).replace("\\", "/")
        if csv_path.exists():
            logger.info(f"openpyxl 不可用或 Excel 写失败，已导出 CSV: {csv_path}")
            return str(csv_path).replace("\\", "/")
        if log_path.exists():
            logger.warning("Excel/CSV 均写失败，返回 full_log 路径作为兜底")
            return str(log_path).replace("\\", "/")
        logger.error("所有报告文件均写失败，返回导出目录路径")
        return str(target_dir).replace("\\", "/")


    def _pull_tombstones(self, target_dir: Path, base: str,
                         native_crash_only: bool = True):
        """拉取设备端最新 tombstone 文件（Native Crash 完整 backtrace）

        tombstone 在 /data/tombstones/ 下，每次 native crash 生成一个。
        默认只在本次确捕获到 Native 崩溃时才拉取：否则会把设备上历史遗留的
        tombstones（可能几十 MB、与本次测试无关）全塞进证据包，既慢又误导。
        """
        if native_crash_only:
            with self._incidents_lock:
                has_native = any(
                    "Native" in str(i.get("type", ""))
                    for i in self._incidents)
            if not has_native:
                logger.debug("本次无 Native 崩溃，跳过 tombstone 拉取")
                return
        try:
            # 列出 tombstone 文件
            r = self._run("adb shell ls /data/tombstones/", timeout=QUICK_SHELL_TIMEOUT)
            if r.returncode != 0 or not r.stdout.strip():
                return
            tdir = target_dir / f"{base}_tombstones"
            tdir.mkdir(parents=True, exist_ok=True)
            # 筛选有效文件名，只取最近 10 个
            # 严格白名单：字母数字开头，仅含字母数字下划线连字符点，
            # 且拒绝 "." / ".." —— 否则 tdir / ".." 会逃逸出导出目录
            fnames = [line.strip() for line in r.stdout.splitlines()
                      if line.strip() and not line.strip().startswith("total")
                      and re.fullmatch(r'[A-Za-z0-9][\w.\-]*', line.strip())
                      and line.strip() not in (".", "..")]
            fnames = fnames[-10:]  # 只拉最近 10 个
            count = 0
            for fname in fnames:
                local_path = tdir / fname
                try:
                    # 本地路径加引号，防止含空格时被 shlex.split 拆成多个参数
                    local_str = str(local_path).replace(chr(92), '/')
                    r2 = self._run(f'adb pull /data/tombstones/{fname} "{local_str}"', timeout=SHELL_QUERY_TIMEOUT)
                    if r2.returncode == 0:
                        count += 1
                except Exception as e:
                    # 单个 tombstone 拉取失败不中断其余文件，但需留痕便于排查
                    logger.debug(f"拉取 tombstone {fname} 失败: {e}")
            if count:
                logger.info(f"已拉取 {count} 个 tombstone 文件到 {tdir}")
        except Exception as e:
            logger.warning(f"拉取 tombstone 失败: {e}")

    def _pull_bugreport(self, target_dir: Path, base: str, has_crash: bool):
        """抓取 bugreport（系统状态快照：内存/CPU/Activity栈/ANR trace）
        bugreport 体积大、采集慢，仅在检测到崩溃时抓取一次
        直接输出到文件，避免 50MB+ 的 stdout 占满内存"""
        if not has_crash:
            return  # 无崩溃不抓 bugreport，避免浪费时间
        if self._export_wait_mode:
            # 退出场景跳过 bugreport：采集可能耗时 60-120s，退出时阻塞太久用户体验差
            logger.info("退出模式：跳过 bugreport 抓取，避免退出阻塞")
            return
        try:
            bugreport_path = target_dir / f"{base}_bugreport.txt"
            self._emit_status("[报告] 正在抓取 bugreport（可能需要30-60秒）...")
            # adb bugreport 直接输出到指定路径，避免 stdout PIPE 将 50MB+ 数据全加载到内存
            adb_path = self._adb.resolve_adb_path()
            if not adb_path:
                return
            args = [adb_path]
            if self._device:
                args += ["-s", self._device]
            args += ["bugreport", str(bugreport_path).replace("\\", "/")]
            # 用 DEVNULL 丢弃 stdout/stderr，bugreport 直接写文件
            proc = None
            try:
                proc = subprocess.Popen(
                    args,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0,
                )
                # 注册到 executor 以便退出时统一清理
                self._adb.register_process(proc)
                proc.wait(timeout=120)
            except subprocess.TimeoutExpired:
                if proc is not None:
                    proc.kill()
                    try:
                        proc.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass  # 进程拒绝退出，放弃 bugreport，不影响其余报告导出
            finally:
                if proc is not None:
                    try:
                        self._adb.unregister_process(proc)
                    except Exception:
                        pass
            if bugreport_path.exists() and bugreport_path.stat().st_size > 0:
                logger.info(f"已导出 bugreport: {bugreport_path}")
            else:
                logger.warning("bugreport 抓取失败或为空")
        except Exception as e:
            logger.warning(f"抓取 bugreport 失败: {e}")

    @staticmethod
    def _write_xlsx(path: Path, rows: list[list[str]]) -> bool:
        """写 Excel，成功返回 True；openpyxl 不可用返回 False

        实现已移到 monkey_excel_export；保留本方法作为可被测试 patch 的钩子。
        layout 钩子在调用时经 MonkeyService._apply_xlsx_layout 解析，
        使「替换注入函数」的测试仍然生效。
        """
        return _excel.write_xlsx(
            path, rows, layout=MonkeyService._apply_xlsx_layout)

    @staticmethod
    def _write_csv(path: Path, rows: list[list[str]]):
        """回退 CSV 导出（实现见 monkey_excel_export）"""
        return _excel.write_csv(path, rows)

    def is_running(self) -> bool:
        return self._running

    def _default_export_dir(self) -> Path:
        """默认目录：用户主目录下/超级ADB/Monkey/（跨平台兼容）"""
        return Path.home() / "超级ADB" / self.SUBDIR

    def get_default_export_dir(self) -> str:
        return str(self._default_export_dir())
