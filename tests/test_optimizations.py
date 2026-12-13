"""优化项回归测试：adb 截断对齐 UTF-8、内存写入可中断、config 脏键落盘、
AdbService.ensure_ready 统一校验、设备轮询间隔随面板切换"""
import pytest

# ---------------------------------------------------------- UTF-8 安全截断

def test_truncate_utf8_safe_keeps_char_boundary():
    """截断必须回退到字符边界：否则 strict-utf8 解码失败后落 GBK
    回退，整段中文被解成乱码"""
    from app.infrastructure.system.adb_executor import AdbExecutor
    src = "设备中文输出测试" * 60000
    b = src.encode("utf-8")
    cut = AdbExecutor._truncate_utf8_safe(b, 500000)
    cut.decode("utf-8")  # 不应抛异常
    out = AdbExecutor._decode_output(cut)
    assert out == src[:len(out)]
    assert "\ufffd" not in out


@pytest.mark.parametrize("limit", [499999, 500000, 500001, 500002])
def test_truncate_utf8_safe_all_offsets_valid(limit):
    from app.infrastructure.system.adb_executor import AdbExecutor
    b = ("中" * 400000).encode("utf-8")
    AdbExecutor._truncate_utf8_safe(b, limit).decode("utf-8")


def test_truncate_utf8_safe_short_and_ascii():
    from app.infrastructure.system.adb_executor import AdbExecutor
    assert AdbExecutor._truncate_utf8_safe(b"abc", 10) == b"abc"
    assert AdbExecutor._truncate_utf8_safe(b"a" * 100, 50) == b"a" * 50


# ---------------------------------------------------------- 内存写入可中断

def test_memory_write_stop_terminates_tagged_procs():
    """stop() 必须定向终止本服务的 adb 子进程，否则 dd(600s) 阻塞时
    用户点停止要等满超时"""
    from unittest.mock import MagicMock

    from app.core.services.memory_write_service import MemoryWriteService

    adb = MagicMock()
    svc = MemoryWriteService(adb, MagicMock())
    svc.stop()

    adb.terminate_tag.assert_called_once_with(MemoryWriteService.PROC_TAG)


def test_memory_write_all_commands_are_tagged():
    """【静态架构守卫】除 _run 封装自身外，不应有裸 run_command 调用。

    不是行为断言：要覆盖每条 adb 路径的行为测试才能等价验证，
    成本远高于收益。此处用 AST 守住单一入口这一架构约束——
    一旦有人绕过 _run 直接调 run_command，该命令就丢了 tag，
    stop() 的 terminate_tag 无法中断它。
    """
    import ast
    import inspect
    import textwrap

    from app.core.services.memory_write_service import MemoryWriteService

    src = textwrap.dedent(inspect.getsource(MemoryWriteService))
    tree = ast.parse(src)
    offenders = []
    for fn in [n for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]:
        if fn.name == "_run":
            continue
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "run_command"
                    # 目标形如 self._adb（任意 xxx.run_command 都算漏网）
                    and "adb" in ast.unparse(node.func.value).lower()):
                offenders.append(f"{fn.name}:{node.lineno}")
    assert not offenders, f"未带 tag 的 adb 调用: {offenders}"


# ---------------------------------------------------------- config 脏键

def test_config_shutdown_flushes_dirty_keys(tmp_config, monkeypatch):
    """shutdown 必须补写队列满时被拒的脏键，否则退出时静默丢失配置"""
    # 队列塞满 → set() 走脏键分支
    queue = tmp_config._write_queue
    monkeypatch.setattr(queue, "put", lambda *a, **k: (_ for _ in ()).throw(
        __import__("queue").Full()))
    tmp_config.set("dirty_key", {"a": 1})
    assert "dirty_key" in tmp_config._dirty_keys

    tmp_config.shutdown()

    # 重新建实例读库，确认脏键已落盘
    from app.core.services.config_service import ConfigService
    svc2 = ConfigService()
    try:
        assert svc2.get("dirty_key") == {"a": 1}
    finally:
        svc2.shutdown()

# ---------------------------------------------------------- ensure_ready 统一校验

