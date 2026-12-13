"""诊断包导出测试

覆盖：zip 结构完整、脱敏正确、单项失败不中断、日志包含与排除。
"""

import json
import os
import zipfile

import pytest

from app.core import diagnostics as D


class _FakeAdb:
    def resolve_adb_path(self):
        return r"D:\tools\platform-tools\adb.exe"

    def get_devices(self, timeout=5):
        return ["C7796099ABC", "192.168.1.100:5555"]


class _FakeConfig:
    def _get_default_config(self):
        return {
            "current_theme": "静谧蓝",
            "adb_timeout": 60,
            "adb_path": r"D:\客户A\产线3\tools\adb.exe",
            "screenshot_dir": r"D:\客户A\产线3\截图",
            "record_dir": None,
            "groups": [{"id": "g1"}, {"id": "g2"}],
        }

    def get(self, key):
        return self._get_default_config().get(key)

    def get_db_path(self):
        return r"C:\data\super_adb.db"


@pytest.fixture
def out_zip(tmp_path):
    return str(tmp_path / "diag_test.zip")


class TestStructure:
    def test_zip_has_core_entries(self, out_zip):
        D.export_diagnostic_package(
            out_zip, adb_service=_FakeAdb(), config_service=_FakeConfig())
        with zipfile.ZipFile(out_zip) as zf:
            names = set(zf.namelist())
        assert "meta.json" in names
        assert "env.json" in names
        assert "config.json" in names
        assert "devices.txt" in names

    def test_meta_contains_version(self, out_zip):
        from app import __version__
        D.export_diagnostic_package(out_zip, config_service=_FakeConfig())
        with zipfile.ZipFile(out_zip) as zf:
            meta = json.loads(zf.read("meta.json"))
        assert meta["app_version"] == __version__
        assert "python" in meta
        assert "platform" in meta
        assert "errors" in meta

    def test_meta_does_not_leak_hostname_or_cwd(self, out_zip):
        """主机名与 cwd 不得以原文出现在 meta.json

        主机名常编码机器编号/产线名，cwd 是完整部署路径（可能含客户名）。
        打包发给外部时这两项属泄露，故只保留哈希与末级目录名。
        """
        import socket
        D.export_diagnostic_package(out_zip, config_service=_FakeConfig())
        with zipfile.ZipFile(out_zip) as zf:
            raw = zf.read("meta.json").decode("utf-8")
            meta = json.loads(raw)
        assert "hostname" not in meta
        assert "cwd" not in meta
        assert "data_dir" not in meta, "完整数据目录路径不得出现在诊断包"
        assert "hostname_hash" in meta
        assert "cwd_masked" in meta
        assert "data_dir_masked" in meta
        # 原文不得出现在整个 meta.json 文本里
        host = socket.gethostname()
        if host:
            assert host not in raw
        assert os.getcwd() not in raw

    def test_hostname_hash_is_stable_and_opaque(self):
        """同一主机的哈希应稳定（便于关联多次报障），且不等于原文"""
        h1 = D._hash_text("AUTO-LINE3-PC")
        h2 = D._hash_text("AUTO-LINE3-PC")
        assert h1 == h2
        assert h1 != "AUTO-LINE3-PC"
        assert len(h1) == 12
        assert D._hash_text("") == ""

    def test_cwd_masked_keeps_only_leaf(self):
        """cwd 脱敏只留末级目录名"""
        masked = D._mask_path(r"D:\客户A\产线3\超级ADB")
        assert "客户A" not in masked
        assert "超级ADB" in masked

    @pytest.mark.parametrize("raw", [
        r"找不到文件: 'D:\客户A\产线3\adb.exe'",
        r"FileNotFoundError: 'C:/Users/bob/secret/x.db'",
        r"读取失败: \fileserver\share\客户资料\app.log",
        r"权限不足: /home/bob/project/data/x.log",
    ])
    def test_scrub_paths_removes_absolute_paths(self, raw):
        """异常消息里的绝对路径必须被脱敏

        FileNotFoundError 等异常的 str(e) 会内嵌完整 filename，
        直接写进 meta.json 就把客户部署路径带出去了。
        """
        out = D._scrub_paths(raw)
        for leak in ("客户A", "产线3", "bob", "secret", "fileserver", "客户资料"):
            assert leak not in out, f"路径片段未脱敏: {leak} in {out}"
        assert "（" in out, "应替换为带存在性的末级名"

    def test_scrub_paths_leaves_plain_text_alone(self):
        """不含路径的普通文案不得被改动"""
        assert D._scrub_paths("连接超时，请检查设备") == "连接超时，请检查设备"
        assert D._scrub_paths("") == ""

    def test_appends_zip_suffix(self, tmp_path):
        p = str(tmp_path / "noext")
        ret = D.export_diagnostic_package(p, config_service=_FakeConfig())
        assert ret.endswith(".zip")
        assert os.path.isfile(ret)


