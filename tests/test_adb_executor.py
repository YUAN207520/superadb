"""ADB 执行器测试"""
import sys

import pytest

from app.infrastructure.system.adb_executor import AdbExecutor


def test_find_adb_none(monkeypatch, tmp_path):
    # find_adb 手动逐 PATH 目录查找（不再用 shutil.which）：
    # 清空 PATH + 禁用内置 adb 兜底 → 找不到返回 None
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(AdbExecutor, "_dev_bundled_adb",
                        staticmethod(lambda: None))
    ex = AdbExecutor()
    assert ex.find_adb(None) is None


def test_find_adb_custom_invalid(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(AdbExecutor, "_dev_bundled_adb",
                        staticmethod(lambda: None))
    ex = AdbExecutor()
    assert ex.find_adb(str(tmp_path / "nonexistent")) is None


def test_find_adb_falls_back_to_bundled_in_dev(monkeypatch, tmp_path):
    """开发态未装 ADB：PATH 无 adb 时应回退到项目根目录的 adb.exe。

    回归一个真实缺口：兜底分支此前只在 PyInstaller 打包（有 _MEIPASS）
    时生效，直接跑源码的机器上未安装 platform-tools 就完全不可用。
    """
    bundled = AdbExecutor._dev_bundled_adb()
    if not bundled:
        pytest.skip("仓库根目录未提供 adb.exe")

    monkeypatch.setenv("PATH", str(tmp_path))
    ex = AdbExecutor()
    # 避免真的去跑 adb.exe（几秒 x 重试）
    monkeypatch.setattr(AdbExecutor, "_adb_runs_with_retry",
                        staticmethod(lambda p, attempts=3, delay=0.8: True))
    assert ex.find_adb(None) == bundled


def test_dev_bundled_adb_disabled_when_frozen(monkeypatch):
    """打包态必须返回 None：那时应走 _MEIPASS 分支，不能指向开发目录"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    assert AdbExecutor._dev_bundled_adb() is None


def test_validate_path_nonexistent():
    ex = AdbExecutor()
    assert ex.validate_path("/nonexistent/path/adb") is False


def test_run_timeout(monkeypatch):
    import subprocess
    ex = AdbExecutor()

    class FakePopen:
        # pid：生产代码超时清理路径的日志引用 proc.pid，缺属性会 AttributeError
        pid = 12345
        def __init__(self, *a, **k):
            pass
        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="adb", timeout=1)
        def poll(self):
            return None
        def terminate(self):
            pass
        def wait(self, timeout=None):
            return 0
        def kill(self):
            pass

    monkeypatch.setattr(subprocess, "Popen", FakePopen)
    result = ex.run(["adb", "devices"], timeout=1)
    assert result.returncode == -1


def test_terminate_all_kills_tracked_procs():
    """terminate_all 应终止所有被跟踪、仍在运行的子进程"""
    ex = AdbExecutor()

    terminated = []

    class FakeProc:
        def __init__(self, running=True):
            self._running = running
        def poll(self):
            return None if self._running else 0
        def terminate(self):
            terminated.append("term")
            self._running = False
        def wait(self, timeout=None):
            return 0

    p_running = FakeProc(running=True)
    p_done = FakeProc(running=False)

    ex._register(p_running)
    ex._register(p_done)
    ex.terminate_all()

    assert terminated == ["term"]
    # 清空后再次调用不应出错
    ex.terminate_all()


def test_test_connection_uses_saved_path(tmp_config, qt_app, monkeypatch):
    """无 path 参数时 test_connection 用已配置的 adb 路径"""
    from app.core.services.adb_service import AdbService
    from app.infrastructure.system.adb_executor import CompletedResult
    adb = AdbService(tmp_config)
    tmp_config.set_adb_path("/saved/adb")
    seen = []
    def fake_run(self, args, timeout=30):
        seen.append(args)
        return CompletedResult(returncode=0, stdout="Android Debug Bridge version 1.0.41", stderr="")
    monkeypatch.setattr(AdbExecutor, "run", fake_run)
    monkeypatch.setattr(AdbExecutor, "find_adb", lambda self, c=None: c or "/saved/adb")
    ok, msg = adb.test_connection()
    assert ok is True
    assert "version" in msg
    assert seen[0][0] == "/saved/adb"


def test_test_connection_with_explicit_path(tmp_config, qt_app, monkeypatch):
    """传入 path 时 test_connection 测试该路径，而非已保存的配置路径"""
    from app.core.services.adb_service import AdbService
    from app.infrastructure.system.adb_executor import CompletedResult
    adb = AdbService(tmp_config)
    tmp_config.set_adb_path("/saved/adb")
    seen = []
    def fake_run(self, args, timeout=30):
        seen.append(args)
        return CompletedResult(returncode=0, stdout="Android Debug Bridge version 1.0.41", stderr="")
    monkeypatch.setattr(AdbExecutor, "run", fake_run)
    monkeypatch.setattr(AdbExecutor, "find_adb", lambda self, c=None: c)
    ok, msg = adb.test_connection(path="/custom/adb")
    assert ok is True
    assert seen[0][0] == "/custom/adb"


def test_test_connection_invalid_path(tmp_config, qt_app, monkeypatch):
    """传入无效路径 test_connection 返回失败"""
    from app.core.services.adb_service import AdbService
    adb = AdbService(tmp_config)
    monkeypatch.setattr(AdbExecutor, "find_adb", lambda self, c=None: None)
    ok, msg = adb.test_connection(path="/nonexistent/adb")
    assert ok is False
    assert "未找到" in msg


def _fake_popen(monkeypatch, calls, fail_first_with=None):
    """替换 subprocess.Popen：记录每次命令行，第一次可按需抛异常。

    返回的 fake proc 满足 run/run_raw 对 communicate()/returncode 的最小
    需求。
    """
    import subprocess as sp

    class _Proc:
        returncode = 0

        def __init__(self):
            self.pid = 12345

        def communicate(self, timeout=None):
            return (b"adb-ok", b"")

        def poll(self):
            return 0

    state = {"n": 0}

    def fake_popen(args, **kwargs):
        calls.append(list(args))
        state["n"] += 1
        if state["n"] == 1 and fail_first_with is not None:
            raise fail_first_with
        return _Proc()

    monkeypatch.setattr(sp, "Popen", fake_popen)


def test_run_falls_back_to_cmd_on_permission_error(monkeypatch):
    """EDR 拦截（PermissionError）时经 cmd.exe 中转，结果照常返回。

    回归一类真实故障：投屏走自己的 subprocess 调用、有降级；而截图/
    查询走 AdbExecutor.run，没有降级——同一台机器上出现「投屏可用但
    截图失败」。降级下沉到 run 后两条路径行为一致。
    """
    calls = []
    _fake_popen(monkeypatch, calls, fail_first_with=PermissionError(5, "Access denied"))
    ex = AdbExecutor()
    r = ex.run(["/fake/adb", "shell", "echo", "ok"], timeout=5)

    assert r.returncode == 0
    assert "adb-ok" in r.stdout
    assert len(calls) == 2, f"应有一次降级重试，实际 {len(calls)} 次"
    assert calls[1][:3] == ["cmd", "/s", "/c"], f"降级命令异常: {calls[1][:3]}"
    # % 必须转义为 %%，防 cmd 二次展开（安装路径含 % 时命令被篡改）
    assert "%" not in calls[1][3] or "%%" in calls[1][3]


def test_run_raw_falls_back_to_cmd_on_permission_error(monkeypatch):
    """run_raw 与 run 共用同一降级策略，且保留 bytes 输出"""
    calls = []
    _fake_popen(monkeypatch, calls, fail_first_with=PermissionError(5, "Access denied"))
    ex = AdbExecutor()
    r = ex.run_raw(["/fake/adb", "push", "a", "b"], timeout=5)

    assert r.returncode == 0
    assert r.stdout == b"adb-ok"
    assert isinstance(r.stdout, bytes)
    assert len(calls) == 2 and calls[1][0] == "cmd"


# ---------------------------------------------------------------- cmd 降级转义

def test_cmd_fallback_escapes_ampersand_without_spaces():
    """无空格参数中的 & 必须转义，否则 cmd 会当命令分隔符

    真实注入路径：adb push 的远端路径可由用户输入，含 "a&b" 时
    list2cmdline 不加引号（无空格），cmd 直接执行后半段。
    """
    from app.infrastructure.system.adb_executor import build_cmd_fallback_text

    text = build_cmd_fallback_text(["echo", "A&echo", "INJ>target"])

    assert "^&" in text
    assert "^>" in text
    # 转义后 & 不再处于未保护状态
    assert text.count("&") == text.count("^&")


def test_cmd_fallback_escapes_percent_not_doubled():
    """% 必须用 ^% 而非 %%

    cmd /c 直接命令中 %% 不会折叠回 %，会原样输出两个百分号；
    而 %VAR% 仍会被展开。实测 `echo ^%PATH^%` 输出字面量。
    """
    from app.infrastructure.system.adb_executor import build_cmd_fallback_text

    text = build_cmd_fallback_text(["echo", "%PATH%"])

    assert "%%" not in text
    assert "^%PATH^%" in text


def test_cmd_fallback_escapes_pipe_and_parens():
    from app.infrastructure.system.adb_executor import build_cmd_fallback_text

    text = build_cmd_fallback_text(["echo", "a|b", "c(d)"])

    assert "a^|b" in text
    assert "c^(d^)" in text


def test_cmd_fallback_escapes_caret():
    """^ 自身也要转义，否则会吃掉后一个字符"""
    from app.infrastructure.system.adb_executor import build_cmd_fallback_text

    text = build_cmd_fallback_text(["echo", "a^b"])

    assert "a^^b" in text


def test_cmd_fallback_keeps_plain_command_readable():
    """常规命令不应被过度转义（可读性与可调试性）"""
    from app.infrastructure.system.adb_executor import build_cmd_fallback_text

    text = build_cmd_fallback_text(
        [r"C:\Program Files\adb.exe", "devices"])

    assert "^" not in text
    assert text.endswith("devices")
