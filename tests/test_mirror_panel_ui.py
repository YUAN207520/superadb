"""MirrorPanel 单服务实例化验证（offscreen Qt，标准 pytest 函数）
不触碰真实用户配置：ConfigService 用 tmp_config fixture 的临时 db。
信号槽行为验证不 disconnect 原连接，改用 QSignalSpy 式的独立临时连接。"""

from app.core.services.adb_service import AdbService
from app.core.services.scrcpy_service import ScrcpyService
from app.presentation.views.mirror_panel import MirrorPanel

# 验证面板持有服务且槽函数存在
_PANEL_ATTRS = (
    "_on_frame", "_on_fps", "_on_started", "_on_stopped",
    "_on_error", "_on_start", "_on_stop", "_on_tap",
    "refresh_display_ids", "apply_colors", "set_device_provider",
)
# 旧回退 API 不应存在
_REMOVED_APIS = ("_on_fallback", "_start_internal", "_scrcpy", "_screencap",
                 "force_legacy")


def _make_panel(tmp_config, qt_app):
    adb = AdbService(tmp_config)
    ss = ScrcpyService(adb)
    panel = MirrorPanel(ss)
    return ss, panel


def test_panel_holds_service_and_slots(tmp_config, qt_app):
    ss, panel = _make_panel(tmp_config, qt_app)
    assert panel._svc is ss, "panel._svc 应为传入的 ScrcpyService"
    for name in _PANEL_ATTRS:
        assert hasattr(panel, name), f"缺少 {name}"


def test_removed_fallback_apis_absent(tmp_config, qt_app):
    _, panel = _make_panel(tmp_config, qt_app)
    for gone in _REMOVED_APIS:
        assert not hasattr(panel, gone), f"已移除的 API 仍存在: {gone}"


def test_error_signal_reaches_slot(tmp_config, qt_app):
    """error 信号发射后应被独立监听者收到（不破坏 panel 原有连接）"""
    ss, panel = _make_panel(tmp_config, qt_app)
    received = []
    # 临时注入独立监听者（不动 panel._on_error 原连接，也不 disconnect 服务信号）
    ss.error.connect(lambda msg: received.append(msg))
    try:
        ss.error.emit("test-err")
        qt_app.processEvents()
        assert received == ["test-err"], f"error 信号异常: {received}"
    finally:
        # 清理临时连接，防影响后续测试
        try:
            ss.error.disconnect()
        except (TypeError, RuntimeError):
            pass


def test_no_fallback_needed_signal(tmp_config, qt_app):
    """服务信号集合中不应再有 fallback_needed"""
    ss, _ = _make_panel(tmp_config, qt_app)
    sig_type = type(ScrcpyService.started)  # PySide6 SignalInstance
    sigs = {s for s in dir(ScrcpyService) if not s.startswith("_") and
            isinstance(getattr(ScrcpyService, s, None), sig_type)}
    assert "fallback_needed" not in sigs, "fallback_needed 信号应已移除"


# ------------------------------------------------- 健康检查会话校验

class _BlankPlayer:
    """截图为纯色的假 mpv 播放器（uniq=1 判为无有效画面）"""
    terminated = False

    def screenshot_raw(self):
        from PIL import Image
        return Image.new("RGB", (16, 16), (0, 0, 0))


def _spy_fallback(panel):
    calls = []
    panel._svc.stop = lambda: calls.append("stop")
    panel._teardown_mpv = lambda: calls.append("teardown")
    panel._on_start = lambda: calls.append("start")
    return calls


def test_health_check_ignores_stale_session(tmp_config, qt_app):
    """5s 重试窗口内用户已重启投屏（会话序号变了），迟到检查必须作废，
    不得把 _mpv_fallback 强加给新会话、不得 stop/restart 正常投屏。"""
    _, panel = _make_panel(tmp_config, qt_app)
    panel._mpv_player = _BlankPlayer()
    panel._mpv_session = 7  # 当前是新会话
    calls = _spy_fallback(panel)

    panel._mpv_health_check(retry=False, seq=6)  # 旧会话的快照

    assert calls == [], f"旧会话检查不应触发回退: {calls}"
    assert getattr(panel, "_mpv_fallback", False) is False


def test_health_check_falls_back_in_same_session(tmp_config, qt_app):
    """同一会话内确实无画面时才回退（确认校验没有把正常回退也挡掉）"""
    _, panel = _make_panel(tmp_config, qt_app)
    panel._mpv_player = _BlankPlayer()
    panel._mpv_session = 7
    calls = _spy_fallback(panel)

    panel._mpv_health_check(retry=False, seq=7)

    assert calls == ["stop", "teardown", "start"], f"同会话应回退: {calls}"
    assert panel._mpv_fallback is True


# --------------------------------------- 全屏放大：显示与触控同一策略

