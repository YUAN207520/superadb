"""诊断面板用例树渲染回归测试"""
import pytest
from PySide6.QtCore import Qt

from app.core.services.diag_test_service import PROTO_MCU, PROTO_UDS


@pytest.fixture
def diag_panel(qt_app):
    from app.core.services.serial_service import SerialService
    from app.presentation.views.diag_panel import DiagPanel

    class FakeCfg:
        def __init__(self):
            self._d = {}

        def get(self, k, d=None):
            return self._d.get(k, d)

        def set(self, k, v):
            self._d[k] = v

    panel = DiagPanel(SerialService(), FakeCfg())
    yield panel
    panel._test_svc.shutdown()


def _seed(panel, results=None, running=None):
    from app.core.models.diag_case import DiagCase
    panel._cases = [
        DiagCase(id="c0", group="流程准备", name="用例一",
                 request="10 01", expect="", note=""),
        DiagCase(id="c1", group="流程准备", name="用例二",
                 request="10 02", expect="", note=""),
        DiagCase(id="c2", group="流程准备", name="用例三",
                 request="10 03", expect="", note=""),
    ]
    panel._results = results or {}
    panel._running_case_id = running
    panel._refresh_tree()


def test_groups_are_expanded(diag_panel):
    """组行必须先入树再 setExpanded，否则始终保持折叠、子用例不可见"""
    _seed(diag_panel)
    top = diag_panel._tree.topLevelItem(0)
    assert top is not None
    assert top.childCount() == 3
    assert top.isExpanded() is True


def test_status_column_uses_icons(diag_panel):
    """状态列应为矢量图标（kind 存 UserRole），不再是文本符号"""
    _seed(diag_panel, results={"c0": (True, ""), "c1": (False, "")},
          running="c2")
    expect = {"c0": "ok", "c1": "fail", "c2": "run"}
    for cid, kind in expect.items():
        item = diag_panel._item_by_id[cid]
        assert item.data(2, Qt.UserRole) == kind
        assert not item.icon(2).isNull()
        assert item.text(2) == ""


def test_group_summary_counts_ok(diag_panel):
    """组行汇总按 UserRole 的 ok 状态计数（不受用户可见文本影响）"""
    _seed(diag_panel, results={"c0": (True, ""), "c1": (False, "")})
    assert diag_panel._tree.topLevelItem(0).text(2) == "1/3"


# ---------------------------------------------------------- CSV 导出

def test_export_writes_csv_and_no_tmp_left(diag_panel, tmp_path, monkeypatch):
    """导出成功后不残留 .tmp 文件"""
    from PySide6.QtWidgets import QFileDialog

    _seed(diag_panel, results={"c0": (True, "50 01"), "c1": (False, "7F")})
    target = tmp_path / "report.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (str(target), "CSV (*.csv)")))
    diag_panel._on_export()

    assert target.exists(), "导出文件应生成"
    assert not (tmp_path / "report.csv.tmp").exists(), ".tmp 不应残留"
    text = target.read_text(encoding="utf-8-sig")
    assert "流程准备" in text and "OK" in text and "FAIL" in text
    # 未测用例也要出现（c2 无结果）
    assert "未测" in text


def test_export_failure_removes_tmp(diag_panel, tmp_path, monkeypatch):
    """写盘失败时 .tmp 必须被清理，不留垃圾文件"""
    import os as _os

    from PySide6.QtWidgets import QFileDialog

    _seed(diag_panel)
    target = tmp_path / "fail.csv"
    monkeypatch.setattr(QFileDialog, "getSaveFileName",
                        staticmethod(lambda *a, **k: (str(target), "CSV (*.csv)")))

    def boom(*a, **k):
        raise OSError("磁盘已满")

    monkeypatch.setattr(_os, "replace", boom)
    # 错误的提示框不能阻塞：patch 统一封装（show_error 内部 exec）
    import app.presentation.views.diag_panel as dp
    monkeypatch.setattr(dp.ui_helpers, "show_error", lambda *a, **k: None)
    diag_panel._on_export()

    assert not target.exists()
    assert not (tmp_path / "fail.csv.tmp").exists(), "失败后 .tmp 必须清理"


def test_incremental_update_keeps_kind(diag_panel):
    """增量更新单个用例状态后 UserRole 与图标同步"""
    _seed(diag_panel)
    diag_panel._results["c1"] = (True, "50 01")
    diag_panel._update_case_item("c1")
    item = diag_panel._item_by_id["c1"]
    assert item.data(2, Qt.UserRole) == "ok"
    assert not item.icon(2).isNull()
    assert diag_panel._tree.topLevelItem(0).text(2) == "1/3"


def test_update_can_buttons_noop_in_serial_mode(diag_panel):
    """串口模式（can_service=None）下刷新 CAN 按钮必须安全返回。

    历史缺陷：_update_can_buttons 无条件 self._can.is_open()，串口模式
    _can 为 None → AttributeError。异常发生在 _start() 里
    _stop_btn.setVisible(True) 之后、test_svc.run() 之前，导致「停止」
    按钮亮着但测试从未启动，点停止完全无反应（_running 仍 False）。
    """
    assert diag_panel._is_can_mode is False
    assert diag_panel._can is None
    diag_panel._update_can_buttons()   # 不得抛异常