def test_ensure_ready_returns_none_when_ok(tmp_config, monkeypatch):
    from app.core.services.adb_service import AdbService
    svc = AdbService(tmp_config)
    monkeypatch.setattr(svc, "is_available", lambda: True)
    monkeypatch.setattr(svc, "get_devices", lambda timeout=30: ["dev1"])
    assert svc.ensure_ready() is None
    assert svc.ensure_ready("dev1") is None


def test_ensure_ready_reports_no_adb(tmp_config, monkeypatch):
    from app.core.services.adb_service import AdbService
    svc = AdbService(tmp_config)
    monkeypatch.setattr(svc, "is_available", lambda: False)
    assert svc.ensure_ready() == AdbService.MSG_NO_ADB


def test_ensure_ready_reports_no_device(tmp_config, monkeypatch):
    from app.core.services.adb_service import AdbService
    svc = AdbService(tmp_config)
    monkeypatch.setattr(svc, "is_available", lambda: True)
    monkeypatch.setattr(svc, "get_devices", lambda timeout=30: [])
    assert svc.ensure_ready() == AdbService.MSG_NO_DEVICE


def test_ensure_ready_reports_missing_target_device(tmp_config, monkeypatch):
    """多设备场景：目标设备拔掉后必须报错，不能默认用别的设备"""
    from app.core.services.adb_service import AdbService
    svc = AdbService(tmp_config)
    monkeypatch.setattr(svc, "is_available", lambda: True)
    monkeypatch.setattr(svc, "get_devices", lambda timeout=30: ["other"])
    err = svc.ensure_ready("dev1")
    assert err and "dev1" in err


# ---------------------------------------------------------- 轮询间隔

def test_poll_interval_switches_by_panel(qt_app, monkeypatch):
    """设备敏感页 3s、其它页 15s；切页时即时生效"""
    from PySide6.QtCore import QTimer

    from app.presentation.controllers.main_controller import MainController

    ctrl = MainController.__new__(MainController)
    ctrl._device_timer = QTimer()
    ctrl._device_timer.setInterval(MainController.POLL_INTERVAL_ACTIVE)
    # 间隔已改由配置驱动，Fake 配置返回与类常量一致的默认值
    ctrl.config_service = _FakePollConfig()

    class FakeView:
        def __init__(self, sensitive):
            self._s = sensitive
        def is_device_sensitive_panel(self):
            return self._s

    ctrl.view = FakeView(True)
    ctrl._sync_device_poll_interval()
    assert ctrl._device_timer.interval() == MainController.POLL_INTERVAL_ACTIVE

    ctrl.view = FakeView(False)
    ctrl._sync_device_poll_interval()
    assert ctrl._device_timer.interval() == MainController.POLL_INTERVAL_IDLE


def test_poll_interval_follows_config(qt_app):
    """设置页改过轮询间隔后，切页应按配置值切换而非写死的常量"""
    from PySide6.QtCore import QTimer

    from app.presentation.controllers.main_controller import MainController

    ctrl = MainController.__new__(MainController)
    ctrl._device_timer = QTimer()
    ctrl.config_service = _FakePollConfig(active=5000, idle=45000)

    class FakeView:
        def __init__(self, sensitive):
            self._s = sensitive
        def is_device_sensitive_panel(self):
            return self._s

    ctrl.view = FakeView(True)
    ctrl._sync_device_poll_interval()
    assert ctrl._device_timer.interval() == 5000

    ctrl.view = FakeView(False)
    ctrl._sync_device_poll_interval()
    assert ctrl._device_timer.interval() == 45000


class _FakePollConfig:
    """轮询间隔的最小配置替身"""

    def __init__(self, active=None, idle=None):
        from app.presentation.controllers.main_controller import MainController
        self._active = (active if active is not None
                        else MainController.POLL_INTERVAL_ACTIVE)
        self._idle = (idle if idle is not None
                      else MainController.POLL_INTERVAL_IDLE)

    def get_poll_interval_active(self):
        return self._active

    def get_poll_interval_idle(self):
        return self._idle


# ---------------------------------------------------------- 主题/样式不变量

def test_all_builtin_themes_are_light():
    """内置主题必须全部自带 panel_fg + background，且不得依赖 is_dark：
    style_factory 已按浅色单一形态实现，主题若变深色会整体不可读"""
    from app.core.services.theme_service import ThemeService
    ts = ThemeService()
    names = ts.get_theme_names()
    assert names, "内置主题列表不能为空"
    for name in names:
        colors = ts.get_theme_colors(name)
        assert "is_dark" not in colors, f"主题 {name} 不应带 is_dark 键"
        assert colors.get("panel_fg"), f"主题 {name} 缺少 panel_fg"
        assert colors.get("background"), f"主题 {name} 缺少 background"
        assert colors.get("panel_bg"), f"主题 {name} 缺少 panel_bg"


