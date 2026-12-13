"""CLI 模式测试：等待器时序、参数解析、子命令行为。

这里不做真机测试（标记 hardware 的由 conftest 统一跳过），
重点覆盖三类内容：
1. wait_for 的时序正确性 —— 尤其是「信号先发、loop 后 exec」的陷阱，
   这是实测踩过的坑，必须回归。
2. 参数解析与退出码约定。
3. 子命令在 mock 服务下的输出与错误路径。
"""
from __future__ import annotations

import csv
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.cli import runtime
from app.cli.__main__ import build_parser, main
from app.infrastructure.system.adb_executor import CompletedResult

# ---------------------------------------------------------------- 等待器

def test_wait_for_receives_async_signal(qt_app):
    """工作线程 emit 的跨线程信号能被 wait_for 收到（核心机制）。

    注意：emit 必须发生在 wait_for 已 connect 之后。用一个启动事件
    让线程等到 connect 完成再发，否则跨线程排队信号会因无接收者丢失。
    """
    import threading

    from PySide6.QtCore import QObject, Signal

    class Src(QObject):
        done = Signal(str)

    src = Src()
    go = threading.Event()

    def worker():
        go.wait(5.0)
        src.done.emit("payload")

    th = threading.Thread(target=worker, daemon=True)
    th.start()
    from PySide6.QtCore import QTimer
    # 进入事件循环后（即 connect 已完成）再放行线程
    QTimer.singleShot(0, go.set)
    result = runtime.wait_for(src.done, timeout=5.0)
    assert result.completed is True
    assert result.timed_out is False
    assert result.payload == "payload"


def test_wait_for_times_out(qt_app):
    from PySide6.QtCore import QObject, Signal

    class Src(QObject):
        done = Signal()

    src = Src()  # 必须持有引用：临时对象被 GC 后信号源失效
    result = runtime.wait_for(src.done, timeout=0.15)
    assert result.completed is False
    assert result.timed_out is True


def test_wait_for_multiple_signals_first_wins(qt_app):
    from PySide6.QtCore import QObject, Signal

    class Src(QObject):
        ok = Signal(str)
        err = Signal(str)

    src = Src()
    payloads = []
    # 用 QTimer 在事件循环内发出 err，验证列表形式能命中任意一个
    from PySide6.QtCore import QTimer
    QTimer.singleShot(0, lambda: src.err.emit("boom"))
    result = runtime.wait_for([src.ok, src.err], timeout=5.0)
    assert result.completed
    assert result.payload == "boom"
    assert payloads == []


def test_wait_for_no_signal_before_exec_does_not_hang(qt_app):
    """回归：信号在 exec 之前同步发出时，靠超时兜底而不是永久阻塞。

    这正是实测踩过的坑。等待器本身无法避免「先发后等」，但只要给了
    timeout 就必须能退出；调用方（各子命令）用状态检查或 exported 等
    设计规避语义问题。
    """
    from PySide6.QtCore import QObject, Signal

    class Src(QObject):
        done = Signal()

    src = Src()
    src.done.emit()  # 先发
    result = runtime.wait_for(src.done, timeout=0.15)
    # 已经错过信号：超时返回，绝不挂死
    assert result.timed_out is True


def test_wait_for_requires_signal():
    with pytest.raises(ValueError):
        runtime.wait_for([], timeout=1.0)


def test_signal_buffer_catches_signal_emitted_before_wait(qt_app):
    """回归：信号在 wait() 之前由工作线程发出时必须被接住。

    这是实测发现的真实缺陷：Qt 排队信号按 emit 时刻的接收者集合投递，
    事后 connect 永远收不到。若服务在 start() 后立刻由后台线程 emit
    failed（设备离线等），旧实现会空等满超时（8 小时测试白等 8h20m），
    真实错误信息也丢失。SignalBuffer 在 start() 之前就 collect，故能
    在 wait() 时立即拿到结果。
    """
    import threading

    from PySide6.QtCore import QObject, Signal

    class Svc(QObject):
        exported = Signal(str)
        failed = Signal(str)

    svc = Svc()
    buf = runtime.SignalBuffer()
    buf.collect(svc.failed, svc.exported)

    # 模拟 _start_worker：后台线程立刻 emit（早于 wait）
    t = threading.Thread(target=lambda: svc.failed.emit("设备离线"))
    t.start()
    t.join()

    import time
    t0 = time.monotonic()
    result = buf.wait(timeout=2.0)
    elapsed = time.monotonic() - t0
    buf.release()

    assert result.completed is True
    assert result.payload == "设备离线"
    assert elapsed < 0.5, f"应立刻返回，实际等了 {elapsed:.2f}s"


