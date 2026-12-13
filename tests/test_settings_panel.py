"""设置页测试：分区结构、读写往返、恢复默认、配置联动

不测像素外观——本环境无法模拟真实鼠标悬浮（见 test_nav_hover 注释），
只验证结构与数据流是否正确。
"""

import pytest
from PySide6.QtWidgets import QGroupBox, QLabel


@pytest.fixture
def settings_panel(qt_app, tmp_config):
    """构造设置页：用真实 ConfigService + ThemeService，adb/autostart 用替身"""
    from app.core.services.theme_service import ThemeService
    from app.presentation.views.settings_panel import SettingsPanel

    class _FakeAdb:
        def validate_path(self, p):
            return True

        def test_connection(self, p=None):
            return True, "ok"

    class _FakeAutostart:
        def __init__(self):
            self.enabled = False

        def is_enabled(self):
            return self.enabled

        def enable(self):
            self.enabled = True
            return True

        def disable(self):
            self.enabled = False
            return True

    theme = ThemeService()
    theme.set_config_service(tmp_config)
    panel = SettingsPanel(tmp_config, theme, _FakeAutostart(), _FakeAdb())
    yield panel
    panel.deleteLater()


def _group_titles(panel):
    return [b.title() for b in panel.findChildren(QGroupBox)]


def test_sections_exist(settings_panel):
    """设置项按功能分区，分区标题齐全"""
    titles = _group_titles(settings_panel)
    for expected in ("通用", "ADB", "存储位置", "性能", "关于"):
        assert expected in titles, f"缺少分区：{expected}"


def test_section_order_is_logical(settings_panel):
    """分区顺序：通用 → ADB → 存储位置 → 性能 → 关于"""
    titles = _group_titles(settings_panel)
    assert titles == ["通用", "ADB", "存储位置", "性能", "关于"]


def test_all_controls_present(settings_panel):
    """每个配置项都有对应控件"""
    p = settings_panel
    assert p._adb_edit is not None
    assert p._timeout_spin is not None
    assert p._screenshot_edit is not None
    assert p._record_edit is not None
    assert p._theme_combo is not None
    assert p._top_check is not None
    assert p._tray_check is not None
    assert p._autostart_check is not None
    assert p._poll_active_spin is not None
    assert p._poll_idle_spin is not None
    assert p._console_spin is not None
    assert p._version_label is not None


def test_load_values_reflects_config(settings_panel, tmp_config):
    """load_values 必须把配置回填到控件"""
    tmp_config.set_adb_path("D:/tools/adb.exe")
    tmp_config.set("always_on_top", True)
    tmp_config.set_close_to_tray(True)
    tmp_config.set_adb_timeout(75)
    tmp_config.set_poll_interval_active(8000)
    tmp_config.set_poll_interval_idle(30000)
    tmp_config.set_console_max_lines(2000)

    settings_panel.load_values()

    assert settings_panel._adb_edit.text() == "D:/tools/adb.exe"
    assert settings_panel._top_check.isChecked() is True
    assert settings_panel._tray_check.isChecked() is True
    assert settings_panel._timeout_spin.value() == 75
    # 毫秒 → 秒
    assert settings_panel._poll_active_spin.value() == 8
    assert settings_panel._poll_idle_spin.value() == 30
    assert settings_panel._console_spin.value() == 2000


def test_collect_values_converts_units(settings_panel):
    """界面秒 → 配置毫秒，避免单位混淆导致轮询变成 3ms"""
    settings_panel._poll_active_spin.setValue(5)
    settings_panel._poll_idle_spin.setValue(20)
    values, _ = settings_panel.collect_values()
    assert values["poll_interval_active"] == 5000
    assert values["poll_interval_idle"] == 20000


def test_collect_values_contains_all_new_keys(settings_panel):
    values, _ = settings_panel.collect_values()
    for key in ("close_to_tray", "adb_timeout", "poll_interval_active",
                "poll_interval_idle", "console_max_lines"):
        assert key in values, f"collect_values 缺少键：{key}"


