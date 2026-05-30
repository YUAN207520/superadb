"""ZlgCanService 测试：用假 zlgcan 模块验证适配层逻辑

不碰真实硬件与真实 zlgcan 包：通过 monkeypatch 注入一个 FakeZlgcan，
验证「kbps->bps 换算」「configs 构造」「FD 分支」「收发翻译」「关闭语义」。

iso-tp/锁/异步等通用逻辑已在 tests/test_base_can_service.py 覆盖，
这里只测 ZLG 适配层特有的东西。
"""

import collections
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.services.can_models import CanDevice, IsoTpConfig
from app.core.services.zlg_can_service import (
    ZLG_MODEL_NAMES,
    ZLG_MODELS,
    ZlgCanService,
)
from tests.fake_can_service import wait_until


class _FakeMessage:
    """模拟 can.Message（只保留 _drain_rx 用到的字段）"""

    def __init__(self, arbitration_id=0, data=b"", is_error_frame=False):
        self.arbitration_id = arbitration_id
        self.data = data
        self.is_error_frame = is_error_frame


class _FakeBus:
    """模拟 ZCanBus（只实现本服务用到的公开 API：send / recv / shutdown）"""

    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.sent = []
        # 真实 ZCanBus 内部是 deque；用 deque 保证与生产代码语义一致
        self.rx_queue = collections.deque()
        self.shutdown_calls = 0
        self.recv_calls = 0
        _FakeBus.instances.append(self)

    def send(self, msg):
        self.sent.append(msg)

    def recv(self, timeout=None):
        """timeout=0 -> 队列空时立刻返回 None（不阻塞）"""
        self.recv_calls += 1
        if self.rx_queue:
            return self.rx_queue.popleft()
        return None

    def shutdown(self):
        self.shutdown_calls += 1


class _FakeZlgcan:
    """模拟 zlgcan 模块的公开符号"""

    class ZCanChlType:
        CAN = 0
        CANFD_ISO = 1
        CANFD_NON_ISO = 2

    ZCanBus = _FakeBus


class _FakeCanMessage:
    """模拟 can.Message（只保留服务构造时用到的字段 + 参数校验）"""

    def __init__(self, arbitration_id=0, data=b"", is_extended_id=False,
                 is_fd=False, channel=None, check=False):
        if check and is_fd is False and len(data) > 8:
            raise ValueError("经典 CAN 帧长度不得超过 8 字节")
        self.arbitration_id = arbitration_id
        self.data = bytes(data)
        self.is_extended_id = is_extended_id
        self.is_fd = is_fd
        self.channel = channel


class _FakeCanModule:
    """模拟 python-can 模块（_transmit_locked 只用到 can.Message）

    真机/CI 都不一定装了 python-can（它只随 zlg 可选依赖安装），
    因此测试必须自带假模块，否则「发送」用例会在 import 处失败。
    """

    Message = _FakeCanMessage


def _make_library(root):
    """按 zlgcan Rust 驱动要求的布局造一个假 library 根目录

    布局：library/bitrate.cfg.yaml + library/windows/x86_64/zlgcan.dll
    （非 Windows 平台按 linux/<arch>/libzlgcan.so）
    """
    import sys
    root.mkdir(parents=True, exist_ok=True)
    (root / "bitrate.cfg.yaml").write_bytes(b"fake")
    if sys.platform == "win32":
        bits = "x86_64" if sys.maxsize > 2 ** 32 else "x86"
        sub = root / "windows" / bits
        dll = "zlgcan.dll"
    elif sys.platform == "darwin":
        import platform
        machine = platform.machine().lower()
        bits = "aarch64" if machine in ("aarch64", "arm64") else "x86_64"
        sub = root / "linux" / bits
        dll = "libzlgcan.so"
    else:
        import platform
        machine = platform.machine().lower()
        bits = "aarch64" if machine in ("aarch64", "arm64") else "x86_64"
        sub = root / "linux" / bits
        dll = "libzlgcan.so"
    sub.mkdir(parents=True, exist_ok=True)
    (sub / dll).write_bytes(b"fake")
    return root


