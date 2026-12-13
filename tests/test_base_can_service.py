"""BaseCanService 厂商无关逻辑测试：ISO-TP、锁、生命周期

这些用例只用 FakeCanService（tests/fake_can_service.py），不碰任何 SDK。
任何新增厂商（ZLG 等）都自动继承这些行为的保障——如果某条用例必须依赖
具体厂商的类才能跑，说明该逻辑没有被下沉到基类。
"""

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.services.base_can_service import BaseCanService
from app.core.services.can_models import IsoTpConfig
from tests.fake_can_service import (
    DEFAULT_CONFIG,
    FakeCanService,
    make_device,
    make_service,
    wait_until,
)


class TestAbstractHooks:
    """基类必须拒绝直接实例化使用，钩子缺失要明确报错"""

    def test_base_hooks_raise(self):
        svc = BaseCanService()
        for name, args in [
            ("_load_driver", ()),
            ("_enumerate_devices", ()),
            ("_open_hardware", (make_device(), 0, 500, DEFAULT_CONFIG)),
            ("_close_hardware", ()),
            ("_transmit_locked", (0x725, b"\x00")),
            ("_drain_rx", ()),
        ]:
            try:
                getattr(svc, name)(*args)
            except NotImplementedError:
                continue
            raise AssertionError(f"{name} 应抛 NotImplementedError")

    def test_finalize_driver_default_is_noop(self):
        """默认空实现：驱动常驻策略下多数厂商无需重写"""
        BaseCanService()._finalize_driver()


