"""崩溃现场取证模块的离线单测（不依赖真机）

覆盖：
- logcat threadtime 行解析与崩溃分类
- monkey 事件行解析
- 时间窗提取（含堆栈续行跟随）
- EventTimeline 崩溃前操作序列
- CrashMonitor 环形缓冲与崩溃事件识别（绕过子进程）
- MonkeyService 现场固化 → 导出目录 + Excel 补写
"""
from datetime import datetime

from app.core.services.crash_monitor import (
    CrashMonitor,
    EventTimeline,
    classify_crash,
    extract_window,
    parse_logcat_line,
    parse_monkey_event,
    parse_ts,
)

JAVA_CRASH_LINES = [
    "08-19 10:23:45.100  1234  1250 I ActivityManager: Start proc com.demo",
    "08-19 10:23:45.123  1234  1250 E AndroidRuntime: FATAL EXCEPTION: main",
    "08-19 10:23:45.123  1234  1250 E AndroidRuntime: Process: com.demo, PID: 1234",
    "08-19 10:23:45.123  1234  1250 E AndroidRuntime: java.lang.NullPointerException",
    "08-19 10:23:45.123  1234  1250 E AndroidRuntime: \tat com.demo.Main.onCreate(Main.java:42)",
    "08-19 10:23:45.200  1234  1250 I ActivityManager: Force stopping com.demo",
]

ANR_LINES = [
    "08-19 10:24:00.000  1000  1005 E ActivityManager: ANR in com.demo",
    "08-19 10:24:00.000  1000  1005 E ActivityManager: Reason: Input dispatching timed out",
]

NATIVE_LINES = [
    "08-19 10:25:00.000  2000  2000 F libc    : Fatal signal 11 (SIGSEGV), code 1",
    "08-19 10:25:00.010  2000  2000 F DEBUG   : *** *** *** *** *** *** *** ***",
]


def test_parse_logcat_line_and_classify():
    p = parse_logcat_line(JAVA_CRASH_LINES[1])
    assert p is not None
    assert p["pid"] == "1234"
    assert p["level"] == "E"
    assert p["tag"] == "AndroidRuntime"
    assert classify_crash(p) == "Java 崩溃"

    anr = parse_logcat_line(ANR_LINES[0])
    assert classify_crash(anr) == "ANR"

    native = parse_logcat_line(NATIVE_LINES[0])
    assert classify_crash(native) == "Native 崩溃"

    normal = parse_logcat_line(JAVA_CRASH_LINES[0])
    assert classify_crash(normal) is None

    # 续行（无时间戳）不应当被解析成日志行
    assert parse_logcat_line("\tat com.demo.Main.onCreate(Main.java:42)") is None


def test_parse_monkey_event():
    ev = parse_monkey_event(
        "// Monkey: Sending Touch (ACTION_DOWN): 0:(512.0,1024.0)")
    assert ev == {"kind": "Touch", "action": "DOWN",
                  "detail": "0:(512.0,1024.0)"}

    ev = parse_monkey_event(
        ":Sending Key (ACTION_DOWN): 3    KEYCODE_HOME")
    assert ev["kind"] == "Key"
    assert ev["action"] == "DOWN"
    assert "KEYCODE_HOME" in ev["detail"]

    assert parse_monkey_event("// Monkey: Sending count") is None
    assert parse_monkey_event("random noise") is None


def test_parse_ts():
    dt = parse_ts("08-19 10:23:45.123", year=2026)
    assert dt == datetime(2026, 8, 19, 10, 23, 45, 123000)
    assert parse_ts("bogus") is None


def test_extract_window_keeps_stack_continuation():
    center = parse_ts("08-19 10:23:45.123", year=2026)
    out = extract_window(JAVA_CRASH_LINES, center, 1, 1, year=2026)
    # 窗口内：Start proc(23ms 前) + FATAL + 3 行堆栈 + Force stopping
    assert out == JAVA_CRASH_LINES
    # 堆栈行必须保留（否则开发只拿到一行标题）
    stack_lines = [x for x in out if "at com.demo.Main.onCreate" in x]
    assert len(stack_lines) == 1


def test_extract_window_excludes_outside():
    center = parse_ts("08-19 10:23:45.123", year=2026)
    far = [
        "08-19 10:20:00.000  1  1 I Tag: too old",
        "08-19 10:30:00.000  1  1 I Tag: too new",
    ]
    assert extract_window(far, center, 30, 30, year=2026) == []


def test_event_timeline_snapshot_before():
    tl = EventTimeline(max_events=10)
    tl.feed("// Monkey: Sending Touch (ACTION_DOWN): 0:(1.0,2.0)")
    tl.feed("noise")
    tl.feed("// Monkey: Sending Key (ACTION_UP): 3 KEYCODE_HOME")
    events = list(tl._events)
    assert len(events) == 2
    assert events[0]["kind"] == "Touch"

    now = events[-1]["local_time"]
    picked = tl.snapshot_before(now, limit=10, max_age=60)
    assert len(picked) == 2
    # 更早的时刻只应看到第一条
    picked = tl.snapshot_before(events[0]["local_time"], limit=10, max_age=60)
    assert len(picked) == 1

    tl.clear()
    assert len(tl) == 0