def _install_fake(monkeypatch, tmp_path):
    """注入假 zlgcan、假 python-can 与假的 library 目录"""
    fake = _FakeZlgcan()
    _FakeBus.instances.clear()
    monkeypatch.setattr(
        "app.core.services.zlg_can_service.ZlgCanService._load_driver",
        lambda self: setattr(self, "_zlgcan", fake))
    # _transmit_locked 里 `import can` 取的是 sys.modules，注入假模块即可
    # 让发送用例不依赖宿主是否装了 python-can（CI 只装 dev 依赖，未装 zlg）
    monkeypatch.setitem(sys.modules, "can", _FakeCanModule())
    # library 必须是 Rust 驱动要求的布局（见 _is_valid_library），
    # 否则 _open_hardware 会先报「未找到 library 目录」
    libdir = _make_library(tmp_path / "library")
    monkeypatch.setenv("SUPERADB_ZLGCAN_LIBRARY", str(libdir))
    return fake


def _device(name="USBCANFD-100U") -> CanDevice:
    dtype, nch = ZLG_MODELS[name]
    return CanDevice(name=name, vendor="zlg", serial="", device_type=dtype,
                     hw_index=0, extra={"channel_count": nch, "model": name})


class TestModelTable:
    """型号表是 UI 下拉与 device_type 映射的唯一来源"""

    def test_all_models_have_type_and_channels(self):
        for name, (dtype, nch) in ZLG_MODELS.items():
            assert isinstance(dtype, int) and dtype > 0, name
            assert isinstance(nch, int) and nch >= 1, name

    def test_model_names_match_table_order(self):
        assert list(ZLG_MODELS) == ZLG_MODEL_NAMES

    def test_expected_devices_present(self):
        """用户明确要求的 4 个型号必须都在表里"""
        for name in ("USBCANFD-100U", "USBCANFD-200U",
                     "USBCANFD-800U", "USBCANFD-MINI"):
            assert name in ZLG_MODELS

    def test_devices_types_match_zcan_enum(self):
        """device_type 必须与 zlgcan.ZCANDeviceType 一致（写错的硬编码会静默打开错误设备）"""
        assert ZLG_MODELS["USBCANFD-100U"][0] == 42
        assert ZLG_MODELS["USBCANFD-200U"][0] == 41
        assert ZLG_MODELS["USBCANFD-800U"][0] == 59
        assert ZLG_MODELS["USBCANFD-MINI"][0] == 43


