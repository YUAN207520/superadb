"""MonkeyPanel 布局拆分后的结构回归。

_init_ui 已拆为 _build_* 方法；本测试确保拆分后所有控件仍被创建、
关键属性仍存在（防止某段构建方法被漏调）。
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from app.presentation.views.monkey_panel import MonkeyPanel

EXPECTED_ATTRS = (
    # 顶栏
    "_scan_btn", "_scan_status", "_start_btn", "_stop_btn", "_quick_start_btn",
    # 进度行
    "_progress_label", "_timer_label",
    # 左列
    "_select_modules_btn", "_selected_label", "_log_view",
    # 右配置卡片
    "_events_combo", "_duration_combo", "_mode_combo",
    "_throttle_edit", "_seed_edit", "_window_edit",
    "_dir_edit", "_dir_btn", "_open_dir_btn",
    # 底部
    "_result_label",
)


@pytest.fixture
def panel(qt_app):
    cfg = MagicMock()
    cfg.get_monkey_dir.return_value = ""
    cfg.get_monkey_throttle.return_value = 1000
    cfg.get_monkey_seed.return_value = ""
    cfg.get_monkey_capture_window.return_value = 30
    cfg.get_monkey_mode.return_value = "random"
    cfg.get_monkey_event_count.return_value = 2000
    cfg.get_monkey_duration_min.return_value = 60
    p = MonkeyPanel(MagicMock(), cfg)
    yield p
    p.deleteLater()


def test_all_widgets_created(panel):
    """拆分后每个 section 的控件都必须存在"""
    missing = [n for n in EXPECTED_ATTRS if not hasattr(panel, n)]
    assert missing == [], f"拆分后丢失控件: {missing}"


def test_build_methods_are_called(panel):
    """_init_ui 必须把四个构建方法的结果真正装进布局树。

    验证方式：控件必须有父级（没 add 到布局的孤儿 QWidget 无 parent）。
    """
    for name in EXPECTED_ATTRS:
        w = getattr(panel, name)
        assert w.parent() is not None, f"{name} 未加入布局（无父级）"


def test_result_label_is_wordwrapped(panel):
    """底部摘要长文本必须换行，否则长路径会把面板撑宽"""
    assert panel._result_label.wordWrap() is True


def test_log_view_caps_block_count(panel):
    """日志窗口限行，防止长时运行（15 天）内存无限增长"""
    assert panel._log_view.maximumBlockCount() == 2000