def test_start_serial_mode_actually_runs(diag_panel, monkeypatch):
    """串口模式点「运行选中」必须真正启动执行，而不是崩在按钮刷新上。

    回归上述缺陷：_start 中的 _update_can_buttons 崩溃会让 run() 永不执行。
    用 spy 替换 run() —— 服务是否真跑由服务层测试覆盖，这里只校验
    「_start 走到了 run()」这一曾被 AttributeError 截断的调用链。
    """
    from app.core.models.diag_case import DiagCase
    c = DiagCase(id="c0", group="g", name="n",
                 request="10 01", expect="50 01", timeout=5.0)
    diag_panel._cases = [c]
    diag_panel._case_by_id = {"c0": c}
    monkeypatch.setattr(diag_panel, "_transport_open", lambda: True)
    calls = []
    monkeypatch.setattr(diag_panel._test_svc, "run", lambda cases: calls.append(cases))
    diag_panel._start([c])
    assert calls == [[c]], "run() 必须被调用（旧代码崩在 _update_can_buttons）"
    # panel 本身未 show 时 isVisible() 恒为 False，用 isHidden() 判断
    # setVisible(True) 是否已执行（停止按钮是用户中止的唯一入口）
    assert diag_panel._stop_btn.isHidden() is False


# ---- 诊断串口连接设置改为弹窗 ----

class TestDiagSerialConfigUX:
    """串口诊断页改用连接设置弹窗，控制行只留摘要。

    回归点：顶部工具栏已有 7 个按钮，原先再摆端口/刷新/协议/波特率/
    连接/断开 6 个控件会挤到换行；CAN 模式已是弹窗式，两页应一致。
    """

    def test_top_bar_has_single_summary_label(self, diag_panel):
        """控制行只剩连接/断开 + 一行摘要，不再有独立下拉框"""
        assert hasattr(diag_panel, "_diag_summary")
        for gone in ("_diag_port_combo", "_diag_baud_combo",
                     "_diag_proto_combo", "_diag_refresh_btn"):
            assert not hasattr(diag_panel, gone), f"{gone} 应已移除"

    def test_summary_shows_target(self, diag_panel):
        cfg = {"port": "COM14", "baudrate": 921600,
               "protocol": PROTO_UDS}
        text = diag_panel._diag_target_text(cfg)
        assert "COM14" in text
        assert "921600" in text
        assert "UDS" in text
        assert "8N1" in text

    def test_summary_without_port(self, diag_panel):
        text = diag_panel._diag_target_text({})
        assert "未选择端口" in text
        assert "115200" in text      # 默认波特率
        assert "MCU 私有" in text     # 默认协议

    def test_cfg_button_opens_dialog_in_serial_mode(
            self, diag_panel, monkeypatch):
        """串口模式下「连接设置」必须打开诊断串口弹窗（而非 CAN 弹窗）"""
        import app.presentation.views.diag_serial_config_dialog as mod
        opened = []

        class _Fake:
            @staticmethod
            def show_dialog(parent, ports, params=None):
                opened.append(("serial", ports, params))
                return None

        monkeypatch.setattr(mod, "DiagSerialConfigDialog", _Fake)
        monkeypatch.setattr(diag_panel, "_on_open_can_config",
                            lambda: opened.append(("can",)))
        diag_panel._on_open_diag_serial_config()
        assert opened and opened[0][0] == "serial"

    def test_dialog_switch_protocol_syncs_engine(
            self, diag_panel, monkeypatch):
        """弹窗里改协议后必须同步到执行引擎并持久化"""
        import app.presentation.views.diag_serial_config_dialog as mod

        class _Fake:
            @staticmethod
            def show_dialog(parent, ports, params=None):
                return {"port": "COM14", "baudrate": 921600,
                        "protocol": PROTO_UDS}

        monkeypatch.setattr(mod, "DiagSerialConfigDialog", _Fake)
        diag_panel._on_open_diag_serial_config()
        assert diag_panel._test_svc.protocol() == PROTO_UDS
        saved = diag_panel._config.get("diag_serial_config")
        assert saved["port"] == "COM14"
        assert saved["baudrate"] == 921600
        assert saved["protocol"] == PROTO_UDS

    def test_dialog_cancel_keeps_config(self, diag_panel, monkeypatch):
        """取消弹窗不改任何配置"""
        import app.presentation.views.diag_serial_config_dialog as mod

        class _Fake:
            @staticmethod
            def show_dialog(parent, ports, params=None):
                return None

        monkeypatch.setattr(mod, "DiagSerialConfigDialog", _Fake)
        before = dict(diag_panel._diag_serial_cfg())
        diag_panel._on_open_diag_serial_config()
        assert diag_panel._diag_serial_cfg() == before

    def test_connect_without_port_prompts(self, diag_panel, monkeypatch):
        """未配置端口时点连接要给可见提示，不能静默失败"""
        msgs = []
        monkeypatch.setattr(diag_panel, "append_output",
                            lambda t: msgs.append(t))
        diag_panel._on_diag_serial_connect()
        assert any("连接设置" in m for m in msgs), msgs

    def test_switch_protocol_warns_stale_cases(self, diag_panel, monkeypatch):
        """切换协议时若用例树里有不匹配的旧用例，必须提示

        UDS 与 MCU 应用层语义完全不同，混跑必然有一半超时失败。
        用户很容易带着旧用例直接点「运行全部」，然后看到整片 FAIL
        却不知道是协议选错了。
        """
        import app.presentation.views.diag_serial_config_dialog as mod
        from app.core.models.uds_standard_cases import standard_cases

        class _Fake:
            @staticmethod
            def show_dialog(parent, ports, params=None):
                return {"port": "COM14", "baudrate": 115200,
                        "protocol": PROTO_MCU}

        monkeypatch.setattr(mod, "DiagSerialConfigDialog", _Fake)
        diag_panel._test_svc.set_protocol(PROTO_UDS)
        diag_panel._save_diag_serial_cfg(
            {"port": "COM14", "baudrate": 115200, "protocol": PROTO_UDS})
        diag_panel._cases = list(standard_cases())   # 32 条 UDS 用例
        msgs = []
        monkeypatch.setattr(diag_panel, "append_output",
                            lambda t: msgs.append(t))
        diag_panel._on_open_diag_serial_config()
        assert any("不匹配" in m and "32" in m for m in msgs), msgs

    def test_switch_protocol_no_warning_when_cases_match(
            self, diag_panel, monkeypatch):
        """用例本就属于新协议时不提示，避免无意义打扰"""
        import app.presentation.views.diag_serial_config_dialog as mod
        from app.core.models.mcu_standard_cases import mcu_standard_cases

        class _Fake:
            @staticmethod
            def show_dialog(parent, ports, params=None):
                return {"port": "COM14", "baudrate": 115200,
                        "protocol": PROTO_MCU}

        monkeypatch.setattr(mod, "DiagSerialConfigDialog", _Fake)
        diag_panel._test_svc.set_protocol(PROTO_UDS)
        diag_panel._save_diag_serial_cfg(
            {"port": "COM14", "baudrate": 115200, "protocol": PROTO_UDS})
        diag_panel._cases = list(mcu_standard_cases())
        msgs = []
        monkeypatch.setattr(diag_panel, "append_output",
                            lambda t: msgs.append(t))
        diag_panel._on_open_diag_serial_config()
        assert not any("不匹配" in m for m in msgs), msgs


