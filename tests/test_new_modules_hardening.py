"""新增代码的回归测试：崩溃监控资源管理、CLI 编码与串口回收。

这些用例针对深度审查中发现的真实缺陷，防止回归：
1. _pump 必须能响应 stop（否则设备假死时线程滞留）
2. events 必须有上限（否则长时压测内存无界增长）
3. stop 必须让已入队的崩溃回调跑完（否则最后一次崩溃截图丢失）
4. Windows 上 adb 子进程必须不弹控制台窗口
5. CLI 输出必须容忍 GBK 无法表示的字符
6. CLI diag run 任何异常路径都必须关闭串口
"""
import io
import os
import threading
import time

import pytest

# ---------------------------------------------------------------- 崩溃监控

class _FakeAdb:
    def __init__(self, path="adb"):
        self._path = path

    def resolve_adb_path(self):
        return self._path


class _NonBlockingPipe:
    """模拟 Windows 管道：支持 setblocking，无数据时返回 b''"""

    def __init__(self):
        self.r, self.w = os.pipe()
        os.set_blocking(self.r, False)

    def setblocking(self, flag):
        os.set_blocking(self.r, flag)

    def read1(self, n):
        try:
            return os.read(self.r, n)
        except BlockingIOError:
            return b""

    def feed(self, data: bytes):
        os.write(self.w, data)

    def close(self):
        for fd in (self.r, self.w):
            try:
                os.close(fd)
            except OSError:
                pass


CRASH_LINE = ("01-01 10:00:00.000  1234  1234 E AndroidRuntime: "
              "FATAL EXCEPTION: main")


def test_pump_exits_promptly_on_stop(qt_app):
    """_pump 在流无数据时必须能及时响应 stop"""
    from app.core.services.crash_monitor import CrashMonitor

    mon = CrashMonitor(_FakeAdb(), None)
    stream = _NonBlockingPipe()
    stream.feed(b"01-01 10:00:00.000  1  1 E AndroidRuntime: x\n")
    t = threading.Thread(target=mon._pump, args=(stream,), daemon=True)
    t.start()
    time.sleep(0.12)
    assert mon.snapshot()

    t0 = time.monotonic()
    mon._stop.set()
    t.join(timeout=2)
    elapsed = time.monotonic() - t0
    stream.close()

    assert not t.is_alive(), "_pump 未响应 stop：设备假死时会滞留线程"
    assert elapsed < 0.5, f"退出过慢: {elapsed:.2f}s"


def test_events_capped_keeps_newest(qt_app):
    """崩溃事件超上限时截断最旧的，避免内存无界增长"""
    from app.core.services.crash_monitor import CrashMonitor

    mon = CrashMonitor(_FakeAdb(), None, buffer_lines=50)
    total = mon.MAX_EVENTS + 200
    for _ in range(total):
        mon._handle_line(CRASH_LINE)

    events = mon.crash_events()
    assert len(events) == mon.MAX_EVENTS, \
        f"未按上限截断: {len(events)} != {mon.MAX_EVENTS}"
    assert len(mon._lines) == 50, "日志缓冲应保持独立的上限"


def test_stop_drains_callback_queue(qt_app):
    """stop() 必须让已入队的崩溃回调执行完（最后一次截图不能丢）"""
    from app.core.services.crash_monitor import CrashMonitor

    done = []

    def on_crash(ev):
        time.sleep(0.02)
        done.append(ev)

    mon = CrashMonitor(_FakeAdb(), None, on_crash=on_crash)
    mon._cb_thread = threading.Thread(target=mon._cb_worker, daemon=True)
    mon._cb_thread.start()
    for i in range(5):
        mon._cb_queue.put_nowait({"type": "crash", "i": i})

    mon.stop(timeout=3.0)
    assert len(done) == 5, f"队列残留任务丢失: 仅执行 {len(done)}/5"


def test_run_once_sets_no_window_flag(qt_app, monkeypatch):
    """Windows 上 adb 子进程必须带 CREATE_NO_WINDOW（否则弹黑框）"""
    import subprocess as sp

    from app.core.services import crash_monitor as cm

    captured = {}

    class _FakeProc:
        stdout = io.BytesIO(b"")

        def terminate(self):
            pass

    monkeypatch.setattr(
        cm.subprocess, "Popen",
        lambda cmd, **kw: (captured.update(cmd=cmd, kwargs=kw), _FakeProc())[1])

    mon = cm.CrashMonitor(_FakeAdb(), None)
    mon._run_once()

    kw = captured["kwargs"]
    assert "creationflags" in kw, \
        "缺 creationflags：Windows 上每次重连都会弹一个控制台窗口"
    if cm.sys.platform == "win32":
        assert kw["creationflags"] == sp.CREATE_NO_WINDOW
    assert kw.get("stdin") is sp.DEVNULL, "logcat 不应继承 stdin"


# ---------------------------------------------------------------- overlay 路径

def test_apk_path_uses_meipass_when_frozen(monkeypatch):
    """打包后必须走 sys._MEIPASS，否则悬浮窗功能静默失效"""
    import sys

    from app.core.services import monkey_overlay as mo

    monkeypatch.setattr(sys, "_MEIPASS", r"C:\tmp\_MEI123", raising=False)
    p = mo.apk_path()
    assert str(p).startswith(r"C:\tmp\_MEI123"), p
    assert p.name == "monkey-overlay.apk"


