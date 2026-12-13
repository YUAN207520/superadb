"""Monkey 崩溃现场固化与导出落盘的集成测试（不依赖真机）

覆盖 `_export_incidents` 目录结构/文件内容，以及
`_rewrite_excel_with_incidents` 对报告 Excel 的增强（新增列 + 操作序列 sheet）。
"""
import time

from app.core.services.monkey_service import MonkeyService

PNG_MAGIC = bytes([0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A])


class FakeRaw:
    def __init__(self, rc=0, out=b""):
        self.returncode = rc
        self.stdout = out
        self.stderr = b""


class FakeAdb:
    """只提供取证相关的两个接口，避免真实 adb 调用"""

    def __init__(self, anr_listing=b"traces_123\n", anr_body=b"ANR TRACE",
                 dropbox=b"dropbox crash entry"):
        self._anr_listing = anr_listing
        self._anr_body = anr_body
        self._dropbox = dropbox
        self.calls = []

    def run_args_raw(self, args, device=None, timeout=30):
        self.calls.append(list(args))
        if args[:2] == ["shell", "ls"]:
            return FakeRaw(0, self._anr_listing)
        if args[:2] == ["shell", "cat"] or (
                len(args) > 1 and args[0] == "shell"
                and str(args[1]).startswith("cat ")):
            return FakeRaw(0, self._anr_body)
        if args[:3] == ["shell", "dumpsys", "dropbox"]:
            return FakeRaw(0, self._dropbox)
        return FakeRaw(1, b"")


class _FakeMonitor:
    """替代真实 CrashMonitor：直接回放预置崩溃事件"""

    def __init__(self, events):
        self._events = events

    def snapshot(self):
        return []

    def stop(self, timeout=2.0):
        return None

    def crash_events(self):
        return list(self._events)


def _make_incident(**over):
    now = time.time()
    inc = {
        "pkg": "com.demo",
        "type": "Java 崩溃",
        "ts": "08-19 10:23:45.123",
        "pid": "1234",
        "msg": "FATAL EXCEPTION: main",
        "raw": "08-19 10:23:45.123  1234  1250 E AndroidRuntime: FATAL EXCEPTION: main",
        "window_before": 30.0,
        "window_after": 30.0,
        "ops": [
            {"kind": "Touch", "action": "DOWN", "detail": "0:(512.0,1024.0)",
             "local_time": now - 3, "line": "// Monkey: Sending Touch"},
            {"kind": "Key", "action": "DOWN", "detail": "3 KEYCODE_HOME",
             "local_time": now - 1, "line": "// Monkey: Sending Key"},
        ],
        "window_log": [
            "08-19 10:23:45.123  1234  1250 E AndroidRuntime: FATAL EXCEPTION: main",
        ],
        "screenshot": b"\x89PNG\r\n\x1a\n" + b"0" * 32,
        "repro_cmd": "adb shell monkey -p com.demo -s 42 --throttle 100 1000",
    }
    inc.update(over)
    return inc


def _mk_service(adb, tmp_config):
    svc = MonkeyService(adb, tmp_config)
    svc._device = "fake_serial"
    return svc


def test_export_incidents_creates_directory_and_files(tmp_path, tmp_config):
    adb = FakeAdb()
    svc = _mk_service(adb, tmp_config)
    svc._incidents = [_make_incident(), _make_incident(type="ANR", ts="08-19 10:24:00.000")]

    atts = svc._export_incidents(tmp_path, "base")

    assert len(atts) == 2
    root = tmp_path / "base_incidents"
    assert root.is_dir()

    d1 = root / atts[0]["dir"].split("/")[-1]
    assert d1.is_dir()
    assert "crash_001" in d1.name
    assert (d1 / "scene.txt").read_text(encoding="utf-8").count("崩溃类型") >= 1
    assert "复现命令" in (d1 / "scene.txt").read_text(encoding="utf-8")
    assert (d1 / "window.log").exists()
    ops = (d1 / "operations.txt").read_text(encoding="utf-8")
    assert "Touch" in ops and "KEYCODE_HOME" in ops
    assert (d1 / "screenshot.png").read_bytes().startswith(b"\x89PNG")
    # Java 崩溃不抓 ANR traces，但 dropbox 一律抓
    assert not (d1 / "anr_traces.txt").exists()
    assert (d1 / "dropbox.txt").exists()

    d2 = root / atts[1]["dir"].split("/")[-1]
    assert "ANR" in d2.name
    assert (d2 / "anr_traces.txt").read_bytes() == b"ANR TRACE"

    # 附件记录带完整相对路径与复现命令
    assert atts[0]["dir"].startswith("base_incidents/")
    assert "--throttle" in atts[0]["repro_cmd"]


