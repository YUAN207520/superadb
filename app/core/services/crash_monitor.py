"""Monkey 问题现场取证：实时崩溃监控、操作序列对齐、时间窗日志。

**为什么需要这个模块**：原有实现是「包跑完后 `logcat -d` 整段扫描」，
只能知道「这个包崩过」，无法回答开发真正关心的问题——

  - 崩溃发生在哪一分哪一秒？
  - 崩之前用户（monkey）做了什么操作？
  - 崩溃前后那几十秒的完整日志是什么？
  - 怎么复现？

本模块回答这四个问题：

1. `CrashMonitor`：每包启动时并行拉起 `logcat -v threadtime` 流式订阅
   main/system/crash 三个 buffer，按行解析出崩溃事件并记录**毫秒级设备
   时间戳**。断流（设备重启/adb 抖动）自动重连，不影响 monkey 主流程。
2. `EventTimeline`：给 monkey stdout 每行打本地时间戳，解析
   `Sending Touch/Motion/Key` 事件，环形保留最近 N 条。崩溃发生时取
   崩溃时刻之前的操作序列。
3. 时间窗提取：按崩溃时刻回放缓冲，截取前后各 N 秒的全量日志。
4. 证据落盘：截图、ANR traces、dropbox 摘要，按崩溃分目录存放。

设计约束：
- **不阻塞主流程**：全部工作在线程里做，monkey 的 tick/stop 不受影响。
- **不引入新依赖**：仅用标准库 + 项目已有的 AdbService。
- **可独立测试**：解析函数是纯函数，不依赖设备。
"""

import logging
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

logger = logging.getLogger("超级ADB.CrashMonitor")

# --------------------------------------------------------------------- 解析

# logcat -v threadtime 行格式：
#   08-19 10:23:45.123  1234  1250 E AndroidRuntime: FATAL EXCEPTION: main
_LOGCAT_LINE = re.compile(
    r'^(?P<ts>\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d{3})'
    r'\s+(?P<pid>\d+)\s+(?P<tid>\d+)'
    r'\s+(?P<level>[VDIWEF])'
    r'\s+(?P<tag>[^:]*?)\s*:\s?(?P<msg>.*)$'
)

# 与 logcat_parser 保持一致的崩溃判定（此处用于实时流识别）
_JAVA_CRASH = re.compile(r'^FATAL EXCEPTION:\s*(?P<name>\S+)')
_ANR = re.compile(r'(ANR in |Application Not Responding)')
_NATIVE = re.compile(r'(Fatal signal \d+|signal \d+ \(SIG)')

# monkey 事件行（stdout）：
#   :Sending Touch (ACTION_DOWN): 0:(512.0,1024.0)
#   :Sending Key (ACTION_DOWN): 3    KEYCODE_HOME
#   :Sending Trackball (ACTION_MOVE): ...
_EVENT_LINE = re.compile(
    r'Sending\s+(?P<kind>Touch|Key|Trackball|Pointer|Rotation|Flip|'
    r'Nav|Music|AppSwitch|ScreenOff|AnyEvent)\s*'
    r'\(?(?P<action>ACTION_\w+)?\)?'
    r'[:\s]*(?P<detail>.*)$'
)


def parse_logcat_line(line: str) -> dict | None:
    """解析一行 threadtime 日志，返回 {ts,pid,tid,level,tag,msg} 或 None。"""
    m = _LOGCAT_LINE.match(line)
    if not m:
        return None
    return m.groupdict()


def classify_crash(parsed: dict) -> str | None:
    """判断一行是否为崩溃/ANR，返回类型名；否则 None。"""
    msg = parsed.get("msg") or ""
    tag = (parsed.get("tag") or "").strip()
    if tag == "AndroidRuntime":
        if _JAVA_CRASH.match(msg):
            return "Java 崩溃"
    if _ANR.search(msg):
        return "ANR"
    if _NATIVE.search(msg):
        return "Native 崩溃"
    return None


def parse_monkey_event(line: str) -> dict | None:
    """解析一行 monkey stdout 事件，返回 {kind,action,detail} 或 None。"""
    m = _EVENT_LINE.search(line)
    if not m:
        return None
    return {
        "kind": m.group("kind") or "",
        "action": (m.group("action") or "").replace("ACTION_", ""),
        "detail": (m.group("detail") or "").strip(),
    }


def parse_ts(ts: str, year: int | None = None) -> datetime | None:
    """把 'MM-DD HH:MM:SS.mmm' 解析为 datetime（补当前年）。"""
    try:
        dt = datetime.strptime(ts.strip(), "%m-%d %H:%M:%S.%f")
    except ValueError:
        return None
    y = year if year is not None else datetime.now().year
    return dt.replace(year=y)


