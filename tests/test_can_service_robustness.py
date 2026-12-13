"""TOSUN（TSMaster.dll）专属测试：SDK 守卫与硬件通道探测

厂商无关的逻辑（ISO-TP、流控、锁、生命周期）已下沉到
tests/test_base_can_service.py，用 FakeCanService 覆盖。
本文件只保留必须依赖 TosunCanService 内部实现（_lib / _initialized /
_release_sdk / _finalize_sdk）的用例。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.services.can_models import IsoTpConfig
from app.core.services.tosun_can_service import TosunCanService


class TestSdkGuard:
    """SDK 未加载/已释放时的发送兜底：必须返回 False 而非抛 AttributeError"""

    def test_transmit_without_lib_returns_false(self):
        svc = TosunCanService()
        svc._config = IsoTpConfig(req_id=0x725, res_id=0x7A5)
        errors = []
        svc.error.connect(errors.append)
        assert svc._lib is None
        ok = svc._transmit_locked(0x725, bytes([0x02, 0x10, 0x03]))
        assert ok is False
        assert errors and "SDK 未加载" in errors[0]

    def test_release_sdk_keeps_lib_resident(self):
        """_release_sdk 只 disconnect，绝不 finalize/卸载 DLL

        回归防护：曾因探测后 finalize+FreeLibrary 卸载 TSMaster.dll，
        导致 Delphi VCL 残留回调被消息泵触发 -> DEP 违规进程闪退
        （0xc0000005 ExceptionInformation[0]=8）。
        """
        svc = TosunCanService()

        class _FakeLib:
            finalized = 0
            disconnected = 0

            def tsapp_disconnect(self):
                _FakeLib.disconnected += 1

            def finalize_lib_tsmaster(self):
                _FakeLib.finalized += 1

        fake = _FakeLib()
        svc._lib = fake
        svc._initialized = True
        svc._release_sdk()
        # 只断开，不 finalize，DLL 保持常驻
        assert _FakeLib.disconnected >= 1
        assert _FakeLib.finalized == 0
        assert svc._lib is fake
        assert svc._initialized is True

        # 退出专用路径才 finalize 并清引用
        svc._finalize_sdk()
        assert _FakeLib.finalized == 1
        assert svc._lib is None
        assert svc._initialized is False
        # 二次调用必须是无害的 no-op（不得重复 finalize）
        svc._finalize_sdk()
        assert _FakeLib.finalized == 1

    def test_load_lib_raises_when_dll_missing(self):
        """找不到 DLL 时必须抛 RuntimeError 并缓存原因，不能静默返回 None"""
        svc = TosunCanService()
        svc._dll_error = "未找到 TSMaster.dll（测试注入）"
        try:
            svc._load_lib()
        except RuntimeError as e:
            assert "未找到" in str(e)
        else:
            raise AssertionError("应抛 RuntimeError")


class TestProbe:
    """TOSUN 通道探测：映射失败即视为该通道不是 CAN"""

    def test_probe_refused_while_connected(self):
        svc = TosunCanService()
        svc._open = True
        errors = []
        svc.error.connect(errors.append)
        out = svc.probe_can_channels(type("D", (), {"subtype": lambda s: 1})())
        assert out == [False] * 8
        assert errors and "已连接" in errors[0]

    def test_probe_unknown_model_returns_all_false(self):
        """未知型号（subtype=0）无法映射，探测必须全 False 且报错"""
        svc = TosunCanService()

        class _Lib:
            def tsapp_disconnect(self):
                return 0

            def tsapp_del_mapping_verbose(self, *a):
                return 0

        svc._lib = _Lib()
        svc._initialized = True
        errors = []
        svc.error.connect(errors.append)
        dev = type("D", (), {"name": "未知型号XYZ", "subtype": lambda s: 0})()
        out = svc.probe_can_channels(dev, 4)
        assert out == [False] * 4
        assert errors and "不支持的设备型号" in errors[0]
        # 探测流程结束后必须清理映射，否则后续正式连接会撞车
        assert svc._lib is not None, "探测后 SDK 必须常驻"


class TestDrainRx:
    """_drain_rx 的 SDK 结构体解析：DLC 越界必须钳位而非崩溃"""

    def test_fdlen_out_of_range_clamped(self):
        """FDLC 读到未初始化值（如 255）时不能索引越界崩溃接收线程"""
        svc = TosunCanService()
        svc._config = IsoTpConfig(use_fd=False)

        class _LibReal:
            def tsfifo_receive_can_msgs(self, buf, size, ch, inc_tx):
                m = buf[0]
                m.FProperties = 0
                m.FDLC = 255        # 远越界
                m.FIdentifier = 0x7A5
                for i, b in enumerate([0x02, 0x50, 0x01, 0, 0, 0, 0, 0]):
                    m.FData[i] = b
                size._obj.value = 1
                return 0

        svc._lib = _LibReal()
        frames = svc._drain_rx()
        assert len(frames) == 1
        cid, data, is_tx = frames[0]
        assert cid == 0x7A5
        assert is_tx is False
        assert len(data) == 8, "越界 DLC 必须回退到 8"
        assert data[:3] == b"\x02\x50\x01"

    def test_no_lib_returns_empty(self):
        svc = TosunCanService()
        assert svc._drain_rx() == []
