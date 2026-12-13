"""串口连接设置弹窗的下拉项填充容错测试

背景：Qt 的 QComboBox.setCurrentText 在无匹配项时**静默失败**，不选中
任何项。若保存值类型/格式与选项文本不一致（典型：stopbits 存 float 1.0，
str() 得到 "1.0" 而选项是 "1"），配置会凭空丢失且无任何提示。
SerialConfigDialog._select_text 用 findText + fallback 兜住这种情况。
"""
import pytest


@pytest.fixture
def combo(qt_app):
    from app.presentation.widgets.styled_combo_box import StyledComboBox
    c = StyledComboBox()
    c.addItems(["5", "6", "7", "8"])
    return c


def test_select_text_exact_match(combo):
    from app.presentation.views.serial_config_dialog import SerialConfigDialog as D
    D._select_text(combo, "8", "5")
    assert combo.currentText() == "8"


def test_select_text_accepts_int(combo):
    """配置里存的是 int（bytesize=8），必须能选中 "8" 而非丢失"""
    from app.presentation.views.serial_config_dialog import SerialConfigDialog as D
    D._select_text(combo, 8, "5")
    assert combo.currentText() == "8"


def test_select_text_float_string_falls_back(combo):
    """stopbits 存 float 1.0 → "1.0"，选项里没有，必须回退 fallback 而不是空选"""
    from app.presentation.views.serial_config_dialog import SerialConfigDialog as D
    D._select_text(combo, 1.0, "8")
    assert combo.currentText() == "8"


def test_select_text_none_falls_back(combo):
    from app.presentation.views.serial_config_dialog import SerialConfigDialog as D
    D._select_text(combo, None, "7")
    assert combo.currentText() == "7"


def test_select_text_illegal_falls_back(combo):
    from app.presentation.views.serial_config_dialog import SerialConfigDialog as D
    D._select_text(combo, "abc", "6")
    assert combo.currentText() == "6"


def test_select_text_never_leaves_empty_selection(combo):
    """任何输入都不得留下「无选中项」状态"""
    from app.presentation.views.serial_config_dialog import SerialConfigDialog as D
    for val in (None, "", "zzz", 99, 1.5, object()):
        D._select_text(combo, val, "5")
        assert combo.currentText(), f"value={val!r} 导致空选中"


def test_dialog_survives_dirty_saved_params(qt_app):
    """脏配置（非法 bytesize/parity/stopbits/encoding/flow）打开不崩、不留空项"""
    from app.presentation.views.serial_config_dialog import SerialConfigDialog
    bad = {"port": "COM99", "baudrate": 9600, "bytesize": 99, "parity": "X",
           "stopbits": 1.0, "encoding": "bogus", "send_encoding": "nope",
           "flow": "bad", "dtr": False, "rts": True}
    dlg = SerialConfigDialog(None, [("COM3", "USB Serial")], bad)
    for name in ("_databits_combo", "_parity_combo", "_stopbits_combo",
                 "_encoding_combo", "_send_encoding_combo", "_flow_combo",
                 "_dtr_combo", "_rts_combo"):
        cb = getattr(dlg, name)
        assert cb.currentText(), f"{name} 处于空选中状态"
    assert dlg._dtr_combo.currentText() == "低"   # dtr=False 必须正确反映
    dlg.deleteLater()


def test_dialog_roundtrip_normal_params(qt_app):
    """正常配置确定后应原样往返，不被 _select_text 改坏"""
    from app.presentation.views.serial_config_dialog import SerialConfigDialog
    ok = {"port": "COM3", "baudrate": 115200, "bytesize": 8, "parity": "N",
          "stopbits": 1, "encoding": "auto", "send_encoding": "utf-8",
          "flow": "none", "dtr": True, "rts": True}
    dlg = SerialConfigDialog(None, [("COM3", "USB Serial")], ok)
    dlg._on_ok()
    v = dlg.get_values()
    assert v is not None
    for k in ("bytesize", "parity", "stopbits", "encoding",
              "send_encoding", "flow", "dtr", "rts"):
        assert v[k] == ok[k], f"{k}: {v[k]!r} != {ok[k]!r}"
