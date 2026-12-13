"""快捷键编辑弹窗的往返测试

覆盖三类真实风险：
1. 加载已有快捷指令 → 各控件必须回填正确（含指令多行拆分）
2. 用户编辑后确定 → get_values() 必须返回编辑后的值
3. 非法输入（空名称/空指令）必须被拦下，不能产生脏数据
"""
import pytest


@pytest.fixture
def dialog_factory(qt_app):
    from app.core.models.shortcut import Shortcut
    from app.presentation.views.shortcut_edit_dialog import ShortcutEditDialog

    def make(shortcut=None):
        return ShortcutEditDialog(None, shortcut, group_id="g1")

    return make, Shortcut


def test_load_existing_shortcut_roundtrip(dialog_factory, qt_app):
    """已有快捷指令的字段必须完整回填"""
    make, Shortcut = dialog_factory
    sc = Shortcut(name="抓日志", commands=["adb logcat -c", "adb logcat"],
                  interval=1.5, loop_count=3)
    dlg = make(sc)
    assert dlg._name_edit.text() == "抓日志"
    assert dlg._commands_edit.toPlainText() == "adb logcat -c\nadb logcat"
    assert dlg._interval_spin.value() == pytest.approx(1.5)
    assert dlg._loop_spin.value() == 3


def test_new_shortcut_ok_returns_values(dialog_factory, qt_app):
    """新建：填完点确定，返回的 dict 内容与输入一致"""
    make, _ = dialog_factory
    dlg = make(None)
    dlg._name_edit.setText("重挂载")
    dlg._commands_edit.setPlainText("adb root\n\nadb remount\n")
    dlg._interval_spin.setValue(2.0)
    dlg._loop_spin.setValue(5)
    dlg._on_ok()
    vals = dlg.get_values()
    assert vals is not None
    assert vals["name"] == "重挂载"
    # 空行必须被剔除
    assert vals["commands"] == ["adb root", "adb remount"]
    assert vals["interval"] == pytest.approx(2.0)
    assert vals["loop_count"] == 5


def test_empty_name_rejected(dialog_factory, qt_app):
    """名称为空（或纯空白）必须拒绝，不能产生脏数据"""
    make, _ = dialog_factory
    dlg = make(None)
    dlg._name_edit.setText("   ")
    dlg._commands_edit.setPlainText("adb devices")
    dlg._on_ok()
    assert dlg.get_values() is None


def test_empty_commands_rejected(dialog_factory, qt_app):
    """指令全为空行必须拒绝"""
    make, _ = dialog_factory
    dlg = make(None)
    dlg._name_edit.setText("空指令")
    dlg._commands_edit.setPlainText("\n\n   \n")
    dlg._on_ok()
    assert dlg.get_values() is None


def test_edit_existing_preserves_and_updates(dialog_factory, qt_app):
    """编辑已有快捷指令：未改的字段保持原值，改动的字段生效"""
    make, Shortcut = dialog_factory
    sc = Shortcut(name="旧名", commands=["adb devices"],
                  interval=0.5, loop_count=1)
    dlg = make(sc)
    dlg._name_edit.setText("新名")
    dlg._on_ok()
    vals = dlg.get_values()
    assert vals["name"] == "新名"
    assert vals["commands"] == ["adb devices"]   # 未改动
    assert vals["interval"] == pytest.approx(0.5)
    assert vals["loop_count"] == 1