def test_screen_label_upscales_when_label_larger(qt_app):
    """全屏时 label 大于设备分辨率必须等比放大铺满，而非停在原始尺寸。

    历史缺陷：_recalc_mapping 用 fit<1 才缩放（"只缩不放"），全屏后
    1280x720 设备画面只占 1920x1080 屏幕中央一小块，四周大幅留白。
    """
    from app.presentation.views.mirror_panel import _ScreenLabel
    lab = _ScreenLabel()
    lab.resize(1920, 1080)              # 全屏 label（dpr=1 环境下）
    lab.set_device_resolution(1280, 720)
    assert abs(lab._scale - 1.5) < 1e-6, \
        f"scale 应为 1.5（放大铺满），实际 {lab._scale}"
    assert abs(lab._offset_x) < 1e-6 and abs(lab._offset_y) < 1e-6, \
        "画面应铺满，不留偏移"
    # 触控映射随同一 scale：四角与中心都必须落在设备坐标域内
    assert lab._to_device(0, 0) == (0, 0)
    assert lab._to_device(960, 540) == (640, 360)
    assert lab._to_device(1919, 1079) == (1279, 719)


def test_screen_label_downsizes_when_label_smaller(qt_app):
    """缩小场景（面板窗口小于设备分辨率）保持等比缩小 + 居中留白"""
    from app.presentation.views.mirror_panel import _ScreenLabel
    lab = _ScreenLabel()
    lab.resize(640, 360)
    lab.set_device_resolution(1280, 720)
    assert abs(lab._scale - 0.5) < 1e-6
    assert lab._to_device(320, 180) == (640, 360)
    assert lab._to_device(0, 0) == (0, 0)


def test_refit_last_frame_upscales_to_fill(qt_app):
    """全屏切换后静止画面（0 新帧）也要按铺满尺寸重绘缓存帧"""
    from PySide6.QtGui import QImage
    _, panel = _make_panel(None, qt_app)
    panel._device_w, panel._device_h = 1280, 720
    panel._screen_label.resize(1920, 1080)
    img = QImage(1280, 720, QImage.Format_ARGB32)
    img.fill(0xFF112233)
    panel._last_frame = img
    panel._refit_last_frame()
    pm = panel._screen_label.pixmap()
    assert not pm.isNull()
    dpr = panel._screen_label.devicePixelRatioF()
    assert abs(pm.width() - 1920 * dpr) <= 2, \
        f"缓存帧应放大到铺满宽度，实际 {pm.width()}"


# --------------------------------------- 全屏放大：尺寸反馈环回归

def test_screen_label_size_hints_ignore_pixmap(qt_app):
    """sizeHint/minimumSizeHint 不得随 pixmap 增长。

    回归缺陷：QLabel 默认 sizeHint = pixmap 逻辑尺寸 + 样式表边框，
    而 pixmap 又按 label 当前尺寸逐帧缩放 —— 每帧撑大 4px，全屏
    （主窗口尺寸锁已解除）时无上限放大直至超出屏幕。
    """
    from PySide6.QtGui import QImage, QPixmap

    from app.presentation.views.mirror_panel import _ScreenLabel
    lab = _ScreenLabel()
    lab.resize(800, 450)
    base = lab.sizeHint()
    big = QImage(4000, 2250, QImage.Format_ARGB32)
    big.fill(0xFF112233)
    lab.setPixmap(QPixmap.fromImage(big))
    qt_app.processEvents()
    assert lab.sizeHint() == base, \
        f"sizeHint 随 pixmap 变化: {base} -> {lab.sizeHint()}"
    # minimumSizeHint 必须归零：返回当前尺寸会让布局把「当前大小」
    # 当成下限，形成只能放大不能缩小的尺寸棘轮
    assert lab.minimumSizeHint().width() == 0 and \
        lab.minimumSizeHint().height() == 0, \
        f"minimumSizeHint 未归零: {lab.minimumSizeHint()}"


def test_window_shrinkable_after_large_pixmap(qt_app):
    """大 pixmap 之后窗口必须仍可缩小（minimumSizeHint 棘轮回归）。

    曾把 minimumSizeHint 实现为返回 self.size()，布局因而把当前尺寸
    当作下限：放大窗口/全屏后无法再缩回，面板被永久撑大。
    """
    from PySide6.QtGui import QImage, QPixmap
    from PySide6.QtWidgets import QSizePolicy, QVBoxLayout, QWidget

    from app.presentation.views.mirror_panel import _ScreenLabel
    lab = _ScreenLabel()
    lab.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
    lab.setMinimumSize(0, 0)
    container = QWidget()
    box = QVBoxLayout(container)
    box.setContentsMargins(0, 0, 0, 0)
    box.addWidget(lab)
    win = QWidget()
    outer = QVBoxLayout(win)
    outer.setContentsMargins(0, 0, 0, 0)
    outer.addWidget(container)
    win.resize(1000, 620)
    win.show()
    qt_app.processEvents()

    img = QImage(4000, 2250, QImage.Format_ARGB32)
    img.fill(0xFF445566)
    lab.setPixmap(QPixmap.fromImage(img))
    for _ in range(5):
        qt_app.processEvents()
    win.resize(500, 320)
    for _ in range(10):
        qt_app.processEvents()
    try:
        assert win.width() == 500, f"缩窗被阻: {win.width()}"
        assert win.height() == 320, f"缩窗被阻: {win.height()}"
    finally:
        win.close()
        win.deleteLater()
        qt_app.processEvents()


