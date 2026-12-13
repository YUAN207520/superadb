"""端到端离线演练：走完整的 _collect_and_export_inner 导出流程，
验证崩溃现场目录 + Excel 增强产物真实生成。

不依赖真机：用假 adb 与预置崩溃事件/日志缓冲。
"""
import time

from app.core.services.adb_service import AdbService
from app.core.services.monkey_service import MonkeyService
from app.infrastructure.system import adb_executor
from app.infrastructure.system.adb_executor import CompletedResult


def _make_adb(tmp_config, monkeypatch):
    adb = AdbService(tmp_config)
    monkeypatch.setattr(adb, "is_available", lambda: True)
    monkeypatch.setattr(adb, "get_devices", lambda timeout=30: ["fake_serial"])
    monkeypatch.setattr(adb_executor.AdbExecutor, "find_adb",
                        lambda self, c=None: "/fake/adb")

    def fake_run(self, args, timeout=30, tag=None):
        cmd = " ".join(str(a) for a in args)
        if "tombstones" in cmd and "ls" in cmd:
            return CompletedResult(0, "", "")
        if "dumpsys dropbox" in cmd:
            return CompletedResult(0, "dropbox crash entry", "")
        if "ls /data/anr" in cmd:
            return CompletedResult(0, "traces_1000\n", "")
        if "cat /data/anr" in cmd:
            return CompletedResult(0, "ANR TRACE BODY", "")
        if "screencap" in cmd:
            return CompletedResult(0, "PNG", "")
        return CompletedResult(0, "", "")

    monkeypatch.setattr(adb_executor.AdbExecutor, "run", fake_run)

    def fake_run_raw(self, args, timeout=30):
        from app.infrastructure.system.adb_executor import RawResult
        cmd = " ".join(str(a) for a in args)
        if "dumpsys dropbox" in cmd:
            return RawResult(0, b"dropbox crash entry", b"")
        if "ls /data/anr" in cmd:
            return RawResult(0, b"traces_1000\n", b"")
        if "cat /data/anr" in cmd:
            return RawResult(0, b"ANR TRACE BODY", b"")
        return RawResult(0, b"", b"")

    monkeypatch.setattr(adb_executor.AdbExecutor, "run_raw", fake_run_raw)
    return adb


