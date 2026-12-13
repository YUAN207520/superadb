"""pytest 共享 fixture"""
import os
import sys

import pytest

# 项目根目录入 sys.path：所有测试统一依赖 conftest 提供导入路径，
# 各测试文件不再自行 sys.path.insert
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))


@pytest.fixture(scope="session")
def qt_app():
    """保证单一 QApplication 实例"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication
    app = QApplication.instance() or QApplication(sys.argv)
    yield app


@pytest.fixture(autouse=True)
def isolated_data_dir(tmp_path_factory, monkeypatch):
    """全测试隔离数据目录

    应用默认便携优先：程序目录可写就把配置/日志写进 <仓库>/data。
    若测试不隔离，跑一遍测试就会在源码树里留下 data/super_adb.db，
    污染开发环境、也让用例之间通过真实 db 互相串味。
    这里强制把 SUPERADB_DATA 指向每个测试独立的临时目录。
    """
    from app.core import paths as app_paths

    data_dir = tmp_path_factory.mktemp("appdata")
    monkeypatch.setenv("SUPERADB_DATA", str(data_dir))
    # 重置路径解析缓存，使本用例第一次取路径时就落到临时目录
    app_paths._resolved_data_dir = None
    app_paths._resolved_source = ""
    yield
    app_paths._resolved_data_dir = None
    app_paths._resolved_source = ""


@pytest.fixture
def tmp_config(tmp_path, monkeypatch):
    """在 tmp_path 下建临时 db，返回已初始化的 ConfigService（teardown 不泄漏单例）"""
    monkeypatch.setenv("APPDATA", str(tmp_path))
    from app.core.services.config_service import ConfigService
    ConfigService._instance = None
    svc = ConfigService()
    yield svc
    # teardown：停掉写入线程并清空单例，防止临时实例泄漏到其他测试
    # （不恢复 _instance=None 的话，后续用真实 APPDATA 的测试会拿到
    # 指向已删除 tmp db 的旧单例）
    try:
        svc.shutdown()
    except Exception:
        pass
    ConfigService._instance = None


@pytest.fixture
def mock_adb_results(monkeypatch):
    """mock AdbExecutor.run / popen，返回可变结果 dict

    命名与 test_memory_write_service 的 MagicMock 型 mock_adb_client 区分：
    本 fixture patch 的是类方法并返回结果 dict，不返回 mock 对象。
    """
    from app.infrastructure.system import adb_executor
    results = {"returncode": 0, "stdout": "", "stderr": ""}

    class FakeResult:
        def __init__(self, rc, out, err):
            self.returncode = rc
            self.stdout = out
            self.stderr = err

    def fake_run(self, args, timeout=30, tag=None):
        return FakeResult(results["returncode"], results["stdout"], results["stderr"])

    def fake_popen(self, args, drain=True):
        class FakePopen:
            # stdout/stderr 类属性：录屏等服务的收尾逻辑会 getattr 管道并 close，
            # 缺属性会走实例 __getattr__ 报 AttributeError（subprocess.Popen 接口对齐）
            stdout = None
            stderr = None
            def __init__(self):
                self.returncode = 0
            def poll(self):
                return 0
            def terminate(self): pass
            def kill(self): pass
            def wait(self, timeout=None): return 0
        return FakePopen()

    monkeypatch.setattr(adb_executor.AdbExecutor, "run", fake_run)
    monkeypatch.setattr(adb_executor.AdbExecutor, "popen", fake_popen)
    return results


# ============ 硬件依赖测试隔离 ============
# 标记了 @pytest.mark.hardware 的测试需要真实设备（ADB/串口/CAN 适配器）。
# 默认跳过，避免在无硬件的开发机和 CI 上出现大量"红"，
# 真正要跑时设 SUPERADB_HW_TESTS=1。
# marker 已在 pyproject.toml [tool.pytest.ini_options].markers 注册，
# 配合 --strict-markers 可防止拼写错误。

def pytest_collection_modifyitems(config, items):
    if os.environ.get("SUPERADB_HW_TESTS") == "1":
        return
    skip_hw = pytest.mark.skip(
        reason="需要真实硬件；设 SUPERADB_HW_TESTS=1 启用")
    for item in items:
        if "hardware" in item.keywords:
            item.add_marker(skip_hw)