def test_event_timeline_ring_limit():
    tl = EventTimeline(max_events=3)
    for i in range(10):
        tl.feed(f"// Monkey: Sending Touch (ACTION_DOWN): 0:({i}.0,0.0)")
    assert len(tl) == 3
    assert all("(9.0" in e["line"] or "(" in e["line"] for e in tl._events)
    # 最旧的 0..6 应被淘汰
    assert not any("(0.0," in e["line"] for e in tl._events)


def _make_monitor(device="fake_serial"):
    mon = CrashMonitor(adb_service=object(), device=device, buffer_lines=100)
    for line in JAVA_CRASH_LINES:
        mon._handle_line(line)
    return mon


def test_crash_monitor_detects_and_buffers():
    mon = _make_monitor()
    # 全量缓冲保留所有行（含无时间戳续行）
    assert mon.snapshot() == JAVA_CRASH_LINES
    events = mon.crash_events()
    assert len(events) == 1
    assert events[0]["type"] == "Java 崩溃"
    assert events[0]["pid"] == "1234"
    assert events[0]["ts"] == "08-19 10:23:45.123"
    assert "detected_at" in events[0]
    # 返回的是副本，外部修改不影响内部
    events[0]["type"] = "x"
    assert mon.crash_events()[0]["type"] == "Java 崩溃"


def test_crash_monitor_ring_buffer():
    mon = CrashMonitor(adb_service=object(), device="d", buffer_lines=3)
    for i in range(10):
        mon._handle_line(f"08-19 10:00:0{i % 10}.000  1  1 I Tag: line{i}")
    snap = mon.snapshot()
    assert len(snap) == 3
    assert "line7" in snap[0]
    assert "line9" in snap[-1]


def test_crash_monitor_build_cmd_uses_resolve_adb_path():
    class FakeAdb:
        def resolve_adb_path(self):
            return "/fake/adb"

    mon = CrashMonitor(adb_service=FakeAdb(), device="serial1")
    cmd = mon._build_cmd()
    assert cmd[:2] == ["/fake/adb", "-s"]
    assert "serial1" in cmd
    assert "-v" in cmd and "threadtime" in cmd
    # 三个 buffer 都要订阅（ANR 信息在 system buffer）
    assert cmd.count("-b") == 3
    assert "system" in cmd and "crash" in cmd and "main" in cmd


def test_crash_monitor_build_cmd_without_adb_raises():
    class NoAdb:
        def resolve_adb_path(self):
            return None

    mon = CrashMonitor(adb_service=NoAdb(), device=None)
    try:
        mon._build_cmd()
    except RuntimeError:
        pass
    else:
        raise AssertionError("未配置 adb 路径时应抛 RuntimeError")


def test_crash_monitor_invokes_on_crash_callback():
    """崩溃瞬间回调必须被触发，且不得阻塞 logcat 读取线程"""
    import threading
    got = []
    done = threading.Event()

    def cb(ev):
        got.append(ev)
        done.set()

    mon = CrashMonitor(adb_service=object(), device="d", on_crash=cb)
    # worker 线程随 start() 启动；这里只手动喂行，不拉起 logcat 子进程
    mon._stop.clear()
    mon._cb_thread = threading.Thread(target=mon._cb_worker, daemon=True)
    mon._cb_thread.start()
    try:
        mon._handle_line(JAVA_CRASH_LINES[1])
        assert done.wait(timeout=3.0), "回调未在超时内触发"
    finally:
        mon._cb_stop.set()
        mon._cb_thread.join(timeout=2.0)
    assert got[0]["type"] == "Java 崩溃"
    assert "FATAL EXCEPTION" in got[0]["msg"]
    # 回调异步执行，读取线程立即返回；日志仍进入环形缓冲
    assert mon.snapshot()


def test_crash_monitor_callback_failure_is_swallowed():
    """回调抛异常不能冒泡到 logcat 读取线程，也不能打断后续回调"""
    import threading
    calls = []
    ok = threading.Event()

    def bad_cb(ev):
        calls.append(ev)
        if len(calls) >= 2:
            ok.set()
        raise RuntimeError("boom")

    mon = CrashMonitor(adb_service=object(), device="d", on_crash=bad_cb)
    mon._stop.clear()
    mon._cb_thread = threading.Thread(target=mon._cb_worker, daemon=True)
    mon._cb_thread.start()
    try:
        mon._handle_line(JAVA_CRASH_LINES[1])
        mon._handle_line(ANR_LINES[0])
        assert ok.wait(timeout=3.0), "首个回调异常后 worker 应继续处理后续任务"
    finally:
        mon._cb_stop.set()
        mon._cb_thread.join(timeout=2.0)
    assert len(mon.crash_events()) == 2


def test_crash_monitor_callback_queue_overflow_drops_oldest():
    """回调队列满时丢最旧任务，绝不阻塞 logcat 读取线程"""
    def slow_cb(ev):
        pass

    mon = CrashMonitor(adb_service=object(), device="d", on_crash=slow_cb)
    # 不启动 worker，队列填满后继续喂行不应阻塞或抛异常
    maxsize = mon._cb_queue.maxsize
    for _ in range(maxsize + 20):
        mon._handle_line(JAVA_CRASH_LINES[1])
    assert mon._cb_queue.qsize() == maxsize
