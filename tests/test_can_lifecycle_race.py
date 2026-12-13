"""CAN 生命周期竞态回归：轮询线程卡在驱动内时，关闭/补关闭/卸载都不得并发访问驱动

背景（实测复现的真实缺陷）：
close() 因 join 超时跳过 _close_hardware() 以避免与卡死线程并发，
但 open() 的 hw_dirty 补救路径直接调 _close_hardware()——把 close()
刚规避掉的竞态原样制造出来。ZLG/TOSUN 的驱动句柄被两个线程同时操作
时表现为 access violation（进程静默闪退，无 Python 栈）。
"""
import threading
import time

from app.core.services.base_can_service import BaseCanService
from app.core.services.can_models import CanDevice


class _FakeDriver:
    """记录驱动调用并追踪并发进入驱动层的线程数"""

    def __init__(self):
        self.open_evt = threading.Event()
        self.release = threading.Event()
        self.calls = []
        self.in_driver = 0
        self.max_in_driver = 0
        self.finalized = False
        self._mu = threading.Lock()

    def note(self, name, block=False):
        with self._mu:
            self.calls.append(name)
            self.in_driver += 1
            if self.in_driver > self.max_in_driver:
                self.max_in_driver = self.in_driver
        if block:
            self.open_evt.set()
            self.release.wait(10)
        with self._mu:
            self.in_driver -= 1

    def count(self, name):
        return self.calls.count(name)


class _Svc(BaseCanService):
    def __init__(self, drv):
        super().__init__()
        self.drv = drv

    def _load_driver(self):
        self.drv.note("load_driver")

    def _enumerate_devices(self):
        return []

    def _open_hardware(self, device, hw_channel, baudrate_kbps, config):
        self.drv.note("open_hardware")

    def _close_hardware(self):
        self.drv.note("close_hardware")

    def _finalize_driver(self):
        self.drv.note("finalize_driver")
        self.drv.finalized = True

    def _drain_rx(self):
        self.drv.note("drain_rx", block=True)
        return []

    def _transmit(self, can_id, data):
        return True


def _dev():
    return CanDevice(name="Fake", vendor="zlg", serial="",
                     device_type=1, hw_index=0)


def test_reopen_does_not_reclose_while_poll_thread_stuck(qt_app):
    """open() 补关闭前必须确认卡死线程已退出，否则并发访问驱动"""
    drv = _FakeDriver()
    svc = _Svc(drv)
    try:
        assert svc.open(_dev()) is True
        assert drv.open_evt.wait(3), "轮询线程应已进入驱动"

        svc.close()   # join 1.5s 超时 -> 跳过关闭 + 置 hw_dirty
        assert svc._hw_dirty is True
        assert drv.count("close_hardware") == 0, "close 超时不应关闭硬件"

        # 卡死线程仍在驱动内：此时重新 open 不得补关闭
        svc.open(_dev())
        print(f"\n[max_in_driver]={drv.max_in_driver} calls={drv.calls}")
        assert drv.max_in_driver == 1, (
            f"补关闭与残留轮询线程并发进入驱动: max={drv.max_in_driver}")
        assert drv.count("close_hardware") == 0, "不得在卡死线程存活时关硬件"
    finally:
        drv.release.set()
        time.sleep(0.2)
        svc.shutdown()


def test_reopen_recovers_after_stuck_thread_exits(qt_app):
    """卡死线程退出后，重新 open 应正常补关闭并可用"""
    drv = _FakeDriver()
    svc = _Svc(drv)
    try:
        assert svc.open(_dev()) is True
        assert drv.open_evt.wait(3)
        svc.close()
        assert svc._hw_dirty is True

        # 放行卡死线程，等它自然退出
        drv.release.set()
        for _ in range(50):
            if not (svc._stuck_poll_thread and svc._stuck_poll_thread.is_alive()):
                break
            time.sleep(0.05)
        assert not svc._stuck_poll_thread.is_alive(), "线程应已退出"

        drv.open_evt.clear()
        drv.release.clear()
        assert svc.open(_dev()) is True, "线程退出后应能恢复打开"
        assert drv.count("close_hardware") == 1, "恢复时应补关闭一次"
        assert svc._hw_dirty is False
        print(f"\n[recovered] calls={drv.calls}")
    finally:
        drv.release.set()
        time.sleep(0.2)
        svc.shutdown()


def test_shutdown_skips_finalize_when_worker_stuck(qt_app):
    """线程卡在驱动内时，shutdown 不得卸载驱动（否则跳进野指针）"""
    drv = _FakeDriver()
    svc = _Svc(drv)
    try:
        assert svc.open(_dev()) is True
        assert drv.open_evt.wait(3)

        svc.shutdown()   # 线程仍卡在 _drain_rx
        print(f"\n[shutdown stuck] finalized={drv.finalized} calls={drv.calls}")
        assert drv.finalized is False, "线程未退出时不得卸载驱动"
        assert drv.count("finalize_driver") == 0
    finally:
        drv.release.set()
        time.sleep(0.2)


def test_shutdown_finalizes_after_workers_exit(qt_app):
    """正常情况下 shutdown 只卸载驱动一次（幂等）"""
    drv = _FakeDriver()
    svc = _Svc(drv)
    try:
        assert svc.open(_dev()) is True
        drv.release.set()          # 放行轮询，使其在 close 时能及时退出
        time.sleep(0.1)
        svc.shutdown()
        svc.shutdown()             # 幂等
        print(f"\n[normal shutdown] finalized={drv.finalized} calls={drv.calls}")
        assert drv.count("finalize_driver") == 1, "驱动只应卸载一次"
    finally:
        drv.release.set()