# ---------------------------------------------------------- monkey adb tag

def test_monkey_all_adb_calls_use_proc_tag():
    """【静态架构守卫】monkey 服务所有同步 adb 必须走 _run（带 tag）。

    不是行为断言：否则 stop 时阻塞中的 dumpsys(30s)/logcat(20s)
    无法被 terminate_tag 定向中断。用 AST 守住"只有 _run 能调
    run_command"这一约定，比逐个路径写行为测试更经济。
    """
    import ast
    import inspect
    import textwrap

    from app.core.services import monkey_service

    tree = ast.parse(textwrap.dedent(inspect.getsource(monkey_service)))

    run_body_lines = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "_run":
            run_body_lines.update(range(node.lineno, (node.end_lineno or 0) + 1))

    untagged = []
    for node in ast.walk(tree):
        if (isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "run_command"
                and node.lineno not in run_body_lines):
            untagged.append(node.lineno)
    assert not untagged, f"存在未带 tag 的 run_command 调用: {untagged}"


def test_monkey_run_helper_passes_tag():
    """_run 统一入口必须把 PROC_TAG 传下去。

    行为验证：注入 fake adb，调用 _run 后检查 run_command 收到的 tag。
    tag 缺失会导致 stop 时 terminate_tag 无法中断阻塞中的
    dumpsys(30s)/logcat(20s)。
    """
    from unittest.mock import MagicMock

    from app.core.services.monkey_service import MonkeyService

    adb = MagicMock()
    adb.run_command.return_value = MagicMock(returncode=0, stdout="", stderr="")
    svc = MonkeyService(adb, MagicMock())
    svc._device = "SERIAL"
    svc._run("adb shell echo hi", timeout=5)

    assert adb.run_command.call_count == 1
    kwargs = adb.run_command.call_args.kwargs
    assert kwargs.get("tag") == MonkeyService.PROC_TAG, \
        f"_run 未传 PROC_TAG，实际 tag={kwargs.get('tag')!r}"
    assert kwargs.get("device") == "SERIAL", "应把当前设备传下去"


def test_monkey_stop_calls_terminate_tag():
    """stop 必须调用 terminate_tag 中断阻塞命令。

    行为验证：fake adb 记录 terminate_tag 调用，断言收到的是本服务的
    PROC_TAG（用错 tag 会杀不掉自己的进程，也可能误杀别的服务）。
    terminate_tag 在 stop 的后台清理线程里执行，故轮询等待。
    """
    from unittest.mock import MagicMock

    from app.core.services.monkey_service import MonkeyService
    from tests.wait_utils import wait_until

    adb = MagicMock()
    svc = MonkeyService(adb, MagicMock())
    svc._running = True      # stop() 对未运行状态提前返回
    svc.stop()

    # 纯后台线程状态，无 Qt 信号参与，无需泵事件；2s 足够（原先固定 10s）
    assert wait_until(lambda: adb.terminate_tag.called, timeout=2.0,
                      pump_events=False), "stop 未在限时内调用 terminate_tag"
    svc._join_workers()

    adb.terminate_tag.assert_called_once_with(MonkeyService.PROC_TAG)


def test_monkey_stop_emits_outside_finish_lock():
    """stopped 必须在 _finish_lock 外发射（与 _finish 一致）。

    持锁 emit 时，若槽内同步调用 stop()/_finish()（都持同一把锁）
    会自死锁。行为判定：槽内非阻塞重入获取 _finish_lock，
    拿不到即说明 emit 时仍持锁。
    """
    from unittest.mock import MagicMock

    from app.core.services.monkey_service import MonkeyService

    svc = MonkeyService(MagicMock(), MagicMock())
    svc._running = True          # stop() 对未运行状态提前返回

    reentered = []
    # DirectConnection + 同线程 emit：槽在 emit() 调用栈内同步执行
    svc.stopped.connect(
        lambda: reentered.append(svc._finish_lock.acquire(blocking=False)))
    svc.stop()
    svc._join_workers()

    if reentered and reentered[0]:
        svc._finish_lock.release()
    assert reentered == [True], \
        "stopped 在 _finish_lock 内发射，槽内重入会自死锁"