def test_full_export_produces_incident_evidence(tmp_path, tmp_config,
                                                qt_app, monkeypatch):
    adb = _make_adb(tmp_config, monkeypatch)
    svc = MonkeyService(adb, tmp_config)
    svc._device = "fake_serial"
    svc._export_dir = str(tmp_path)

    # 预置：实时监控已捕获 1 次 Java 崩溃，缓冲含前后文
    svc._monitor = None
    svc._monitor_snapshot = []
    svc._timeline.feed("// Monkey: Sending Touch (ACTION_DOWN): 0:(100.0,200.0)")
    svc._timeline.feed("// Monkey: Sending Key (ACTION_DOWN): 3 KEYCODE_BACK")
    now = time.time()
    svc._incidents = [{
        "pkg": "com.demo",
        "type": "Java 崩溃",
        "ts": "08-19 10:23:45.123",
        "pid": "1234",
        "msg": "FATAL EXCEPTION: main",
        "raw": "08-19 10:23:45.123  1234  1250 E AndroidRuntime: FATAL EXCEPTION: main",
        "window_before": 30.0,
        "window_after": 30.0,
        "ops": list(svc._timeline.snapshot_before(now, limit=30)),
        "window_log": [
            "08-19 10:23:45.100  1234  1250 I ActivityManager: Start proc com.demo",
            "08-19 10:23:45.123  1234  1250 E AndroidRuntime: FATAL EXCEPTION: main",
            "   at com.demo.Main.onCreate(Main.java:42)",
            "08-19 10:23:45.200  1234  1250 I ActivityManager: Force stopping com.demo",
        ],
        "screenshot": b"\x89PNG\r\n\x1a\n" + b"\x00" * 64,
        "repro_cmd": "adb shell monkey -p com.demo -s 42 --throttle 100 1000",
    }]
    # 预置崩溃行（供 Excel 主表）
    svc._crash_rows = [[
        "com.demo", "08-19 10:23:45", "1234", "Java 崩溃",
        "FATAL EXCEPTION: main",
        "java.lang.NullPointerException\n\tat com.demo.Main.onCreate(Main.java:42)",
    ]]
    svc._raw_logs = ["\n".join(svc._incidents[0]["window_log"])]
    svc._run_log_max = 1000

    # export_wait_mode=True：跳过耗时的 bugreport 抓取
    svc._export_wait_mode = True

    result = svc._collect_and_export_inner()
    assert result, "导出应返回报告路径"

    import zipfile
    from pathlib import Path

    report = Path(result)
    assert report.exists()
    # 单 zip 输出：只留一个压缩包，散落文件应已被清理
    assert report.suffix == ".zip"
    base = report.stem
    staging = tmp_path / f".{base}_tmp"
    assert not staging.exists(), "打包成功后临时目录应被删除"
    leftovers = [p.name for p in tmp_path.iterdir()
                 if p.is_file() and p.suffix != ".zip"]
    assert leftovers == [], f"导出目录不应残留散落文件: {leftovers}"

    with zipfile.ZipFile(str(report)) as zf:
        names = zf.namelist()

        # 1) 崩溃现场目录与文件齐全
        incident_names = [n for n in names if n.startswith(f"{base}_incidents/")]
        assert incident_names
        crash_dirs = {n.split("/")[1] for n in incident_names
                      if len(n.split("/")) > 2}
        assert len(crash_dirs) == 1
        crash_dir = crash_dirs.pop()
        assert "crash_001" in crash_dir
        assert "Java 崩溃" in crash_dir
        prefix = f"{base}_incidents/{crash_dir}/"

        scene = zf.read(prefix + "scene.txt").decode("utf-8")
        assert "Java 崩溃" in scene
        assert "08-19 10:23:45.123" in scene
        assert "--throttle 100" in scene

        window = zf.read(prefix + "window.log").decode("utf-8")
        assert "FATAL EXCEPTION" in window
        # 堆栈续行必须保留（这是开发分析的核心）
        assert "at com.demo.Main.onCreate" in window

        ops = zf.read(prefix + "operations.txt").decode("utf-8")
        assert "Touch" in ops
        assert "KEYCODE_BACK" in ops

        assert zf.read(prefix + "screenshot.png")[:8] == b"\x89PNG\r\n\x1a\n"
        assert prefix + "dropbox.txt" in names

        # 2) 环境信息与 BUG 正文（新增能力）
        assert f"{base}_device_info.json" in names
        assert "BUG_REPORT.md" in names
        bug = zf.read("BUG_REPORT.md").decode("utf-8")
        assert "# [Monkey]" in bug
        assert "## 环境信息" in bug
        assert "## 复现步骤" in bug
        assert "## 实际结果" in bug
        assert "## 附件清单" in bug
        assert "com.demo" in bug

        # 3) 基础产物在包内
        assert f"{base}.xlsx" in names
        assert f"{base}_full_log.txt" in names
        assert f"{base}_run_log.txt" in names

        # 4) Excel 主表增强 + 操作序列 sheet
        import io

        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(zf.read(f"{base}.xlsx")))
        ws = wb.active
        header = [c.value for c in ws[1]]
        assert header[-3:] == ["崩溃时刻", "现场目录", "复现命令"]
        assert ws.cell(row=2, column=len(header) - 1).value.startswith(
            base + "_incidents/")
        assert "操作序列" in wb.sheetnames
        assert wb["操作序列"].max_row >= 2


def test_full_export_no_crash_still_writes_report(tmp_path, tmp_config,
                                                  qt_app, monkeypatch):
    adb = _make_adb(tmp_config, monkeypatch)
    svc = MonkeyService(adb, tmp_config)
    svc._device = "fake_serial"
    svc._export_dir = str(tmp_path)
    svc._export_wait_mode = True
    svc._crash_rows = []
    svc._raw_logs = []
    svc._incidents = []

    result = svc._collect_and_export_inner()
    assert result
    import zipfile
    from pathlib import Path
    report = Path(result)
    assert report.exists()
    assert report.suffix == ".zip"
    base = report.stem

    with zipfile.ZipFile(str(report)) as zf:
        names = zf.namelist()
        # 无崩溃时不应产生现场目录
        assert not any(n.startswith(f"{base}_incidents/") for n in names)
        # 无崩溃仍要有 Excel 与可读正文
        assert f"{base}.xlsx" in names
        assert "BUG_REPORT.md" in names
        bug = zf.read("BUG_REPORT.md").decode("utf-8")
        assert "未发现崩溃" in bug
        import io

        from openpyxl import load_workbook
        wb = load_workbook(io.BytesIO(zf.read(f"{base}.xlsx")))
        assert "操作序列" not in wb.sheetnames


def test_export_failure_preserves_partial_output(tmp_path, tmp_config,
                                                 qt_app, monkeypatch):
    """导出中途失败时必须保留已生成的部分产物（不能白跑一趟）"""
    adb = _make_adb(tmp_config, monkeypatch)
    svc = MonkeyService(adb, tmp_config)
    svc._device = "fake_serial"
    svc._export_dir = str(tmp_path)
    svc._export_wait_mode = True
    svc._crash_rows = []
    svc._raw_logs = []
    svc._incidents = []

    def boom(*a, **kw):
        raise RuntimeError("模拟导出中途失败")

    monkeypatch.setattr(svc, "_export_incidents", boom)

    try:
        svc._collect_and_export_inner()
    except RuntimeError:
        pass

    # 已写完的 Excel/日志不能丢，且需以非隐藏名保留，用户才能找到
    partial = [p for p in tmp_path.iterdir() if p.name.endswith("_partial")]
    assert len(partial) == 1, f"应保留一个 _partial 目录: {list(tmp_path.iterdir())}"
    assert partial[0].is_dir()
    assert any(partial[0].iterdir()), "部分产物不应为空"
    # 不应残留隐藏临时目录
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".")]


