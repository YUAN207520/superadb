"""process_utils 单元测试"""
import subprocess
import sys
import time

from app.infrastructure.system import process_utils
from app.infrastructure.system.process_utils import (
    _kill_tree,
    terminate_and_wait,
)


def _spawn_sleeper(seconds: int = 30) -> subprocess.Popen:
    return subprocess.Popen(
        [sys.executable, "-c", f"import time; time.sleep({seconds})"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_none_proc_returns_true():
    assert terminate_and_wait(None) is True


def test_already_exited_proc_returns_true():
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait(timeout=10)
    assert terminate_and_wait(proc) is True


def test_terminates_running_process():
    proc = _spawn_sleeper()
    try:
        assert proc.poll() is None
        assert terminate_and_wait(proc, timeout=5) is True
        assert proc.poll() is not None
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_escalates_to_kill_when_terminate_ignored():
    """模拟 terminate 被忽略（超时）时走 kill 兜底"""

    class StubbornProc:
        """terminate 后进程仍存活，仅 kill 生效"""

        pid = 999999

        def __init__(self):
            self.killed = False

        def poll(self):
            return None

        def terminate(self):
            pass  # 模拟被忽略

        def wait(self, timeout=None):
            time.sleep(min(timeout or 0, 0.05))
            if not self.killed:
                raise subprocess.TimeoutExpired(cmd="stub", timeout=timeout)
            return 0

        def kill(self):
            self.killed = True

    proc = StubbornProc()
    assert terminate_and_wait(proc, timeout=0.01, kill_timeout=1) is True
    assert proc.killed is True


def test_returns_false_when_both_terminate_and_kill_fail():
    class UnkillableProc:
        pid = 999998

        def poll(self):
            return None

        def terminate(self):
            raise OSError("denied")

        def kill(self):
            raise OSError("denied")

        def wait(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="stub", timeout=timeout)

    assert terminate_and_wait(UnkillableProc(), timeout=0.01) is False


def _make_stub_proc(pid: int = 4321):
    """最小 Popen 替身：记录 kill 是否被调用"""
    class StubProc:
        def __init__(self):
            self.pid = pid
            self.killed = False

        def kill(self):
            self.killed = True

    return StubProc()


def test_kill_tree_uses_taskkill_on_windows(monkeypatch):
    """Windows 下必须走 taskkill /T 递归终止整棵树

    只调用 proc.kill() 会留下 adb.exe 派生的子进程成为孤儿，
    继续占用设备端口（真实故障场景）。
    """
    recorded = {}

    class FakeTaskkill:
        returncode = 0

        def __init__(self, cmd, **kw):
            recorded["cmd"] = cmd

        def wait(self, timeout=None):
            return 0

        def kill(self):
            pass

    monkeypatch.setattr(process_utils.sys, "platform", "win32")
    monkeypatch.setattr(process_utils.subprocess, "Popen", FakeTaskkill)
    proc = _make_stub_proc(pid=4321)

    _kill_tree(proc)

    cmd = recorded["cmd"]
    assert cmd[:2] == ["taskkill", "/PID"]
    assert cmd[2] == "4321"
    assert "/T" in cmd and "/F" in cmd
    assert proc.killed is False     # taskkill 成功即不再调 kill


def test_kill_tree_falls_back_when_taskkill_fails(monkeypatch):
    """taskkill 返回非 0（进程已退出/无权限）时回退 proc.kill()"""

    class FakeTaskkill:
        returncode = 128

        def __init__(self, cmd, **kw):
            pass

        def wait(self, timeout=None):
            return 128

        def kill(self):
            pass

    monkeypatch.setattr(process_utils.sys, "platform", "win32")
    monkeypatch.setattr(process_utils.subprocess, "Popen", FakeTaskkill)
    proc = _make_stub_proc()

    _kill_tree(proc)

    assert proc.killed is True


def test_kill_tree_falls_back_when_taskkill_raises(monkeypatch):
    """taskkill 无法启动（如被安全软件拦截）时回退 proc.kill()"""

    def boom(cmd, **kw):
        raise OSError("blocked")

    monkeypatch.setattr(process_utils.sys, "platform", "win32")
    monkeypatch.setattr(process_utils.subprocess, "Popen", boom)
    proc = _make_stub_proc()

    _kill_tree(proc)

    assert proc.killed is True


def test_kill_tree_uses_plain_kill_on_posix(monkeypatch):
    """非 Windows 平台不做 taskkill 尝试，直接 kill"""

    def fail_popen(cmd, **kw):
        raise AssertionError("Posix 不应调用 taskkill")

    monkeypatch.setattr(process_utils.sys, "platform", "linux")
    monkeypatch.setattr(process_utils.subprocess, "Popen", fail_popen)
    proc = _make_stub_proc()

    _kill_tree(proc)

    assert proc.killed is True
