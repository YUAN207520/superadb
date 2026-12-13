"""CanConfigDialog 测试：厂商切换、型号/通道联动、配置回填、校验

用 offscreen Qt，不弹真实窗口。重点验证双厂商改造后：
- 厂商下拉决定设备/通道的填充来源
- ZLG 选型号后通道数随之变化
- 旧配置（无 vendor 字段）按 TOSUN 打开
- 保存的 dict 里带 vendor 字段
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.services.can_models import CanDevice
from app.presentation.views.can_config_dialog import CanConfigDialog


def _tosun_device(name="TC1034", serial="SN123"):
    return CanDevice(name=name, vendor="tosun", serial=serial,
                     device_type=3, hw_index=0)


def _zlg_devices():
    from app.core.services.zlg_can_service import ZLG_MODELS
    out = []
    for name, (dtype, nch) in ZLG_MODELS.items():
        out.append(CanDevice(name=name, vendor="zlg", serial="",
                             device_type=dtype, hw_index=0,
                             extra={"channel_count": nch, "model": name}))
    return out


def _make(qt_app, devices, channels, params=None, vendor=None):
    return CanConfigDialog(
        None, devices, channels, params or {}, "", vendor=vendor)


class TestVendorSelection:
    def test_vendor_combo_lists_both(self, qt_app):
        dlg = _make(qt_app, [_tosun_device()], [0, 1])
        items = [dlg._vendor_combo.itemData(i)
                 for i in range(dlg._vendor_combo.count())]
        assert "tosun" in items and "zlg" in items

    def test_default_vendor_is_tosun(self, qt_app):
        """旧配置没有 vendor 字段时必须按 TOSUN 打开（历史默认）"""
        dlg = _make(qt_app, [_tosun_device()], [0, 1], params={})
        assert dlg._current_vendor() == "tosun"

    def test_vendor_from_params(self, qt_app):
        dlg = _make(qt_app, _zlg_devices(), [], params={"vendor": "zlg"})
        assert dlg._current_vendor() == "zlg"

    def test_unknown_vendor_falls_back(self, qt_app):
        dlg = _make(qt_app, [_tosun_device()], [0], params={"vendor": "xxx"})
        assert dlg._current_vendor() == "tosun"

    def test_switch_to_zlg_refills_devices(self, qt_app):
        dlg = _make(qt_app, _zlg_devices(), [], vendor="tosun")
        # 切到 zlg：旧的 TOSUN 设备必须被换掉
        dlg._vendor_combo.setCurrentIndex(
            dlg._vendor_combo.findData("zlg"))
        names = [dlg._device_combo.itemData(i).name
                 for i in range(dlg._device_combo.count())
                 if dlg._device_combo.itemData(i) is not None]
        assert "USBCANFD-200U" in names
        assert "TC1034" not in names


class TestDevicesAndChannels:
    def test_tosun_uses_probed_channels(self, qt_app):
        dlg = _make(qt_app, [_tosun_device()], [0, 1], vendor="tosun")
        chans = [dlg._channel_combo.itemData(i)
                 for i in range(dlg._channel_combo.count())
                 if dlg._channel_combo.itemData(i) is not None]
        assert chans == [0, 1]

    def test_zlg_channels_from_model(self, qt_app):
        """ZLG 未探测也能填通道：通道数由型号决定"""
        dlg = _make(qt_app, _zlg_devices(), [], vendor="zlg")
        # 换到 200U（2 通道）验证按型号给出对应数量
        for i in range(dlg._device_combo.count()):
            dev = dlg._device_combo.itemData(i)
            if dev is not None and dev.name == "USBCANFD-200U":
                dlg._device_combo.setCurrentIndex(i)
                break
        assert dlg._channel_combo.count() == 2

    def test_zlg_model_change_updates_channels(self, qt_app):
        """换成 8 通道型号后，通道下拉必须变成 8 项"""
        dlg = _make(qt_app, _zlg_devices(), [], vendor="zlg")
        target = None
        for i in range(dlg._device_combo.count()):
            dev = dlg._device_combo.itemData(i)
            if dev is not None and dev.name == "USBCANFD-800U":
                target = i
                break
        assert target is not None
        dlg._device_combo.setCurrentIndex(target)
        assert dlg._channel_combo.count() == 8

    def test_tosun_no_devices_shows_hint(self, qt_app):
        dlg = _make(qt_app, [], [], vendor="tosun")
        text = dlg._device_combo.itemText(0)
        assert "未检测到" in text and "TOSUN" in text

    def test_channel_restored_from_params(self, qt_app):
        dlg = _make(qt_app, [_tosun_device()], [0, 1],
                    params={"channel": 1, "device_serial": "SN123"},
                    vendor="tosun")
        assert dlg._channel_combo.currentData() == 1

    def test_switch_to_zlg_builds_model_devices_without_scan(self, qt_app):
        """切到 ZLG：设备来自静态型号表，无需后台扫描，但调用方仍需重扫"""
        dlg = _make(qt_app, [_tosun_device()], [0], vendor="tosun")
        assert dlg.needs_rescan() is False
        dlg._vendor_combo.setCurrentIndex(dlg._vendor_combo.findData("zlg"))
        # ZLG 型号表是同步填的，不需要后台枚举；但调用方手上还是 TOSUN
        # 的设备列表，语义已失效，必须重扫（见 needs_rescan 的 docstring）
        assert dlg.needs_rescan() is True
        assert dlg._device_combo.count() == len(_zlg_devices())

    def test_switch_to_tosun_requires_rescan(self, qt_app):
        """切到 TOSUN：必须真实枚举硬件，标记重扫并清空旧设备"""
        dlg = _make(qt_app, _zlg_devices(), [], vendor="zlg")
        assert dlg.needs_rescan() is False
        dlg._vendor_combo.setCurrentIndex(dlg._vendor_combo.findData("tosun"))
        assert dlg.needs_rescan() is True
        # 旧厂商（ZLG）的型号条目必须全部消失，避免误选后打开错设备
        for i in range(dlg._device_combo.count()):
            assert dlg._device_combo.itemData(i) is None

    def test_switch_back_to_same_vendor_keeps_saved_choice(self, qt_app):
        """切到同厂商不触发重填，已保存的选择不该被清掉"""
        dlg = _make(qt_app, [_tosun_device()], [0, 1], vendor="tosun")
        dlg._vendor_combo.setCurrentIndex(dlg._vendor_combo.findData("tosun"))
        assert dlg.needs_rescan() is False
        assert dlg._channel_combo.currentData() == 0


class TestValidation:
    def test_ok_produces_vendor_field(self, qt_app):
        dlg = _make(qt_app, [_tosun_device()], [0, 1], vendor="tosun")
        dlg._req_edit.setText("0x725")
        dlg._res_edit.setText("0x7A5")
        dlg._on_ok()
        vals = dlg.get_values()
        assert vals is not None
        assert vals["vendor"] == "tosun"
        assert vals["channel"] == 0
        assert vals["resolved"]["req_id"] == 0x725

    def test_zlg_ok_without_serial(self, qt_app):
        """ZLG 无序列号，不能用 serial 作为「已配置」的判据"""
        dlg = _make(qt_app, _zlg_devices(), [], vendor="zlg")
        dlg._req_edit.setText("0x725")
        dlg._res_edit.setText("0x7A5")
        dlg._on_ok()
        vals = dlg.get_values()
        assert vals is not None
        assert vals["device_serial"] == ""
        assert vals["device_name"]
        assert vals["vendor"] == "zlg"

    def test_reject_when_no_device(self, qt_app):
        dlg = _make(qt_app, [], [], vendor="tosun")
        dlg._on_ok()
        assert dlg.get_values() is None
        assert "未检测到" in dlg._hint.text()

    def test_reject_zero_request_id(self, qt_app):
        dlg = _make(qt_app, [_tosun_device()], [0], vendor="tosun")
        dlg._req_edit.setText("0")
        dlg._on_ok()
        assert dlg.get_values() is None
        assert "请求 ID" in dlg._hint.text()

    def test_reject_no_channel(self, qt_app):
        dlg = _make(qt_app, [_tosun_device()], [], vendor="tosun")
        dlg._req_edit.setText("0x725")
        dlg._res_edit.setText("0x7A5")
        dlg._on_ok()
        assert dlg.get_values() is None

    def test_parse_id_variants(self):
        assert CanConfigDialog._parse_id("0x725") == (0x725, "")
        assert CanConfigDialog._parse_id("725") == (0x725, "")
        # 允许为空（响应 ID 可为空）时返回 0，不允许时给错误消息
        assert CanConfigDialog._parse_id("", allow_empty=True) == (0, "")
        assert CanConfigDialog._parse_id(None, allow_empty=True) == (0, "")
        assert CanConfigDialog._parse_id("", allow_empty=False)[0] is None
        val, err = CanConfigDialog._parse_id("zz")
        assert val is None and err
        val, err = CanConfigDialog._parse_id("-1")
        assert val is None and err
        # 边界：29 位扩展帧上限 0x1FFFFFFF 合法，越界必须报错而非静默截断
        assert CanConfigDialog._parse_id("0x1FFFFFFF") == (0x1FFFFFFF, "")
        val, err = CanConfigDialog._parse_id("0x20000000")
        assert val is None and err
        val, err = CanConfigDialog._parse_id("ffffffff")
        assert val is None and err


class TestBaudrateAndFd:
    def test_baudrate_options(self, qt_app):
        from app.core.services.can_models import CANDIDATE_BAUDRATES
        dlg = _make(qt_app, [_tosun_device()], [0], vendor="tosun")
        bauds = [dlg._baud_combo.itemData(i)
                 for i in range(dlg._baud_combo.count())]
        assert bauds == CANDIDATE_BAUDRATES

    def test_baudrate_restored(self, qt_app):
        dlg = _make(qt_app, [_tosun_device()], [0],
                    params={"baudrate": 250}, vendor="tosun")
        assert dlg._baud_combo.currentData() == 250

    def test_fd_flag_roundtrip(self, qt_app):
        dlg = _make(qt_app, [_tosun_device()], [0],
                    params={"use_fd": True}, vendor="tosun")
        assert dlg._fd_check.isChecked() is True
        dlg._req_edit.setText("0x725")
        dlg._res_edit.setText("0x7A5")
        dlg._on_ok()
        assert dlg.get_values()["use_fd"] is True