def test_memory_write_ensure_ready_in_worker_not_entry():
    """【静态架构守卫】ensure_ready 不得出现在 UI 线程调用的公共入口里。

    写行为测试需构造 adb 慢响应并测量 UI 线程阻塞时长，脆弱且慢；
    此处检查调用位置这一架构约束即可：write_to_device/clean_device
    由按钮槽直接调用（UI 线程），其中的 ensure_ready 会同步跑
    adb devices（最长 10s）冻结界面。
    """
    import inspect
    import textwrap

    from app.core.services.memory_write_service import MemoryWriteService

    for name in ("write_to_device", "clean_device"):
        src = textwrap.dedent(inspect.getsource(getattr(MemoryWriteService, name)))
        # 只匹配真实调用，忽略注释里的说明文字
        call_lines = [ln for ln in src.splitlines()
                      if "self._adb.ensure_ready(" in ln and not ln.strip().startswith("#")]
        assert not call_lines, f"{name} 在 UI 线程入口调用了 ensure_ready"

    # worker 内必须有校验
    for name in ("_write_device_worker", "_write_device_all_worker",
                 "_clean_device_worker", "_clean_device_all_worker"):
        src = textwrap.dedent(inspect.getsource(getattr(MemoryWriteService, name)))
        assert "self._adb.ensure_ready(" in src, f"{name} 缺少前置校验"


# ---------------------------------------------------------- 投屏空闲停止

def test_mirror_idle_timer_uses_config(qt_app):
    """投屏空闲定时器必须按配置的分钟数计时，不能用写死的 5 分钟

    回归点：该超时原为硬编码 5*60*1000，用户无法调整；改为配置后
    若忘了读配置，设置项就成了摆设。
    """

    from app.presentation.controllers.main_controller import MainController

    class _FakeMirrorRunning:
        def is_running(self):
            return True

    class _FakeView:
        def mirror_panel_index(self):
            return 3

    ctrl = MainController.__new__(MainController)
    ctrl.view = _FakeView()
    ctrl.mirror_service = _FakeMirrorRunning()
    ctrl.config_service = _FakeIdleConfig(17)
    ctrl._mirror_idle_timer = None

    ctrl._on_panel_switched(0)   # 切到非投屏页 -> 启动空闲计时

    timer = ctrl._mirror_idle_timer
    assert timer is not None, "切走投屏页应启动空闲定时器"
    assert timer.interval() == 17 * 60 * 1000, (
        f"应按配置 17 分钟计时，实际 {timer.interval()} ms")
    timer.stop()
    timer.deleteLater()


def test_mirror_idle_timer_cancelled_on_return(qt_app):
    """切回投屏页必须取消计时（否则回来还会被自动停止）"""
    from app.presentation.controllers.main_controller import MainController

    class _FakeMirrorRunning:
        def is_running(self):
            return True

    class _FakeView:
        def mirror_panel_index(self):
            return 3

    ctrl = MainController.__new__(MainController)
    ctrl.view = _FakeView()
    ctrl.mirror_service = _FakeMirrorRunning()
    ctrl.config_service = _FakeIdleConfig(5)
    ctrl._mirror_idle_timer = None

    ctrl._on_panel_switched(0)      # 切走
    assert ctrl._mirror_idle_timer is not None
    ctrl._on_panel_switched(3)      # 切回投屏页
    assert ctrl._mirror_idle_timer is None, "切回后定时器应被清除"


class _FakeIdleConfig:
    """投屏空闲超时的最小配置替身"""

    def __init__(self, minutes):
        self._minutes = minutes

    def get_mirror_idle_timeout(self):
        return self._minutes

    def get_poll_interval_active(self):
        return 3000

    def get_poll_interval_idle(self):
        return 15000


# ---------------------------------------------------------- service 侧下沉

