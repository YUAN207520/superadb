"""截图控件剪贴板行为测试（offscreen Qt）

不触发真实 ADB：直接向 ScreenshotService 的信号注入结果，
验证控件对「截图成功」的响应（剪贴板写入与失败降级提示）。
"""

from pathlib import Path

from PIL import Image
from PySide6.QtWidgets import QApplication

from app.core.services.adb_service import AdbService
from app.core.services.screenshot_service import ScreenshotService
from app.presentation.views.screenshot_widget import ScreenshotWidget


def _make_widget(tmp_config, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    svc = ScreenshotService(AdbService(tmp_config), tmp_config)
    widget = ScreenshotWidget(svc)
    return svc, widget


def _make_png(tmp_path, size=(32, 24)):
    path = tmp_path / "shot.png"
    img = Image.new("RGB", size, (10, 120, 200))
    img.save(path, "PNG")
    return path


def test_captured_writes_image_to_clipboard(tmp_config, tmp_path, qt_app, monkeypatch):
    svc, widget = _make_widget(tmp_config, tmp_path, monkeypatch)
    QApplication.clipboard().clear()
    png = _make_png(tmp_path)

    svc.captured.emit(str(png))

    clip = QApplication.clipboard().image()
    assert not clip.isNull(), "截图成功信号后剪贴板应包含图片"
    assert (clip.width(), clip.height()) == (32, 24)
    assert "剪贴板" in widget._dir_label.text()


def test_captured_invalid_file_keeps_clipboard_and_reports(
    tmp_config, tmp_path, qt_app, monkeypatch
):
    """文件不可解码时：不抛异常、不污染剪贴板，且给出可见提示"""
    svc, widget = _make_widget(tmp_config, tmp_path, monkeypatch)
    QApplication.clipboard().clear()
    bad = tmp_path / "bad.png"
    bad.write_bytes(b"not a png")

    svc.captured.emit(str(bad))

    assert QApplication.clipboard().image().isNull(), "解码失败不得写入剪贴板"
    assert "失败" in widget._dir_label.text()
    # 按钮状态仍应复位（该信号的既有职责不被新槽破坏）
    assert widget._capture_btn.isEnabled()


def test_failed_signal_does_not_touch_clipboard(tmp_config, tmp_path, qt_app, monkeypatch):
    svc, widget = _make_widget(tmp_config, tmp_path, monkeypatch)
    QApplication.clipboard().clear()

    svc.failed.emit("模拟失败")

    assert QApplication.clipboard().image().isNull()
    assert widget._capture_btn.isEnabled()
    assert "剪贴板" not in widget._dir_label.text()
