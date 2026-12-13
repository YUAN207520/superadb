"""SerialPanel 日志开关快照回归测试

背景：日志开关状态原先由 _write_log 直接读 QCheckBox.isChecked()。
QWidget 只保证 GUI 线程可安全访问，_write_log 虽目前只在主线程触发，
但一旦调用链变化（如将来从写线程/信号回调触达）会变成跨线程读控件。
改为锁保护的布尔快照，行为不变且线程安全。
"""
import contextlib

import pytest


@pytest.fixture
def panel(qt_app, tmp_config):
    from app.core.services.serial_service import SerialService
    from app.presentation.views.serial_panel import SerialPanel
    svc = SerialService()
    p = SerialPanel(svc, tmp_config)
    yield p
    with contextlib.suppress(Exception):
        p.shutdown()


def test_snapshot_defaults_off_and_follows_checkbox(panel):
    assert panel._log_save_enabled is False, "默认应关闭日志"

    panel._log_save_check.setChecked(True)
    qt_events = __import__("PySide6.QtWidgets", fromlist=["QApplication"])
    qt_events.QApplication.processEvents()
    assert panel._log_save_enabled is True, "勾选后快照必须同步"

    panel._log_save_check.setChecked(False)
    qt_events.QApplication.processEvents()
    assert panel._log_save_enabled is False, "取消勾选后快照必须同步"


def test_write_log_reads_snapshot_not_widget(panel, monkeypatch):
    """快照关闭时即使 checkbox 被强行置为勾选也不入队。

    证明 _write_log 的行为来自快照而非控件状态。
    """
    panel._log_save_enabled = False
    panel._log_save_check.blockSignals(True)
    panel._log_save_check.setChecked(True)   # 故意制造控件与快照不一致
    panel._log_save_check.blockSignals(False)
    try:
        panel._write_log("should-be-dropped", "RX: ")
        assert panel._log_queue.empty(), "快照关闭时不应入队"
    finally:
        panel._log_save_check.blockSignals(True)
        panel._log_save_check.setChecked(False)
        panel._log_save_check.blockSignals(False)


def test_write_log_enqueues_when_snapshot_on(panel):
    panel._log_save_enabled = True
    try:
        panel._write_log("hello", "RX: ")
        assert not panel._log_queue.empty(), "快照开启时应入队"
        line = panel._log_queue.get_nowait()
        assert "hello" in line
    finally:
        panel._log_save_enabled = False