def test_run_sequence_with_loop_expands_commands():
    """循环次数必须在 service 侧展开为重复序列。

    展开发生在 service 可让所有调用方（串口快捷键、脚本、诊断）共用
    同一语义，也便于单测覆盖；此前散落在 controller 里，只能靠读源码确认。
    """
    from unittest.mock import MagicMock

    from app.core.services.serial_service import SerialService

    svc = SerialService.__new__(SerialService)
    svc.run_sequence = MagicMock()
    svc.run_sequence_with_loop("seq", ["a", "b"], loop_count=3,
                               interval=0.1, hex_mode=True)
    args, kwargs = svc.run_sequence.call_args
    assert args[0] == "seq"
    assert args[1] == ["a", "b"] * 3, "循环次数必须展开成重复序列"
    assert kwargs["interval"] == 0.1
    assert kwargs["hex_mode"] is True
    assert kwargs["append_newline"] is True


def test_run_sequence_with_loop_clamps_zero():
    """loop_count < 1 按 1 处理：用户意图是最少跑一遍，不是不执行"""
    from unittest.mock import MagicMock

    from app.core.services.serial_service import SerialService

    svc = SerialService.__new__(SerialService)
    svc.run_sequence = MagicMock()
    svc.run_sequence_with_loop("seq", ["a"], loop_count=0)
    assert svc.run_sequence.call_args[0][1] == ["a"]


def test_adb_execute_async_reports_success(tmp_config):
    """execute_async 在工作线程执行并把格式化输出交给回调"""
    import threading
    import time
    from unittest.mock import MagicMock

    from app.core.services.adb_service import AdbService
    from app.infrastructure.system.adb_executor import CompletedResult

    svc = AdbService(tmp_config)
    svc.ensure_ready = lambda device=None: None
    svc.run_command = MagicMock(return_value=CompletedResult(
        returncode=0, stdout="line1\n\n", stderr="warn\n"))

    got = []
    done = threading.Event()

    def _on_done(rc, out):
        got.append((rc, out))
        done.set()

    svc.execute_async("shell echo hi", "SERIAL", on_done=_on_done)
    assert done.wait(10), "回调未在 10s 内触发"
    time.sleep(0.05)
    rc, out = got[0]
    assert rc == 0
    assert out == "line1\n[stderr] warn", f"输出格式不符: {out!r}"
    assert svc.run_command.call_args.kwargs["device"] == "SERIAL"


def test_adb_execute_async_reports_not_ready(tmp_config):
    """前置检查失败时以 -1 回报，且不执行命令"""
    import threading
    from unittest.mock import MagicMock

    from app.core.services.adb_service import AdbService

    svc = AdbService(tmp_config)
    svc.ensure_ready = lambda device=None: "未检测到设备"
    svc.run_command = MagicMock()

    got = []
    done = threading.Event()

    def _on_done(rc, out):
        got.append((rc, out))
        done.set()

    svc.execute_async("shell echo hi", None, on_done=_on_done)
    assert done.wait(10), "回调未在 10s 内触发"
    rc, out = got[0]
    assert rc == -1
    assert "未检测到设备" in out
    svc.run_command.assert_not_called()


# ---------------------------------------------------------- config getter 收敛

def test_config_int_getters_clamp_and_fallback(tmp_config):
    """_get_int 收敛后的语义必须与各 getter 原有行为一致：

    - 类型错误/缺失 → 默认值
    - 越界值 → 夹到声明区间
    夹取在读取侧做，手改配置文件写入的越界值同样被纠正。
    """
    # 类型错误 → 默认值
    tmp_config.set("adb_timeout", "not-a-number")
    assert tmp_config.get_adb_timeout() == 60

    # 越界 → 夹取
    tmp_config.set("adb_timeout", 9999)
    assert tmp_config.get_adb_timeout() == 300
    tmp_config.set("adb_timeout", 1)
    assert tmp_config.get_adb_timeout() == 5

    tmp_config.set("poll_interval_active", 1)
    assert tmp_config.get_poll_interval_active() == 1000
    tmp_config.set("poll_interval_idle", 10**9)
    assert tmp_config.get_poll_interval_idle() == 300000
    tmp_config.set("console_max_lines", 1)
    assert tmp_config.get_console_max_lines() == 200
    tmp_config.set("mirror_idle_timeout", 0)
    assert tmp_config.get_mirror_idle_timeout() == 1
    tmp_config.set("mirror_idle_timeout", 999)
    assert tmp_config.get_mirror_idle_timeout() == 60


