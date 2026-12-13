"""ui_helpers 消息框统一入口：owner 策略与确认语义。

为何要测：这些函数是所有面板的用户可见反馈出口，一旦 owner 选择错误，
消息框会被压在主窗口后面（用户以为程序卡住）；ask_confirm 的默认按钮
若变成「是」，误触回车就会执行高危操作。
"""
from __future__ import annotations

from PySide6.QtWidgets import QMainWindow, QWidget

from app.presentation.widgets import ui_helpers


def test_owner_prefers_top_level_window(qt_app):
    """嵌入 QStackedWidget 的面板：owner 必须是顶层窗口，不是面板本身。"""
    win = QMainWindow()
    inner = QWidget(win)
    win.setCentralWidget(inner)
    assert ui_helpers._owner(inner) is win
    win.deleteLater()


def test_owner_falls_back_to_widget_when_no_window(qt_app):
    """独立 widget（window() 返回自身）时直接用自身。"""
    w = QWidget()
    assert ui_helpers._owner(w) is w
    w.deleteLater()


def test_owner_survives_broken_object(qt_app):
    """传入无 window() 方法的对象时不抛异常，退回原对象。"""
    class _Bare:
        pass

    obj = _Bare()
    assert ui_helpers._owner(obj) is obj


def test_show_helpers_accept_plain_widget(qt_app, monkeypatch):
    """show_info/warning/error 走同一条 owner 路径，不得抛异常。"""
    from PySide6.QtWidgets import QMessageBox

    calls = []
    for name in ("information", "warning", "critical"):
        monkeypatch.setattr(
            QMessageBox, name,
            staticmethod(lambda *a, _n=name, **k: calls.append((_n, a))))

    w = QWidget()
    ui_helpers.show_info(w, "标题", "正文")
    ui_helpers.show_warning(w, "标题", "正文")
    ui_helpers.show_error(w, "标题", "正文")
    assert [c[0] for c in calls] == ["information", "warning", "critical"]
    # 第一个位置参数必须是 owner widget
    assert all(c[1][0] is w for c in calls)
    w.deleteLater()


def test_ask_confirm_returns_true_on_yes(qt_app, monkeypatch):
    """点「确定」返回 True；默认按钮必须是「取消」以防误触回车。"""
    from PySide6.QtWidgets import QMessageBox

    captured = {}

    def fake_exec(self):
        default = self.defaultButton()
        captured["default_text"] = default.text() if default else None
        # 找到 YesRole 按钮并模拟点击它
        for b in self.buttons():
            if self.buttonRole(b) == QMessageBox.YesRole:
                self._fake_clicked = b
                return 0
        raise AssertionError("未找到 YesRole 按钮")

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    monkeypatch.setattr(QMessageBox, "clickedButton",
                        lambda self: getattr(self, "_fake_clicked", None))

    assert ui_helpers.ask_confirm(QWidget(), "t", "m") is True
    assert captured["default_text"] == "取消", "默认按钮必须是取消"


def test_ask_confirm_returns_false_when_cancelled(qt_app, monkeypatch):
    """用户点「取消」时返回 False。"""
    from PySide6.QtWidgets import QMessageBox

    def fake_exec(self):
        for b in self.buttons():
            if self.buttonRole(b) == QMessageBox.NoRole:
                self._fake_clicked = b
                return 0
        raise AssertionError("未找到 NoRole 按钮")

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    monkeypatch.setattr(QMessageBox, "clickedButton",
                        lambda self: getattr(self, "_fake_clicked", None))

    assert ui_helpers.ask_confirm(QWidget(), "t", "m") is False


def test_ask_confirm_uses_custom_button_text(qt_app, monkeypatch):
    """自定义按钮文案（如「清空」「写入」）必须生效。"""
    from PySide6.QtWidgets import QMessageBox

    texts = []

    def fake_exec(self):
        texts.extend(b.text() for b in self.buttons())
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    monkeypatch.setattr(QMessageBox, "clickedButton", lambda self: None)

    ui_helpers.ask_confirm(QWidget(), "t", "m",
                           yes_text="清空", no_text="算了")
    assert texts == ["清空", "算了"]