def test_export_incidents_no_incidents_returns_empty(tmp_path, tmp_config):
    svc = _mk_service(FakeAdb(), tmp_config)
    assert svc._export_incidents(tmp_path, "base") == []
    assert not (tmp_path / "base_incidents").exists()


def test_export_incidents_survives_adb_failure(tmp_path, tmp_config):
    class BrokenAdb(FakeAdb):
        def run_args_raw(self, args, device=None, timeout=30):
            raise RuntimeError("adb gone")

    svc = _mk_service(BrokenAdb(), tmp_config)
    svc._incidents = [_make_incident(type="ANR")]
    atts = svc._export_incidents(tmp_path, "base")
    # adb 挂了也要落核心文件，只是少了 traces/dropbox
    assert len(atts) == 1
    d = tmp_path / atts[0]["dir"]
    assert (d / "scene.txt").exists()
    assert (d / "window.log").exists()
    assert not (d / "anr_traces.txt").exists()


def test_rewrite_excel_adds_columns_and_ops_sheet(tmp_path, tmp_config):
    svc = _mk_service(FakeAdb(), tmp_config)
    svc._incidents = [_make_incident()]

    xlsx = tmp_path / "report.xlsx"
    rows = [["com.demo", "08-19 10:23:45", "1234", "Java 崩溃",
             "FATAL EXCEPTION: main", "at com.demo.Main.onCreate"]]
    assert MonkeyService._write_xlsx(xlsx, rows)

    atts = svc._export_incidents(tmp_path, "base")
    svc._rewrite_excel_with_incidents(xlsx, rows, atts)

    from openpyxl import load_workbook
    wb = load_workbook(str(xlsx))
    ws = wb.active
    header = [c.value for c in ws[1]]
    assert header[-3:] == ["崩溃时刻", "现场目录", "复现命令"]
    # 数据行对应
    assert ws.cell(row=2, column=len(header) - 2).value == "08-19 10:23:45.123"
    assert "crash_001" in ws.cell(row=2, column=len(header) - 1).value

    assert "操作序列" in wb.sheetnames
    ws2 = wb["操作序列"]
    assert ws2.max_row == 3  # 表头 + 2 条操作
    kinds = [ws2.cell(row=r, column=5).value for r in (2, 3)]
    assert kinds == ["Touch", "Key"]


def test_rewrite_excel_without_incidents_is_noop(tmp_path, tmp_config):
    svc = _mk_service(FakeAdb(), tmp_config)
    xlsx = tmp_path / "report.xlsx"
    rows = [["-", "-", "-", "无崩溃", "-", "-"]]
    assert MonkeyService._write_xlsx(xlsx, rows)

    svc._rewrite_excel_with_incidents(xlsx, rows, [])
    from openpyxl import load_workbook
    wb = load_workbook(str(xlsx))
    assert "操作序列" not in wb.sheetnames


def test_capture_screenshot_rejects_non_png(tmp_config):
    class TextAdb(FakeAdb):
        def run_args_raw(self, args, device=None, timeout=30):
            return FakeRaw(0, b"adb: error: no display")

    svc = _mk_service(TextAdb(), tmp_config)
    assert svc._capture_screenshot("com.demo") is None


def test_capture_screenshot_accepts_png(tmp_config):
    png = b"\x89PNG\r\n\x1a\n" + b"data"

    class PngAdb(FakeAdb):
        def run_args_raw(self, args, device=None, timeout=30):
            return FakeRaw(0, png)

    svc = _mk_service(PngAdb(), tmp_config)
    assert svc._capture_screenshot("com.demo") == png


def test_build_repro_cmd_contains_params(tmp_config):
    svc = _mk_service(FakeAdb(), tmp_config)
    svc._seed = "12345"
    svc._throttle_ms = 200
    svc._event_count = 5000
    cmd = svc._build_repro_cmd("com.demo")
    assert "-p com.demo" in cmd
    assert "-s 12345" in cmd
    assert "--throttle 200" in cmd
    assert cmd.rstrip().endswith("5000")


def test_col_letter():
    assert MonkeyService._col_letter(1) == "A"
    assert MonkeyService._col_letter(8) == "H"
    assert MonkeyService._col_letter(26) == "Z"
    assert MonkeyService._col_letter(27) == "AA"
    assert MonkeyService._col_letter(29) == "AC"


def test_finalize_incidents_without_monitor_is_safe(tmp_config):
    """无监控实例时（启动失败退化路径）不应抛异常"""
    svc = _mk_service(FakeAdb(), tmp_config)
    svc._monitor = None
    svc._finalize_crash_incidents("com.demo")
    assert svc._incidents == []
    svc._finalize_crash_incidents(None)
    assert svc._incidents == []


