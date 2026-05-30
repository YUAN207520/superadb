"""数据目录解析（便携优先）测试

覆盖优先级链、缓存一致性与旧数据检测/迁移。
"""

import os

import pytest

from app.core import paths as P


@pytest.fixture(autouse=True)
def _reset_cache():
    """每个用例重置解析缓存，避免相互污染"""
    P._resolved_data_dir = None
    P._resolved_source = ""
    yield
    P._resolved_data_dir = None
    P._resolved_source = ""


@pytest.fixture
def portable_root(tmp_path, monkeypatch):
    """把程序目录指向可写的临时目录，模拟便携部署"""
    monkeypatch.setattr(P, "program_dir", lambda: str(tmp_path))
    monkeypatch.delenv("SUPERADB_DATA", raising=False)
    return tmp_path


class TestPriority:
    def test_env_var_wins(self, portable_root, tmp_path, monkeypatch):
        env_dir = tmp_path / "custom_data"
        monkeypatch.setenv("SUPERADB_DATA", str(env_dir))
        assert P.data_dir() == os.path.abspath(str(env_dir))
        assert not P.is_portable()

    def test_portable_when_program_dir_writable(self, portable_root):
        d = P.data_dir()
        assert d == os.path.join(str(portable_root), P.DATA_DIR_NAME)
        assert P.is_portable()
        assert "程序目录" in P.data_source()

    def test_fallback_when_program_dir_readonly(self, tmp_path, monkeypatch):
        # 用文件占位：program_dir/data 无法创建
        readonly_root = tmp_path / "ro"
        readonly_root.mkdir()
        blocker = readonly_root / P.DATA_DIR_NAME
        blocker.write_text("占位，阻止创建同名目录", encoding="utf-8")
        monkeypatch.setattr(P, "program_dir", lambda: str(readonly_root))
        monkeypatch.delenv("SUPERADB_DATA", raising=False)
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        d = P.data_dir()
        assert not d.startswith(str(readonly_root)), d
        assert not P.is_portable()

    def test_env_var_unwritable_falls_through(
            self, portable_root, tmp_path, monkeypatch):
        """指定的目录不可写 → 记错误但不阻断，继续走后续优先级"""
        blocker = tmp_path / "blocked"
        blocker.write_text("占位文件，无法当目录用", encoding="utf-8")
        monkeypatch.setenv("SUPERADB_DATA", str(blocker))
        d = P.data_dir()
        assert d != str(blocker)
        assert P.is_portable()  # 落回便携


class TestConsistency:
    def test_cache_stable(self, portable_root):
        assert P.data_dir() == P.data_dir()

    def test_db_and_log_share_root(self, portable_root):
        assert os.path.dirname(P.db_path()) == P.data_dir()
        assert os.path.dirname(P.log_path()) == P.data_dir()

    def test_source_non_empty(self, portable_root):
        assert P.data_source()


class TestLegacyMigration:
    def test_no_legacy_returns_none(self, portable_root, tmp_path, monkeypatch):
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        assert P.has_legacy_user_data() is None

    def test_legacy_detected_in_portable_mode(
            self, portable_root, tmp_path, monkeypatch):
        appdata = tmp_path / "appdata" / "超级ADB"
        appdata.mkdir(parents=True)
        legacy = appdata / "super_adb.db"
        legacy.write_bytes(b"SQLite format 3\x00")
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        found = P.has_legacy_user_data()
        assert found is not None and found.endswith("super_adb.db")

    def test_legacy_ignored_when_current_db_exists(
            self, portable_root, tmp_path, monkeypatch):
        """便携目录已有数据库时不再提示（避免反复打扰）"""
        appdata = tmp_path / "appdata" / "超级ADB"
        appdata.mkdir(parents=True)
        (appdata / "super_adb.db").write_bytes(b"old")
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        d = P.db_path()
        os.makedirs(os.path.dirname(d), exist_ok=True)
        with open(d, "wb") as f:
            f.write(b"new")
        assert P.has_legacy_user_data() is None

    def test_migrate_copies_db(self, portable_root, tmp_path, monkeypatch):
        appdata = tmp_path / "appdata" / "超级ADB"
        appdata.mkdir(parents=True)
        legacy = appdata / "super_adb.db"
        legacy.write_bytes(b"SQLite format 3\x00payload")
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        assert P.migrate_legacy_data(str(legacy))
        with open(P.db_path(), "rb") as f:
            assert f.read() == b"SQLite format 3\x00payload"
        # 原文件保留（用户可能同时装着旧版）
        assert legacy.exists()


class TestOfferLegacyMigrationIsSilent:
    """首次启动的旧配置迁移必须静默完成，不弹任何对话框。

    迁移是复制语义（原数据保留）、失败也只回到全新配置，没有需要
    用户决策的破坏性后果；首次启动就打断用户反而更差。
    """

    def test_migrates_without_any_dialog(
            self, portable_root, tmp_path, monkeypatch):
        import app.main as M

        appdata = tmp_path / "appdata" / "超级ADB"
        appdata.mkdir(parents=True)
        legacy = appdata / "super_adb.db"
        legacy.write_bytes(b"SQLite format 3\x00payload")
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))

        # 任何 QMessageBox 被创建都判定失败（不允许询问/告知）
        from PySide6 import QtWidgets

        def _boom(*a, **k):
            raise AssertionError("迁移过程不得弹窗")

        monkeypatch.setattr(QtWidgets.QMessageBox, "exec", _boom)
        monkeypatch.setattr(QtWidgets.QMessageBox, "information", _boom)
        monkeypatch.setattr(QtWidgets.QMessageBox, "warning", _boom)
        monkeypatch.setattr(QtWidgets.QMessageBox, "question", _boom)

        M._offer_legacy_migration()

        assert os.path.isfile(P.db_path())
        with open(P.db_path(), "rb") as f:
            assert f.read() == b"SQLite format 3\x00payload"
        assert legacy.exists()  # 原数据保留

    def test_no_legacy_noop(self, portable_root, tmp_path, monkeypatch):
        import app.main as M
        monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
        M._offer_legacy_migration()  # 不应抛异常
        assert not os.path.exists(P.db_path())