def test_roundtrip_load_save_load(settings_panel, tmp_config):
    """改控件 → collect → 写配置 → load 回来值不变（防单侧遗漏）"""
    settings_panel._tray_check.setChecked(True)
    settings_panel._timeout_spin.setValue(120)
    settings_panel._poll_active_spin.setValue(2)
    settings_panel._poll_idle_spin.setValue(60)
    settings_panel._console_spin.setValue(10000)

    values, _ = settings_panel.collect_values()
    tmp_config.set_close_to_tray(values["close_to_tray"])
    tmp_config.set_adb_timeout(values["adb_timeout"])
    tmp_config.set_poll_interval_active(values["poll_interval_active"])
    tmp_config.set_poll_interval_idle(values["poll_interval_idle"])
    tmp_config.set_console_max_lines(values["console_max_lines"])

    # 先打乱控件，再 load，确认真的从配置回填
    settings_panel._tray_check.setChecked(False)
    settings_panel._timeout_spin.setValue(5)
    settings_panel._poll_active_spin.setValue(1)
    settings_panel._poll_idle_spin.setValue(1)
    settings_panel._console_spin.setValue(200)
    settings_panel.load_values()

    assert settings_panel._tray_check.isChecked() is True
    assert settings_panel._timeout_spin.value() == 120
    assert settings_panel._poll_active_spin.value() == 2
    assert settings_panel._poll_idle_spin.value() == 60
    assert settings_panel._console_spin.value() == 10000


def test_no_fixed_height_on_wordwrap_labels(settings_panel):
    """设置页不得出现「固定高度 + 自动换行」的标签组合。

    wordWrap 开启后长文本会折成 2~3 行，而固定高度只画得下第一行，
    其余被裁掉（ADB 状态栏曾因此显示不全）。
    """
    for lab in settings_panel.findChildren(QLabel):
        if lab.wordWrap():
            assert lab.minimumHeight() != lab.maximumHeight(), (
                f"标签开启了自动换行又限制了固定高度：{lab.text()!r}")


def test_save_signal_emits_values(settings_panel, qt_app):
    """点保存发出完整设置字典"""

    captured = []
    settings_panel.save_requested.connect(captured.append)
    settings_panel._tray_check.setChecked(True)
    settings_panel._on_save()
    qt_app.processEvents()

    assert len(captured) == 1
    assert captured[0]["close_to_tray"] is True


def test_reset_emits_signal(settings_panel, monkeypatch, qt_app):
    """恢复默认：确认后发出 reset_requested"""
    import app.presentation.views.settings_panel as sp

    # 跳过二次确认（真实弹窗会阻塞测试）；patch 统一封装而非 QMessageBox.question，
    # 否则 ask_confirm 内部走 box.exec() 会真弹模态框卡死测试
    monkeypatch.setattr(sp.ui_helpers, "ask_confirm", lambda *a, **k: True)

    fired = []
    settings_panel.reset_requested.connect(lambda: fired.append(1))
    settings_panel._on_reset()
    qt_app.processEvents()
    assert fired == [1]


def test_reset_aborts_when_declined(settings_panel, monkeypatch, qt_app):
    """二次确认点「否」时不得重置"""
    import app.presentation.views.settings_panel as sp

    monkeypatch.setattr(sp.ui_helpers, "ask_confirm", lambda *a, **k: False)

    fired = []
    settings_panel.reset_requested.connect(lambda: fired.append(1))
    settings_panel._on_reset()
    qt_app.processEvents()
    assert fired == []


def test_spin_ranges_guard_invalid_input(settings_panel):
    """数值输入的上下限必须与配置层的夹取范围一致"""
    p = settings_panel
    assert p._timeout_spin.minimum() >= 5
    assert p._timeout_spin.maximum() <= 300
    assert p._poll_active_spin.minimum() >= 1
    assert p._poll_idle_spin.maximum() >= 300
    assert p._console_spin.minimum() >= 200


def test_version_shown_in_about(settings_panel):
    """关于区必须显示版本号（用户报障时需要确认版本）"""
    from app import __version__

    assert __version__ in settings_panel._version_label.text()


def test_config_path_shown(settings_panel, tmp_config):
    """存储位置区显示配置文件完整路径"""
    assert settings_panel._about_path.text() == tmp_config.get_db_path()


def test_mirror_idle_timeout_control_present(settings_panel):
    """投屏空闲超时必须有对应控件"""
    assert settings_panel._mirror_idle_spin is not None


def test_mirror_idle_timeout_roundtrip(settings_panel, tmp_config):
    """投屏空闲超时：改控件 → collect → 写配置 → load 回来值不变"""
    settings_panel._mirror_idle_spin.setValue(20)
    values, _ = settings_panel.collect_values()
    assert values["mirror_idle_timeout"] == 20

    tmp_config.set_mirror_idle_timeout(values["mirror_idle_timeout"])
    settings_panel._mirror_idle_spin.setValue(1)   # 先打乱
    settings_panel.load_values()
    assert settings_panel._mirror_idle_spin.value() == 20


def test_mirror_idle_timeout_range(settings_panel):
    """控件范围必须与配置层夹取范围一致（1~60 分钟）"""
    assert settings_panel._mirror_idle_spin.minimum() == 1
    assert settings_panel._mirror_idle_spin.maximum() == 60