def test_config_int_getters_without_clamp(tmp_config):
    """未声明区间的 getter（monkey/投屏参数）只做类型兜底，不做夹取"""
    tmp_config.set("monkey_events", "bad")
    assert tmp_config.get_monkey_events() == 2000
    tmp_config.set("monkey_duration", "bad")
    assert tmp_config.get_monkey_duration() == 60
    tmp_config.set("monkey_throttle", "bad")
    assert tmp_config.get_monkey_throttle() == 1000

    # 无区间限制：大值原样返回
    tmp_config.set("monkey_events", 999999)
    assert tmp_config.get_monkey_events() == 999999
    tmp_config.set("mirror_bitrate", 123456789)
    assert tmp_config.get_mirror_bitrate() == 123456789
    tmp_config.set("mirror_max_fps", "bad")
    assert tmp_config.get_mirror_max_fps() == 30
    tmp_config.set("mirror_max_size", "bad")
    assert tmp_config.get_mirror_max_size() == 0


def test_config_str_getters_fallback(tmp_config):
    """_get_str 收敛后的路径/种子 getter：缺失返回默认，非字符串回落默认"""
    assert tmp_config.get_adb_path() is None
    assert tmp_config.get_screenshot_dir() is None
    assert tmp_config.get_record_dir() is None
    assert tmp_config.get_monkey_dir() is None
    assert tmp_config.get_monkey_seed() == ""

    tmp_config.set("adb_path", "C:/platform-tools/adb.exe")
    assert tmp_config.get_adb_path() == "C:/platform-tools/adb.exe"
    tmp_config.set("monkey_seed", "abc")
    assert tmp_config.get_monkey_seed() == "abc"

    # 手改配置写入非字符串：不能把 int 透给调用方拼路径
    tmp_config.set("screenshot_dir", 123)
    assert tmp_config.get_screenshot_dir() is None


def test_config_bool_getters_fallback(tmp_config):
    """_get_bool 收敛后的开关 getter 保持 bool 转换语义"""
    assert tmp_config.get_close_to_tray() is False
    assert tmp_config.get_mirror_enhanced() is False
    tmp_config.set("close_to_tray", True)
    assert tmp_config.get_close_to_tray() is True
    # 非布尔真值同样为 True（与原 bool(...) 行为一致）
    tmp_config.set("mirror_enhanced", 1)
    assert tmp_config.get_mirror_enhanced() is True


# ---------------------------------------------------------- 启动失败恢复

def test_mirror_start_failure_recovers_buttons_even_if_teardown_raises(qt_app, monkeypatch):
    """start() 失败 + mpv teardown 也抛异常时，按钮仍必须恢复。

    回归点：teardown 在 except 块内且未包裹，它抛异常会跳过后续全部
    按钮恢复，开始/停止按钮永久停在禁用态，用户只能重启应用。
    """
    from unittest.mock import MagicMock

    import app.core.services.mpv_player as MP
    from app.presentation.views.mirror_panel import MirrorPanel

    # 隔离 mpv：_on_start 会走 _try_setup_mpv，开发机存在
    # _mpvdev/libmpv-2.dll 时会真的加载 120MB DLL 并起事件线程。
    # 线程挂在 MpvPlayer 上，测试结束后面板被 GC、线程仍在跑，
    # 解释器关闭时 mpv 事件循环访问已释放内存 → 间歇性 access
    # violation（实测约 1/4 命中，与测试逻辑无关）。本用例只关心
    # 按钮状态恢复，让 ensure_mpv_dll 返回 None 走 PyAV 路径即可。
    monkeypatch.setattr(MP, "ensure_mpv_dll", lambda: None)

    panel = MirrorPanel(MagicMock())
    panel._mirror_idle_timer = None
    panel._devices_available = True      # 跳过前置设备检查
    panel._get_selected_device = lambda: "SERIAL"
    panel._get_selected_display_id = lambda: None

    def _boom(*a, **k):
        raise RuntimeError("mpv teardown 炸了")

    panel._teardown_mpv = _boom
    panel._svc = MagicMock()
    panel._svc.start.side_effect = RuntimeError("server 启动失败")

    panel._on_start()

    assert panel._start_btn.isEnabled(), "启动按钮必须恢复可用"
    assert not panel._stop_btn.isEnabled(), "停止按钮应保持禁用"
    assert "启动失败" in panel._screen_label.text()
