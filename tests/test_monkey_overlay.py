"""悬浮窗控制层单测（不依赖真机 / 不需要 APK 真实安装）

覆盖：
- APK 存在性探测
- 安装幂等（已安装不再 push/install）
- 授权失败时 start() 返回 False 且不抛异常
- start/stop 状态机与限流
- 状态推送内容正确性
- 所有 adb 失败路径都不抛异常
"""
import json
import time

import app.core.services.monkey_overlay as mo
from app.core.services.monkey_overlay import OverlayController


class Raw:
    def __init__(self, rc=0, out=b"", err=b""):
        self.returncode = rc
        self.stdout = out
        self.stderr = err


class FakeAdb:
    """记录所有 shell 调用，按规则返回结果"""

    def __init__(self, installed=False, grant_ok=True, start_ok=True,
                 installed_version=None, watchdog_text="", watchdog_rc=0):
        self.calls = []
        self.installed = installed
        self.grant_ok = grant_ok
        self.start_ok = start_ok
        self.installed_version = installed_version or mo.OVERLAY_VERSION
        self.watchdog_text = watchdog_text
        self.watchdog_rc = watchdog_rc
        self.pushes = []

    def resolve_adb_path(self):
        return "/fake/adb"

    def run_args_raw(self, args, device=None, timeout=30):
        self.calls.append(list(args))
        joined = " ".join(str(a) for a in args)
        if "dumpsys package" in joined:
            if not self.installed:
                return Raw(0, b"", b"")
            out = (f"Packages:\n  Package [{mo.PACKAGE}]\n"
                   f"    versionName={self.installed_version}\n")
            return Raw(0, out.encode(), b"")
        if "appops set" in joined:
            return Raw(0 if self.grant_ok else 1, b"", b"")
        if "appops get" in joined:
            return Raw(0, b"SYSTEM_ALERT_WINDOW: allow" if self.grant_ok
                       else b"SYSTEM_ALERT_WINDOW: deny", b"")
        if "pm grant" in joined:
            return Raw(1, b"", b"not supported")
        if "pm install" in joined:
            return Raw(0, b"Success\n", b"")
        if "start-foreground-service" in joined:
            return Raw(0 if self.start_ok else 1, b"", b"" if self.start_ok
                       else b"Error: not found")
        if "force-stop" in joined:
            return Raw(0, b"", b"")
        if joined.endswith("cat " + mo.WATCHDOG_PATH):
            return Raw(self.watchdog_rc,
                       self.watchdog_text.encode(), b"")
        if joined.startswith("shell cat "):
            return Raw(1, b"", b"No such file")
        return Raw(0, b"", b"")

    def _fake_push_file(self, local, remote):
        self.pushes.append((str(local), remote))
        return True


def _make(adb, monkeypatch, apk_exists=True):
    monkeypatch.setattr(mo, "apk_available", lambda: apk_exists)

    def fake_push(self, local, remote):
        self._adb.pushes.append((str(local), remote))
        return True

    monkeypatch.setattr(OverlayController, "_push_file", fake_push)
    return OverlayController(adb, "serial1")


def test_apk_path_points_to_vendor():
    p = mo.apk_path()
    assert p.name == "monkey-overlay.apk"
    assert p.parent.name == "vendor"


def test_start_skips_when_apk_missing(monkeypatch):
    adb = FakeAdb()
    ctl = _make(adb, monkeypatch, apk_exists=False)
    assert ctl.start() is False
    assert adb.calls == []


def test_start_installs_when_absent(monkeypatch):
    adb = FakeAdb(installed=False)
    ctl = _make(adb, monkeypatch)
    assert ctl.start() is True
    joined = [" ".join(c) for c in adb.calls]
    assert any("pm install" in j for j in joined)
    assert any("start-foreground-service" in j for j in joined)
    # 安装后应推送 APK
    assert adb.pushes


