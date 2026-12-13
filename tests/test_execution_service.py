"""执行引擎测试：间隔、循环、停止"""
import time
from unittest.mock import MagicMock

from PySide6.QtWidgets import QApplication

from app.core.models.shortcut import Shortcut
from app.core.services.execution_service import ExecutionService
from app.infrastructure.system.adb_executor import CompletedResult
from tests.wait_utils import wait_until as _wait_until


def _make_mock_adb():
    m = MagicMock()
    m.is_available.return_value = True
    m.run_command.return_value = CompletedResult(returncode=0, stdout="OK", stderr="")
    return m


def test_single_command(qt_app):
    adb = _make_mock_adb()
    exec_svc = ExecutionService(adb)
    finished = MagicMock()
    exec_svc.finished.connect(finished)
    sc = Shortcut(name="t", commands=["adb devices"], interval=0, loop_count=1)
    exec_svc.execute_shortcut(sc)
    assert _wait_until(lambda: finished.called), "finished 未在限时内触发"
    # 单命令恰执行 1 次
    assert adb.run_command.call_count == 1


def test_multi_commands_interval(qt_app):
    adb = _make_mock_adb()
    exec_svc = ExecutionService(adb)
    finished = MagicMock()
    exec_svc.finished.connect(finished)
    sc = Shortcut(name="t", commands=["adb cmd1", "adb cmd2", "adb cmd3"], interval=0.05, loop_count=1)
    exec_svc.execute_shortcut(sc)
    assert _wait_until(lambda: finished.called), "finished 未在限时内触发"
    # 三条命令各执行 1 次，且按声明顺序执行
    assert adb.run_command.call_count == 3
    assert [c.args[0] for c in adb.run_command.call_args_list] == \
        ["adb cmd1", "adb cmd2", "adb cmd3"]


def test_loop_count(qt_app):
    adb = _make_mock_adb()
    exec_svc = ExecutionService(adb)
    finished = MagicMock()
    exec_svc.finished.connect(finished)
    sc = Shortcut(name="t", commands=["adb cmd"], interval=0, loop_count=3)
    exec_svc.execute_shortcut(sc)
    assert _wait_until(lambda: finished.called), "finished 未在限时内触发"
    # loop_count=3 → 序列整体重复 3 次，恰 3 次调用
    assert adb.run_command.call_count == 3


def test_stop(qt_app):
    exec_svc = ExecutionService(_make_mock_adb())
    stopped = MagicMock()
    exec_svc.stopped.connect(stopped)
    sc = Shortcut(name="t", commands=["adb c1", "adb c2", "adb c3"], interval=0.5, loop_count=5)
    exec_svc.execute_shortcut(sc)
    time.sleep(0.05)
    QApplication.processEvents()
    exec_svc.stop()
    assert _wait_until(lambda: stopped.called), "stopped 未在限时内触发"


def test_empty_commands_emits_error(qt_app):
    exec_svc = ExecutionService(_make_mock_adb())
    err = MagicMock()
    exec_svc.error.connect(err)
    sc = Shortcut(name="t", commands=[], interval=0, loop_count=1)
    exec_svc.execute_shortcut(sc)
    QApplication.processEvents()
    assert err.called


def test_stop_wait_blocks_until_thread_done(qt_app):
    """stop(wait=True) 返回后工作线程应已结束，is_running 为 False"""
    exec_svc = ExecutionService(_make_mock_adb())
    sc = Shortcut(name="t", commands=["adb c1", "adb c2", "adb c3"], interval=0.3, loop_count=5)
    exec_svc.execute_shortcut(sc)
    time.sleep(0.05)
    QApplication.processEvents()
    assert exec_svc.is_running() is True
    exec_svc.stop(wait=True, timeout=5.0)
    # stop(wait=True) 返回后线程应已退出
    assert exec_svc.is_running() is False


def test_reject_concurrent_execute(qt_app):
    """运行中再次 execute 应被拒绝并 emit error，不会启动第二个线程"""
    exec_svc = ExecutionService(_make_mock_adb())
    err = MagicMock()
    exec_svc.error.connect(err)
    sc = Shortcut(name="t", commands=["adb c1", "adb c2"], interval=0.5, loop_count=5)
    exec_svc.execute_shortcut(sc)
    time.sleep(0.05)
    QApplication.processEvents()
    # 运行中再发起一次
    exec_svc.execute_shortcut(sc)
    QApplication.processEvents()
    assert err.called
    exec_svc.stop(wait=True, timeout=5.0)


def test_stop_sets_flag_inside_lock(qt_app):
    """stop() 必须在 _state_lock 内置位停止标志。

    若 set() 在锁外，迟到的 stop 可能夹在"读到 running=True"与 set()
    之间，被新一轮 execute_shortcut 的 clear() 覆盖后仍置位 → 误停新会话。
    """
    import threading as _th

    exec_svc = ExecutionService(_make_mock_adb())
    exec_svc._running = True
    exec_svc._stop_flag.clear()

    acquired = exec_svc._state_lock.acquire(timeout=0)
    assert acquired
    try:
        t = _th.Thread(target=exec_svc.stop, daemon=True)
        t.start()
        t.join(timeout=0.3)
        assert t.is_alive(), "stop() 应在锁外阻塞（说明 set 在锁内）"
        assert not exec_svc._stop_flag.is_set(), "锁未释放前不应置位"
        exec_svc._state_lock.release()
        acquired = False
        t.join(timeout=2.0)
        assert exec_svc._stop_flag.is_set(), "释放锁后应完成置位"
    finally:
        if acquired:
            exec_svc._state_lock.release()


def test_stop_noop_when_not_running(qt_app):
    """未运行时的 stop 不置位，避免误停紧随其后的新一轮"""
    exec_svc = ExecutionService(_make_mock_adb())
    exec_svc._running = False
    exec_svc._stop_flag.clear()
    exec_svc.stop()
    assert not exec_svc._stop_flag.is_set()