class TestDiagSerialConfigDialog:
    """弹窗本身的行为（端口/波特率/协议的加载与校验）"""

    @staticmethod
    def _dlg(ports, params):
        from app.presentation.views.diag_serial_config_dialog import (
            DiagSerialConfigDialog,
        )
        return DiagSerialConfigDialog(None, ports, params)

    def test_loads_saved_values(self, qt_app):
        dlg = self._dlg(
            [("COM14", "CH340"), ("COM3", "")],
            {"port": "COM14", "baudrate": 921600, "protocol": PROTO_UDS})
        assert dlg._port_combo.currentData() == "COM14"
        assert dlg._baud_combo.currentText() == "921600"
        assert dlg._proto_combo.currentData() == PROTO_UDS

    def test_missing_port_still_listed(self, qt_app):
        """已拔掉的端口仍要显示出来，避免静默回落到别的口"""
        dlg = self._dlg([("COM3", "")], {"port": "COM99",
                                        "baudrate": 115200})
        assert dlg._port_combo.currentData() == "COM99"
        assert "未检测到" in dlg._port_combo.currentText()

    def test_defaults_when_no_params(self, qt_app):
        dlg = self._dlg([("COM14", "")], {})
        assert dlg._baud_combo.currentText() == "115200"
        assert dlg._proto_combo.currentData() == PROTO_MCU

    def test_invalid_baud_rejected(self, qt_app):
        dlg = self._dlg([("COM14", "")], {"port": "COM14"})
        dlg._baud_combo.setEditText("abc")
        dlg._on_ok()
        assert dlg.get_values() is None
        assert "正整数" in dlg._hint.text()

    def test_ok_returns_config(self, qt_app):
        dlg = self._dlg([("COM14", "")], {"port": "COM14",
                                         "baudrate": 115200})
        dlg._on_ok()
        assert dlg.get_values() == {"port": "COM14", "baudrate": 115200,
                                   "protocol": PROTO_MCU}

    def test_no_ports_shows_error(self, qt_app):
        dlg = self._dlg([], {})
        dlg._on_ok()
        assert dlg.get_values() is None
        assert "未检测到可用串口" in dlg._hint.text()