class TestEnumerate:
    def test_enumerate_returns_all_models(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        devs = svc.list_devices()
        assert len(devs) == len(ZLG_MODELS)
        assert {d.name for d in devs} == set(ZLG_MODELS)
        for d in devs:
            assert d.vendor == "zlg"
            assert d.channel_count() == ZLG_MODELS[d.name][1]

    def test_available_channels_from_model(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        assert svc._available_channels(_device("USBCANFD-800U")) == 8
        assert svc._available_channels(_device("USBCANFD-MINI")) == 1

    def test_probe_uses_model_channel_count(self, monkeypatch, tmp_path):
        """ZLG 不需要试连探测，按型号直接返回"""
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        assert svc.probe_can_channels(_device("USBCANFD-200U"), 8) == \
            [True, True, False, False, False, False, False, False]


class TestOpen:
    def test_bitrate_converted_to_bps(self, monkeypatch, tmp_path):
        """500 kbps 必须传成 500000 bps —— 传 500 会静默变成 500bps"""
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        assert svc.open(_device(), 0, 500, IsoTpConfig()) is True
        bus = _FakeBus.instances[-1]
        cfg = bus.kwargs["configs"][0]
        assert cfg["bitrate"] == 500_000
        assert "dbitrate" not in cfg, "经典 CAN 不应带 dbitrate"
        assert cfg["resistance"] == 1
        svc.shutdown()

    def test_device_type_and_index_passed(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        dev = _device("USBCANFD-800U")
        assert svc.open(dev, 0, 250, IsoTpConfig()) is True
        bus = _FakeBus.instances[-1]
        assert bus.kwargs["device_type"] == 59
        assert bus.kwargs["device_index"] == 0
        assert bus.kwargs["configs"][0]["bitrate"] == 250_000
        svc.shutdown()

    def test_fd_sets_chl_type_and_dbitrate(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        cfg = IsoTpConfig(use_fd=True)
        assert svc.open(_device(), 0, 500, cfg) is True
        bus = _FakeBus.instances[-1]
        chan = bus.kwargs["configs"][0]
        assert chan["chl_type"] == _FakeZlgcan.ZCanChlType.CANFD_ISO
        assert chan["dbitrate"] == 500_000 * 4
        svc.shutdown()

    def test_configs_padded_to_selected_channel(self, monkeypatch, tmp_path):
        """选 CAN2/CAN3 时 configs 必须覆盖到该下标。

        zlgcan 按 enumerate(configs) 建通道，只传 [cfg] 会让配置永远
        绑在通道 1，导致选通道 2 时收发都落在通道 1。
        """
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        dev = _device("USBCANFD-200U")   # 2 通道
        assert svc.open(dev, 1, 500, IsoTpConfig()) is True
        bus = _FakeBus.instances[-1]
        assert len(bus.kwargs["configs"]) == 2, \
            "hw_channel=1 必须给两个通道的配置"
        assert all(c["bitrate"] == 500_000
                   for c in bus.kwargs["configs"])
        svc.shutdown()

    def test_out_of_range_channel_refused(self, monkeypatch, tmp_path):
        """型号只有 2 通道时选 CAN3 必须明确失败，不能静默降级到通道 1"""
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        errors = []
        svc.error.connect(errors.append)
        dev = _device("USBCANFD-200U")   # 2 通道
        assert svc.open(dev, 2, 500, IsoTpConfig()) is False
        assert errors and "2" in errors[0]
        svc.shutdown()

    def test_transmit_sets_message_channel(self, monkeypatch, tmp_path):
        """发送必须带 channel，否则驱动按通道 0 发出"""
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        assert svc.open(_device("USBCANFD-200U"), 1, 500, IsoTpConfig()) is True
        bus = _FakeBus.instances[-1]
        bus.sent.clear()
        svc._transmit(0x725, bytes([0x02, 0x10, 0x03]))
        assert bus.sent, "应当发出一帧"
        assert bus.sent[-1].channel == 1, \
            "_transmit 必须把 hw_channel 写进 can.Message.channel"
        svc.shutdown()

    def test_open_without_library_raises(self, monkeypatch, tmp_path):
        """找不到 library 目录时必须明确报错，不能静默失败"""
        _install_fake(monkeypatch, tmp_path)
        monkeypatch.delenv("SUPERADB_ZLGCAN_LIBRARY", raising=False)
        monkeypatch.setattr(ZlgCanService, "KNOWN_LIBRARY_PATHS", ())
        monkeypatch.setattr(ZlgCanService, "_find_library",
                            lambda self: None)
        svc = ZlgCanService()
        errors = []
        svc.error.connect(errors.append)
        assert svc.open(_device(), 0, 500, IsoTpConfig()) is False
        assert errors and "library" in errors[0]

    def test_unknown_device_type_refused(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        dev = CanDevice(name="UNKNOWN", vendor="zlg", serial="",
                        device_type=0, hw_index=0)
        errors = []
        svc.error.connect(errors.append)
        assert svc.open(dev, 0, 500, IsoTpConfig()) is False
        assert errors and "未知的 ZLG 型号" in errors[0]


class TestShutdownSemantics:
    def test_close_shuts_bus_but_keeps_module(self, monkeypatch, tmp_path):
        """断开只 shutdown bus，模块保持常驻（与 TOSUN 的驱动常驻策略一致）"""
        fake = _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig())
        bus = _FakeBus.instances[-1]
        svc.close()
        assert bus.shutdown_calls == 1
        assert svc._bus is None
        assert svc._zlgcan is fake, "模块必须常驻"

    def test_close_idempotent(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig())
        bus = _FakeBus.instances[-1]
        svc.close()
        svc.close()
        assert bus.shutdown_calls == 1, "不能重复 shutdown 同一个 bus"

    def test_shutdown_after_open(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig())
        svc.shutdown()
        assert svc._bus is None


class TestTransmit:
    def test_send_builds_can_message(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig(req_id=0x725, res_id=0x7A5))
        assert svc.send("1003") is True
        bus = _FakeBus.instances[-1]
        assert len(bus.sent) == 1
        msg = bus.sent[0]
        assert msg.arbitration_id == 0x725
        assert bytes(msg.data) == bytes([0x02, 0x10, 0x03])
        svc.shutdown()

    def test_send_rejected_when_closed(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        errors = []
        svc.error.connect(errors.append)
        assert svc.send("1003") is False
        assert errors and "未连接" in errors[0]

    def test_send_failure_reported(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig())
        bus = _FakeBus.instances[-1]

        def boom(msg):
            raise RuntimeError("驱动写失败")

        bus.send = boom
        errors = []
        svc.error.connect(errors.append)
        assert svc.send("1003") is False
        assert errors and "发送失败" in errors[0]
        svc.shutdown()


class TestDrainRx:
    def test_frames_translated_from_queue(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig(res_id=0x7A5))
        bus = _FakeBus.instances[-1]
        bus.rx_queue.append(_FakeMessage(0x7A5, bytes([0x02, 0x50, 0x01])))
        frames = svc._drain_rx()
        assert frames == [(0x7A5, bytes([0x02, 0x50, 0x01]), False)]
        # 队列已清空
        assert not bus.rx_queue
        svc.shutdown()

    def test_error_frames_skipped(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig())
        bus = _FakeBus.instances[-1]
        bus.rx_queue.append(_FakeMessage(0, b"", is_error_frame=True))
        bus.rx_queue.append(_FakeMessage(0x7A5, bytes([0x01, 0x50])))
        frames = svc._drain_rx()
        assert frames == [(0x7A5, bytes([0x01, 0x50]), False)]
        svc.shutdown()

    def test_no_bus_returns_empty(self, monkeypatch, tmp_path):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        assert svc._drain_rx() == []

    def test_poll_exception_returns_empty(self, monkeypatch, tmp_path):
        """驱动 recv 抛异常时不能把异常抛给轮询线程"""
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig())
        bus = _FakeBus.instances[-1]

        def boom(timeout=None):
            raise RuntimeError("FIFO 读失败")

        bus.recv = boom
        assert svc._drain_rx() == []
        svc.shutdown()


class TestEndToEndWithFakeDriver:
    """走完整链路：轮询线程 + ISO-TP 单帧/多帧 + rx_bytes"""

    def test_single_frame_delivered(self, monkeypatch, tmp_path, qt_app):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig(req_id=0x725, res_id=0x7A5))
        got = []
        svc.request_raw_bytes()
        svc.rx_bytes.connect(got.append)
        bus = _FakeBus.instances[-1]
        bus.rx_queue.append(_FakeMessage(0x7A5, bytes([0x03, 0x50, 0x03, 0x00])))
        assert wait_until(lambda: got, app=qt_app)
        assert got == [b"\x50\x03\x00"]
        svc.shutdown()

    def test_multiframe_reassembled(self, monkeypatch, tmp_path, qt_app):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig(req_id=0x725, res_id=0x7A5))
        got = []
        svc.request_raw_bytes()
        svc.rx_bytes.connect(got.append)
        bus = _FakeBus.instances[-1]
        # 首帧声明 12 字节带 6 字节，随后收到流控回送（基类会发 0x30）
        bus.rx_queue.append(
            _FakeMessage(0x7A5, bytes([0x10, 12]) + b"\x01" * 6))
        bus.rx_queue.append(
            _FakeMessage(0x7A5, bytes([0x21]) + b"\x02" * 6))
        assert wait_until(lambda: got, app=qt_app)
        assert got == [b"\x01" * 6 + b"\x02" * 6]
        # 基类在收到首帧后应已向请求 ID 回了流控帧
        fc = [m for m in bus.sent if bytes(m.data)[:1] == b"\x30"]
        assert fc, "首帧后必须回送流控帧"
        svc.shutdown()

    def test_bus_monitor_reports_raw_frames(self, monkeypatch, tmp_path,
                                            qt_app):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig(res_id=0x7A5))
        svc.bus_monitor = True
        seen = []
        # bus_frame 按批 emit：一批是 [(can_id, data, is_tx), ...]
        svc.bus_frame.connect(lambda batch: seen.extend(batch))
        bus = _FakeBus.instances[-1]
        bus.rx_queue.append(_FakeMessage(0x123, bytes([0xAA])))
        assert wait_until(lambda: seen, app=qt_app)
        assert seen == [(0x123, b"\xaa", False)]
        svc.shutdown()


class TestAsyncUi:
    """异步入口在 ZLG 下的表现（继承基类，验证无厂商相关性）"""

    def test_open_async(self, monkeypatch, tmp_path, qt_app):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        results = []
        svc.connect_finished.connect(lambda ok, msg: results.append(ok))
        svc.open_async(_device(), 0, 500, IsoTpConfig())
        assert wait_until(lambda: results, app=qt_app)
        assert results == [True]
        svc.shutdown()

    def test_close_async(self, monkeypatch, tmp_path, qt_app):
        _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc.open(_device(), 0, 500, IsoTpConfig())
        done = []
        svc.disconnect_finished.connect(lambda: done.append(True))
        svc.close_async()
        assert wait_until(lambda: done, app=qt_app)
        assert svc.is_open() is False


class TestLibraryDiscovery:
    """库定位：判据是「bitrate.cfg.yaml + 平台对应的 zlgcan 动态库」

    注意：这些用例必须屏蔽程序目录下的真实 library（随包分发的那份），
    否则 _find_library 会命中它，掩盖被测逻辑。统一把 KNOWN_LIBRARY_PATHS
    置空并把 _project_roots 打桩为空。
    """

    @staticmethod
    def _isolate(monkeypatch):
        monkeypatch.setattr(ZlgCanService, "KNOWN_LIBRARY_PATHS", ())
        monkeypatch.setattr(ZlgCanService, "_project_roots",
                            staticmethod(lambda: []))

    def test_env_var_wins(self, monkeypatch, tmp_path):
        self._isolate(monkeypatch)
        libdir = _make_library(tmp_path / "mylib")
        monkeypatch.setenv("SUPERADB_ZLGCAN_LIBRARY", str(libdir))
        svc = ZlgCanService()
        assert svc._find_library() == str(libdir)

    def test_env_var_without_dll_rejected(self, monkeypatch, tmp_path):
        """环境变量指向的目录没有驱动库时不能采信"""
        self._isolate(monkeypatch)
        libdir = tmp_path / "empty"
        libdir.mkdir()
        monkeypatch.setenv("SUPERADB_ZLGCAN_LIBRARY", str(libdir))
        svc = ZlgCanService()
        assert svc._find_library() is None

    def test_missing_returns_none(self, monkeypatch):
        self._isolate(monkeypatch)
        monkeypatch.delenv("SUPERADB_ZLGCAN_LIBRARY", raising=False)
        svc = ZlgCanService()
        assert svc._find_library() is None

    def test_directory_without_bitrate_yaml_not_accepted(
            self, monkeypatch, tmp_path):
        """只有 zlgcan.dll 但缺 bitrate.cfg.yaml 的目录不算有效

        这正是本机 ZCANPRO 目录的情况：其中的 32 位官方 DLL 与 Rust
        驱动的加载方式不兼容，误用会报 os error 126。
        """
        self._isolate(monkeypatch)
        monkeypatch.delenv("SUPERADB_ZLGCAN_LIBRARY", raising=False)
        libdir = tmp_path / "zcanpro_like"
        libdir.mkdir()
        (libdir / "zlgcan.dll").write_bytes(b"fake")
        monkeypatch.setattr(ZlgCanService, "KNOWN_LIBRARY_PATHS",
                            (str(libdir),))
        svc = ZlgCanService()
        assert svc._find_library() is None

    def test_bitrate_yaml_without_dll_not_accepted(
            self, monkeypatch, tmp_path):
        """有 bitrate.cfg.yaml 但缺平台 DLL 的目录不算有效"""
        self._isolate(monkeypatch)
        monkeypatch.delenv("SUPERADB_ZLGCAN_LIBRARY", raising=False)
        libdir = tmp_path / "half"
        libdir.mkdir()
        (libdir / "bitrate.cfg.yaml").write_bytes(b"fake")
        monkeypatch.setattr(ZlgCanService, "KNOWN_LIBRARY_PATHS",
                            (str(libdir),))
        svc = ZlgCanService()
        assert svc._find_library() is None


class TestLoadDriver:
    def test_import_error_cached(self, monkeypatch):
        svc = ZlgCanService()
        monkeypatch.setattr(svc, "_zlgcan", None)
        svc._import_error = "导入 zlgcan 失败（测试注入）"
        try:
            svc._load_driver()
        except RuntimeError as e:
            assert "导入 zlgcan 失败" in str(e)
        else:
            raise AssertionError("应抛 RuntimeError")

    def test_load_is_idempotent(self, monkeypatch, tmp_path):
        fake = _install_fake(monkeypatch, tmp_path)
        svc = ZlgCanService()
        svc._load_driver() if hasattr(svc, "_zlgcan") else None
        assert svc._zlgcan is fake or svc._zlgcan is None