def test_export_failure_allows_retry(tmp_path, tmp_config, qt_app, monkeypatch):
    """导出异常后必须回滚幂等标志，否则用户永远拿不到报告"""
    adb = _make_adb(tmp_config, monkeypatch)
    svc = MonkeyService(adb, tmp_config)
    svc._device = "fake_serial"
    svc._export_dir = str(tmp_path)

    def boom(*a, **kw):
        raise RuntimeError("失败")

    monkeypatch.setattr(svc, "_export_incidents", boom)

    # _collect_and_export 是 UI/CLI 实际调用的入口：它内部兜底异常
    svc._collect_and_export()

    assert svc._exported is False, "失败后必须回滚 _exported 才能重试"
    # 再试一次仍应真正执行（而不是幂等直接返回 None）
    svc._collect_and_export()
    assert svc._exported is False


GETPROP_SAMPLE = "\n".join([
    "[ro.product.model]: [VX6]",
    "[ro.product.brand]: [Desay]",
    "[ro.product.device]: [vx6]",
    "[ro.product.manufacturer]: [DesaySV]",
    "[ro.build.version.release]: [12]",
    "[ro.build.version.sdk]: [31]",
    "[ro.build.display.id]: [VX6_V1.2.3]",
    "[ro.build.type]: [userdebug]",
    "[ro.build.fingerprint]: [Desay/VX6/vx6:12/SKQ1/123:userdebug/test-keys]",
    "[ro.hardware]: [qcom]",
    "[ro.product.cpu.abi]: [arm64-v8a]",
])


def _fake_device_run(responses):
    class R:
        returncode = 0

        def __init__(self, out):
            self.stdout = out

    def fake_run(command, timeout=30, tag=None):
        for key, out in responses.items():
            if key in command:
                return R(out)
        return R("")

    return fake_run


def test_device_info_parses_real_adb_shape(tmp_config, monkeypatch):
    """设备信息采集必须能从真实 adb 输出格式中解析出关键字段"""
    from app.core.services.adb_service import AdbService

    svc = MonkeyService(AdbService(tmp_config), tmp_config)
    svc._device = "fake_serial"

    responses = {
        "getprop": GETPROP_SAMPLE,
        "wm size": "Physical size: 1920x1080\nOverride size: 1280x720",
        "wm density": "Physical density: 240",
        "cat /proc/meminfo | head -1": "MemTotal:        3891220 kB",
        "dumpsys battery": "  level: 87\n  temperature: 315",
        "dumpsys package com.demo": (
            "  versionName=3.4.5\n  versionCode=34500\n"
            "  firstInstallTime=2026-01-02 03:04:05\n"
            "  lastUpdateTime=2026-05-06 07:08:09\n"),
    }
    monkeypatch.setattr(svc, "_run", _fake_device_run(responses))
    svc._orig_packages = ["com.demo"]
    svc._mode = "smart"
    svc._event_count = 500
    svc._duration_sec = 600
    svc._throttle_ms = 200
    svc._seed = ""
    svc._per_pkg_timeout = 300
    svc._capture_window = 30.0

    info = svc._collect_device_info()

    dev = info["device"]
    assert dev["model"] == "VX6"
    assert dev["manufacturer"] == "DesaySV"
    assert dev["android_version"] == "12"
    assert dev["sdk"] == "31"
    assert dev["build_type"] == "userdebug"
    # 有 override 时以 override 为准（实际渲染分辨率）
    assert info["display"]["size"] == "1280x720"
    assert info["display"]["physical"] == "1920x1080"
    assert info["memory_total_mb"] == 3800
    assert info["battery"]["level"] == 87
    assert info["battery"]["temperature_c"] == 31.5
    app = info["apps"][0]
    assert app["package"] == "com.demo"
    assert app["version_name"] == "3.4.5"
    assert app["version_code"] == "34500"
    assert info["run_config"]["mode"] == "smart"
    assert info["run_config"]["packages"] == ["com.demo"]


def test_device_info_tolerates_missing_fields(tmp_config, monkeypatch):
    """取不到字段时留空，绝不抛异常中断导出"""
    from app.core.services.adb_service import AdbService

    svc = MonkeyService(AdbService(tmp_config), tmp_config)
    svc._device = "fake_serial"

    class R:
        returncode = 1
        stdout = ""

    monkeypatch.setattr(svc, "_run",
                        lambda command, timeout=30, tag=None: R())

    info = svc._collect_device_info()
    assert info["device"]["model"] == ""
    assert not info.get("display")
    assert info["run_config"]["mode"] == "random"