def test_signal_buffer_times_out_and_release_isolates(qt_app):
    """无信号时超时返回；release 后迟到信号不再污染缓冲区。"""
    from PySide6.QtCore import QObject, Signal

    class Svc(QObject):
        done = Signal(str)

    svc = Svc()
    buf = runtime.SignalBuffer()
    buf.collect(svc.done)
    result = buf.wait(timeout=0.15)
    assert result.timed_out is True
    assert result.completed is False

    buf.release()
    svc.done.emit("迟到")
    assert buf.has_result() is False


def test_wait_for_disconnects_after_return(qt_app):
    """返回后回调必须断开，否则服务复用时会被上一次的迟到信号提前唤醒。"""
    from PySide6.QtCore import QObject, Signal

    class Src(QObject):
        done = Signal()

    src = Src()
    runtime.wait_for(src.done, timeout=0.1)  # 超时返回
    # 再等一次仍应超时（若上次连接残留，本次会被立即唤醒）
    src.done.emit()  # 这次发出但应无监听者触发 quit
    result = runtime.wait_for(src.done, timeout=0.15)
    assert result.timed_out is True


# ---------------------------------------------------------------- 参数解析

def test_parser_adb_subcommands():
    parser = build_parser()
    ns = parser.parse_args(["adb", "devices"])
    assert ns.command_name == "adb"
    assert ns.adb_op == "devices"
    assert ns.needs_qt is False


def test_parser_shell_collects_remainder():
    parser = build_parser()
    ns = parser.parse_args(["adb", "shell", "pm", "list", "packages"])
    assert ns.adb_op == "shell"
    assert ns.command == ["pm", "list", "packages"]


def test_parser_monkey_run_defaults():
    parser = build_parser()
    ns = parser.parse_args(["monkey", "run", "--packages", "com.a,com.b"])
    assert ns.monkey_op == "run"
    assert ns.packages == "com.a,com.b"
    assert ns.needs_qt is True
    assert ns.events is None and ns.duration is None


def test_parser_diag_run_requires_cases_and_port():
    parser = build_parser()
    with pytest.raises(SystemExit):
        parser.parse_args(["diag", "run"])
    ns = parser.parse_args(["diag", "run", "--cases", "x.xlsx", "--port", "COM3"])
    assert ns.diag_op == "run"
    assert ns.protocol == "uds"


def test_no_subcommand_prints_help(capsys):
    rc = main([])
    assert rc == 0
    assert "adb" in capsys.readouterr().out


# ---------------------------------------------------------------- adb 子命令

def _fake_services(monkeypatch, *, devices=None, run_result=None):
    adb = MagicMock()
    adb.is_available.return_value = True
    adb.get_devices.return_value = devices if devices is not None else ["DEV1"]
    adb.run_command.return_value = run_result or CompletedResult(
        returncode=0, stdout="ok\n", stderr="")
    monkeypatch.setattr(runtime, "make_services", lambda: (MagicMock(), adb))
    return adb


