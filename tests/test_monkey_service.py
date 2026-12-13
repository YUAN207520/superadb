"""Monkey 测试服务测试"""
import time

from PySide6.QtWidgets import QApplication

from app.core.services.adb_service import AdbService
from app.core.services.monkey_service import MonkeyService
from app.infrastructure.system import adb_executor
from app.infrastructure.system.adb_executor import CompletedResult


def _wait_events(timeout=1.5):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.02)


def _make_adb(tmp_config, monkeypatch):
    adb = AdbService(tmp_config)
    monkeypatch.setattr(adb, "is_available", lambda: True)
    monkeypatch.setattr(adb, "get_devices", lambda timeout=30: ["fake_serial"])
    monkeypatch.setattr(adb_executor.AdbExecutor, "find_adb", lambda self, c=None: "/fake/adb")
    return adb


def test_fetch_packages_parses_output(tmp_config, qt_app, monkeypatch):
    adb = _make_adb(tmp_config, monkeypatch)
    def fake_run(self, args, timeout=30, tag=None):
        # pm list packages -s 查询系统包，build_command 保留 shell 后的 -s 参数
        # args = [adb, "-s", device, "shell", "pm", "list", "packages", "-s"] for system query
        # args = [adb, "-s", device, "shell", "pm", "list", "packages"] for all packages
        if args[-1] == "-s":
            return CompletedResult(0, "package:com.android.systemui\npackage:com.android.settings\n", "")
        return CompletedResult(0, "package:com.android.systemui\npackage:com.android.settings\npackage:com.example.app\n", "")
    monkeypatch.setattr(adb_executor.AdbExecutor, "run", fake_run)
    svc = MonkeyService(adb, tmp_config)
    pkgs = svc.fetch_packages()
    names = [p[0] for p in pkgs]
    assert "com.android.systemui" in names
    assert "com.example.app" in names
    # 去重：全集已含全部，不应有重复
    assert len(names) == len(set(names))
    types = {p[0]: p[1] for p in pkgs}
    assert types["com.android.systemui"] == "system"
    assert types["com.example.app"] == "third-party"


def test_start_runs_first_package(tmp_config, tmp_path, qt_app, monkeypatch):
    adb = _make_adb(tmp_config, monkeypatch)
    captured = []
    class FakePopen:
        def __init__(self):
            self._exited = False
        def poll(self):
            return None
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return 0
    fake = FakePopen()
    monkeypatch.setattr(adb_executor.AdbExecutor, "popen", lambda self, args, drain=True: (captured.append(args) or fake))
    monkeypatch.setattr(adb_executor.AdbExecutor, "run", lambda self, args, timeout=30, tag=None: CompletedResult(0, "", ""))

    svc = MonkeyService(adb, tmp_config)
    progress = []
    svc.progress.connect(lambda i, t, p: progress.append((i, t, p)))
    svc.start(["com.a", "com.b"], event_count=100, duration_minutes=1, export_dir=str(tmp_path))
    assert svc.is_running() is True
    # 首包启动在后台线程执行，需等待信号到达
    _wait_events(2.0)
    assert len(progress) == 1
    assert progress[0][0] == 1
    assert progress[0][2] == "com.a"
    # popen 收到 monkey -p com.a 100
    assert "com.a" in captured[0]
    svc.stop()


def test_on_tick_progresses_to_next_package(tmp_config, tmp_path, qt_app, monkeypatch):
    adb = _make_adb(tmp_config, monkeypatch)
    class FakePopen:
        def __init__(self):
            self._exited = True   # 已退出
        def poll(self):
            return 0
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return 0
    fake = FakePopen()
    monkeypatch.setattr(adb_executor.AdbExecutor, "popen", lambda self, args, drain=True: fake)
    monkeypatch.setattr(adb_executor.AdbExecutor, "run", lambda self, args, timeout=30: CompletedResult(0, "", ""))

    svc = MonkeyService(adb, tmp_config)
    progress = []
    svc.progress.connect(lambda i, t, p: progress.append((i, t, p)))
    svc.start(["com.a", "com.b"], event_count=50, duration_minutes=10, export_dir=str(tmp_path))
    # 首包在后台线程启动，先等待第一包 progress 信号
    _wait_events(2.0)
    svc._on_tick()  # 检测到第一包退出 → 推进第二包
    # 第二包启动在后台线程，需等待信号到达
    _wait_events(2.0)
    assert any(p[0] == 2 and p[2] == "com.b" for p in progress)
    svc.stop()


def test_stop_is_idempotent(tmp_config, tmp_path, qt_app, monkeypatch):
    adb = _make_adb(tmp_config, monkeypatch)
    class FakePopen:
        def poll(self): return None
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return 0
    monkeypatch.setattr(adb_executor.AdbExecutor, "popen", lambda self, args, drain=True: FakePopen())
    monkeypatch.setattr(adb_executor.AdbExecutor, "run", lambda self, args, timeout=30: CompletedResult(0, "", ""))

    svc = MonkeyService(adb, tmp_config)
    svc.start(["com.a"], event_count=10, duration_minutes=1, export_dir=str(tmp_path))
    svc.stop()
    svc.stop()  # 重复 stop 不报错
    assert svc.is_running() is False