def test_finalize_incidents_builds_incident_from_monitor(tmp_config, monkeypatch):
    """模拟监控产出崩溃事件，校验现场固化的字段完整性"""
    svc = _mk_service(FakeAdb(), tmp_config)
    svc._capture_window = 30.0
    svc._timeline.feed("// Monkey: Sending Touch (ACTION_DOWN): 0:(1.0,2.0)")

    class FakeMonitor:
        def snapshot(self):
            return ["08-19 10:23:45.123  1  1 E AndroidRuntime: FATAL EXCEPTION: main"]

        def stop(self, timeout=3.0):
            pass

        def crash_events(self):
            return [{"type": "Java 崩溃", "ts": "08-19 10:23:45.123",
                     "pid": "1", "tag": "AndroidRuntime",
                     "msg": "FATAL EXCEPTION: main",
                     "detected_at": time.time(), "raw": "raw line"}]

    svc._monitor = FakeMonitor()
    monkeypatch.setattr(svc, "_capture_screenshot", lambda pkg: b"\x89PNG\r\n\x1a\nX")
    svc._finalize_crash_incidents("com.demo")

    assert len(svc._incidents) == 1
    inc = svc._incidents[0]
    assert inc["type"] == "Java 崩溃"
    assert inc["pkg"] == "com.demo"
    assert inc["window_before"] == 30.0
    assert inc["screenshot"].startswith(b"\x89PNG")
    assert "--ignore-crashes" in inc["repro_cmd"]
    # 崩溃事件在时间线喂入之后检测，因此能取到之前的操作
    assert any(op["kind"] == "Touch" for op in inc["ops"])
    # 时间窗日志应当包含崩溃行
    assert any("FATAL EXCEPTION" in ln for ln in inc["window_log"])
    # 固化后清空快照，避免污染下一个包
    assert svc._monitor_snapshot == []


def test_finalize_prefers_crash_moment_screenshot(tmp_config):
    """崩溃瞬间抓到的画面优先于包结束补抓（包结束时往往只剩桌面）"""
    adb = FakeAdb()
    svc = _mk_service(adb, tmp_config)
    svc._current_pkg = "com.demo"
    svc._shot_generation = 1

    detected = 1_700_000_000.0
    svc._crash_shots = [{"detected_at": detected,
                         "png": PNG_MAGIC + b"MOMENT",
                         "type": "Java 崩溃", "generation": 1}]
    svc._monitor_snapshot = [
        "08-19 10:23:45.123  1234  1250 E AndroidRuntime: FATAL EXCEPTION: main"]
    svc._monitor = _FakeMonitor([{
        "type": "Java 崩溃", "ts": "08-19 10:23:45.123", "pid": "1234",
        "msg": "FATAL EXCEPTION: main",
        "raw": "x", "detected_at": detected,
    }])

    svc._finalize_crash_incidents("com.demo")

    inc = svc._incidents[0]
    assert inc["screenshot_source"] == "crash_moment"
    assert b"MOMENT" in inc["screenshot"]
    # 实时图命中后不应再走 adb screencap 补抓
    assert not any("screencap" in " ".join(c) for c in adb.calls)


def test_finalize_falls_back_to_run_end_screenshot(tmp_config, monkeypatch):
    """无崩溃瞬间图时回退到包结束补抓，并标注来源"""
    adb = FakeAdb()
    svc = _mk_service(adb, tmp_config)
    svc._current_pkg = "com.demo"
    svc._crash_shots = []
    monkeypatch.setattr(svc, "_capture_screenshot",
                        lambda pkg: PNG_MAGIC + b"LATE")
    svc._monitor_snapshot = [
        "08-19 10:23:45.123  1234  1250 E AndroidRuntime: FATAL EXCEPTION: main"]
    svc._monitor = _FakeMonitor([{
        "type": "Java 崩溃", "ts": "08-19 10:23:45.123", "pid": "1234",
        "msg": "FATAL EXCEPTION: main", "raw": "x",
        "detected_at": time.time(),
    }])

    svc._finalize_crash_incidents("com.demo")

    inc = svc._incidents[0]
    assert inc["screenshot_source"] == "run_end"