def _in_window(ts_str: str, center: datetime, before: float,
               after: float, year: int) -> bool:
    """判断一行时间戳是否落在 [center-before, center+after] 窗口内。"""
    dt = parse_ts(ts_str, year)
    if dt is None:
        return False
    # 跨年兜底：解析出的时间与 center 相差超过半年则视为跨年
    if (dt - center).days > 180:
        dt = dt.replace(year=year - 1)
    elif (center - dt).days > 180:
        dt = dt.replace(year=year + 1)
    return (center - timedelta(seconds=before)) <= dt <= \
           (center + timedelta(seconds=after))


def extract_window(log_lines, center: datetime, before: float,
                   after: float, year: int | None = None) -> list[str]:
    """从缓冲日志中截取崩溃时刻前后时间窗内的行。

    续行处理（关键）：logcat 的堆栈是多行文本，只有首行带时间戳
    （如 `E AndroidRuntime: FATAL EXCEPTION: main`），后续 `   at ...`
    行没有时间戳。若只按「本行时间戳在窗口内」判断，堆栈会被整段丢弃，
    开发拿到的崩溃记录只剩一行标题。因此：无时间戳的行**继承上一行**
    的窗口归属——上一行在窗口内则保留，否则丢弃。
    """
    y = year if year is not None else datetime.now().year
    out = []
    keep_continuation = False
    for line in log_lines:
        p = parse_logcat_line(line)
        if p is None:
            # 无时间戳：续行跟随上一行的归属；空行直接跳过
            if keep_continuation and line.strip():
                out.append(line)
            continue
        keep_continuation = _in_window(p["ts"], center, before, after, y)
        if keep_continuation:
            out.append(line)
    return out


# --------------------------------------------------------------------- 事件时间线


@dataclass
class EventTimeline:
    """环形保留最近 N 条 monkey 操作，崩溃时取出「崩溃前做了什么」。

    monkey stdout 本身不带墙钟时间，只能按读到该行的本地时间近似。
    精度受 adb 管道缓冲影响（通常 <100ms），用于定位「崩溃前的操作
    顺序」足够，不用于严格时序测量。
    """

    max_events: int = 500
    _events: list = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def feed(self, line: str) -> None:
        """喂入一行 stdout；是事件则记录（带本地时间戳）。"""
        ev = parse_monkey_event(line)
        if not ev:
            return
        ev["local_time"] = time.time()
        ev["line"] = line.strip()
        with self._lock:
            self._events.append(ev)
            if len(self._events) > self.max_events:
                del self._events[: len(self._events) - self.max_events]

    def snapshot_before(self, ts: float, limit: int = 30,
                        max_age: float = 60.0) -> list[dict]:
        """返回 ts 之前（且不超过 max_age 秒）最近 limit 条事件。"""
        with self._lock:
            picked = [e for e in self._events
                      if e["local_time"] <= ts
                      and ts - e["local_time"] <= max_age]
        return picked[-limit:]

    def clear(self) -> None:
        with self._lock:
            self._events.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._events)


# --------------------------------------------------------------------- 实时监控