class TestBusyMutex:
    """_busy 的检查-置位必须原子，否则并发 open/close 会撞车"""

    def test_acquire_once(self):
        svc = FakeCanService()
        assert svc.is_busy() is False
        assert svc._try_acquire_busy() is True
        assert svc.is_busy() is True
        # 第二次获取必须失败（这正是互斥的意义）
        assert svc._try_acquire_busy() is False
        svc._release_busy()
        assert svc.is_busy() is False
        # 释放后可以再次获取
        assert svc._try_acquire_busy() is True
        svc._release_busy()

    def test_concurrent_acquire_only_one_wins(self):
        """20 个线程同时抢，必须有且仅有 1 个成功"""
        svc = FakeCanService()
        results = []
        barrier = threading.Barrier(20)

        def worker():
            barrier.wait()
            results.append(svc._try_acquire_busy())

        threads = [threading.Thread(target=worker) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert sum(results) == 1, f"应只有 1 个成功，实际 {sum(results)}"
        assert svc.is_busy() is True
        svc._release_busy()

    def test_release_idempotent(self):
        svc = FakeCanService()
        svc._release_busy()
        svc._release_busy()
        assert svc.is_busy() is False


class TestUnknownPciResetsMultiFrame:
    """PCI 0x4~0xF 未定义；重组中途收到必须立即复位而非白等超时"""

    @staticmethod
    def _feed(svc, data: bytes):
        svc._on_raw_frame(0x7A5, data, is_tx=False)

    def test_unknown_pci_discards_pending_multiframe(self):
        svc = make_service()
        # 先起一个多帧重组：首帧声明 20 字节，已带 6 字节
        self._feed(svc, bytes([0x10, 20]) + b"\xAA" * 6)
        assert svc._multi_expect == 20
        # 收到未定义 PCI（0x4x）→ 必须立即复位
        self._feed(svc, bytes([0x40, 0x00, 0x00]))
        assert svc._multi_expect == 0
        assert len(svc._multi_buf) == 0

    def test_unknown_pci_without_pending_is_harmless(self):
        svc = make_service()
        self._feed(svc, bytes([0x40, 1, 2, 3]))
        assert svc._multi_expect == 0

    def test_sn_jump_still_discards(self):
        svc = make_service()
        self._feed(svc, bytes([0x10, 20]) + b"\xAA" * 6)
        # 期望 SN=1，给 5 → 跳变丢弃
        self._feed(svc, bytes([0x25]) + b"\xBB" * 7)
        assert svc._multi_expect == 0

    def test_flow_control_parsed(self):
        svc = make_service()
        svc._fc_event.clear()
        # CTS: BlockSize=8, STmin=0x0A (10ms)
        self._feed(svc, bytes([0x30, 0x08, 0x0A]))
        assert svc._fc_block_size == 8
        assert abs(svc._fc_stmin - 0.010) < 1e-9
        assert svc._fc_event.is_set()

    def test_flow_control_overflow(self):
        svc = make_service()
        svc._fc_block_size = 4
        self._feed(svc, bytes([0x32, 0x00, 0x00]))
        assert svc._fc_block_size == 0

    def test_flow_control_on_req_id_is_accepted(self):
        """ECU 的流控帧回在 req_id 上，必须被接收

        ISO 15765-2：FC 由接收方发给发送方，方向与数据帧相反。
        测试仪把 FF 发到 req_id，ECU 的 CTS 就回到 req_id。默认配置
        req_id=0x725 != res_id=0x7A5，若过滤只认 res_id，CTS 会被整条
        丢弃 → _fc_event 永不置位 → 长请求只能靠超时降级强发。
        """
        svc = make_service()
        svc._fc_event.clear()
        # 发到 req_id(0x725) 的 CTS：BlockSize=8, STmin=10ms
        svc._on_raw_frame(0x725, bytes([0x30, 0x08, 0x0A]), is_tx=False)
        assert svc._fc_event.is_set()
        assert svc._fc_block_size == 8
        assert abs(svc._fc_stmin - 0.010) < 1e-9

    def test_non_flow_control_on_req_id_is_ignored(self):
        """req_id 上非流控帧（噪声/回显）不得当作诊断响应交付"""
        svc = make_service()
        got = []
        svc.request_raw_bytes()
        svc.rx_bytes.connect(got.append)
        # 0x725 上的单帧（PCI=0x0）：不是 FC，必须被丢弃
        svc._on_raw_frame(0x725, bytes([0x03, 0x50, 0x03, 0x00]), is_tx=False)
        assert got == []

    def test_flow_control_stmin_microseconds(self):
        svc = make_service()
        self._feed(svc, bytes([0x30, 0x00, 0xF1]))
        assert abs(svc._fc_stmin - 0.0001) < 1e-9


class TestFlowControlSafety:
    """ECU 流控帧必须能阻止发送方继续灌帧"""

    def _svc(self):
        return make_service()

    def _feed(self, svc, data: bytes):
        svc._on_raw_frame(0x7A5, data, is_tx=False)

    def test_overflow_sets_abort_flag(self):
        svc = self._svc()
        self._feed(svc, bytes([0x32, 0x00, 0x00]))
        assert svc._fc_overflow is True
        assert svc._fc_event.is_set()

    def test_overflow_not_treated_as_normal_cts(self):
        """OVFLW 帧的 BlockSize 字段无意义，不能被当作「不限块」继续发"""
        svc = self._svc()
        self._feed(svc, bytes([0x32, 0x08, 0x00]))
        assert svc._fc_overflow is True
        assert svc._fc_block_size == 0

    def test_repeated_wait_eventually_aborts(self):
        svc = self._svc()
        for i in range(1, BaseCanService.MAX_FC_WAIT):
            self._feed(svc, bytes([0x31, 0x00, 0x00]))
            assert svc._fc_overflow is False, f"第 {i} 次 WAIT 不应中止"
            assert not svc._fc_event.is_set()
        # 达到上限的那一次必须置 overflow 并唤醒发送方
        self._feed(svc, bytes([0x31, 0x00, 0x00]))
        assert svc._fc_overflow is True
        assert svc._fc_event.is_set()

    def test_cts_resets_wait_count(self):
        svc = self._svc()
        self._feed(svc, bytes([0x31, 0x00, 0x00]))
        self._feed(svc, bytes([0x31, 0x00, 0x00]))
        assert svc._fc_wait_count == 2
        svc._fc_event.clear()
        self._feed(svc, bytes([0x30, 0x00, 0x00]))
        assert svc._fc_wait_count == 0
        assert svc._fc_overflow is False

    def test_reserved_stmin_clamped_to_max_millisecond(self):
        """STmin 保留值（0x80-0xF0/0xFA-0xFF）应按 0x7F 处理而非 0"""
        svc = self._svc()
        self._feed(svc, bytes([0x30, 0x00, 0x80]))
        assert abs(svc._fc_stmin - 0.127) < 1e-9
        self._feed(svc, bytes([0x30, 0x00, 0xFF]))
        assert abs(svc._fc_stmin - 0.127) < 1e-9

    def test_short_cts_does_not_keep_stale_values(self):
        svc = self._svc()
        svc._fc_block_size = 8
        svc._fc_stmin = 0.5
        self._feed(svc, bytes([0x30, 0x00]))
        assert svc._fc_block_size == 0
        assert svc._fc_stmin == 0.0


class TestReceiveAssembly:
    """完整接收路径：帧 -> ISO-TP 重组 -> rx_bytes"""

    def test_single_frame_emitted(self):
        svc = make_service()
        got = []
        svc.request_raw_bytes()
        svc.rx_bytes.connect(got.append)
        svc._on_raw_frame(0x7A5, bytes([0x03, 0x50, 0x03, 0x00]), False)
        assert got == [b"\x50\x03\x00"]

    def test_multiframe_reassembled(self):
        svc = make_service()
        got = []
        svc.request_raw_bytes()
        svc.rx_bytes.connect(got.append)
        # 首帧声明 12 字节，带 6 字节
        svc._on_raw_frame(0x7A5, bytes([0x10, 12]) + b"\x01" * 6, False)
        assert got == []
        # 连续帧 SN=1，带 6 字节 -> 凑满 12
        svc._on_raw_frame(0x7A5, bytes([0x21]) + b"\x02" * 6, False)
        assert got == [b"\x01" * 6 + b"\x02" * 6]

    def test_wrong_id_ignored(self):
        """非响应 ID 的帧不能当诊断响应（总线上的其他报文）"""
        svc = make_service()
        got = []
        svc.request_raw_bytes()
        svc.rx_bytes.connect(got.append)
        svc._on_raw_frame(0x123, bytes([0x03, 0x50, 0x03, 0x00]), False)
        assert got == []

    def test_tx_echo_ignored(self):
        """本机回显帧（is_tx）不得被当响应重组"""
        svc = make_service()
        got = []
        svc.request_raw_bytes()
        svc.rx_bytes.connect(got.append)
        svc._on_raw_frame(0x7A5, bytes([0x03, 0x50, 0x03, 0x00]), True)
        assert got == []

    def test_no_subscriber_no_emit(self):
        """无订阅方时不发射（省开销），但内部状态正常推进"""
        svc = make_service()
        svc._on_raw_frame(0x7A5, bytes([0x10, 12]) + b"\x01" * 6, False)
        assert svc._multi_expect == 12

    def test_multiframe_padding_ignored(self):
        """末帧 CF 的填充字节必须被忽略，有效响应仍要交付

        经典 CAN 的 DLC 表达不了真实长度，ECU 会把最后一帧填到 8 字节
        （本项目的 TOSUN 发送路径也强制填满 8 字节）。ISO 15765-2 规定
        接收方忽略超出声明长度的字节。
        """
        svc = make_service()
        got = []
        errors = []
        svc.request_raw_bytes()
        svc.rx_bytes.connect(got.append)
        svc.error.connect(errors.append)
        # 声明 9 字节：FF 带 6 字节，CF 带 7 字节（其中 4 字节是填充）
        svc._on_raw_frame(0x7A5, bytes([0x10, 9]) + b"\x01" * 6, False)
        svc._on_raw_frame(0x7A5, bytes([0x21, 0x02, 0x03, 0x04])
                          + b"\xAA" * 4, False)
        assert errors == []
        assert got == [b"\x01" * 6 + b"\x02\x03\x04"]

    def test_multiframe_incomplete_stays_pending(self):
        """实收不足声明长度：继续等后续帧，超时后整条丢弃"""
        svc = make_service()
        got = []
        svc.request_raw_bytes()
        svc.rx_bytes.connect(got.append)
        svc._on_raw_frame(0x7A5, bytes([0x10, 20]) + b"\x01" * 6, False)
        svc._on_raw_frame(0x7A5, bytes([0x21]) + b"\x02" * 7, False)
        # 13/20：仍在重组，不应交付
        assert got == []
        assert svc._multi_expect == 20
        # 把 deadline 拨到过去，模拟超时
        svc._multi_deadline = 0.0
        svc._check_multi_timeout()
        assert svc._multi_expect == 0, "超时后必须释放重组状态"
        assert got == []


class TestLifecycle:
    """连接/断开生命周期：基类状态机必须自洽"""

    def test_open_close_cycle(self):
        svc = FakeCanService()
        dev = make_device()
        assert svc.open(dev, 0, 500, DEFAULT_CONFIG) is True
        assert svc.is_open() is True
        assert svc.open_calls == [(dev.name, 0, 500)]
        assert svc._poll_thread is not None and svc._poll_thread.is_alive()
        svc.close()
        assert svc.is_open() is False
        assert svc.close_calls == 1
        assert svc._poll_thread is None, "close 后应清掉线程引用"

    def test_open_twice_refused(self):
        svc = FakeCanService()
        errors = []
        svc.error.connect(errors.append)
        assert svc.open(make_device(), 0, 500, DEFAULT_CONFIG) is True
        assert svc.open(make_device(), 0, 500, DEFAULT_CONFIG) is False
        assert errors and "已连接" in errors[0]
        svc.close()

    def test_open_failure_cleans_up(self):
        """_open_hardware 抛异常时必须清理硬件，不留半连接状态"""
        svc = FakeCanService()
        svc.open_exc = RuntimeError("硬件拒绝连接")
        errors = []
        svc.error.connect(errors.append)
        assert svc.open(make_device(), 0, 500, DEFAULT_CONFIG) is False
        assert svc.is_open() is False
        assert svc.close_calls == 1, "失败后必须调用 _close_hardware 清理"
        assert errors and "硬件拒绝连接" in errors[0]

    def test_close_idempotent(self):
        svc = FakeCanService()
        svc.close()
        svc.close()
        assert svc.is_open() is False

    def test_shutdown_calls_finalize_once(self):
        svc = FakeCanService()
        svc.open(make_device(), 0, 500, DEFAULT_CONFIG)
        svc.shutdown()
        assert svc.finalize_calls == 1
        assert svc.is_open() is False
        # shutdown 幂等：closeEvent 与 aboutToQuit 可能重复触发，
        # 驱动 finalize 必须只做一次（重复 FreeLibrary 有崩溃先例）
        svc.shutdown()
        assert svc.finalize_calls == 1, "重复 shutdown 不应再次 finalize"

    def test_description_and_response_id(self):
        svc = FakeCanService()
        assert svc.description() == ""      # 未连接
        svc.open(make_device(), 1, 250, IsoTpConfig(res_id=0x7A6))
        assert svc.response_id() == 0x7A6
        desc = svc.description()
        assert "CAN2" in desc and "250kbps" in desc
        svc.close()


class TestAsyncWrappers:
    """异步入口：结果必须通过信号回传，且互斥不重入"""

    def test_open_async_success(self, qt_app):
        svc = FakeCanService()
        results = []
        svc.connect_finished.connect(lambda ok, msg: results.append((ok, msg)))
        svc.open_async(make_device(), 0, 500, DEFAULT_CONFIG)
        assert wait_until(lambda: results, app=qt_app)
        assert results == [(True, "")]
        assert svc.is_open() is True
        svc.shutdown()

    def test_open_async_failure_reports_reason(self, qt_app):
        svc = FakeCanService()
        svc.open_exc = RuntimeError("端口被占用")
        results = []
        svc.connect_finished.connect(lambda ok, msg: results.append((ok, msg)))
        svc.open_async(make_device(), 0, 500, DEFAULT_CONFIG)
        assert wait_until(lambda: results, app=qt_app)
        assert results[0][0] is False
        assert "端口被占用" in results[0][1]

    def test_concurrent_async_refused_while_busy(self, qt_app):
        """上一操作未完成时再次发起，必须立刻拒绝而非并发放行"""
        svc = FakeCanService()
        svc.open_delay = 0.5
        results = []
        svc.connect_finished.connect(lambda ok, msg: results.append((ok, msg)))
        svc.open_async(make_device(), 0, 500, DEFAULT_CONFIG)
        time.sleep(0.05)          # 确保已进入 open 的阻塞段
        svc.open_async(make_device(), 0, 500, DEFAULT_CONFIG)
        # 拒绝是同步发射（同线程直连），无需泵事件
        assert (False, "上一次操作尚未完成") in results
        assert wait_until(lambda: len(results) >= 2, app=qt_app)
        assert results[-1][0] is True
        svc.shutdown()

    def test_close_async_emits_finished(self, qt_app):
        svc = FakeCanService()
        svc.open(make_device(), 0, 500, DEFAULT_CONFIG)
        done = []
        svc.disconnect_finished.connect(lambda: done.append(True))
        svc.close_async()
        assert wait_until(lambda: done, app=qt_app)
        assert svc.is_open() is False


class TestProbe:
    """探测：默认实现 / 连接时拒绝 / 异常兜底"""

    def test_default_probe_uses_channel_count(self):
        svc = FakeCanService(channel_count=2)
        expected = [True, True, False, False, False, False, False, False]
        assert svc.probe_can_channels(make_device(), 8) == expected

    def test_probe_zero_channels_all_false(self):
        svc = FakeCanService(channel_count=0)
        assert svc.probe_can_channels(make_device(), 4) == [False] * 4

    def test_probe_refused_while_connected(self):
        svc = FakeCanService()
        svc._open = True
        errors = []
        svc.error.connect(errors.append)
        out = svc.probe_can_channels(make_device(), 8)
        assert out == [False] * 8
        assert errors and "已连接" in errors[0]

    def test_probe_exception_returns_all_false(self):
        svc = FakeCanService()

        def boom(*a, **kw):
            raise RuntimeError("探测炸了")

        svc.probe_channels_sync = boom
        errors = []
        svc.error.connect(errors.append)
        assert svc.probe_can_channels(make_device(), 8) == [False] * 8
        assert errors and "探测炸了" in errors[0]


class TestTransmit:
    """发送：HEX 解析、长度校验、ISO-TP 切帧、锁串行"""

    def _connected(self):
        svc = FakeCanService()
        svc.open(make_device(), 0, 500, DEFAULT_CONFIG)
        return svc

    def test_send_single_frame(self):
        svc = self._connected()
        assert svc.send("1003") is True
        assert svc.tx_frames_for(0x725) == [bytes([0x02, 0x10, 0x03])]
        svc.shutdown()

    def test_send_rejects_bad_hex(self):
        svc = self._connected()
        errors = []
        svc.error.connect(errors.append)
        assert svc.send("10 0") is False       # 奇数长度
        assert errors and "格式非法" in errors[0]
        svc.shutdown()

    def test_send_rejects_empty(self):
        svc = self._connected()
        errors = []
        svc.error.connect(errors.append)
        assert svc.send("") is False
        assert errors and "为空" in errors[0]
        svc.shutdown()

    def test_send_when_closed(self):
        svc = FakeCanService()
        errors = []
        svc.error.connect(errors.append)
        assert svc.send("1003") is False
        assert errors and "未连接" in errors[0]

    def test_multiframe_splits_into_ff_and_cf(self):
        """20 字节负载 -> 首帧(6) + 2 个连续帧，且不带流控等待"""
        svc = self._connected()
        svc._fc_event.set()          # 模拟 ECU 已回 CTS
        payload = bytes(range(20))
        assert svc._send_isotp(payload) is True
        frames = svc.tx_frames_for(0x725)
        assert len(frames) == 3
        assert frames[0][:2] == bytes([0x10, 20])
        assert frames[1][0] == 0x21 and frames[2][0] == 0x22
        from app.core.services.can_models import ISOTP_MAX_LEN
        assert ISOTP_MAX_LEN >= 20
        svc.shutdown()

    def test_multiframe_aborts_on_overflow(self):
        """ECU 回 OVFLW 后必须中止，不能继续把 CF 刷上总线

        注意：不能预置 _fc_overflow=True —— _send_isotp 开头会清零
        （正确行为：上一次传输的残留状态不能污染新传输）。必须在
        发送线程等流控时由 ECU 侧回 OVFLW，这里用 poll 线程模拟。
        """
        svc = self._connected()
        import threading as _th

        def ecu_replies_overflow():
            # 等到首帧已发出、发送方进入 _fc_event.wait 后再回 OVFLW
            deadline = time.monotonic() + 2.0
            while not svc.tx_frames_for(0x725) and time.monotonic() < deadline:
                time.sleep(0.005)
            time.sleep(0.02)
            svc._on_raw_frame(0x7A5, bytes([0x32, 0x00, 0x00]), False)

        errors = []
        svc.error.connect(errors.append)
        _th.Thread(target=ecu_replies_overflow, daemon=True).start()
        assert svc._send_isotp(bytes(range(20))) is False
        # 只发了首帧，没有连续帧
        assert len(svc.tx_frames_for(0x725)) == 1
        assert errors and "拒绝接收" in errors[0]
        svc.shutdown()

    def test_transmit_failure_propagates(self):
        svc = self._connected()
        svc.tx_fail = True
        errors = []
        svc.error.connect(errors.append)
        assert svc.send("1003") is False
        assert errors and "fake 发送失败" in errors[0]
        svc.shutdown()


class TestLifecycleLockIsolation:
    """SDK 长阻塞操作不得持 _lock，否则 UI 线程的 is_open() 会冻结"""

    def test_is_open_not_blocked_by_open_in_progress(self):
        svc = FakeCanService()
        svc._config = DEFAULT_CONFIG
        svc.open_delay = 0.6         # 模拟驱动层 tsapp_connect 阻塞
        t = threading.Thread(target=svc.open,
                             args=(make_device(), 0, 500, DEFAULT_CONFIG),
                             daemon=True)
        t.start()
        time.sleep(0.15)             # 确保已进入阻塞段
        t0 = time.monotonic()
        assert svc.is_open() is False    # 必然为 False，但必须「立刻」返回
        elapsed = time.monotonic() - t0
        assert elapsed < 0.1, f"is_open() 被连接流程阻塞了 {elapsed:.2f}s"
        t.join(timeout=5.0)
        svc.shutdown()


class TestBusMonitor:
    """总线监视：原始帧不论 ID 都要上报，且区分收发

    bus_frame 由 _poll_loop 按轮批量 emit（逐帧 emit 会压垮 UI 队列），
    因此测试必须走轮询线程，不能直接调 _on_raw_frame 期待发信号。
    """

    def test_bus_frame_emitted_for_any_id(self, qt_app):
        svc = FakeCanService()
        svc.bus_monitor = True
        seen = []
        svc.bus_frame.connect(lambda batch: seen.extend(batch))
        svc.open(make_device(), 0, 500, DEFAULT_CONFIG)
        svc.push_rx(0x123, bytes([0xAA, 0xBB]))
        svc.push_rx(0x456, bytes([0xCC]))
        assert wait_until(lambda: len(seen) >= 2, app=qt_app)
        svc.shutdown()
        # 不论 ID 是否匹配响应 ID，都要上报；is_tx 为 False
        assert (0x123, b"\xaa\xbb", False) in seen
        assert (0x456, b"\xcc", False) in seen

    def test_bus_frame_silent_when_disabled(self, qt_app):
        svc = FakeCanService()
        svc.bus_monitor = False     # 默认关
        svc.request_raw_bytes()     # 打开 rx_bytes 才会走解帧
        got = []
        seen = []
        svc.rx_bytes.connect(got.append)
        svc.bus_frame.connect(lambda batch: seen.extend(batch))
        svc.open(make_device(), 0, 500, DEFAULT_CONFIG)
        svc.push_rx(0x7A5, bytes([0x02, 0x50, 0x01]))
        assert wait_until(lambda: got, app=qt_app)
        svc.shutdown()
        assert seen == []


class TestPollLoop:
    """轮询线程：从 _drain_rx 取帧并走完整解帧路径"""

    def test_frames_from_drain_are_assembled(self, qt_app):
        svc = FakeCanService()
        got = []
        svc.request_raw_bytes()
        svc.rx_bytes.connect(got.append)
        svc.open(make_device(), 0, 500, DEFAULT_CONFIG)
        svc.push_rx(0x7A5, bytes([0x02, 0x50, 0x01]))
        assert wait_until(lambda: got, app=qt_app)
        assert got == [b"\x50\x01"]
        svc.shutdown()

    def test_drain_exception_does_not_kill_thread(self, qt_app):
        """_drain_rx 抛一次异常后线程必须继续工作"""
        svc = FakeCanService()
        got = []
        calls = {"n": 0}
        orig = svc._drain_rx

        def flaky():
            calls["n"] += 1
            if calls["n"] == 2:
                raise RuntimeError("驱动抖动")
            return orig()

        svc._drain_rx = flaky
        svc.request_raw_bytes()
        svc.rx_bytes.connect(got.append)
        svc.open(make_device(), 0, 500, DEFAULT_CONFIG)
        time.sleep(0.2)
        svc.push_rx(0x7A5, bytes([0x02, 0x50, 0x02]))
        assert wait_until(lambda: got, app=qt_app), "异常后轮询线程必须存活"
        assert got == [b"\x50\x02"]
        assert svc._poll_thread.is_alive()
        svc.shutdown()


class TestWorkerThreadTracking:
    """后台工作线程必须在驱动释放前退出

    回归点：_start_worker 起的线程会在 _load_driver/_enumerate_devices
    里直接调 DLL。若 shutdown 先执行 _finalize_driver 卸载库，线程
    随后跳进已卸载代码段 → access violation。真实崩溃现场：进程退出
    时偶发，栈落在 list_devices / _enumerate_devices。
    """

    def test_worker_registered_and_joined_on_shutdown(self):
        svc = FakeCanService()
        done = threading.Event()

        def work():
            time.sleep(0.15)
            done.set()

        svc._start_worker(work, "Test")
        assert len(svc._worker_threads) == 1
        # shutdown 内部 join 工作线程：返回时线程必然已结束
        svc.shutdown()
        assert done.is_set(), "shutdown 应等待工作线程完成"

    def test_join_workers_tolerates_timeout(self):
        """线程卡死时 join 不得无限阻塞（daemon 属性兜底进程退出）"""
        svc = FakeCanService()
        release = threading.Event()

        def stuck():
            release.wait(30)

        t0 = time.monotonic()
        svc._start_worker(stuck, "Stuck")
        svc._join_workers(timeout=0.2)
        elapsed = time.monotonic() - t0
        assert elapsed < 2.0, f"join 超时未生效（耗时 {elapsed:.1f}s）"
        release.set()

    def test_finished_workers_pruned_from_registry(self):
        """已结束的线程在下次登记时清理，避免长期运行列表无限增长"""
        svc = FakeCanService()
        for _ in range(5):
            ev = threading.Event()
            svc._start_worker(ev.set, "Quick")
            ev.wait(1)
        # 主动再起一个，触发清理逻辑
        svc._start_worker(lambda: None, "Trigger")
        assert len(svc._worker_threads) <= 2,             f"已结束线程未被清理（{len(svc._worker_threads)} 个残留）"


    def test_poll_thread_is_registered(self):
        """open() 起的轮询线程必须登记到 _worker_threads

        回归点：轮询线程此前是裸 threading.Thread(...).start()，不走
        _start_worker，因此 shutdown 的 _join_workers 根本看不到它。
        线程在 _drain_rx 里直接调 DLL，若 _finalize_driver 先卸载库，
        线程跳到已卸载代码段 → access violation（进程退出时偶发）。
        """
        svc = FakeCanService()
        assert svc.open(make_device(), 0, 500, DEFAULT_CONFIG) is True
        try:
            names = [t.name for t in svc._worker_threads]
            assert any("Poll" in n for n in names),                 f"Poll 线程未登记（已登记：{names}）"
            assert svc._poll_thread is not None
            assert svc._poll_thread.is_alive()
        finally:
            svc.close()
            svc.shutdown()

    def test_shutdown_waits_for_poll_thread(self):
        """shutdown 返回时轮询线程必须已退出（驱动释放前的前提）"""
        svc = FakeCanService()
        assert svc.open(make_device(), 0, 500, DEFAULT_CONFIG) is True
        poll = svc._poll_thread
        svc.close()
        svc.shutdown()
        assert not poll.is_alive(), "shutdown 未等待轮询线程退出"