def test_adb_devices_lists(monkeypatch, capsys):
    _fake_services(monkeypatch, devices=["A1", "B2"])
    rc = main(["adb", "devices"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "A1" in out and "B2" in out


def test_adb_devices_none(monkeypatch, capsys):
    _fake_services(monkeypatch, devices=[])
    rc = main(["adb", "devices"])
    assert rc == 0
    assert "未检测到在线设备" in capsys.readouterr().out


def test_adb_shell_prepends_shell(monkeypatch, capsys):
    adb = _fake_services(monkeypatch)
    rc = main(["adb", "shell", "getprop", "ro.build.version.release"])
    assert rc == 0
    args, kwargs = adb.run_command.call_args
    # 关键：必须带 shell 前缀，否则 adb 会把它当成未知命令
    assert args[0] == "shell getprop ro.build.version.release"
    assert kwargs["device"] == "DEV1"


def test_adb_shell_nonzero_exit_code(monkeypatch):
    _fake_services(monkeypatch, run_result=CompletedResult(
        returncode=1, stdout="", stderr="error\n"))
    rc = main(["adb", "shell", "bad"])
    assert rc == 1


def test_adb_shell_no_command(monkeypatch):
    _fake_services(monkeypatch)
    rc = main(["adb", "shell"])
    assert rc == 2


def test_adb_multi_device_without_s_errors(monkeypatch, capsys):
    _fake_services(monkeypatch, devices=["A1", "B2"])
    # resolve_device 用 SystemExit 终止（print_and_exit），代表 CLI 退出码
    with pytest.raises(SystemExit) as exc:
        main(["adb", "shell", "echo", "x"])
    assert exc.value.code == 2
    assert "--device" in capsys.readouterr().err


def test_adb_explicit_device_not_online(monkeypatch, capsys):
    _fake_services(monkeypatch, devices=["A1"])
    with pytest.raises(SystemExit) as exc:
        main(["adb", "shell", "echo", "x", "--device", "ZZZ"])
    assert exc.value.code == 2
    assert "不在线" in capsys.readouterr().err


def test_adb_push_quotes_paths_with_spaces(monkeypatch):
    adb = _fake_services(monkeypatch)
    rc = main(["adb", "push", r"C:\my file.txt", "/sdcard/a.txt"])
    assert rc == 0
    cmd = adb.run_command.call_args[0][0]
    assert '"C:\\my file.txt"' in cmd
    assert cmd.startswith("push ")


# ---------------------------------------------------------------- monkey 子命令

def test_monkey_run_waits_for_exported(monkeypatch, capsys):
    """CLI 必须等 exported 而不是 finished（finished 早于报告写完）。"""
    from PySide6.QtCore import QObject, QTimer, Signal

    class FakeMonkey(QObject):
        finished = Signal()
        exported = Signal(str)
        stopped = Signal()
        failed = Signal(str)

        def __init__(self):
            super().__init__()
            self.started = None

        def get_default_export_dir(self):
            return "/tmp/reports"

        def fetch_packages(self):
            return [("com.a", "third-party")]

        def start(self, packages, event_count, duration_minutes,
                  export_dir=None, device=None):
            self.started = dict(packages=packages, event_count=event_count,
                                duration=duration_minutes, device=device)
            # 模拟真实顺序：先 finished，后 exported
            QTimer.singleShot(0, self.finished.emit)
            QTimer.singleShot(10, lambda: self.exported.emit("/tmp/reports/x.xlsx"))
            return True

        def stop(self):
            pass

    fake = FakeMonkey()
    config = MagicMock()
    config.get_monkey_events.return_value = 1000
    config.get_monkey_duration.return_value = 5
    adb = MagicMock()
    adb.get_devices.return_value = ["DEV1"]

    monkeypatch.setattr(runtime, "make_services", lambda: (config, adb))
    import app.core.services.monkey_service as ms_mod
    monkeypatch.setattr(ms_mod, "MonkeyService", lambda *a, **k: fake)

    rc = main(["monkey", "run", "--packages", "com.a", "--timeout", "30"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "/tmp/reports/x.xlsx" in out
    assert fake.started["packages"] == ["com.a"]
    assert fake.started["device"] == "DEV1"


def test_monkey_run_start_failure(monkeypatch, capsys):
    from PySide6.QtCore import QObject, Signal

    class FakeMonkey(QObject):
        finished = Signal()
        exported = Signal(str)
        stopped = Signal()
        failed = Signal(str)

        def get_default_export_dir(self):
            return "/tmp/r"

        def start(self, *a, **k):
            self.failed.emit("包名非法")
            return False

    fake = FakeMonkey()
    config = MagicMock()
    config.get_monkey_events.return_value = 100
    config.get_monkey_duration.return_value = 1
    adb = MagicMock()
    adb.get_devices.return_value = ["DEV1"]
    monkeypatch.setattr(runtime, "make_services", lambda: (config, adb))
    import app.core.services.monkey_service as ms_mod
    monkeypatch.setattr(ms_mod, "MonkeyService", lambda *a, **k: fake)

    rc = main(["monkey", "run", "--packages", "bad pkg"])
    assert rc == 2
    assert "包名非法" in capsys.readouterr().err


def test_monkey_all_excludes_system(monkeypatch):
    """--packages all 只选第三方应用。"""
    from app.cli.commands import monkey as monkey_cmd

    svc = MagicMock()
    svc.fetch_packages.return_value = [
        ("com.sys", "system"),
        ("com.user1", "third-party"),
        ("com.user2", "third-party"),
    ]
    pkgs = monkey_cmd._resolve_packages(svc, "all")
    assert pkgs == ["com.user1", "com.user2"]


def test_monkey_all_returns_empty_when_no_packages():
    from app.cli.commands import monkey as monkey_cmd
    svc = MagicMock()
    svc.fetch_packages.return_value = []
    assert monkey_cmd._resolve_packages(svc, "all") == []


# ---------------------------------------------------------------- diag 子命令

def test_diag_list_prints_cases(monkeypatch, capsys, tmp_path):
    import app.core.services.diag_importer as imp_mod
    from app.core.models.diag_case import DiagCase
    from app.core.services.diag_importer import ImportResult

    xlsx = tmp_path / "cases.xlsx"
    xlsx.write_bytes(b"PK\x03\x04fake")

    cases = [
        DiagCase(id="c1", group="Sessions", name="10 03",
                 request="10 03", expect="50 03"),
        DiagCase(id="c2", group="DTC", name="19 02",
                 request="19 02 FF", expect="59 02"),
    ]
    monkeypatch.setattr(imp_mod, "import_pts_excel_detailed",
                        lambda path: ImportResult(cases=cases, skipped=[]))

    rc = main(["diag", "list", "--cases", str(xlsx)])
    out = capsys.readouterr().out
    assert rc == 0
    assert "10 03" in out and "19 02" in out
    assert "共 2 条" in out


def test_diag_list_filters_group(monkeypatch, capsys, tmp_path):
    import app.core.services.diag_importer as imp_mod
    from app.core.models.diag_case import DiagCase
    from app.core.services.diag_importer import ImportResult

    xlsx = tmp_path / "cases.xlsx"
    xlsx.write_bytes(b"PK\x03\x04fake")
    cases = [
        DiagCase(id="c1", group="Sessions", name="a", request="10 03", expect="50 03"),
        DiagCase(id="c2", group="DTC", name="b", request="19 02", expect="59 02"),
    ]
    monkeypatch.setattr(imp_mod, "import_pts_excel_detailed",
                        lambda path: ImportResult(cases=cases, skipped=[]))

    rc = main(["diag", "list", "--cases", str(xlsx), "--group", "DTC"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "19 02" in out and "共 1 条" in out


def test_diag_run_dry_run_does_not_touch_serial(monkeypatch, capsys, tmp_path):
    import app.core.services.diag_importer as imp_mod
    from app.core.models.diag_case import DiagCase
    from app.core.services.diag_importer import ImportResult

    xlsx = tmp_path / "cases.xlsx"
    xlsx.write_bytes(b"PK\x03\x04fake")
    cases = [DiagCase(id="c1", group="G", name="a",
                      request="10 03", expect="50 03")]
    monkeypatch.setattr(imp_mod, "import_pts_excel_detailed",
                        lambda path: ImportResult(cases=cases, skipped=[]))

    # 若 dry-run 误连串口，SerialService 构造会失败（未 mock）
    rc = main(["diag", "run", "--cases", str(xlsx),
               "--port", "COM_NOPE", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert "dry-run" in out


def test_diag_run_collects_and_writes_csv(monkeypatch, capsys, tmp_path):
    from PySide6.QtCore import QObject, QTimer, Signal

    import app.core.services.diag_importer as imp_mod
    from app.core.models.diag_case import DiagCase
    from app.core.services.diag_importer import ImportResult

    xlsx = tmp_path / "cases.xlsx"
    xlsx.write_bytes(b"PK\x03\x04fake")
    cases = [
        DiagCase(id="c1", group="Sessions", name="10 03",
                 request="10 03", expect="50 03"),
        DiagCase(id="c2", group="DTC", name="19 02",
                 request="19 02 FF", expect="59 02"),
    ]
    monkeypatch.setattr(imp_mod, "import_pts_excel_detailed",
                        lambda path: ImportResult(cases=cases, skipped=[]))

    class FakeDiag(QObject):
        case_started = Signal(str)
        case_finished = Signal(str, bool, str)
        progress = Signal(int, int)
        finished = Signal()
        stopped = Signal()
        error = Signal(str)

        def set_protocol(self, p):
            self.protocol = p

        def run(self, cases):
            def fire():
                self.case_finished.emit("c1", True, "50 03")
                self.case_finished.emit("c2", False, "7F 19 11")
                self.finished.emit()
            QTimer.singleShot(0, fire)

        def stop(self):
            pass

    import app.core.services.diag_test_service as dts_mod
    import app.core.services.serial_service as ser_mod
    monkeypatch.setattr(dts_mod, "DiagTestService", lambda *a, **k: FakeDiag())
    fake_serial = MagicMock()
    fake_serial.open.return_value = True
    monkeypatch.setattr(ser_mod, "SerialService", lambda *a, **k: fake_serial)

    out_csv = tmp_path / "result.csv"
    rc = main(["diag", "run", "--cases", str(xlsx),
               "--port", "COM3", "--out", str(out_csv)])

    assert rc == 1  # c2 失败 → 非 0 退出码
    assert out_csv.is_file()
    rows = list(csv.DictReader(out_csv.open(encoding="utf-8-sig")))
    assert len(rows) == 2
    assert rows[0]["结果"] == "通过"
    assert rows[1]["结果"] == "失败"
    assert rows[0]["分组"] == "Sessions"
    fake_serial.close.assert_called()


def test_diag_run_serial_open_failure(monkeypatch, capsys, tmp_path):
    import app.core.services.diag_importer as imp_mod
    import app.core.services.diag_test_service as dts_mod
    import app.core.services.serial_service as ser_mod
    from app.core.models.diag_case import DiagCase
    from app.core.services.diag_importer import ImportResult

    xlsx = tmp_path / "cases.xlsx"
    xlsx.write_bytes(b"PK\x03\x04fake")
    monkeypatch.setattr(imp_mod, "import_pts_excel_detailed",
                        lambda path: ImportResult(cases=[DiagCase(
                            id="c1", group="G", name="a",
                            request="10 03", expect="50 03")], skipped=[]))

    fake_serial = MagicMock()
    fake_serial.open.return_value = False
    monkeypatch.setattr(ser_mod, "SerialService", lambda *a, **k: fake_serial)
    monkeypatch.setattr(dts_mod, "DiagTestService", lambda *a, **k: MagicMock())

    rc = main(["diag", "run", "--cases", str(xlsx), "--port", "COM9"])
    assert rc == 2
    assert "无法打开串口" in capsys.readouterr().err


# ---------------------------------------------------------------- 工具函数

def test_human_size():
    assert runtime.human_size(512) == "512B"
    assert runtime.human_size(2048) == "2.0KB"
    assert runtime.human_size(5 * 1024 * 1024) == "5.0MB"


def test_q_quotes_and_rejects_quotes():
    from app.cli.commands.adb import _q
    assert _q("/simple/path") == "/simple/path"
    assert _q(r"C:\my file") == '"C:\\my file"'
    with pytest.raises(SystemExit):
        _q('bad"path')


def test_default_out_name(tmp_path):
    from app.cli.commands.diag import _default_out
    src = tmp_path / "cases.xlsx"
    out = _default_out(str(src))
    assert out.parent == tmp_path
    assert out.name.startswith("cases_result_")
    assert out.suffix == ".csv"


def test_cli_does_not_import_presentation():
    """架构约束：CLI 不得依赖 GUI 层，否则 QApplication 会被间接拉起。"""
    import subprocess
    import sys
    code = (
        "import sys;"
        "import app.cli.__main__;"
        "from app.cli.commands import adb, monkey, diag;"
        "bad = [m for m in sys.modules if m.startswith('app.presentation')];"
        "print(','.join(bad))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        cwd=str(Path(__file__).resolve().parent.parent),
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "", f"CLI 间接导入了 GUI 层: {proc.stdout}"
