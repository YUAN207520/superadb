"""monkey_report 单元测试：Markdown BUG 报告各段落与整体组装。

覆盖从 MonkeyService 拆出的纯逻辑模块。重点验证：
- 崩溃与无崩溃两条主路径
- 复现命令回调注入（服务侧持有 seed/throttle）
- 附件清单按实际落盘内容列出，不虚构
"""
from pathlib import Path

import pytest

from app.core.services import monkey_report as mr

ROW_LIST = ["com.example.app", "08-19 10:00:00.000", "123", "FATAL", "摘要", "stack"]
ROW_DICT = {"pkg": "com.example.app", "ts": "08-19 10:00:00.000",
            "pid": "123", "type": "FATAL", "msg": "摘要", "stack": "stack"}


class TestRowField:
    @pytest.mark.parametrize("idx,expect", [
        (0, "com.example.app"), (1, "08-19 10:00:00.000"), (3, "FATAL"),
        (5, "stack"),
    ])
    def test_list_form(self, idx, expect):
        assert mr.row_field(ROW_LIST, idx) == expect

    @pytest.mark.parametrize("idx,expect", [
        (0, "com.example.app"), (3, "FATAL"), (5, "stack"),
    ])
    def test_dict_form(self, idx, expect):
        assert mr.row_field(ROW_DICT, idx) == expect

    def test_missing_values_become_empty(self):
        assert mr.row_field({}, 0) == ""
        assert mr.row_field([], 3) == ""
        assert mr.row_field({"pkg": None}, 0) == ""


class TestSections:
    def test_conclusion_with_crash_counts_by_type(self):
        L = []
        rows = [ROW_LIST, ROW_LIST,
                ["com.b", "ts", "2", "ANR", "m", "s"]]
        mr.section_conclusion(L, rows, ["ANR", "FATAL"], True)
        text = "\n".join(L)
        assert "## 结论" in text
        assert "**3**" in text
        assert "**FATAL**：2 次" in text
        assert "**ANR**：1 次" in text

    def test_conclusion_without_crash(self):
        L = []
        mr.section_conclusion(L, [], [], False)
        text = "\n".join(L)
        assert "未检测到崩溃" in text

    def test_environment_lists_device_and_apps(self):
        L = []
        dev = {"model": "Pixel", "android_version": "13", "abi": "arm64"}
        apps = [{"package": "com.a", "version_name": "1.0",
                 "version_code": "1", "last_update": "2025-01-01"}]
        mr.section_environment(L, {"memory_total_mb": 8192}, dev,
                              {"size": "1080x1920"},
                              {"level": 80, "temperature_c": 30}, apps)
        text = "\n".join(L)
        assert "| 设备型号 | Pixel |" in text
        assert "| 内存 | 8192 MB |" in text
        assert "| 电量 | 80% |" in text
        assert "| 温度 | 30 ℃ |" in text
        assert "com.a" in text and "1.0" in text

    def test_environment_skips_empty_values(self):
        L = []
        mr.section_environment(L, {}, {}, {}, {}, [])
        text = "\n".join(L)
        assert "设备型号" not in text
        assert "被测应用版本" not in text

    def test_steps_injects_repro_cmd_callback(self):
        L = []
        seen = []

        def build(pkg):
            seen.append(pkg)
            return f"monkey -p {pkg} -s 42"

        mr.section_steps(L, {"event_count": 1000, "throttle_ms": 50, "seed": 42,
                             "per_pkg_timeout_sec": 60, "capture_window_sec": 5},
                         [{"package": "com.a"}, {"package": "com.b"}],
                         "com.a、com.b", build)
        text = "\n".join(L)
        assert seen == ["com.a", "com.b"]
        assert "monkey -p com.a -s 42" in text
        assert "事件数 1000" in text

    def test_actual_lists_incident_details(self):
        L = []
        atts = [{"type": "FATAL", "ts": "10:00", "dir": "inc1",
                 "pkg": "com.a", "pid": "123", "repro_cmd": "monkey",
                 "files": ["log.txt", "shot.png"], "msg": "Exception!"}]
        mr.section_actual(L, [ROW_LIST], atts, True)
        text = "\n".join(L)
        assert "### 1. FATAL @ 10:00" in text
        assert "`log.txt`" in text and "`shot.png`" in text
        assert "```\nException!\n```" in text
        assert "## 预期结果" in text

    def test_actual_without_crash(self):
        L = []
        mr.section_actual(L, [], [], False)
        text = "\n".join(L)
        assert "未捕获到 FATAL EXCEPTION" in text

    def test_attachments_only_lists_present_files(self, tmp_path):
        (tmp_path / "base.xlsx").write_text("x")
        (tmp_path / "base_bugreport.txt").write_text("x")
        (tmp_path / "base_tombstone_01").write_text("x")
        L = []
        mr.section_attachments(L, tmp_path, "base", True, {"device": {}})
        text = "\n".join(L)
        assert "base_bugreport.txt" in text
        assert "base_device_info.json" in text
        assert "tombstone_01" in text
        assert "incidents/" in text

    def test_attachments_missing_dir_does_not_raise(self, tmp_path):
        L = []
        mr.section_attachments(L, tmp_path / "nope", "base", False, {})
        assert "## 附件清单" in "\n".join(L)


class TestWriteBugReport:
    def test_title_reflects_crash_types(self, tmp_path):
        info = {"apps": [{"package": "com.a"}], "run_config": {}}
        p = mr.write_bug_report(tmp_path, "b", [ROW_LIST], [], info)
        assert p is not None
        assert "稳定性问题：FATAL（1 次）" in p.read_text(encoding="utf-8")

    def test_title_without_crash(self, tmp_path):
        info = {"apps": [{"package": "com.a"}], "run_config": {}}
        p = mr.write_bug_report(tmp_path, "b", [], [], info)
        assert p is not None
        assert "未发现崩溃" in p.read_text(encoding="utf-8")

    def test_all_sections_present_in_order(self, tmp_path):
        info = {"device": {"model": "Pixel"},
                "apps": [{"package": "com.a", "version_name": "1.0"}],
                "run_config": {"mode": "smart", "event_count": 100,
                               "throttle_ms": 10, "seed": 7},
                "display": {"size": "1080x1920"},
                "battery": {"level": 90}}
        p = mr.write_bug_report(tmp_path, "b", [ROW_LIST], [], info,
                                build_repro_cmd=lambda pkg: f"repro {pkg}")
        text = p.read_text(encoding="utf-8")
        order = ["## 结论", "## 环境信息", "## 复现步骤",
                 "## 实际结果", "## 预期结果", "## 附件清单"]
        positions = [text.index(h) for h in order]
        assert positions == sorted(positions)
        assert "repro com.a" in text
        assert "测试模式：smart" in text

    def test_default_repro_cmd_when_callback_absent(self, tmp_path):
        p = mr.write_bug_report(tmp_path, "b", [ROW_LIST], [],
                                {"apps": [{"package": "com.a"}]})
        assert "adb shell monkey -p com.a" in p.read_text(encoding="utf-8")

    def test_honors_row_dict_forms(self, tmp_path):
        p = mr.write_bug_report(tmp_path, "b", [ROW_DICT], [],
                                {"apps": [{"package": "com.example.app"}]})
        assert "com.example.app" in p.read_text(encoding="utf-8")

    def test_returns_none_when_write_fails(self, tmp_path, monkeypatch):
        def boom(*a, **k):
            raise OSError("无权限")

        monkeypatch.setattr(Path, "write_text", boom)
        assert mr.write_bug_report(tmp_path, "b", [], [], {}) is None
