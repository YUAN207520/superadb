"""录屏服务测试"""
import time

from app.core.services.adb_service import AdbService
from app.core.services.record_service import RecordService
from app.infrastructure.system import adb_executor


def _wait_events(timeout=2.0):
    """固定时长泵 Qt 事件（用于「让后台线程推进一点」而非等待明确条件）。"""
    from tests.wait_utils import _pump_events
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        _pump_events()
        time.sleep(0.01)


def _wait_until(pred, timeout=10.0, interval=0.05):
    """轮询等待（Qt 事件派发由 wait_utils 负责）。录屏启动涉及真实进程拉起，
    窗口放宽到 10s。"""
    from tests.wait_utils import wait_until
    return wait_until(pred, timeout=timeout, interval=interval)


def test_start_sets_recording(tmp_config, mock_adb_results, qt_app, monkeypatch):
    adb = AdbService(tmp_config)
    monkeypatch.setattr(adb_executor.AdbExecutor, "find_adb", lambda self, c=None: "/fake/adb")
    monkeypatch.setattr(adb, "is_available", lambda: True)
    monkeypatch.setattr(adb, "get_devices", lambda timeout=30: ["fake_serial"])
    svc = RecordService(adb, tmp_config)
    assert not svc.is_recording()
    svc.start()  # 异步启动（恒返回 None），结果经 started/failed 信号
    # 等 worker 完成 Popen 赋值 _process
    assert _wait_until(svc.is_recording), "start worker 未在限时内启动录屏"
    svc.stop()
    _wait_events(0.5)
    assert not svc.is_recording()
    # 等待 stop 的后台 pull 线程结束，防其泄漏到后续测试
    # （泄漏线程会调用后续测试新 patch 的 AdbExecutor.run，污染参数捕获）
    svc.wait_pull(timeout=10.0)
    assert svc._pull_thread is None or not svc._pull_thread.is_alive()


def test_stop_pulls_and_saves(tmp_config, mock_adb_results, tmp_path, qt_app, monkeypatch):
    """stop() 重构后 SIGINT+pull 在后台线程执行、stop 立即返回。
    适配新行为：捕获 pull 命令参数、等待后台线程完成、断言保存路径。"""
    adb = AdbService(tmp_config)
    monkeypatch.setattr(adb, "is_available", lambda: True)
    monkeypatch.setattr(adb, "get_devices", lambda timeout=30: ["fake_serial"])
    monkeypatch.setattr(adb_executor.AdbExecutor, "find_adb", lambda self, c=None: "/fake/adb")

    # 录屏目录指向 tmp_path，防写入用户目录
    tmp_config.set_record_dir(str(tmp_path))

    # 捕获 AdbExecutor.run 的参数（pull / kill / pgrep / rm 都走 run）
    pull_args = []
    from app.infrastructure.system.adb_executor import CompletedResult

    def fake_run(self, args, timeout=30, tag=None):
        pull_args.append(args)
        if "pull" in args:
            # pull 成功时需在本地落一个 >100 字节的文件（size 校验）
            local_target = args[-1]
            with open(local_target, "wb") as f:
                f.write(b"\x00" * 1024)
        return CompletedResult(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(adb_executor.AdbExecutor, "run", fake_run)

    svc = RecordService(adb, tmp_config)
    saved_signals = []
    svc.saved.connect(lambda p: saved_signals.append(p))
    svc.start()  # 异步启动（恒返回 None）
    assert _wait_until(svc.is_recording), "start worker 未在限时内启动录屏"

    saved = svc.stop()
    assert saved is None  # stop 立即返回，pull 在后台线程

    # 等待后台线程完成（SIGINT → pull → save，最长 ~10s：含 2s moov 等待）
    t = svc._pull_thread
    assert t is not None
    t.join(timeout=15.0)
    assert not t.is_alive(), "stop 后台线程未在限时内完成"
    _wait_events(0.2)

    # 不再录制
    assert not svc.is_recording()
    # pull 命令携带本次会话的远端路径
    pulls = [a for a in pull_args if "pull" in a]
    assert len(pulls) == 1, f"应恰好 1 次 pull，实际 {len(pulls)}"
    # full args = [adb_path, "pull", remote, local] → 远端路径在下标 2
    assert pulls[0][2].startswith("/sdcard/super_adb_record_"), \
        f"pull 远端路径异常: {pulls[0]}"
    # 保存路径在配置的 tmp 目录内，且通过 saved 信号上报
    assert len(saved_signals) == 1
    local = saved_signals[0]
    assert str(tmp_path).replace("\\", "/") in local.replace("\\", "/"), \
        f"保存路径不在 tmp 目录: {local}"
    import os
    assert os.path.exists(local) and os.path.getsize(local) >= 100


def test_on_tick_auto_stops_when_process_exits(tmp_config, mock_adb_results, qt_app, monkeypatch):
    """录屏进程自行退出（到达时间限制）时，_on_tick 应自动触发 stop 收尾"""
    adb = AdbService(tmp_config)
    monkeypatch.setattr(adb, "is_available", lambda: True)
    monkeypatch.setattr(adb, "get_devices", lambda timeout=30: ["fake_serial"])
    monkeypatch.setattr(adb_executor.AdbExecutor, "find_adb", lambda self, c=None: "/fake/adb")

    # 用可控制 poll 返回的 FakePopen 替换 mock_adb_results 的固定 popen
    class FakePopen:
        stdout = None
        stderr = None

        def __init__(self):
            self._exited = False
        def poll(self):
            return 0 if self._exited else None
        def terminate(self):
            pass
        def kill(self):
            pass
        def wait(self, timeout=None):
            return 0

    fake_proc = FakePopen()
    monkeypatch.setattr(adb_executor.AdbExecutor, "popen", lambda self, args, drain=True: fake_proc)

    # auto-stop 收尾也会走 run（pgrep/kill/pull），全部返回成功
    from app.infrastructure.system.adb_executor import CompletedResult
    monkeypatch.setattr(adb_executor.AdbExecutor, "run",
                        lambda self, args, timeout=30, tag=None: CompletedResult(0, "", ""))

    svc = RecordService(adb, tmp_config)
    svc.start()  # 异步启动（恒返回 None）
    assert _wait_until(svc.is_recording), "start worker 未在限时内启动录屏"
    assert svc.is_recording()
    # 模拟设备端 screenrecord 到达时间限制自行退出
    fake_proc._exited = True
    svc._on_tick()  # 应自动调用 stop
    assert not svc.is_recording()
    # 等待自动收尾的后台线程结束，防泄漏到后续测试
    t = svc._pull_thread
    if t is not None:
        t.join(timeout=10.0)
