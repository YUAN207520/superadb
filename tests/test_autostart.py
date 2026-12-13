"""AutostartManager 命令行构造回归测试

重点：路径含空格时注册表命令必须给每个参数独立加引号，否则 pythonw
会收到错误的脚本路径，开机自启静默失败。
"""
import sys

import pytest

from app.infrastructure.system.autostart_manager import AutostartManager


@pytest.fixture
def mgr():
    return AutostartManager()


def test_quote_path_wraps_and_rejects_quotes(mgr):
    assert mgr._quote_path(r"C:\Program Files\App\App.exe") == \
        r'"C:\Program Files\App\App.exe"'
    with pytest.raises(ValueError):
        mgr._quote_path(r'C:\bad"path\app.exe')


def test_dev_mode_quotes_both_interpreter_and_script(mgr, monkeypatch):
    """开发模式：解释器与 main.py 必须各自被引号包住。

    回归缺陷：早先只对解释器加引号，main.py 路径若含空格
    （如 ...\\My Tools\\超级ADB\\main.py）会被拆成多个参数。
    """
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(
        mgr, "_get_raw_exe_path",
        lambda: r"C:\My Tools\proj\main.py")
    monkeypatch.setattr(sys, "executable", r"C:\Python 3.13\python.exe")
    # 没有同目录 pythonw.exe 时回退 sys.executable
    monkeypatch.setattr("os.path.isfile", lambda p: False)

    cmd = mgr._get_exe_path()
    assert cmd == r'"C:\Python 3.13\python.exe" "C:\My Tools\proj\main.py"', cmd


def test_dev_mode_prefers_pythonw(mgr, monkeypatch):
    monkeypatch.setattr(sys, "frozen", False, raising=False)
    monkeypatch.setattr(
        mgr, "_get_raw_exe_path", lambda: r"D:\p\main.py")
    monkeypatch.setattr(sys, "executable", r"C:\Py\python.exe")
    monkeypatch.setattr("os.path.isfile", lambda p: True)

    cmd = mgr._get_exe_path()
    assert cmd == r'"C:\Py\pythonw.exe" "D:\p\main.py"', cmd


def test_frozen_mode_quotes_single_path(mgr, monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        mgr, "_get_raw_exe_path",
        lambda: r"C:\Program Files\SuperADB\SuperADB.exe")
    cmd = mgr._get_exe_path()
    assert cmd == r'"C:\Program Files\SuperADB\SuperADB.exe"', cmd


def test_enable_fails_cleanly_on_quote_path(mgr, monkeypatch):
    """路径含引号时必须返回 False 并记日志，不能写入畸形注册表值"""
    monkeypatch.setattr(sys, "platform", "win32")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(
        mgr, "_get_raw_exe_path", lambda: 'C:\\bad"name\\app.exe')
    assert mgr.enable() is False
