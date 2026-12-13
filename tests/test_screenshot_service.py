"""截图服务测试"""
import os
import time
from pathlib import Path

from PySide6.QtWidgets import QApplication

from app.core.services.adb_service import AdbService
from app.core.services.screenshot_service import ScreenshotService


def _wait_events(timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        QApplication.processEvents()
        time.sleep(0.02)


def test_get_target_dir_creates(tmp_config, tmp_path, qt_app, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    adb = AdbService(tmp_config)
    svc = ScreenshotService(adb, tmp_config)
    target = svc.get_target_dir()
    assert target.exists()
    assert target.is_dir()


def test_get_target_dir_exists_no_error(tmp_config, tmp_path, qt_app, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    adb = AdbService(tmp_config)
    svc = ScreenshotService(adb, tmp_config)
    target = svc.get_target_dir()
    target2 = svc.get_target_dir()
    assert target == target2


def test_get_target_dir_bad_config_falls_back(tmp_config, tmp_path, qt_app, monkeypatch):
    """配置目录不可创建时不得抛异常（该方法被 UI 槽直接调用），
    应静默回退到默认目录"""
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    # 配置指向"已存在的普通文件"，mkdir(parents=True) 会抛 NotADirectoryError
    blocked = tmp_path / "blocked_file"
    blocked.write_text("x", encoding="utf-8")
    tmp_config.set_screenshot_dir(str(blocked / "sub"))

    adb = AdbService(tmp_config)
    svc = ScreenshotService(adb, tmp_config)
    target = svc.get_target_dir()  # 不应抛异常

    assert target.is_dir()
    assert target == svc._default_dir(), "应回退到默认目录"


def test_capture_does_not_touch_adb_on_caller_thread(tmp_config, tmp_path, qt_app, monkeypatch):
    """capture() 在 UI 线程被调用，不得同步执行任何 adb 子进程。

    冷缓存下 is_available() 会试跑多次子进程（含 3×0.8s 重试），
    UI 线程同步执行会冻结界面数秒。校验必须在 worker 内。
    """
    import threading as _th

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    adb = AdbService(tmp_config)
    calls = []

    def _spy_is_available():
        calls.append(_th.current_thread().name)
        return False  # 返回不可用，让 worker 尽早结束

    monkeypatch.setattr(adb, "is_available", _spy_is_available)
    svc = ScreenshotService(adb, tmp_config)
    failed = []
    svc.failed.connect(lambda m: failed.append(m))

    caller = _th.current_thread().name
    svc.capture()
    _wait_events(2.0)
    assert calls, "校验应发生（在 worker 线程）"
    # 核心断言：adb 校验绝不在调用线程执行
    assert all(c != caller for c in calls), \
        f"adb 校验不得在调用线程执行: {calls} (caller={caller})"
    assert failed, "不可用时应 emit failed"


def test_capture_writes_file(tmp_config, mock_adb_results, tmp_path, qt_app, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    mock_adb_results["returncode"] = 0
    mock_adb_results["stdout"] = ""
    adb = AdbService(tmp_config)
    monkeypatch.setattr(adb, "is_available", lambda: True)
    monkeypatch.setattr(adb, "get_devices", lambda timeout=30: ["fake_serial"])
    from app.infrastructure.system import adb_executor
    from app.infrastructure.system.adb_executor import CompletedResult

    def fake_run(self, args, timeout=30, tag=None):
        # 按命令类型分发：pull 时把真实 PNG 写到目标路径，其余返回 rc=0
        if "pull" in args:
            # 找到 pull 的目标路径（最后一个参数）
            local_target = args[-1]
            # 生成真实非黑 PNG（黑图检测会做 PIL 像素级校验，伪造字节会走降级链失败）
            import random

            from PIL import Image
            rng = random.Random(42)
            img = Image.new("RGB", (64, 64))
            img.putdata([(rng.randint(30, 255), rng.randint(30, 255), rng.randint(30, 255)) for _ in range(64 * 64)])
            img.save(local_target, "PNG")
            return CompletedResult(returncode=0, stdout="", stderr="")
        # shell screencap：生成截图数据（PNG 模式）
        if "screencap" in args:
            return CompletedResult(returncode=0, stdout="", stderr="")
        return CompletedResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(adb_executor.AdbExecutor, "run", fake_run)
    monkeypatch.setattr(adb_executor.AdbExecutor, "find_adb", lambda self, c=None: "/fake/adb")
    svc = ScreenshotService(adb, tmp_config)
    # capture 现在异步，通过 captured 信号获取路径
    captured_paths = []
    svc.captured.connect(lambda p: captured_paths.append(p))
    svc.capture()
    _wait_events(2.0)
    assert len(captured_paths) == 1
    path = captured_paths[0]
    assert os.path.exists(path)
    # 验证是可被 PIL 打开的真实 PNG
    from PIL import Image
    img = Image.open(path)
    assert img.size == (64, 64)
