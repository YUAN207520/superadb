"""
logcat 崩溃日志解析器
从 adb logcat -d 输出中识别 Java 崩溃、ANR、Native crash，提取结构化条目
"""
import re
from dataclasses import dataclass


@dataclass
class CrashEntry:
    """一条崩溃/异常记录"""
    time: str = ""
    pid: str = ""
    ptype: str = ""      # "Java Crash" / "ANR" / "Native Crash"
    summary: str = ""
    stack: str = ""      # 完整堆栈块（供开发者定位代码行）


# Java 崩溃：通常是 "FATAL EXCEPTION" 起始块
# msg 用 .* 贪婪匹配 + 调用侧 rstrip：.*? 与 \s*$ 语义重叠（非贪婪逐位
# 前移都让 \s* 重扫空白段）会造成多项式回溯，恶意行长空白行可拖垮解析
# tag 后的 \s* 不可省：logcat 的 tag 字段定宽对齐，真机日志形如
# "E AndroidRuntime: ..."（多数情况下紧贴）也可能带对齐空格，
# 写死冒号会漏判
_JAVA_HEAD = re.compile(
    r'^(?P<time>\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+(?P<pid>\d+)\s+\d+\s+E\s+AndroidRuntime\s*:\s*(?P<msg>FATAL EXCEPTION:.*)$'
)

# ANR： "ANR in com.xxx" 或 "Not Responding"，tag 可能是 ActivityManager/system_server 等
# 真实 ANR 行通常带后缀（如 "ANR in com.xxx (com.xxx@123)"），msg 需容忍行尾额外内容
# PID 必选：logcat 用户态行均为 "time PID LEVEL TAG: msg" 格式；
# 若 PID 可选则无 PID 的内核态行（"time E libc: ..."）也会被 \s*\d*\s+ 误吃产生假 ANR
# tag 后的对齐空格同理不可省，见 _JAVA_HEAD 处说明
# tag 用 [^:]{1,80}? 而非 \S+?：实际 tag 可能含空格（如 "Activity Manager"），
# \S 会在首个空格处停住导致漏判。{1,80} 限定上界，且 [^:] 已能吃掉对齐
# 空格，不必再加 \s*（那样 `[^:]*\s*` 两段都能吃空格的歧义会引发回溯）
_ANR_HEAD = re.compile(
    r'^(?P<time>\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+(?P<pid>\d+)\s+\d+\s+[EW]\s+[^:]{1,80}?:\s*(?P<msg>ANR in .*|.*\bNot Responding\b.*)$'
)

# Native crash： "signal 11 (SIGSEGV)" 等，tag 为 libc/DEBUG/tombstoned
# 捕获 tag：libc 行运行在崩溃进程内（pid 即崩溃进程 pid，保留）；
# DEBUG/tombstoned 行由外部服务进程打印（pid 是服务自身而非崩溃进程，
# 需清空让 _scan_following 从 Process 行回填真实崩溃 pid）
# tag 与冒号之间必须允许空白：Android logcat 的 tag 字段是定宽对齐的，
# 真实输出形如 "F libc    : Fatal signal 11"，冒号前有一串空格。
# 原来写成 (?P<tag>...):\s* 只匹配紧贴冒号的形式，导致真机日志里
# 不带 "Fatal signal" 前缀的 native crash（"signal 11"）全部漏识别。
_NATIVE_HEAD = re.compile(
    r'^(?P<time>\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+(?P<pid>\d+)\s+\d+\s+[EF]\s+(?P<tag>libc|DEBUG|tombstoned)\s*:\s*(?P<msg>signal\s+\d+.*)$'
)
_NATIVE_HEAD2 = re.compile(
    r'^(?P<time>\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\.\d+)\s+\d+\s+(?P<pid>\d+)\s+[EF]\s+(?:libc|DEBUG)\s*:\s*(?P<msg>Fatal signal.*)$'
)

# 后续摘要行：取 "Process: com.xxx, PID: 1234"、"Reason:"、"Caused by:" 或 Java 异常类行
_PROC_LINE = re.compile(r'Process:\s*(?P<pkg>\S+),\s*PID:\s*(?P<pid>\d+)')
_REASON_LINE = re.compile(r'(?:Reason|Caused by):\s*(?P<reason>.+)')
# Java 堆栈首行异常类（java.lang.* / android.* / com.* 等异常），用于补充 Java Crash 摘要
_EXC_LINE = re.compile(r'AndroidRuntime:\s*(?P<exc>(?:java|android|com|dalvik)[\w.$]*Exception.*)')