class CrashMonitor:
    """每包一个实例：流式订阅 logcat，实时识别崩溃并留存全量窗口日志。

    生命周期：`start()` → 运行期间 `feed` 由 logcat 子进程读取线程完成 →
    `stop()`。崩溃事件记录在 `self.events`（元素为 dict），供导出阶段
    取用。断流自动重连（最多 max_reconnects 次）。

    为控制内存：全量日志环形保留最近 `buffer_lines` 行（默认 20000，
    约 4MB），足以覆盖默认前后 30s 窗口（车机高负载下 30s 约 2-5k 行）。
    """

    def __init__(self, adb_service, device: str | None,
                 buffer_lines: int = 20000,
                 max_reconnects: int = 10,
                 on_crash=None):
        self._adb = adb_service
        self._device = device
        self._buffer_lines = buffer_lines
        self._max_reconnects = max_reconnects
        # 崩溃瞬间回调：由上层注入（如立刻截图）。**不在读取线程里同步执行**
        # ——回调要跑 adb screencap，耗时可达数十秒，会堵死 logcat 管道丢日志，
        # 而且每次崩溃起一个线程会在高频崩溃下线程爆炸。改用常驻单 worker
        # + 队列：读取线程只入队（微秒级），worker 串行执行（顺带避免与
        # 其它 adb 调用争抢 adb server）。
        # 队列满时丢弃最旧任务：宁可少一张截图，也不能拖慢日志采集。
        self._on_crash = on_crash
        self._cb_queue: queue.Queue | None = (
            queue.Queue(maxsize=32) if on_crash is not None else None)
        self._cb_thread: threading.Thread | None = None
        self._cb_stop = threading.Event()
        self._cb_drop_warned = False
        self._lines: list[str] = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._proc: subprocess.Popen | None = None
        self.events: list[dict] = []
        self._events_lock = threading.Lock()
        self.reconnects = 0

    # -- 公共 API

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        # 回调 worker 与读取线程同生命周期：先起 worker，保证首个崩溃不丢
        if self._cb_queue is not None and (
                self._cb_thread is None or not self._cb_thread.is_alive()):
            self._cb_stop.clear()
            self._cb_thread = threading.Thread(
                target=self._cb_worker, daemon=True, name="CrashCallback")
            self._cb_thread.start()
        self._thread = threading.Thread(
            target=self._worker, daemon=True, name="MonkeyCrashMonitor")
        self._thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop.set()
        proc = self._proc
        if proc is not None:
            try:
                proc.terminate()
            except Exception:
                pass
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        # 排空回调队列：让已入队的崩溃截图机会跑完（最多等 timeout），
        # 否则最后一次崩溃的瞬间图会丢失。
        # 注意顺序：_cb_stop 一旦置位，worker 立刻退出循环，队列里还没取出的
        # 任务全部丢弃。故先等队列自然清空（worker 仍在消费），超时才停止。
        q = self._cb_queue
        ct = self._cb_thread
        if q is not None and ct is not None and ct.is_alive():
            deadline = time.monotonic() + timeout
            while not q.empty() and time.monotonic() < deadline:
                time.sleep(0.05)
        self._cb_stop.set()
        if ct is not None and ct.is_alive():
            ct.join(timeout=timeout)

    def snapshot(self) -> list[str]:
        """取当前缓冲的日志快照（副本）。"""
        with self._lock:
            return list(self._lines)

    def crash_events(self) -> list[dict]:
        with self._events_lock:
            return [dict(e) for e in self.events]

    # -- 内部

    MAX_EVENTS = 2000   # 崩溃事件上限（避免长时压测内存无界增长）

    def _build_cmd(self) -> list[str]:
        """构造 logcat 流命令。

        - `-v threadtime`：唯一带毫秒级时间戳的格式（`-v time` 无毫秒）
        - 三个 buffer：main（应用日志）、system（ANR/ActivityManager 关键
          信息在此）、crash（原生崩溃）。原有实现漏了 system，导致 ANR
          的 `ANR in <pkg>` 上下文缺失。
        - `*:W` 只收 W 以上，降低流量

        解析 adb 路径的方式与 AdbService 保持一致（resolve_adb_path），
        未解析到则抛错由上层退化为事后扫描。
        """
        adb = None
        if hasattr(self._adb, "resolve_adb_path"):
            adb = self._adb.resolve_adb_path()
        if not adb:
            raise RuntimeError("ADB 路径未配置，无法启动崩溃监控")
        cmd = [adb]
        if self._device:
            cmd += ["-s", self._device]
        cmd += ["logcat", "-v", "threadtime", "*:W",
                "-b", "main", "-b", "system", "-b", "crash"]
        return cmd

    def _worker(self) -> None:
        attempts = 0
        while not self._stop.is_set() and attempts <= self._max_reconnects:
            try:
                self._run_once()
                # 正常退出（stop）或流结束
                if self._stop.is_set():
                    return
            except Exception as e:
                logger.debug(f"崩溃监控流中断: {e}")
            if self._stop.is_set():
                return
            attempts += 1
            self.reconnects = attempts
            if attempts > self._max_reconnects:
                logger.warning(
                    f"崩溃监控重连 {self._max_reconnects} 次仍失败，停止监控")
                return
            # 指数退避，最多 5s；不干扰 monkey 主流程
            delay = min(2 ** (attempts - 1) * 0.5, 5.0)
            logger.info(f"崩溃监控断流，{delay:.1f}s 后重连 "
                        f"({attempts}/{self._max_reconnects})")
            if self._stop.wait(delay):
                return

    def _run_once(self) -> None:
        cmd = self._build_cmd()
        kwargs = {}
        if hasattr(self._adb, "build_popen_kwargs"):
            kwargs = self._adb.build_popen_kwargs()
        else:
            # AdbService 没有这个接口（当前就是如此）：必须自己传
            # CREATE_NO_WINDOW，否则 Windows 上每次重连都弹一个控制台黑框
            kwargs = {
                "stdin": subprocess.DEVNULL,
                "creationflags": (subprocess.CREATE_NO_WINDOW
                                  if sys.platform == "win32" else 0),
            }
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            bufsize=0, **kwargs)
        self._proc = proc
        try:
            self._pump(proc.stdout)
        finally:
            try:
                proc.terminate()
            except Exception:
                pass
            self._proc = None

    def _pump(self, stream) -> None:
        """读取 logcat 流直到 stop 或 EOF。

        不能在 read 上无边界阻塞：设备端 adb daemon 假死时 read1 可能永不
        返回，stop() 里的 proc.terminate() 虽能杀子进程，但线程要等 read
        返回才会检查 _stop，join(timeout) 超时后线程滞留。改为把流设为
        非阻塞 + 短轮询：每 100ms 检查一次停止标志，stop 后最迟 100ms 退出。

        非阻塞读在 Windows 管道上不生效时（部分 Python 版本），退回阻塞读
        但用 select 兜底不可行，故优先尝试 setblocking(False) 并在
        BlockingIOError/b"" 时短暂 sleep 轮询。
        """
        try:
            stream.setblocking(False)
            nonblocking = True
        except Exception:
            nonblocking = False
        buf = b""
        while not self._stop.is_set():
            if nonblocking:
                try:
                    chunk = stream.read1(4096) if hasattr(stream, "read1") \
                        else stream.read(4096)
                except (BlockingIOError, OSError):
                    chunk = b""
                if not chunk:
                    # 无数据：让出 CPU 后重试，同时给 _stop 检查让路
                    if self._stop.wait(0.1):
                        return
                    continue
            else:
                # 无法设非阻塞：退回阻塞读，只能靠 proc.terminate() 打断
                chunk = stream.read1(4096) if hasattr(stream, "read1") \
                    else stream.read(4096)
                if not chunk:
                    return
            buf += chunk
            while b"\n" in buf:
                raw, buf = buf.split(b"\n", 1)
                line = raw.decode("utf-8", errors="replace").rstrip("\r")
                self._handle_line(line)

    def _handle_line(self, line: str) -> None:
        if not line:
            return
        with self._lock:
            self._lines.append(line)
            if len(self._lines) > self._buffer_lines:
                del self._lines[: len(self._lines) - self._buffer_lines]
        parsed = parse_logcat_line(line)
        if not parsed:
            return
        kind = classify_crash(parsed)
        if kind:
            ev = {
                "type": kind,
                "ts": parsed["ts"],
                "pid": parsed["pid"],
                "tag": parsed["tag"],
                "msg": parsed["msg"],
                "detected_at": time.time(),
                "raw": line,
            }
            with self._events_lock:
                self.events.append(ev)
                # 上限保护：长时间压测下崩溃事件可达上千条，每条含完整
                # 原始日志行（可能数 KB），不截断会持续增长到占满内存。
                # 保留最近 MAX_EVENTS 条——早期的崩溃已经过时，
                # 报告只关心本轮测试的崩溃集合
                if len(self.events) > self.MAX_EVENTS:
                    del self.events[: len(self.events) - self.MAX_EVENTS]
            logger.info(f"实时捕获 {kind}: {parsed['ts']} {parsed['msg'][:80]}")
            # 只入队，不在这里执行回调：screencap 耗时数十秒，同步执行会
            # 堵死 logcat 管道。队列满则丢最旧任务（保住日志采集优先）。
            q = self._cb_queue
            if q is not None:
                try:
                    q.put_nowait(dict(ev))
                except queue.Full:
                    try:
                        q.get_nowait()
                        q.put_nowait(dict(ev))
                    except Exception:
                        pass
                    # 高频崩溃时这条会刷屏，只在首次丢任务时告警
                    if not self._cb_drop_warned:
                        self._cb_drop_warned = True
                        logger.warning(
                            "崩溃回调队列已满（截图速度跟不上崩溃速度），"
                            "已丢弃最旧任务；后续同类丢弃不再重复提示")

    def _cb_worker(self) -> None:
        """常驻回调 worker：串行执行上层注入的回调（如崩溃瞬间截图）。

        串行而非并发，既避免高频崩溃时线程爆炸，也避免多个 screencap
        同时争抢 adb server。单个任务异常只记录日志，不影响后续任务。
        """
        q = self._cb_queue
        if q is None:
            return
        cb = self._on_crash
        while not self._cb_stop.is_set():
            try:
                ev = q.get(timeout=0.2)
            except queue.Empty:
                continue
            try:
                cb(dict(ev))
            except Exception as e:
                logger.debug(f"崩溃回调执行失败: {e}")
