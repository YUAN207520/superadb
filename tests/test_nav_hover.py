"""回归：导航栏重复应用同名 QSS 不得触发 repolish

背景（真实缺陷）：QPushButton.setStyleSheet() 每次调用都会触发
StyleChange → unpolish/polish。Qt 在 repolish 时不重算 :hover 伪状态
（伪状态依赖鼠标移动事件），因此「鼠标正悬停在设置按钮上」时，
任何多余的 setStyleSheet（例如每次导航切换都重设一次）都会把
悬浮高亮刷掉，且鼠标不动就一直不恢复 —— 表现为「悬浮效果偶尔失效」。

修复：以内容签名为准去重，内容未变时跳过 setStyleSheet。
"""
import sys
from pathlib import Path

import pytest
from PySide6.QtCore import QEvent, QObject

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _PolishSpy(QObject):
    """统计控件收到的 StyleChange 次数（repolish 的可靠信号）"""

    def __init__(self):
        super().__init__()
        self.count = 0

    def eventFilter(self, obj, ev):
        if ev.type() == QEvent.StyleChange:
            self.count += 1
        return False


@pytest.fixture
def nav(qt_app):
    from app.presentation.widgets.side_nav_bar import SideNavBar
    bar = SideNavBar()
    yield bar
    bar.deleteLater()


def test_settings_qss_not_reapplied_when_unchanged(nav):
    """重复 set_active / apply_colors 不得重设设置按钮 QSS"""
    btn = nav._settings_btn
    first = btn.styleSheet()
    assert ":hover" in first, "设置按钮必须有 hover 样式"

    spy = _PolishSpy()
    btn.installEventFilter(spy)
    try:
        # 模拟反复切换导航（原缺陷路径）
        for i in range(6):
            nav.set_active(i)
        # 模拟主题重复应用（颜色未变）
        nav.apply_colors(dict(nav._colors))
        assert spy.count == 0, (
            f"样式未变时不应触发 repolish，实际触发 {spy.count} 次"
        )
    finally:
        btn.removeEventFilter(spy)


def test_nav_group_qss_not_reapplied_when_unchanged(nav):
    """分组内功能按钮同样不得被重复 repolish"""
    group = nav._adb_group
    btn = nav._nav_buttons[0]
    spy = _PolishSpy()
    btn.installEventFilter(spy)
    try:
        for _ in range(5):
            group.apply_colors(dict(nav._colors))
        assert spy.count == 0, (
            f"分组样式未变时不应 repolish，实际 {spy.count} 次"
        )
    finally:
        btn.removeEventFilter(spy)


def test_settings_qss_updated_when_accent_changes(nav):
    """强调色真的变了必须刷新样式（去重不能把正确更新也挡掉）"""
    btn = nav._settings_btn
    before = btn.styleSheet()
    nav.apply_colors({"accent": "#FF5722"})
    after = btn.styleSheet()
    assert after != before, "accent 变化后设置按钮样式必须更新"
    assert "#FF5722" in after


def test_nav_bar_self_qss_not_reapplied_when_unchanged(nav):
    """导航栏自身 QSS 会级联 repolish 整棵子树，同样必须去重"""
    spy = _PolishSpy()
    nav.installEventFilter(spy)
    try:
        for _ in range(5):
            nav.apply_colors(dict(nav._colors))
        assert spy.count == 0, (
            f"导航栏 QSS 未变时不应 repolish，实际 {spy.count} 次"
        )
    finally:
        nav.removeEventFilter(spy)


def test_new_item_gets_group_style(nav):
    """apply_colors 之后新加的按钮必须继承分组样式（否则是裸默认外观）"""
    new_btn = nav._serial_group.add_item("新增项", 99)
    try:
        assert new_btn.styleSheet() == nav._serial_group._applied_item_qss
        assert ":hover" in new_btn.styleSheet()
    finally:
        new_btn.setParent(None)
        new_btn.deleteLater()


def test_settings_qss_has_checked_state(nav):
    """设置按钮必须是 checkable 且有 :checked 样式，否则点进设置页没有选中反馈"""
    btn = nav._settings_btn
    assert btn.isCheckable(), "设置按钮必须可选中，才能显示选中态"
    assert ":checked" in btn.styleSheet(), "设置按钮 QSS 必须包含 :checked 分支"


def test_settings_checked_state_follows_set_active(nav):
    """set_active 传入设置页索引时点亮设置按钮，切走后熄灭"""
    btn = nav._settings_btn
    nav.set_active(0, settings_index=7)
    assert not btn.isChecked(), "停留在功能页时设置按钮不应选中"

    nav.set_active(7, settings_index=7)
    assert btn.isChecked(), "进入设置页后设置按钮必须点亮"

    nav.set_active(3, settings_index=7)
    assert not btn.isChecked(), "离开设置页后设置按钮必须熄灭"


def test_settings_not_checked_when_settings_index_omitted(nav):
    """不传 settings_index（设置面板未入栈）时不得点亮设置按钮"""
    btn = nav._settings_btn
    for i in range(0, 8):
        nav.set_active(i)
        assert not btn.isChecked(), f"index={i} 时设置按钮被误点亮"


def test_nav_style_has_no_left_border(nav):
    """hover 样式不得使用单侧 border-left：圆角 + 单侧直边会画出半截弧（视觉伪影）"""
    from app.presentation.widgets import side_nav_bar as snb
    assert "border-left" not in nav._settings_btn.styleSheet()
    assert "border-left" not in nav._nav_buttons[0].styleSheet()
    assert snb.NAV_HOVER_BG_STRONG in nav._settings_btn.styleSheet()
    assert snb.NAV_HOVER_BG_STRONG in nav._nav_buttons[0].styleSheet()


@pytest.mark.parametrize("which", ["settings", "item"])
def test_hover_rule_declared_last(nav, which):
    """:hover 必须是最后一个伪状态规则块

    QSS 层叠：特异性相同时后定义者胜出，而 :hover 与 :checked 特异性相同。
    若 :hover 写在 :checked 之前，按钮处于选中态时 :checked 的
    background-color 会盖掉悬停底色 —— 表现为「鼠标在按钮上却无悬浮效果」，
    切到未选中页面时又正常，即用户反馈的「偶尔失效」。
    """
    sheet = (nav._settings_btn.styleSheet() if which == "settings"
             else nav._nav_buttons[0].styleSheet())
    hover_at = sheet.find("QPushButton:hover")
    checked_at = sheet.find("QPushButton:checked")
    pressed_at = sheet.find("QPushButton:pressed")
    assert hover_at > 0, "必须定义 :hover"
    assert hover_at > checked_at, ":hover 必须晚于 :checked 定义"
    assert hover_at > pressed_at, ":hover 必须晚于 :pressed 定义"


@pytest.mark.parametrize("which", ["settings", "item"])
def test_hover_sets_background(nav, which):
    """悬停必须给出可见的背景色变化（不能只改边框/字色）"""
    from app.presentation.widgets import side_nav_bar as snb
    sheet = (nav._settings_btn.styleSheet() if which == "settings"
             else nav._nav_buttons[0].styleSheet())
    start = sheet.find("QPushButton:hover")
    end = sheet.find("}", start)
    block = sheet[start:end]
    assert "background-color" in block, "悬停块必须设置 background-color"
    assert snb.NAV_HOVER_BG_STRONG in block