def parse(log_text: str) -> list[CrashEntry]:
    """
    解析 logcat 文本，返回崩溃/异常条目列表
    识别三类：Java 崩溃(FATAL EXCEPTION)、ANR(ANR in / Not Responding)、Native crash(signal)
    """
    if not log_text:
        return []

    entries: list[CrashEntry] = []
    # 限制单行长度防止 ReDoS（设备端可能返回极长的无换行数据）。
    # 超长行同时保留头部与尾部：崩溃关键词既可能在行首（正则锚定 ^），
    # 也可能出现在行尾（如超长参数行末尾的 "Fatal signal"），只截头部会漏判
    MAX_LINE = 100000
    HEAD_KEEP = MAX_LINE - 1024
    lines = [(ln if len(ln) <= MAX_LINE
              else ln[:HEAD_KEEP] + " ..." + ln[-1000:])
             for ln in log_text.splitlines()]
    n = len(lines)

    i = 0
    while i < n:
        line = lines[i]
        matched = False

        m = None
        # 与 ANR 分支同款字符串预筛：_JAVA_HEAD 的 msg 部分是贪婪 .*，
        # 对「以合法时间戳开头但整行很长」的行会做全量扫描。绝大多数
        # 日志行不含这些关键字，先 in 判断可把正则调用次数降到极低。
        if "FATAL EXCEPTION" in line:
            m = _JAVA_HEAD.match(line)
        if m:
            entry = CrashEntry(
                time=m.group("time"),
                pid=m.group("pid"),
                ptype="Java Crash",
                summary=m.group("msg").rstrip(),
            )
            _scan_following(lines, i, entry)
            entries.append(entry)
            matched = True

        if not matched:
            if "signal " in line or "Fatal signal" in line:
                m = _NATIVE_HEAD.match(line) or _NATIVE_HEAD2.match(line)
            else:
                m = None
            if m:
                entry = CrashEntry(
                    time=m.group("time"),
                    pid=m.group("pid"),
                    ptype="Native Crash",
                    summary=m.group("msg").rstrip(),
                )
                # 头行 pid 语义按来源正则区分：
                # - _NATIVE_HEAD2（Fatal signal，第二列 pid）：libc/DEBUG 运行
                #   在崩溃进程内，pid 即崩溃进程 pid，保留
                # - _NATIVE_HEAD 的 DEBUG/tombstoned tag：由外部服务进程
                #   打印，pid 是服务自身——清空让 _scan_following 从
                #   "Process: ... PID: N" 回填真实崩溃 pid（与 Java/ANR
                #   语义一致，否则去重 key 会把同一次崩溃误判为不同条目）。
                #   libc tag 同样运行在崩溃进程内，pid 保留
                if m.re is _NATIVE_HEAD and m.groupdict().get("tag") != "libc":
                    entry.pid = ""
                _scan_following(lines, i, entry)
                entries.append(entry)
                matched = True

        if not matched:
            # 字符串预筛：ANR 正则含 .*?\bNot Responding\b.*?，对不含关键字的
            # 长行（100KB 截断上限）会 O(行长) 回溯；先用 in 预筛再 match，
            # 压测 200 行×99KB 场景 652ms → <5ms
            if "ANR in" in line or "Not Responding" in line:
                m = _ANR_HEAD.match(line)
                if m:
                    entry = CrashEntry(
                        time=m.group("time"),
                        pid=m.group("pid"),
                        ptype="ANR",
                        summary=m.group("msg").rstrip(),
                    )
                    _scan_following(lines, i, entry)
                    entries.append(entry)
                    matched = True

        i += 1

    return entries


def _scan_following(lines, start_idx, entry, max_look=80):
    """从匹配行向后扫描补充 Process/Reason/堆栈信息到 summary 和 stack
    max_look=80 行，覆盖典型 Java Crash 完整堆栈（30-60行）和 Native Crash backtrace"""
    end = min(len(lines), start_idx + 1 + max_look)
    stack_lines = []
    for j in range(start_idx + 1, end):
        ln = lines[j]
        # 字符串预筛（对照 parse() 的 ANR 预筛）：四个头正则对不含
        # 关键字的长行做全量匹配开销大，先 in 预筛再 match
        if ("FATAL EXCEPTION" in ln or "signal " in ln
                or "ANR in" in ln or "Not Responding" in ln):
            if (_JAVA_HEAD.match(ln) or _NATIVE_HEAD.match(ln) or
                    _NATIVE_HEAD2.match(ln) or _ANR_HEAD.match(ln)):
                break
        mp = _PROC_LINE.search(ln)
        if mp and not entry.pid:
            entry.pid = mp.group("pid")
        mr = _REASON_LINE.search(ln)
        if mr and len(entry.summary) < 2000:
            extra = mr.group("reason").strip()
            if extra and extra not in entry.summary:
                entry.summary = (entry.summary + " | " + extra) if entry.summary else extra
        # Java 异常类行补充到摘要（仅对 Java Crash）
        me = _EXC_LINE.search(ln)
        if me and entry.ptype == "Java Crash" and len(entry.summary) < 2000:
            extra = me.group("exc").strip()
            if extra and extra not in entry.summary:
                entry.summary = (entry.summary + " | " + extra) if entry.summary else extra
        # 收集堆栈行：含 "at "、栈帧、backtrace 等行，拼接为完整堆栈块
        stripped = ln.strip()
        if stripped and (
            stripped.startswith("at ") or
            stripped.startswith("Caused by:") or
            stripped.startswith("Process:") or
            "backtrace:" in stripped or
            stripped.startswith("#") or
            "ABI:" in stripped or
            "signal " in stripped
        ):
            stack_lines.append(stripped)
    # max_look 到界仍有堆栈行 → 标记截断（Caused by 链超 80 行的场景）
    if start_idx + 1 + max_look < len(lines) and stack_lines:
        stack_lines.append(f"... (扫描行数上限 {max_look} 行，堆栈可能不完整)")
    if stack_lines:
        # 堆栈总量上限（防超长 backtrace 撑爆单元格），到界加截断标记
        if len(stack_lines) > 500:
            entry.stack = "\n".join(stack_lines[:500]) + f"\n... (截断，共 {len(stack_lines)} 行)"
        else:
            entry.stack = "\n".join(stack_lines)


def parse_to_rows(log_text: str):
    """解析并返回可写表格的行（不含表头）：[时间, PID, 类型, 摘要, 完整堆栈]"""
    return [
        [e.time, e.pid, e.ptype, e.summary, e.stack]
        for e in parse(log_text)
    ]
