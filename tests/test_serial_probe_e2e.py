"""端到端验证：清屏 -> 探测回车 -> 提示符更新 的完整链路"""
import pytest
from PySide6.QtTest import QTest


@pytest.fixture
def panel(qt_app, tmp_config):
    from app.core.services.serial_service import SerialService
    from app.presentation.views.serial_panel import SerialPanel
    p = SerialPanel(SerialService(), tmp_config)
    yield p
    p.shutdown()


def test_probe_fires_when_prompt_stays_placeholder(panel, qt_app):
    """清屏后若停在占位符，120ms 后必须向设备发一个裸回车"""
    svc = panel._svc
    sent = []
    svc.send_async = lambda text, **kw: sent.append((text, kw)) or True
    svc.is_open = lambda: True

    assert panel._console.PROMPT == panel._console.DEFAULT_PROMPT
    panel._schedule_prompt_probe()
    QTest.qWait(300)          # 超过 120ms

    assert len(sent) == 1, sent
    text, kw = sent[0]
    assert text == ""
    assert kw.get("newline") == "\r"


def test_probe_skipped_when_same_batch_has_real_prompt(panel, qt_app):
    """清屏与真实提示符同批到达时，不得再向设备发回车

    在 vi/top 等全屏程序里注入回车会破坏用户正在编辑的内容。
    """
    svc = panel._svc
    sent = []
    svc.send_async = lambda text, **kw: sent.append((text, kw)) or True
    svc.is_open = lambda: True

    panel._on_data_received("\x1b[H\x1b[Jconsole:/ $")
    assert panel._console.PROMPT.endswith("$")

    QTest.qWait(300)
    assert sent == [], f"已有真实提示符却仍发了探测：{sent}"


def test_probe_skipped_when_disconnected(panel, qt_app):
    """未连接时不得发探测（send_async 会报错刷屏）"""
    svc = panel._svc
    sent = []
    svc.send_async = lambda text, **kw: sent.append((text, kw)) or True
    svc.is_open = lambda: False

    panel._schedule_prompt_probe()
    QTest.qWait(300)
    assert sent == []


def test_probe_timer_cancelled_on_disconnect(panel, qt_app):
    """断开时取消等待中的探测，避免重连后误发到新设备"""
    svc = panel._svc
    sent = []
    svc.send_async = lambda text, **kw: sent.append((text, kw)) or True
    svc.is_open = lambda: True

    panel._schedule_prompt_probe()
    panel._on_disconnected()
    QTest.qWait(300)
    assert sent == [], f"断开后仍发了探测：{sent}"


def test_clear_screen_resets_prompt_and_shows_readable_text(panel, qt_app):
    """清屏行显示为可读提示，且本地提示符失效"""
    panel._console.detect_prompt("console:/ #")
    panel._console.refresh_prompt()
    assert panel._console.PROMPT.endswith("#")

    panel._on_data_received("\x1b[H\x1b[J")
    assert panel._console.PROMPT == panel._console.DEFAULT_PROMPT
    text = panel._console.toPlainText()
    assert "终端控制" in text
    assert "\\x1B[" not in text      # 已是可读形式，不是转义天书