def test_start_upgrades_when_version_mismatch(monkeypatch):
    """旧版本（无 watchdog 的 1.x）必须触发重装，否则永远停留在旧版"""
    adb = FakeAdb(installed=True, installed_version="1.0")
    ctl = _make(adb, monkeypatch)
    assert ctl.start() is True
    joined = [" ".join(c) for c in adb.calls]
    assert any("pm install" in j for j in joined)
    assert adb.pushes


def test_start_is_idempotent_when_installed(monkeypatch):
    adb = FakeAdb(installed=True)
    ctl = _make(adb, monkeypatch)
    assert ctl.start() is True
    joined = [" ".join(c) for c in adb.calls]
    assert not any("pm install" in j for j in joined)
    assert not adb.pushes  # 已安装不重复 push


def test_start_returns_false_when_permission_denied(monkeypatch):
    adb = FakeAdb(installed=True, grant_ok=False)
    ctl = _make(adb, monkeypatch)
    assert ctl.start() is False
    assert ctl._running is False


def test_start_returns_false_when_service_fails(monkeypatch):
    adb = FakeAdb(installed=True, start_ok=False)
    ctl = _make(adb, monkeypatch)
    assert ctl.start() is False


def test_update_requires_running(monkeypatch):
    adb = FakeAdb(installed=True)
    ctl = _make(adb, monkeypatch)
    before = len(adb.pushes)
    ctl.update({"pkg": "com.x"})
    assert len(adb.pushes) == before   # 未启动不推送


def test_update_payload_contents(monkeypatch):
    adb = FakeAdb(installed=True)
    ctl = _make(adb, monkeypatch)
    assert ctl.start() is True

    # 拦截实际写入，捕获 JSON 内容（推送在后台线程，需 flush 等待）
    written = {}
    real_push_text = ctl._push_text

    def spy(text):
        written["text"] = text
        return real_push_text(text)

    ctl._push_text = spy
    ctl.update({"pkg": "com.demo", "events": 42, "mode": "智能"},
               force=True)
    assert ctl.flush(timeout=3.0)

    assert "text" in written
    data = json.loads(written["text"])
    assert data["pkg"] == "com.demo"
    assert data["events"] == 42
    assert data["mode"] == "智能"
    # 设备端依赖 running 判断是否计入「PC 断连」与重启后是否自愈
    assert data["running"] is True
    ctl.shutdown()


def test_update_payload_carries_run_id(monkeypatch):
    adb = FakeAdb(installed=True)
    ctl = _make(adb, monkeypatch)
    assert ctl.start() is True
    ctl.set_run_id("abc123")

    written = {}

    def spy(text):
        written["text"] = text
        return True

    ctl._push_text = spy
    ctl.update({"pkg": "x"}, force=True)
    assert ctl.flush(timeout=3.0)
    assert json.loads(written["text"])["run_id"] == "abc123"
    ctl.shutdown()


def test_update_throttles(monkeypatch):
    adb = FakeAdb(installed=True)
    ctl = _make(adb, monkeypatch)
    assert ctl.start() is True
    ctl._last_push = 0
    adb.pushes.clear()
    ctl.update({"pkg": "a"}, force=False)
    assert ctl.flush(timeout=3.0)
    assert len(adb.pushes) == 1
    # 紧接着的第二次更新应被 1s 限流拦截
    ctl.update({"pkg": "b"}, force=False)
    ctl.flush(timeout=1.0)
    assert len(adb.pushes) == 1
    ctl.shutdown()


def test_update_merges_pending_frames(monkeypatch):
    """推送慢时只保留最新一帧：中间帧可丢，设备端只关心最新统计"""
    adb = FakeAdb(installed=True)
    ctl = _make(adb, monkeypatch)
    assert ctl.start() is True

    seen = []

    def slow_push(text):
        seen.append(json.loads(text)["pkg"])
        time.sleep(0.15)
        return True

    ctl._push_text = slow_push
    for i in range(10):
        ctl.update({"pkg": f"pkg{i}"}, force=True)
    assert ctl.flush(timeout=5.0)
    # 10 帧全部入队，但后台合并后实际推送次数应显著少于 10
    assert len(seen) < 10
    assert seen[-1] == "pkg9"
    ctl.shutdown()