def test_finalize_never_reuses_one_screenshot(tmp_config, monkeypatch):
    """两个崩溃时间接近时，必须各自拿到最近的图，不能复用同一张"""
    adb = FakeAdb()
    svc = _mk_service(adb, tmp_config)
    svc._current_pkg = "com.demo"
    svc._shot_generation = 1

    svc._crash_shots = [
        {"detected_at": 1000.0, "png": PNG_MAGIC + b"AAA",
         "type": "Java 崩溃", "generation": 1},
        {"detected_at": 1030.0, "png": PNG_MAGIC + b"BBB",
         "type": "Java 崩溃", "generation": 1},
    ]
    svc._monitor_snapshot = []
    svc._monitor = _FakeMonitor([
        # 崩溃 A 距 1000 更近（0s），距 1030 是 9s → 应拿 AAA
        {"type": "Java 崩溃", "ts": "08-19 10:23:45.123", "pid": "1",
         "msg": "A", "raw": "x", "detected_at": 1000.5},
        # 崩溃 B 距 1030 更近（1s），距 1000 是 31s → 应拿 BBB
        {"type": "Java 崩溃", "ts": "08-19 10:23:46.123", "pid": "2",
         "msg": "B", "raw": "y", "detected_at": 1031.0},
    ])
    monkeypatch.setattr(svc, "_capture_screenshot",
                        lambda pkg: PNG_MAGIC + b"LATE")

    svc._finalize_crash_incidents("com.demo")

    a, b = svc._incidents
    # 每张图只能被消费一次，且各自匹配最近的崩溃
    assert a["screenshot"] == PNG_MAGIC + b"AAA"
    assert b["screenshot"] == PNG_MAGIC + b"BBB"
    assert a["screenshot_source"] == b["screenshot_source"] == "crash_moment"


def test_finalize_discards_stale_generation_shots(tmp_config, monkeypatch):
    """换包后旧代次的截图必须作废，不能贴到新包的崩溃上"""
    adb = FakeAdb()
    svc = _mk_service(adb, tmp_config)
    svc._current_pkg = "com.demo"
    svc._shot_generation = 2          # 当前是第 2 代
    svc._crash_shots = [
        {"detected_at": 1000.0, "png": PNG_MAGIC + b"OLD",
         "type": "Java 崩溃", "generation": 1},   # 上一代遗留
    ]
    svc._monitor_snapshot = []
    svc._monitor = _FakeMonitor([
        {"type": "Java 崩溃", "ts": "08-19 10:23:45.123", "pid": "1",
         "msg": "A", "raw": "x", "detected_at": 1000.0},
    ])
    monkeypatch.setattr(svc, "_capture_screenshot",
                        lambda pkg: PNG_MAGIC + b"LATE")

    svc._finalize_crash_incidents("com.demo")

    inc = svc._incidents[0]
    assert inc["screenshot_source"] == "run_end"
    assert b"OLD" not in inc["screenshot"]


def test_crash_shot_writes_to_disk_not_memory(tmp_config, monkeypatch):
    """崩溃截图应落盘而非长期驻留内存（长测上百崩溃会吃几百 MB）"""
    from pathlib import Path
    adb = FakeAdb()
    svc = _mk_service(adb, tmp_config)
    svc._current_pkg = "com.demo"
    svc._shot_generation = 1
    monkeypatch.setattr(svc, "_capture_screenshot",
                        lambda pkg: PNG_MAGIC + b"DISK")

    svc._on_crash_detected({"detected_at": 1000.0, "type": "Java 崩溃"},
                           "com.demo", 1)

    assert len(svc._crash_shots) == 1
    shot = svc._crash_shots[0]
    assert shot["png"] is None, "截图字节不应驻留内存"
    assert shot["path"] is not None
    p = Path(shot["path"])
    assert p.is_file()
    assert p.read_bytes() == PNG_MAGIC + b"DISK"

    # finalize 后读回并删除临时文件
    svc._monitor_snapshot = []
    svc._monitor = _FakeMonitor([
        {"type": "Java 崩溃", "ts": "08-19 10:23:45.123", "pid": "1",
         "msg": "A", "raw": "x", "detected_at": 1000.0},
    ])
    svc._finalize_crash_incidents("com.demo")
    assert svc._incidents[0]["screenshot"] == PNG_MAGIC + b"DISK"
    assert not p.exists(), "读入后应删除临时截图文件"
    svc._cleanup_shot_tmp_dir()


def test_cleanup_shot_tmp_dir_removes_dir(tmp_config, monkeypatch):
    """整轮结束必须清理截图临时目录，不能在系统临时区留垃圾"""
    import tempfile
    from pathlib import Path
    svc = _mk_service(FakeAdb(), tmp_config)
    d = Path(tempfile.mkdtemp(prefix="superadb_test_shots_"))
    svc._shot_tmp_dir = d
    (d / "x.png").write_bytes(b"x")

    svc._cleanup_shot_tmp_dir()

    assert not d.exists()
    assert svc._shot_tmp_dir is None