def test_fullscreen_frame_stream_does_not_grow(qt_app):
    """全屏下连续推帧，label 与窗口尺寸必须稳定（不得逐帧放大）。"""
    from PySide6.QtGui import QImage
    ss, panel = _make_panel(None, qt_app)
    panel.resize(900, 600)
    panel.show()
    qt_app.processEvents()
    ss._running = True
    panel._device_w, panel._device_h = 1280, 720
    panel._screen_label.set_device_resolution(1280, 720)
    panel._enter_fullscreen()
    qt_app.processEvents()
    label_start = (panel._screen_label.width(), panel._screen_label.height())
    win = panel.window()
    win_start = (win.width(), win.height())

    def _push(i):
        img = QImage(1280, 720, QImage.Format_ARGB32)
        img.fill(0xFF000000 | (i * 7919 % 0xFFFFFF))
        panel._on_frame(img)
        qt_app.processEvents()

    for i in range(15):
        _push(i)
    label_end = (panel._screen_label.width(), panel._screen_label.height())
    win_end = (win.width(), win.height())
    try:
        assert label_end == label_start, \
            f"label 逐帧放大: {label_start} -> {label_end}"
        assert win_end == win_start, f"窗口放大: {win_start} -> {win_end}"
    finally:
        panel._exit_fullscreen()
        qt_app.processEvents()
        panel.close()


# --------------------------------------- start() 错误发射不得持锁

def test_start_error_emit_not_holding_lock(tmp_config, qt_app):
    """start() 校验失败时 emit error 必须在 _start_lock 之外。

    _on_error 槽会同步调用 stop()，而 stop() 要拿同一把非重入锁。
    若 emit 在锁内，投屏面板将卡在「连接中」且停止按钮无效。
    这里用"emit 是否可重入获取锁"来判定发射时机。
    """
    adb = AdbService(tmp_config)
    ss = ScrcpyService(adb)
    locked_during_emit = []

    def _probe(msg):
        # 能立即拿到锁说明调用方此刻没有持锁
        got = ss._start_lock.acquire(blocking=False)
        locked_during_emit.append(not got)
        if got:
            ss._start_lock.release()

    ss.error.connect(_probe)
    # 不存在的编码 → 走到 err_msg 分支
    ss.start(device=None, display_id=None, video_codec="vp9")
    qt_app.processEvents()

    assert locked_during_emit, "应至少发射一次 error"
    assert locked_during_emit == [False], \
        f"error 发射时仍持锁（会与 _on_error→stop() 死锁）: {locked_during_emit}"


def test_health_check_schedule_snapshots_current_session(tmp_config, qt_app):
    """不带 seq 调度健康检查时，_hc_seq 必须快照当前会话号而非存 None

    回归点：原先 _hc_seq 被设为 None，等定时器回调时才回填 _mpv_session。
    若定时器等待期间用户停止/重启投屏（_mpv_session 递增），回调拿到的是
    **新**会话号，本次检查会指向并非它所检查的会话——截图失败就会误杀
    刚启动的正常会话。
    """
    _, panel = _make_panel(tmp_config, qt_app)
    panel._mpv_session = 7
    panel._schedule_mpv_health_check(delay_ms=60000)
    try:
        assert panel._hc_seq == 7,             f"_hc_seq 应为调度时的会话号 7，实际 {panel._hc_seq!r}"
        # 会话在定时器等待期间变化，快照不得跟着变
        panel._mpv_session = 8
        assert panel._hc_seq == 7, "_hc_seq 不应随 _mpv_session 变化"
    finally:
        panel._teardown_mpv()


def test_health_check_schedule_keeps_explicit_seq(tmp_config, qt_app):
    """显式传入 seq 时必须原样保留（重试路径依赖旧会话号做判定）"""
    _, panel = _make_panel(tmp_config, qt_app)
    panel._mpv_session = 3
    panel._schedule_mpv_health_check(delay_ms=60000, seq=1)
    try:
        assert panel._hc_seq == 1, f"显式 seq 被覆盖为 {panel._hc_seq!r}"
    finally:
        panel._teardown_mpv()