class TestDesensitization:
    def test_serial_masked_in_devices(self, out_zip):
        D.export_diagnostic_package(out_zip, adb_service=_FakeAdb())
        with zipfile.ZipFile(out_zip) as zf:
            text = zf.read("devices.txt").decode("utf-8")
        assert "C7796099ABC" not in text
        # 保留前后缀、中间折叠为 *
        assert "C7" in text and text.count("*") > 0
        assert "192.168.1.100:5555" not in text
        assert "55" in text  # 末尾保留

    def test_paths_reduced_to_leaf(self, out_zip):
        D.export_diagnostic_package(out_zip, config_service=_FakeConfig())
        with zipfile.ZipFile(out_zip) as zf:
            cfg = json.loads(zf.read("config.json"))
        # 客户部署路径不得原样出现
        dumped = json.dumps(cfg, ensure_ascii=False)
        assert "客户A" not in dumped
        assert "adb.exe" in cfg["adb_path"] or "adb" in cfg["adb_path"]
        # 分组只报数量
        assert "2" in str(cfg["groups"])

    def test_non_path_config_preserved(self, out_zip):
        D.export_diagnostic_package(out_zip, config_service=_FakeConfig())
        with zipfile.ZipFile(out_zip) as zf:
            cfg = json.loads(zf.read("config.json"))
        assert cfg["current_theme"] == "静谧蓝"
        assert cfg["adb_timeout"] == 60


class TestRobustness:
    def test_no_services_still_works(self, out_zip):
        """未注入任何服务也应产出可用包（记录错误而非崩溃）"""
        ret = D.export_diagnostic_package(out_zip)
        assert os.path.isfile(ret)
        with zipfile.ZipFile(ret) as zf:
            assert "meta.json" in zf.namelist()

    def test_failing_adb_recorded_not_fatal(self, out_zip):
        class _Boom(_FakeAdb):
            def get_devices(self, timeout=5):
                raise RuntimeError("adb 挂了")

        ret = D.export_diagnostic_package(out_zip, adb_service=_Boom())
        with zipfile.ZipFile(ret) as zf:
            devices = zf.read("devices.txt").decode("utf-8")
        assert "失败" in devices

    def test_logs_included_when_present(self, out_zip, tmp_path):
        # 造一个日志文件在数据目录
        from app.core import paths as app_paths
        data_dir = app_paths.data_dir()
        os.makedirs(data_dir, exist_ok=True)
        with open(app_paths.log_path(), "w", encoding="utf-8") as f:
            f.write("日志内容行\n")
        D.export_diagnostic_package(out_zip, config_service=_FakeConfig())
        with zipfile.ZipFile(out_zip) as zf:
            log_names = [n for n in zf.namelist() if n.startswith("logs/")]
        assert log_names

    def test_logs_excluded_when_disabled(self, out_zip):
        from app.core import paths as app_paths
        os.makedirs(app_paths.data_dir(), exist_ok=True)
        with open(app_paths.log_path(), "w", encoding="utf-8") as f:
            f.write("x\n")
        D.export_diagnostic_package(
            out_zip, config_service=_FakeConfig(), include_logs=False)
        with zipfile.ZipFile(out_zip) as zf:
            assert not [n for n in zf.namelist() if n.startswith("logs/")]


class TestNaming:
    def test_default_name_has_timestamp(self):
        name = D.default_export_name()
        assert name.startswith("SuperADB_diag_")
        assert name.endswith(".zip")
        assert len(name) > 20

    def test_mask_path_empty(self):
        assert D._mask_path(None) == ""
        assert D._mask_path("") == ""