def test_orphan_shots_are_cleaned(tmp_config, monkeypatch):
    """时间对不上任何崩溃的孤儿截图也要删除，防临时区堆积"""
    import tempfile
    from pathlib import Path
    svc = _mk_service(FakeAdb(), tmp_config)
    svc._current_pkg = "com.demo"
    svc._shot_generation = 1
    d = Path(tempfile.mkdtemp(prefix="superadb_test_orphan_"))
    svc._shot_tmp_dir = d
    orphan = d / "orphan.png"
    orphan.write_bytes(PNG_MAGIC)

    # 截图时间 1000s，崩溃时间 9000s（远超 60s 容差）
    svc._crash_shots = [{"detected_at": 1000.0, "png": None,
                         "path": orphan, "type": "Java 崩溃",
                         "generation": 1}]
    svc._monitor_snapshot = []
    svc._monitor = _FakeMonitor([
        {"type": "Java 崩溃", "ts": "08-19 10:23:45.123", "pid": "1",
         "msg": "A", "raw": "x", "detected_at": 9000.0},
    ])
    monkeypatch.setattr(svc, "_capture_screenshot",
                        lambda pkg: PNG_MAGIC + b"LATE")

    svc._finalize_crash_incidents("com.demo")

    assert not orphan.exists(), "未被认领的截图必须删除"
    svc._cleanup_shot_tmp_dir()


def test_dropbox_fetched_once_for_multiple_crashes(tmp_path, tmp_config):
    """多个崩溃共用一次 dumpsys dropbox，不应每个崩溃都拉一遍"""
    adb = FakeAdb()
    svc = _mk_service(adb, tmp_config)
    svc._incidents = [
        _make_incident(ts="08-19 10:23:45.000"),
        _make_incident(ts="08-19 10:24:45.000"),
        _make_incident(ts="08-19 10:25:45.000"),
    ]

    svc._export_incidents(tmp_path, "base")

    dropbox_calls = [c for c in adb.calls
                     if "dropbox" in " ".join(str(x) for x in c)]
    assert len(dropbox_calls) == 1, f"应只拉一次 dropbox，实际 {len(dropbox_calls)}"
    # 但每个崩溃目录都要有 dropbox.txt
    dirs = list((tmp_path / "base_incidents").iterdir())
    assert len(dirs) == 3
    assert all((d / "dropbox.txt").exists() for d in dirs)


def test_anr_traces_fetched_once_for_multiple_anrs(tmp_path, tmp_config):
    """多个 ANR 共用一次 traces 拉取"""
    adb = FakeAdb()
    svc = _mk_service(adb, tmp_config)
    svc._incidents = [
        _make_incident(type="ANR", ts="08-19 10:23:45.000"),
        _make_incident(type="ANR", ts="08-19 10:24:45.000"),
    ]

    svc._export_incidents(tmp_path, "base")

    cat_calls = [c for c in adb.calls
                 if "cat /data/anr" in " ".join(str(x) for x in c)]
    assert len(cat_calls) == 1, f"应只拉一次 traces，实际 {len(cat_calls)}"
    dirs = list((tmp_path / "base_incidents").iterdir())
    assert all((d / "anr_traces.txt").exists() for d in dirs)


def test_tombstones_skipped_without_native_crash(tmp_path, tmp_config,
                                                 monkeypatch):
    """本次无 Native 崩溃时不该拉设备上的历史 tombstones"""
    adb = FakeAdb()
    svc = _mk_service(adb, tmp_config)
    svc._incidents = [_make_incident(type="Java 崩溃")]

    called = []
    monkeypatch.setattr(svc, "_run",
                        lambda cmd, timeout=30, tag=None: called.append(cmd))

    svc._pull_tombstones(tmp_path, "base")

    assert called == [], "无 Native 崩溃不应触发 tombstone 拉取"
    assert not (tmp_path / "base_tombstones").exists()


def test_tombstones_pulled_with_native_crash(tmp_path, tmp_config,
                                             monkeypatch):
    """确有 Native 崩溃时才拉 tombstone"""
    adb = FakeAdb()
    svc = _mk_service(adb, tmp_config)
    svc._incidents = [_make_incident(type="Native 崩溃")]

    class R:
        returncode = 0
        stdout = ""

    called = []
    monkeypatch.setattr(svc, "_run",
                        lambda cmd, timeout=30, tag=None:
                        (called.append(cmd), R())[1])

    svc._pull_tombstones(tmp_path, "base")

    assert any("tombstones" in c for c in called), "有 Native 崩溃应拉 tombstone"
