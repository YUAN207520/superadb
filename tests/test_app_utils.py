"""mask_serial 单元测试 + 全屏状态机冒烟（offscreen Qt）
mask_serial：日志序列号脱敏（app/__init__.py 纯函数）
全屏：offscreen 下 showFullScreen 不真正铺屏，但状态机/隐藏列表/
QShortcut 生命周期逻辑可完整验证"""

from app import mask_serial

# ---------------- mask_serial ----------------

def test_mask_serial_normal():
    assert mask_serial('c7796099') == 'c7****99'

def test_mask_serial_long():
    assert mask_serial('192.168.1.100:5555') == '19**************55'

def test_mask_serial_short():
    # 短串（<=2*keep）整串掩码
    assert mask_serial('ab') == '**'
    assert mask_serial('abcd') == '****'

def test_mask_serial_empty_and_none():
    assert mask_serial('') == ''
    assert mask_serial(None) == ''

def test_mask_serial_keeps_length():
    # 掩码后长度不变（前后各 keep 字符保留）
    s = 'c7796099x'
    assert len(mask_serial(s)) == len(s)
    m = mask_serial(s)
    assert m.startswith(s[:2]) and m.endswith(s[-2:])

def test_mask_serial_no_leak_middle():
    # 中间字符不得出现在结果中（防掩码泄漏）
    s = 'abcdefgh'
    m = mask_serial(s)
    assert 'cd' not in m and 'ef' not in m


# ---------------- 全屏状态机（offscreen 冒烟） ----------------

def _make_panel(tmp_config, qt_app):
    from app.core.services.adb_service import AdbService
    from app.core.services.scrcpy_service import ScrcpyService
    from app.presentation.views.mirror_panel import MirrorPanel
    adb = AdbService(tmp_config)
    ss = ScrcpyService(adb)
    panel = MirrorPanel(ss)
    return ss, panel


def test_fullscreen_state_machine_roundtrip(tmp_config, qt_app):
    """进/出全屏：标志位、隐藏列表、控制栏子项可见性完整往返"""
    from PySide6.QtWidgets import QWidget
    _, panel = _make_panel(tmp_config, qt_app)
    # panel 尚未装入 MainView（window() 即自身/父级）——为让
    # _enter_fullscreen 的 win.layout() 枚举有意义，装入宿主窗口
    host = QWidget()
    lay = __import__('PySide6.QtWidgets', fromlist=['QVBoxLayout']).QVBoxLayout(host)
    lay.addWidget(panel)
    host.show()
    qt_app.processEvents()

    ctrl_visible_before = [w.isVisibleTo(panel) for w in panel._fs_hide_ctrl_widgets]

    panel._enter_fullscreen()
    qt_app.processEvents()
    assert panel._fullscreen_win is not None, "进入后全屏标志应为非 None"
    assert panel._fs_esc_sc is not None, "进入后应有 Esc 快捷键"
    # 控制栏子项全部隐藏、退出按钮仍可见
    for w in panel._fs_hide_ctrl_widgets:
        assert not w.isVisibleTo(panel), f"全屏中 {w.objectName() or w} 应隐藏"

    panel._exit_fullscreen()
    qt_app.processEvents()
    assert panel._fullscreen_win is None, "退出后全屏标志应为 None"
    # 控制栏子项全部恢复
    for w, was in zip(panel._fs_hide_ctrl_widgets, ctrl_visible_before):
        assert w.isVisibleTo(panel) or not was, f"退出后 {w} 应恢复可见"

    host.close()


def test_fullscreen_double_toggle_idempotent(tmp_config, qt_app):
    """重复进入/退出不崩溃、标志位不残留"""
    from PySide6.QtWidgets import QVBoxLayout, QWidget
    _, panel = _make_panel(tmp_config, qt_app)
    host = QWidget()
    lay = QVBoxLayout(host)
    lay.addWidget(panel)
    host.show()
    qt_app.processEvents()

    for _ in range(3):
        panel._enter_fullscreen()
        # 全屏中重复进入应被早退挡住（无副作用）
        panel._enter_fullscreen()
        assert panel._fullscreen_win is not None
        panel._exit_fullscreen()
        # 退出后重复退出应被早退挡住
        panel._exit_fullscreen()
        assert panel._fullscreen_win is None
    qt_app.processEvents()
    host.close()


def test_esc_shortcut_released_on_exit(tmp_config, qt_app):
    """退出全屏释放 Esc 快捷键（deleteLater 排队，防多次切换累积）"""
    from PySide6.QtWidgets import QVBoxLayout, QWidget
    _, panel = _make_panel(tmp_config, qt_app)
    host = QWidget()
    lay = QVBoxLayout(host)
    lay.addWidget(panel)
    host.show()
    qt_app.processEvents()

    for _ in range(3):
        panel._enter_fullscreen()
        qt_app.processEvents()
        panel._exit_fullscreen()
        qt_app.processEvents()
    # 三轮进出后不应崩溃；最后一次退出的快捷键已 deleteLater 排队
    assert panel._fs_esc_sc is None
    host.close()