def test_stop_resets_state(monkeypatch):
    adb = FakeAdb(installed=True)
    ctl = _make(adb, monkeypatch)
    assert ctl.start() is True
    ctl._last_push = 0  # 避免 stop 内部 sleep 因限流跳过
    ctl.stop(fade=False)
    assert ctl._running is False
    joined = [" ".join(c) for c in adb.calls]
    assert any("force-stop" in j for j in joined)


def test_stop_writes_running_false_before_force_stop(monkeypatch):
    """停止必须先落盘 running=false：设备端 BootReceiver 依赖该标记，
    若顺序反了，车机重启后会把已结束的测试误判为进行中而自动拉起"""
    adb = FakeAdb(installed=True)
    ctl = _make(adb, monkeypatch)
    assert ctl.start() is True
    written = []

    def spy(text):
        written.append(json.loads(text))
        return True

    ctl._push_text = spy
    ctl.stop(fade=False)
    assert written and written[-1]["running"] is False


def test_fetch_watchdog_parses_schema(monkeypatch):
    payload = json.dumps({"schema": 1, "samples": 9, "monkey_alive": True,
                          "events": [{"t_sec": 1.5, "ev": "svc_start"}]})
    adb = FakeAdb(installed=True, watchdog_text=payload)
    ctl = _make(adb, monkeypatch)
    snap = ctl.fetch_watchdog()
    assert snap is not None
    assert snap["samples"] == 9
    assert snap["monkey_alive"] is True


def test_fetch_watchdog_returns_none_on_bad_data(monkeypatch):
    for text, rc in (("", 1), ("not json", 0), ('{"schema": 99}', 0)):
        adb = FakeAdb(installed=True, watchdog_text=text, watchdog_rc=rc)
        assert OverlayController(adb, "s1").fetch_watchdog() is None


def test_cleanup_device_uninstalls_package(monkeypatch):
    """测试结束必须卸载 APK，否则车机上长期残留一个带开机自启和
    常驻前台服务的应用"""
    adb = FakeAdb(installed=True)
    ctl = _make(adb, monkeypatch)
    ctl.cleanup_device()
    joined = [" ".join(c) for c in adb.calls]
    assert any("pm uninstall" in j and mo.PACKAGE in j for j in joined)
    assert ctl._installed is False
    # 顺序：先 force-stop 再 uninstall，避免卸载时服务仍在跑
    fs = next(i for i, j in enumerate(joined) if "force-stop" in j)
    un = next(i for i, j in enumerate(joined) if "pm uninstall" in j)
    assert fs < un


def test_cleanup_device_survives_uninstall_failure(monkeypatch):
    class NoUninstall(FakeAdb):
        def run_args_raw(self, args, device=None, timeout=30):
            joined = " ".join(str(a) for a in args)
            if "pm uninstall" in joined:
                self.calls.append(list(args))
                return Raw(1, b"Failure [not installed]", b"")
            return super().run_args_raw(args, device=device, timeout=timeout)

    adb = NoUninstall(installed=True)
    ctl = _make(adb, monkeypatch)
    ctl.cleanup_device()   # 不抛异常即可


def test_all_adb_failures_are_silent(monkeypatch):
    class BrokenAdb:
        def resolve_adb_path(self):
            return None

        def run_args_raw(self, args, device=None, timeout=30):
            raise RuntimeError("adb gone")

    monkeypatch.setattr(mo, "apk_available", lambda: True)
    ctl = OverlayController(BrokenAdb(), None)
    # 任何一步都不应抛异常
    assert ctl.start() is False
    ctl.update({"pkg": "x"}, force=True)
    ctl.stop()
    ctl.cleanup_device()


def test_cleanup_device_removes_files(monkeypatch):
    adb = FakeAdb(installed=True)
    ctl = _make(adb, monkeypatch)
    ctl.cleanup_device()
    joined = [" ".join(c) for c in adb.calls]
    assert any("rm -f" in j and mo.STATE_PATH in j for j in joined)
