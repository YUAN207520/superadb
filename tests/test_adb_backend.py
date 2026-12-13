"""AdbBackend Protocol 契约测试

验证：默认后端满足协议、注入的后端被真正使用（解耦生效）。
"""


from app.core.services.adb_backend import AdbBackend
from app.infrastructure.system.adb_executor import AdbExecutor, CompletedResult, RawResult


class FakeBackend:
    """最小 fake 后端：记录调用，不启动任何子进程"""

    def __init__(self):
        self.calls: list[tuple] = []
        self._adb_path = "/fake/adb"

    def find_adb(self, custom_path=None):
        self.calls.append(("find_adb", custom_path))
        return self._adb_path

    def validate_path(self, path):
        self.calls.append(("validate_path", path))
        return None if path == self._adb_path else "路径无效"

    def run(self, args, timeout=30, tag=None):
        self.calls.append(("run", list(args), timeout, tag))
        return CompletedResult(0, b"ok", b"")

    def run_raw(self, args, timeout=30):
        self.calls.append(("run_raw", list(args), timeout))
        return RawResult(0, b"raw-ok", b"")

    def popen(self, args, drain=True):
        self.calls.append(("popen", list(args), drain))
        raise AssertionError("本测试不应真正启动进程")

    def terminate_all(self, timeout=1.0):
        self.calls.append(("terminate_all", timeout))

    def terminate_tag(self, tag, timeout=1.0):
        self.calls.append(("terminate_tag", tag, timeout))

    def register(self, proc, tag=None):
        self.calls.append(("register", tag))

    def unregister(self, proc):
        self.calls.append(("unregister",))


def test_real_executor_satisfies_protocol():
    assert isinstance(AdbExecutor(), AdbBackend)


def test_fake_backend_satisfies_protocol():
    assert isinstance(FakeBackend(), AdbBackend)


def test_injected_backend_is_used(tmp_config):
    """注入的后端必须真正被调用，证明解耦生效"""
    from app.core.services.adb_service import AdbService

    fake = FakeBackend()
    svc = AdbService(tmp_config, backend=fake)

    assert svc.resolve_adb_path() == "/fake/adb"
    assert ("find_adb", None) in fake.calls


def test_default_backend_is_real_executor(tmp_config):
    from app.core.services.adb_service import AdbService

    svc = AdbService(tmp_config)
    assert isinstance(svc._executor, AdbExecutor)


def test_fake_backend_run_returns_completed_result(tmp_config):
    from app.core.services.adb_service import AdbService

    fake = FakeBackend()
    svc = AdbService(tmp_config, backend=fake)
    result = svc.run_command("adb devices", timeout=5)
    assert result.returncode == 0
    assert result.stdout == b"ok"
    assert any(c[0] == "run" for c in fake.calls)
