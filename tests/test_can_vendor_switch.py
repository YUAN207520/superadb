"""厂商切换链路测试：DiagTestService.set_transport + DiagPanel 切换逻辑

这部分最容易出隐性故障：切换厂商后若执行引擎仍引用旧服务实例，
请求会发到已 disconnect 的旧驱动，表现为「切换后全部无响应」。
所以这里专门针对「换实例后信号是否真的重新绑定」做断言。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.services import can_service_factory as factory
from app.core.services.can_models import IsoTpConfig
from app.core.services.diag_test_service import DiagTestService
from tests.fake_can_service import FakeCanService

CFG = IsoTpConfig(req_id=0x725, res_id=0x7A5)


class TestSetTransport:
    def test_transport_switched(self):
        a = FakeCanService()
        b = FakeCanService()
        svc = DiagTestService(a)
        svc.set_transport(b)
        assert svc._svc is b

    def test_old_transport_unbound(self):
        """换链路后旧实例必须解绑，否则两个实例的数据会混流"""
        a = FakeCanService()
        b = FakeCanService()
        svc = DiagTestService(a)
        svc._bind_signals()          # 模拟已绑定过（上次执行后的状态）
        assert a._bytes_demand == 1
        svc.set_transport(b)
        assert a._bytes_demand == 0, "旧链路的字节需求必须释放"
        assert b._bytes_demand == 1, "上次已绑定过 -> 新链路要立刻补绑"

    def test_unbound_state_stays_unbound(self):
        """从未执行过（未绑定）时换链路，不应凭空建立绑定"""
        a = FakeCanService()
        b = FakeCanService()
        svc = DiagTestService(a)
        assert svc._bound is False
        svc.set_transport(b)
        assert svc._bound is False
        assert b._bytes_demand == 0
        # 首次 run 时才会绑定（保持原有设计）
        svc._bind_signals()
        assert b._bytes_demand == 1

    def test_new_transport_receives_bytes(self, qt_app):
        """切换后新实例的数据必须能被引擎收到"""
        a = FakeCanService()
        b = FakeCanService()
        svc = DiagTestService(a)
        svc._bind_signals()
        svc.set_transport(b)
        b.rx_bytes.emit(b"\x50\x03")
        assert svc._rx_chunks, "引擎必须收到新链路的数据"
        assert svc._rx_chunks[-1] == b"\x50\x03"

    def test_switch_refused_while_running(self):
        a = FakeCanService()
        b = FakeCanService()
        svc = DiagTestService(a)
        svc._running = True      # 模拟执行中
        try:
            svc.set_transport(b)
        except RuntimeError as e:
            assert "执行中" in str(e)
        else:
            raise AssertionError("执行中切换链路必须被拒绝")
        assert svc._svc is a, "拒绝后不能改变链路"
        svc._running = False
        svc.shutdown()


class TestPanelVendorSwitch:
    """DiagPanel 的厂商切换：用 FakeCanService 替身，不碰真实驱动"""

    def _panel(self, qt_app, monkeypatch):
        from app.core.services.config_service import ConfigService
        from app.core.services.serial_service import SerialService
        from app.presentation.views.diag_panel import CAN_CFG_KEY, DiagPanel

        # 工厂返回假实例，避免加载真实驱动
        fake_tosun = FakeCanService()
        fake_zlg = FakeCanService()
        fake_zlg.VENDOR = "zlg"
        registry = {"tosun": fake_tosun, "zlg": fake_zlg}
        monkeypatch.setattr(factory, "get_shared",
                            lambda v, p=None: registry[factory.normalize_vendor(v)])

        cfg = ConfigService()
        # ConfigService 是单例且读真实数据库：本机配置里可能已经存了
        # vendor=zlg（用户切换过厂商），会让「旧配置默认 TOSUN」的断言
        # 依赖运行环境。这里强制清掉 CAN 配置，保证用例与环境无关。
        monkeypatch.setitem(cfg._config, CAN_CFG_KEY, {})
        serial = SerialService()
        panel = DiagPanel(serial, cfg, can_service=fake_tosun)
        return panel, registry, cfg, serial

    def test_initial_vendor_from_config(self, qt_app, monkeypatch):
        """旧配置（无 vendor 字段）初始化为 TOSUN"""
        panel, registry, cfg, serial = self._panel(qt_app, monkeypatch)
        assert panel._can_cfg["vendor"] == "tosun"
        assert panel._can is registry["tosun"]
        panel.shutdown()
        serial.shutdown()

    def test_switch_changes_service_and_transport(self, qt_app, monkeypatch):
        panel, registry, cfg, serial = self._panel(qt_app, monkeypatch)
        panel._switch_can_vendor("zlg")
        assert panel._can is registry["zlg"]
        assert panel._test_svc._svc is registry["zlg"], \
            "执行引擎必须跟着换链路"
        panel.shutdown()
        serial.shutdown()

    def test_switch_to_same_vendor_noop(self, qt_app, monkeypatch):
        panel, registry, cfg, serial = self._panel(qt_app, monkeypatch)
        before = panel._can
        panel._switch_can_vendor("tosun")
        assert panel._can is before
        assert panel._test_svc._svc is before
        panel.shutdown()
        serial.shutdown()

    def test_old_vendor_signals_disconnected(self, qt_app, monkeypatch):
        """切走后旧实例再 emit 不能让面板状态错乱"""
        panel, registry, cfg, serial = self._panel(qt_app, monkeypatch)
        old = registry["tosun"]
        panel._switch_can_vendor("zlg")
        before = panel._status_label.text()
        old.connected.emit("旧设备已连接")
        assert panel._status_label.text() == before, \
            "旧实例的信号必须已断开"
        panel.shutdown()
        serial.shutdown()


class TestConfigCompatibility:
    """配置持久化兼容：旧配置无 vendor 字段仍可用"""

    def test_normalize_legacy_config(self):
        assert factory.normalize_vendor(None) == "tosun"

    def test_legacy_config_dict_normalized(self):
        legacy = {"device_name": "TC1034", "device_serial": "SN1",
                  "channel": 0, "baudrate": 500}
        vendor = factory.normalize_vendor(legacy.get("vendor"))
        assert vendor == "tosun"
