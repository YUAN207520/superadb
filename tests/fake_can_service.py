"""测试用的最小 CAN 服务实现：只实现钩子，不含任何真实硬件

用途：让 ISO-TP / 锁 / 生命周期等通用逻辑可以在不碰 SDK 的前提下测试，
同时充当 ZlgCanService 的「形态参照」——如果某个通用逻辑必须依赖
TosunCanService 才能测，说明它没被正确地下沉到 BaseCanService。
"""

import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.services.base_can_service import BaseCanService
from app.core.services.can_models import CanDevice, IsoTpConfig


class FakeCanService(BaseCanService):
    """记录型假实现：所有硬件交互都变成内存里的可断言状态"""

    VENDOR = "fake"

    def __init__(self, parent=None, channel_count: int = 1):
        super().__init__(parent)
        self.channel_count = channel_count
        self.load_calls = 0
        self.enumerate_calls = 0
        self.open_calls: list[tuple[str, int, int]] = []
        self.close_calls = 0
        self.finalize_calls = 0
        self.tx_frames: list[tuple[int, bytes]] = []
        # 测试可预置：_drain_rx 依次弹出这些帧，弹空后返回 []
        self.rx_queue: list[tuple[int, bytes, bool]] = []
        # 测试可预置：_open_hardware 抛出此异常（模拟连接失败）
        self.open_exc: Exception | None = None
        # 测试可预置：_transmit_locked 失败
        self.tx_fail = False
        # 模拟 SDK 阻塞（生命周期锁隔离测试用）
        self.open_delay = 0.0
        self._rx_lock = threading.Lock()

    # ---- 钩子实现 ----

    def _load_driver(self) -> None:
        self.load_calls += 1

    def _enumerate_devices(self) -> list[CanDevice]:
        self.enumerate_calls += 1
        return [CanDevice(name=f"FAKE-{self.channel_count}CH", vendor=self.VENDOR,
                          serial="FAKE0001", device_type=1, hw_index=0,
                          extra={"channel_count": self.channel_count})]

    def _available_channels(self, device: CanDevice) -> int:
        return self.channel_count

    def _open_hardware(self, device: CanDevice, hw_channel: int,
                       baudrate_kbps: int, config: IsoTpConfig) -> None:
        if self.open_delay:
            import time as _t
            _t.sleep(self.open_delay)
        if self.open_exc is not None:
            raise self.open_exc
        self.open_calls.append((device.name, hw_channel, baudrate_kbps))

    def _close_hardware(self) -> None:
        self.close_calls += 1

    def _finalize_driver(self) -> None:
        self.finalize_calls += 1

    def _transmit_locked(self, can_id: int, frame: bytes) -> bool:
        if self.tx_fail:
            self._fail("fake 发送失败")
            return False
        self.tx_frames.append((can_id, bytes(frame)))
        return True

    def _drain_rx(self) -> list[tuple[int, bytes, bool]]:
        with self._rx_lock:
            frames = list(self.rx_queue)
            self.rx_queue.clear()
        return frames

    # ---- 测试辅助 ----

    def push_rx(self, can_id: int, data: bytes):
        """把一帧塞进接收队列，等 poll 线程取走"""
        with self._rx_lock:
            self.rx_queue.append((can_id, bytes(data), False))

    def tx_frames_for(self, can_id: int) -> list[bytes]:
        return [f for cid, f in self.tx_frames if cid == can_id]


def make_device(channel_count: int = 1) -> CanDevice:
    return CanDevice(name=f"FAKE-{channel_count}CH", vendor="fake",
                     serial="FAKE0001", device_type=1, hw_index=0,
                     extra={"channel_count": channel_count})


DEFAULT_CONFIG = IsoTpConfig(req_id=0x725, res_id=0x7A5)


def make_service(channel_count: int = 1) -> FakeCanService:
    """构造一个「已配置好 ID、剥离流控发送」的服务，供纯 ISO-TP 测试用

    剥离 _send_flow_control：首帧会触发回送 FC，纯逻辑测试不需要它，
    而且留着会往 tx_frames 里混入 0x30 帧干扰断言。
    """
    svc = FakeCanService(channel_count=channel_count)
    svc._config = IsoTpConfig(req_id=0x725, res_id=0x7A5)
    svc._send_flow_control = lambda: None
    return svc


def wait_until(predicate, timeout: float = 3.0, app=None) -> bool:
    """等待 predicate 为真，期间泵 Qt 事件循环。

    为什么必须泵事件：rx_bytes / connect_finished 等信号由工作线程发射，
    Qt 的 AutoConnection 此时是排队投递（queued），只有主线程处理事件
    才真正调用槽函数。纯 time.sleep 不泵事件会永远收不到——真机有
    QApplication 事件循环所以正常，测试里必须显式模拟。

    实现已统一到 tests/wait_utils.py；保留本包装以兼容既有调用方的
    app= 参数（wait_utils 自行查 QApplication.instance()）。
    """
    from tests.wait_utils import wait_until as _wu
    return _wu(predicate, timeout=timeout)