def test_duration_timeout_finishes(tmp_config, tmp_path, qt_app, monkeypatch):
    adb = _make_adb(tmp_config, monkeypatch)
    class FakePopen:
        def poll(self): return None
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return 0
    monkeypatch.setattr(adb_executor.AdbExecutor, "popen", lambda self, args, drain=True: FakePopen())
    monkeypatch.setattr(adb_executor.AdbExecutor, "run", lambda self, args, timeout=30: CompletedResult(0, "", ""))

    svc = MonkeyService(adb, tmp_config)
    finished = []
    svc.finished.connect(lambda: finished.append(True))
    # duration_minutes=1 → 60 秒；直接把 elapsed 推到边界模拟
    svc.start(["com.a", "com.b"], event_count=10, duration_minutes=1, export_dir=str(tmp_path))
    # 计时基于 monotonic 差值：回拨起点模拟时间已过 60 秒
    svc._start_monotonic = time.monotonic() - 60
    svc._on_tick()  # 到时 → 收尾 finish
    assert len(finished) == 1
    assert svc.is_running() is False


def test_smart_mode_launches_driver(tmp_config, tmp_path, qt_app, monkeypatch):
    """smart 模式下应启动 SmartMonkeyDriver 而非 adb shell monkey"""
    from app.core.services.smart_monkey import SmartMonkeyDriver

    adb = _make_adb(tmp_config, monkeypatch)
    started = []
    orig_start = SmartMonkeyDriver.start

    def fake_start(self):
        started.append(self)
        orig_start(self)

    monkeypatch.setattr(SmartMonkeyDriver, "start", fake_start)
    monkeypatch.setattr(SmartMonkeyDriver, "_connect", lambda self: None)
    monkeypatch.setattr(SmartMonkeyDriver, "_window_size",
                        staticmethod(lambda dev: (1280, 720)))
    monkeypatch.setattr(adb_executor.AdbExecutor, "run",
                        lambda self, args, timeout=30, tag=None: CompletedResult(0, "", ""))

    popen_calls = []
    monkeypatch.setattr(adb_executor.AdbExecutor, "popen",
                        lambda self, args, drain=True: popen_calls.append(args))

    tmp_config.set_monkey_mode("smart")
    svc = MonkeyService(adb, tmp_config)
    progress = []
    svc.progress.connect(lambda i, t, p: progress.append((i, t, p)))
    svc.start(["com.a"], event_count=3, duration_minutes=10,
              export_dir=str(tmp_path))
    _wait_events(2.0)

    assert progress, "应已启动首个包"
    assert started, "smart 模式必须启动智能驱动"
    assert not popen_calls, "smart 模式不应调用 adb shell monkey"
    svc.stop()


def test_smart_mode_falls_back_to_classic(tmp_config, tmp_path, qt_app, monkeypatch):
    """智能驱动构造失败时应回退到经典 monkey，测试不中断"""
    from app.core.services import monkey_service as ms_mod

    adb = _make_adb(tmp_config, monkeypatch)

    def boom(*a, **kw):
        raise ImportError("uiautomator2 not available")

    monkeypatch.setattr(ms_mod, "SmartMonkeyDriver", boom)
    popen_calls = []

    class FakePopen:
        def poll(self):
            return None
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout=None): return 0

    fake = FakePopen()
    monkeypatch.setattr(adb_executor.AdbExecutor, "popen",
                        lambda self, args, drain=True: (
                            popen_calls.append(args) or fake))
    monkeypatch.setattr(adb_executor.AdbExecutor, "run",
                        lambda self, args, timeout=30: CompletedResult(0, "", ""))

    tmp_config.set_monkey_mode("smart")
    svc = MonkeyService(adb, tmp_config)
    progress = []
    svc.progress.connect(lambda i, t, p: progress.append((i, t, p)))
    svc.start(["com.a"], event_count=10, duration_minutes=10,
              export_dir=str(tmp_path))
    _wait_events(2.0)

    assert progress, "回退后仍应启动首个包"
    assert popen_calls, "回退路径必须调用 adb shell monkey"
    assert any("com.a" in str(c) for c in popen_calls)
    svc.stop()


def test_start_survives_unwritable_export_dir(tmp_config, tmp_path, qt_app,
                                              monkeypatch):
    """导出目录无法创建时 start() 不应失败，也不得留下睡眠守卫

    原实现 Path(...).mkdir() 裸调用：目录权限不足时抛异常，此时 _running
    已 True、_prevent_sleep 若已执行则永不恢复，系统一直不休眠。
    """
    from pathlib import Path as _Path

    adb = _make_adb(tmp_config, monkeypatch)
    fake = _FakeExitedPopen()
    monkeypatch.setattr(adb_executor.AdbExecutor, "popen",
                        lambda self, args, drain=True: fake)
    monkeypatch.setattr(adb_executor.AdbExecutor, "run",
                        lambda self, args, timeout=30, tag=None:
                        CompletedResult(0, "", ""))

    svc = MonkeyService(adb, tmp_config)
    sleep_calls = []
    monkeypatch.setattr(svc, "_prevent_sleep",
                        lambda: sleep_calls.append("prevent"))
    monkeypatch.setattr(svc, "_allow_sleep",
                        lambda: sleep_calls.append("allow"))

    def boom(*a, **kw):
        raise PermissionError("拒 access")

    monkeypatch.setattr(_Path, "mkdir", boom)

    ok = svc.start(["com.a"], event_count=10, duration_minutes=1,
                   export_dir=str(tmp_path / "locked"))
    print(f"\n[unwritable dir] start_ok={ok} sleep={sleep_calls}")
    assert ok is True, "目录不可写不应让启动直接失败"
    assert svc.is_running() is True
    assert sleep_calls == ["prevent"], "应正常进入测试（目录问题仅告警）"
    svc.stop()


class _FakeExitedPopen:
    """一个立刻退出的假 monkey 进程"""

    def __init__(self):
        self._exited = False

    def poll(self):
        return 0

    def terminate(self):
        pass

    def kill(self):
        pass

    def wait(self, timeout=None):
        return 0

    def communicate(self, timeout=None):
        return ("", "")