def test_apk_packaged_in_build_datas():
    """overlay APK 必须出现在打包清单里（否则 exe 里根本没有这个文件）"""
    import importlib
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if root not in sys.path:
        sys.path.insert(0, root)
    BC = importlib.import_module("build_common")
    datas = BC.all_datas()
    matches = [d for d in datas if "monkey-overlay.apk" in d[0]]
    assert matches, "build_common 未包含 monkey-overlay.apk"
    assert matches[0][1] == "vendor"


def test_overlay_state_uses_tempdir(monkeypatch, tmp_path):
    """状态文件必须写到系统临时目录（打包后项目目录不可写）"""
    import tempfile

    from app.core.services.monkey_overlay import OverlayController

    captured = {}

    class _Adb:
        def resolve_adb_path(self):
            return "adb"

    ctrl = OverlayController(_Adb(), None)
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setattr(
        ctrl, "_push_file",
        lambda local, remote: captured.update(local=local) or True)

    ctrl._push_text('{"a":1}')
    assert captured, "应调用 _push_file"
    assert str(captured["local"]).startswith(str(tmp_path)), \
        f"未使用临时目录: {captured['local']}"


# ---------------------------------------------------------------- CLI

# ---------------------------------------------------------------- 智能 monkey 超时

def test_smart_loop_has_absolute_timeout():
    """智能模式必须有绝对超时：设备「偶尔失败偶尔成功」时 idle_rounds
    会被反复清零，仅靠连续失败计数无法终止空转。"""
    import inspect

    from app.core.services.smart_monkey import SmartMonkeyDriver

    src = inspect.getsource(SmartMonkeyDriver._loop)
    print(f"\n[absolute timeout] has budget: {'budget' in src}")
    assert "budget" in src, "_loop 缺绝对超时预算：设备半故障时会永久空转"
    assert "time.monotonic()" in src, "应用单调时钟计时"
    assert "仍未完成" in src, "缺超时错误信息"


def test_smart_loop_budget_scales_with_events():
    """预算必须随事件数与 throttle 增长，不能是固定死值"""
    import inspect

    from app.core.services.smart_monkey import SmartMonkeyDriver

    src = inspect.getsource(SmartMonkeyDriver._loop)
    assert "_max_events" in src, "预算应参考目标事件数"
    assert "_throttle" in src, "预算应参考 throttle 间隔"

def _run_cli_raw(args, timeout=60):
    import subprocess
    import sys
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env = os.environ.copy()
    env.pop("PYTHONIOENCODING", None)
    # 强制子进程按 GBK 解释 stdio（等同中文 Windows 控制台 cp936）。
    # 不设这个环境变量时，宿主区域决定默认编码：CI 的 en-US runner
    # 会是 UTF-8/ascii，中文原样输出，测试就失去「GBK 无法编码」这个前提。
    env["PYTHONIOENCODING"] = "gbk"
    return subprocess.run(
        [sys.executable, "-m", "app.cli"] + args,
        cwd=root, capture_output=True, timeout=timeout, env=env)


def test_cli_tolerates_unencodable_chars():
    """GBK 控制台下含 emoji 的路径不得抛 UnicodeEncodeError"""
    r = _run_cli_raw(["diag", "list", "--cases", "测试\U0001F600.xlsx"])
    assert b"UnicodeEncodeError" not in r.stderr
    assert r.returncode != 0
    err = r.stderr.decode("gbk", errors="replace")
    assert "不存在" in err


def test_cli_chinese_output_intact():
    """正常中文输出不受编码防护影响"""
    r = _run_cli_raw(["diag", "list", "--cases", "no_such.xlsx"])
    err = r.stderr.decode("gbk", errors="replace")
    assert "用例文件不存在" in err
    assert "\ufffd" not in err


def test_diag_run_closes_serial_on_exception(monkeypatch, qt_app):
    """diag run 任何异常路径都必须关闭串口（否则句柄泄漏）"""
    import argparse

    from app.cli.commands import diag as diag_mod

    closed = []

    class _Serial:
        def open(self, port, baudrate=115200):
            return True

        def close(self):
            closed.append(True)

    class _Sig:
        def connect(self, slot):
            pass

    class _Svc:
        case_finished = _Sig()
        error = _Sig()
        finished = _Sig()
        stopped = _Sig()

        def __init__(self, serial):
            pass

        def set_protocol(self, p):
            pass

        def run(self, cases):
            raise RuntimeError("模拟执行异常")

    import app.core.services.diag_test_service as dts
    import app.core.services.serial_service as ss
    monkeypatch.setattr(ss, "SerialService", _Serial)
    monkeypatch.setattr(dts, "DiagTestService", _Svc)
    # 跳过用例文件解析，直接给一个可遍历的 case 对象
    monkeypatch.setattr(
        diag_mod, "_filter",
        lambda cases, group, limit: cases)
    monkeypatch.setattr(
        diag_mod, "_load_cases", lambda path: _make_cases())

    args = argparse.Namespace(
        port="COM_TEST", baudrate=115200, protocol="uds",
        group=None, limit=0, dry_run=False, out=None,
        cases="x.xlsx")

    with pytest.raises(RuntimeError):
        diag_mod._run(args)
    assert closed, "异常路径未关闭串口"


def _make_cases():
    class _Case:
        id = "c1"
        group = "g"
        name = "n"
        request = "10 03"
        expect = "50 03"
        timeout = 2.0

    return [_Case()]