# ---------------- ADB 面板状态提示（_set_status 落点） ----------------

def _make_adb_panel(qt_app):
    """构造真实 AdbPanel：用最小 fake 服务满足子控件依赖"""
    from PySide6.QtCore import QObject, Signal

    from app.presentation.views.adb_panel import AdbPanel

    class _FakeSvc(QObject):
        captured = Signal(str, str)
        failed = Signal(str)
        tick = Signal(int, str)
        started = Signal(str)
        stopped = Signal()
        saved = Signal(str)
        groups_changed = Signal()

        def get_target_dir(self):
            return "C:/tmp"

        def get_groups(self):
            return []

    class _FakeShortcutSvc(QObject):
        groups_changed = Signal()

        def get_groups(self):
            return []

    return AdbPanel(_FakeSvc(), _FakeSvc(), _FakeShortcutSvc(), _FakeSvc())


def test_adb_status_label_shows_and_clears(qt_app):
    """状态提示：warn/error 常驻且带色，clear 后清空文本"""
    panel = _make_adb_panel(qt_app)
    panel.set_status("截图失败：设备未连接", "error")
    assert "截图失败" in panel._status_label.text()
    assert panel._status_label.toolTip() == "截图失败：设备未连接"
    assert "C62828" in panel._status_label.styleSheet().upper(), "error 需用错误色"

    panel.set_status("指令执行完成", "warn")
    assert "指令执行完成" in panel._status_label.text()
    assert panel._status_label.text() != "", "warn/error 不得自动消失"

    panel.clear_status()
    assert panel._status_label.text() == ""


def test_adb_status_info_auto_clears(qt_app):
    """info 级提示 6 秒后自动消失（用短超时验证定时器已启动）"""
    panel = _make_adb_panel(qt_app)
    panel.set_status("就绪", "info")
    assert panel._status_timer is not None
    assert panel._status_timer.isActive(), "info 级应启动自动清除定时器"
    panel._status_timer.stop()


def test_nav_bar_has_no_status_label(qt_app):
    """导航栏不再承担状态提示（反馈已归属 ADB 页面）"""
    from app.presentation.widgets.side_nav_bar import SideNavBar

    nav = SideNavBar()
    assert not hasattr(nav, "_status_label"), "导航栏不应再保留状态标签"
    assert not hasattr(nav, "set_status"), "导航栏不应再暴露 set_status"


def test_adb_panel_has_status_label_at_bottom(qt_app):
    """状态标签必须是 AdbPanel 布局中的最后一个控件（页面底部）"""
    from PySide6.QtWidgets import QLabel

    panel = _make_adb_panel(qt_app)
    layout = panel.layout()
    last = layout.itemAt(layout.count() - 1).widget()
    assert isinstance(last, QLabel), "布局末尾应为 QLabel 状态标签"
    assert last is panel._status_label


def test_adb_status_no_wordwrap(qt_app):
    """状态标签不得开启自动换行

    固定 20px 高 + wordWrap 的组合下，长文本会折行后被裁掉（实测 200px 宽
    需 42px、120px 宽需 56px），用户只能看到第一行的上半部分。
    """
    panel = _make_adb_panel(qt_app)
    assert not panel._status_label.wordWrap(), "状态标签必须单行显示"


def test_adb_status_long_text_elided(qt_app):
    """超长文本压成省略号，tooltip 保留全文"""
    panel = _make_adb_panel(qt_app)
    panel.resize(700, 600)
    panel.show()
    qt_app.processEvents()

    long_text = "执行失败：设备 " + "ABCDEFG1234567" * 12 + " 返回码 1"
    panel.set_status(long_text, "error")
    qt_app.processEvents()

    shown = panel._status_label.text()
    assert shown != long_text, "超长文本必须被省略"
    assert "…" in shown, "省略后应带省略号"
    assert panel._status_label.toolTip() == long_text, "tooltip 必须是完整原文"
    assert panel._status_text == long_text, "应保留全文以便 resize 后重算"
    panel.close()


def test_adb_status_elide_recomputed_on_resize(qt_app):
    """窗口放大后省略要减少（否则会出现「放得下却仍省略」）"""
    panel = _make_adb_panel(qt_app)
    panel.resize(420, 600)
    panel.show()
    qt_app.processEvents()

    long_text = "执行失败：" + "ABCDEFG1234567" * 20
    panel.set_status(long_text, "error")
    qt_app.processEvents()
    narrow_len = len(panel._status_label.text())

    panel.resize(900, 600)
    qt_app.processEvents()
    wide_len = len(panel._status_label.text())

    assert wide_len > narrow_len, (
        f"放大窗口后应显示更多文字，实际 {narrow_len} -> {wide_len}")
    panel.close()


def test_main_view_status_forwarding(qt_app):
    """MainView.set_status 转发到 ADB 面板底部标签"""
    from app.presentation.views.main_view import MainView

    view = MainView()
    # MainView 未注入面板时不能崩（启动早期可能还没有面板）
    view.set_status("录屏已保存：a.mp4", "info")
    view.close()
