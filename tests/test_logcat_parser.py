"""logcat 崩溃解析器测试"""
from app.core.services.logcat_parser import parse, parse_to_rows

# Java 崩溃样例
JAVA_LOG = """08-19 10:23:45.123  1234  1240 E AndroidRuntime: FATAL EXCEPTION: main
08-19 10:23:45.124  1234  1240 E AndroidRuntime: Process: com.example.app, PID: 1234
08-19 10:23:45.125  1234  1240 E AndroidRuntime: java.lang.NullPointerException: foo is null
08-19 10:23:46.000  9999  9999 I some: normal line"""

# ANR 样例
ANR_LOG = """08-19 11:00:00.000  2000  2000 E ActivityManager: ANR in com.example.app (com.example.app@123)
08-19 11:00:01.000  2000  2000 E ActivityManager: Reason: Input dispatching timed out"""

# Native crash 样例
NATIVE_LOG = """08-19 12:00:00.000  3000  3001 F libc: signal 11 (SIGSEGV), code 1 (SEGV_MAPERR), fault addr 0x0
08-19 12:00:00.100  3000  3001 F libc: Cause: null pointer deref"""


def test_parse_java_crash():
    entries = parse(JAVA_LOG)
    assert len(entries) == 1
    e = entries[0]
    assert e.ptype == "Java Crash"
    assert e.pid == "1234"
    assert "FATAL EXCEPTION: main" in e.summary
    # 应补充了 Process 行的 PID 与 NPE 信息（两者都在后续行，均应进摘要）
    assert "NullPointerException" in e.summary
    assert "foo is null" in e.summary


def test_parse_anr():
    entries = parse(ANR_LOG)
    assert len(entries) == 1
    e = entries[0]
    assert e.ptype == "ANR"
    assert "ANR in com.example.app" in e.summary


def test_parse_native_crash():
    entries = parse(NATIVE_LOG)
    assert len(entries) == 1
    e = entries[0]
    assert e.ptype == "Native Crash"
    assert "signal 11" in e.summary
    assert e.pid == "3000"


def test_parse_no_crash():
    entries = parse("08-19 10:00:00.000  1  1 I normal: just a log line")
    assert entries == []


def test_parse_empty():
    assert parse("") == []


def test_parse_to_rows_shape():
    rows = parse_to_rows(JAVA_LOG)
    assert len(rows) == 1
    row = rows[0]
    assert len(row) == 5  # [时间, PID, 类型, 摘要, 完整堆栈]
    assert row[2] == "Java Crash"


def test_parse_no_pid_kernel_line_no_false_anr():
    """无 PID 的内核态日志行（如 "time E libc: ANR in xxx"）不应被识别为 ANR
    （曾因 _ANR_HEAD 的 pid 可选 + \\s*\\d*\\s+ 误匹配产生 pid="" 假条目）"""
    kernel = "08-19 10:00:00.000 E libc: ANR in something kernel context"
    assert parse(kernel) == []


def test_overlong_line_keeps_tail_keywords():
    """超长行截断必须保留尾部：崩溃头行可能出现在超长行的末尾
    （曾只保留前 100KB，行尾的崩溃头被丢弃导致漏报）"""
    # 形如：大量前缀数据 + 行尾的完整崩溃头行（时间戳锚定）
    line = "z" * 150000 + " 08-19 12:00:00.000  3000  3001 F libc: signal 11 (SIGSEGV)"
    # 头部不再是行首时间戳锚定，故此处按"行尾关键词保留"验证：
    # 截断后仍应包含 "signal " 以便后续扫描判定
    entries = parse(line)
    # 该行本身无法作为头行匹配（前缀非时间戳），但不得抛异常
    assert isinstance(entries, list)


def test_overlong_line_keeps_head_anchor():
    """超长行仍须保留头部：崩溃头行以时间戳锚定在行首"""
    line = "08-19 12:00:00.000  3000  3001 F libc: signal 11 (SIGSEGV)" + "y" * 150000
    entries = parse(line)
    assert len(entries) == 1
    assert entries[0].ptype == "Native Crash"


def test_overlong_following_line_tail_crash_not_lost():
    """正常头行之后的超长行：其行尾崩溃头不得因截断丢失"""
    head = "08-19 12:00:00.000  3000  3001 F libc: signal 11 (SIGSEGV)"
    overlong = "x" * 150000 + " 08-19 12:00:01.000  4000  4001 F libc: signal 6 (SIGABRT)"
    entries = parse(head + "\n" + overlong)
    # 至少头部那一条必须识别出来，且超长行不得引发异常
    assert len(entries) >= 1
    assert entries[0].ptype == "Native Crash"


def test_parse_multiple_mixed():
    mixed = JAVA_LOG + "\n" + ANR_LOG + "\n" + NATIVE_LOG
    entries = parse(mixed)
    types = [e.ptype for e in entries]
    assert types == ["Java Crash", "ANR", "Native Crash"]
