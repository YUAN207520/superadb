"""投屏面板 — 多屏幕切换投屏 + 触摸交互（scrcpy 视频流）"""

import logging
from time import monotonic

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPalette, QPixmap
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from ...core.constants import DEFAULT_MIRROR_MAX_FPS
from ..widgets import style_factory as sf
from ..widgets.base_panel import BasePanel
from ..widgets.styled_combo_box import StyledComboBox

logger = logging.getLogger("超级ADB.MirrorPanel")


class _ScreenLabel(QLabel):
    """带触摸事件映射的投屏画面 QLabel"""

    touch_tapped = Signal(int, int)
    motion_started = Signal(int, int)
    motion_moved = Signal(int, int)
    motion_ended = Signal(int, int)
    size_changed = Signal()  # 尺寸实际变化（全屏切换等），panel 据此重同步

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAlignment(Qt.AlignCenter)
        self.setScaledContents(False)
        # 错误提示等长文本自动换行，避免单行截断显示不全
        self.setWordWrap(True)
        self._dev_w = 0
        self._dev_h = 0
        self._scale = 1.0
        self._offset_x = 0.0
        self._offset_y = 0.0
        self._press_pos = None
        self._down_sent = False  # 位移超 slop 或长按超时后实际发出 DOWN 才置 True
        self._last_move_xy = None  # 最后一次成功注入的 MOVE 坐标（松开越界时兜底发 UP）
        self._down_xy = None  # DOWN 实际发出的坐标（长按无 MOVE 时兜底发 UP）
        self._lp_timer = QTimer(self)  # 长按检测定时器（600ms），全程复用
        self._lp_timer.setSingleShot(True)
        self._lp_timer.timeout.connect(self._on_long_press)
        self._last_move_sent = 0.0  # MOVE 事件节流时间戳
        self.setCursor(Qt.PointingHandCursor)

    def sizeHint(self):
        """sizeHint 固定为当前尺寸，切断 setPixmap 的尺寸反馈环。

        QLabel 默认 sizeHint = pixmap 逻辑尺寸 + 边框/padding。本标签的
        pixmap 又按 label 当前尺寸逐帧缩放，于是「pixmap 变大 → sizeHint
        变大 → layout 多给 4px（2px×2 边框）→ 下一帧 pixmap 更大」形成
        正反馈。面板态被主窗口 setFixedSize 钳住，全屏（尺寸锁解除）时
        无上限——表现为画面不断放大直至超出屏幕。
        """
        return self.size()

    def minimumSizeHint(self):
        """最小尺寸提示归零，同样切断随 pixmap 增长的下限。

        不能用返回当前尺寸实现：minimumSizeHint 会参与布局的最小尺寸
        计算，返回 self.size() 等于「当前多大，下限就多大」，形成尺寸
        棘轮——窗口只能变大不能变小（实测放大后无法缩回）。

        归零后由 setMinimumSize(0, 0) + Expanding 策略决定实际占用，
        既不受 pixmap 影响，也不锁死缩窗能力。
        """
        return QSize(0, 0)

    def set_device_resolution(self, w: int, h: int):
        self._dev_w = w
        self._dev_h = h
        self._recalc_mapping()

    def _recalc_mapping(self):
        """根据当前 label 尺寸和设备分辨率计算等比缩放参数。

        必须与 _on_frame 的显示策略严格一致：帧等比铺满
        （可缩可放），pixmap 经 setDevicePixelRatio(dpr)
        后按逻辑尺寸 (scaled/dpr) 居中绘制。映射基准因此是
        实际画面区域而非整个 label——等比缩放后画面两侧/上下
        可能出现留白，若按整个 label 映射会导致点击坐标错位。
        """
        if self._dev_w == 0 or self._dev_h == 0:
            return
        lw = self.width()
        lh = self.height()
        if lw <= 0 or lh <= 0:
            return
        dpr = self.devicePixelRatioF()
        pw = lw * dpr  # label 物理像素
        ph = lh * dpr
        fit = min(pw / self._dev_w, ph / self._dev_h)
        # 等比铺满（可缩可放）：全屏时 label 常大于设备分辨率，若沿用
        # "只缩不放"，画面停在设备原始尺寸居中、四周大幅留白（全屏失效）。
        # 映射必须与 _on_frame/_frame_to_qimage/mpv(keepaspect) 完全一致，
        # 否则放大场景点击坐标整体偏移。
        scale = fit
        scaled_w = self._dev_w * scale / dpr  # 画面逻辑尺寸
        scaled_h = self._dev_h * scale / dpr
        self._scale = scale / dpr  # label 逻辑像素 → 设备像素
        self._offset_x = (lw - scaled_w) / 2
        self._offset_y = (lh - scaled_h) / 2

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._recalc_mapping()
        # 尺寸真正变化才通知（全屏切换/面板 resize），驱动 panel 重新
        # 同步预缩放目标——替代定时器轮询，杜绝时序偶现
        self.size_changed.emit()

    def _to_device(self, px: float, py: float) -> tuple:
        if self._dev_w <= 0 or self._dev_h <= 0:
            return -1, -1  # 分辨率未知，返回无效坐标让 send_tap 拒绝
        dx = int((px - self._offset_x) / self._scale)
        dy = int((py - self._offset_y) / self._scale)
        # 命中实际显示画面区域（等比缩放居中后的画面 rect）才有效；
        # 画面外留白（letterbox 黑边）注入会被 clamp 到设备边缘造成误点击，
        # 返回 (-1,-1) 让调用方拒绝注入
        if (px < self._offset_x or py < self._offset_y
                or dx < 0 or dy < 0
                or dx > self._dev_w - 1 or dy > self._dev_h - 1):
            return -1, -1
        dx = max(0, min(dx, self._dev_w - 1))
        dy = max(0, min(dy, self._dev_h - 1))
        return dx, dy

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press_pos = (event.position().x(), event.position().y())
            self._last_move_sent = 0.0
            self._down_sent = False
            self._down_xy = None
            self._last_move_xy = None
            # 长按支持：按下 600ms 未移动 → 注入 DOWN 并保持，设备端
            # 按真实时长触发长按（弹菜单/拖拽排序等）。移动或松开取消
            self._lp_timer.start(600)

    def _on_long_press(self):
        """按住 600ms 未移动：视为长按，注入 DOWN 并保持到松开"""
        if self._press_pos is None or self._down_sent:
            return
        dx, dy = self._to_device(*self._press_pos)
        if dx >= 0:
            self._down_sent = True
            self._down_xy = (dx, dy)
            self.motion_started.emit(dx, dy)

    def mouseMoveEvent(self, event):
        if self._press_pos is None:
            return
        px, py = self._press_pos
        dist = ((event.position().x() - px) ** 2 +
                (event.position().y() - py) ** 2) ** 0.5
        # 位移超过 slop 才算拖动：此时才补发 DOWN（+首个 MOVE），
        # 之后 MOVE 实时注入。tap 场景完全不发 DOWN——避免 GUI 事件
        # 间隔（忙时数百 ms）被设备端判定为长按。
        # slop=8px：鼠标微抖（等比缩放下 GUI 3px ≈ 设备 8px）会被
        # 设备端 touch slop 吸收，不产生拖动；太小则手抖被判为拖动
        if dist < 8:
            return
        self._lp_timer.stop()
        if not self._down_sent:
            dx, dy = self._to_device(px, py)
            if dx >= 0:
                # 仅在 DOWN 实际发出时置 True：按下点在留白区、
                # 拖入画面区时不能只置标志不发 DOWN（设备会收到孤立 MOVE）
                self._down_sent = True
                self._down_xy = (dx, dy)
                self.motion_started.emit(dx, dy)
        # 节流：MOVE 注入最快 ~60Hz（16ms），避免 TCP 写过载
        now = monotonic()
        if now - self._last_move_sent < 0.016:
            return
        self._last_move_sent = now
        dx, dy = self._to_device(event.position().x(), event.position().y())
        if dx >= 0:
            self._last_move_xy = (dx, dy)
            self.motion_moved.emit(dx, dy)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or self._press_pos is None:
            return
        self._lp_timer.stop()
        px, py = self._press_pos
        rx, ry = event.position().x(), event.position().y()
        self._press_pos = None
        dist = ((rx - px) ** 2 + (ry - py) ** 2) ** 0.5
        if not self._down_sent:
            # tap：未发过 DOWN，此刻背靠背发 DOWN+UP（零间隔），
            # 设备端看到干脆的轻点，不受 GUI 事件队列延迟影响
            if dist < 8:
                dx, dy = self._to_device(px, py)
                if dx >= 0:
                    self.touch_tapped.emit(dx, dy)
            return
        self._down_sent = False
        ex, ey = self._to_device(rx, ry)
        if ex < 0:
            # 松开点落在画面外留白（letterbox）：若不补发 UP，设备端
            # 触摸会永久按住（长按卡死）。用最后一次成功注入的 MOVE
            # 坐标兜底发 motion_end；无缓存（从未成功 MOVE）则不发
            #（长按场景该情况已被上面 dx<0 拒绝，设备本就没有 DOWN）
            if self._last_move_xy is not None:
                ex, ey = self._last_move_xy
            elif self._down_xy is not None:
                # 长按场景：DOWN 已发出但从未 MOVE，用 DOWN 坐标补发 UP，
                # 否则设备端同样永久按住
                ex, ey = self._down_xy
            else:
                return
        self.motion_ended.emit(ex, ey)


class MirrorPanel(BasePanel):
    """投屏面板（scrcpy 视频流，无回退方案）"""

    # mpv 状态探针开关（True 时 2s 周期读 mpv 属性；与流回调并发
    # 有崩溃风险，仅诊断时开启）
    DEBUG_PROBE = False

    # 跨线程 mpv play 派发（queued connection 自动派发到 GUI 线程；
    # QTimer.singleShot 在 worker 线程调用不会派发——无事件循环）
    _mpv_play_requested = Signal(object)
    # mpv 事件线程 → GUI 线程的通用派发（黑屏诊断截图等）
    _mpv_guicall = Signal(object)

    def __init__(self, mirror_service, parent=None):
        super().__init__(parent)
        self._svc = mirror_service  # ScrcpyService
        self._colors: dict[str, str] = {}
        self._device_sdk = 0  # set_device_capabilities 更新，0=未知
        self._device_w = 0
        self._device_h = 0
        # 投屏启动时缓存的设备：触摸转发必须注入到投屏的那台设备，
        # 不能每次从 _device_provider() 取当前值（运行中切换顶部
        # 下拉框会导致触摸注入到另一台设备）
        self._mirror_device = None
        self._devices_available = False  # 主控扫描后经 set_devices_available 更新
        self._init_ui()
        self._connect_signals()
        # 全屏窗口（None=非全屏态）
        self._fullscreen_win = None
        self._fs_placeholder = None
        self._fs_esc_sc = None

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)  # sf.PANEL_MARGIN 基准
        layout.setSpacing(8)

        layout.addLayout(self._build_ctrl_row())
        layout.addWidget(self._build_screen_area(), 1)

    def _build_ctrl_row(self) -> QHBoxLayout:
        """控制栏：屏幕/编码/分辨率 + FPS + 开始/停止/全屏"""
        ctrl = QHBoxLayout()
        ctrl.setContentsMargins(0, 0, 0, 0)
        ctrl.setSpacing(6)

        self._screen_combo = StyledComboBox()
        self._screen_combo.setFixedHeight(28)
        self._screen_combo.setMinimumWidth(180)
        self._screen_combo.setMaximumWidth(300)
        self._screen_combo.setCursor(Qt.PointingHandCursor)
        self._screen_combo.setToolTip("选择投屏目标屏幕")
        self._screen_combo.setPopupMinWidth(200)
        self._screen_combo.setPopupMaxHeight(140)
        self._screen_combo.addItem("默认", None)
        ctrl.addWidget(self._screen_combo)

        # 编码选择：H.264 通用兼容；H.265 同码率更清晰（需设备 HEVC 编码器，
        # 老 Android 11 车机自动回退 H.264）
        self._codec_combo = StyledComboBox()
        self._codec_combo.setFixedHeight(28)
        self._codec_combo.setFixedWidth(96)
        self._codec_combo.setCursor(Qt.PointingHandCursor)
        self._codec_combo.setToolTip("视频编码：H.264 通用兼容；H.265 同码率更清晰（需设备支持，不支持时自动回退）")
        self._codec_combo.setPopupMinWidth(200)
        self._codec_combo.setPopupMaxHeight(140)
        self._codec_combo.addItem("H.264", "h264")
        self._codec_combo.addItem("H.265", "h265")
        # 从配置恢复上次选择
        if self._svc._config is not None:
            try:
                saved = self._svc._config.get_mirror_video_codec()
                idx = 1 if saved == "h265" else 0
            except Exception:
                idx = 0
            self._codec_combo.setCurrentIndex(idx)
        self._codec_combo.currentIndexChanged.connect(self._on_codec_changed)
        ctrl.addWidget(self._codec_combo)

        # 帧率固定 30（不再提供选择）：60 帧下点击响应/画面跟进反而更慢
        # （设备编码器与呈现链路积压），实测体验劣于 30 帧。参数由
        # ScrcpyService._resolve_start_params 统一夹到 30，UI 无需控件

        # 分辨率上限：原始=编码端零缩放（点击坐标 1:1 映射，最清晰但
        # 编码耗时长）；降档可显著缩短编码→回显延迟（点击反馈更快）。
        # scrcpy max_size 按长边等比缩放，触摸坐标按 videoSize 比例映射
        self._size_combo = StyledComboBox()
        self._size_combo.setFixedHeight(28)
        self._size_combo.setFixedWidth(96)
        self._size_combo.setCursor(Qt.PointingHandCursor)
        self._size_combo.setToolTip("投屏分辨率上限：降档可显著加快点击画面反馈（编码耗时随分辨率下降）；原始=最清晰。投屏中不可切换，停止后重新开始生效")
        self._size_combo.setPopupMinWidth(200)
        self._size_combo.setPopupMaxHeight(140)
        self._size_combo.addItem("原始", 0)
        self._size_combo.addItem("1280", 1280)
        self._size_combo.addItem("1920", 1920)
        if self._svc._config is not None:
            try:
                saved_size = self._svc._config.get_mirror_max_size()
                idx = {0: 0, 1920: 2}.get(saved_size, 1)  # 非 0/1920 一律 1280
            except Exception:
                idx = 0
            self._size_combo.setCurrentIndex(idx)
        self._size_combo.currentIndexChanged.connect(self._on_size_changed)
        ctrl.addWidget(self._size_combo)

        self._fps_label = QLabel("FPS: --")
        self._fps_label.setStyleSheet("font-size:11px;")  # 颜色由 apply_colors 刷新
        self._fps_label.setFixedHeight(28)
        ctrl.addWidget(self._fps_label)

        ctrl.addStretch()

        self._start_btn = QPushButton("开始")
        self._start_btn.setFixedHeight(28)
        self._start_btn.setFixedWidth(72)
        self._start_btn.setCursor(Qt.PointingHandCursor)
        self._start_btn.clicked.connect(self._on_start)
        ctrl.addWidget(self._start_btn)

        self._stop_btn = QPushButton("停止")
        self._stop_btn.setFixedHeight(28)
        self._stop_btn.setFixedWidth(72)
        self._stop_btn.setCursor(Qt.PointingHandCursor)
        self._stop_btn.setEnabled(False)
        self._stop_btn.clicked.connect(self._on_stop)
        ctrl.addWidget(self._stop_btn)

        # 全屏投屏：视频画面 reparent 到独立全屏窗口（黑底无边框），
        # Esc/按钮/双击标题区退出并回到面板原位置
        self._fullscreen_btn = QPushButton("全屏")
        self._fullscreen_btn.setFixedHeight(28)
        self._fullscreen_btn.setFixedWidth(72)
        self._fullscreen_btn.setCursor(Qt.PointingHandCursor)
        self._fullscreen_btn.setToolTip(
            "全屏显示投屏画面（Esc 退出）")
        self._fullscreen_btn.clicked.connect(self._toggle_fullscreen)
        ctrl.addWidget(self._fullscreen_btn)

        # 全屏时隐藏的控制栏子项（退出全屏按钮保留——鼠标退出入口）
        self._fs_hide_ctrl_widgets = [
            self._screen_combo, self._codec_combo,
            self._size_combo, self._fps_label,
            self._start_btn, self._stop_btn,
        ]

        return ctrl

    def _build_screen_area(self) -> QWidget:
        """画面区：mpv 原生 host + 透明触控层 _ScreenLabel

        libmpv 硬解模式：原生 host 窗口承载 mpv 渲染（wid 嵌入），
        _ScreenLabel 作为 host 的原生子窗口叠在上层负责触控映射。
        Windows 原生窗口始终覆盖非原生绘制，故两者都置 native，
        栈序：host（mpv 视频底层）< label（透明触控层，天然在父之上）。
        """
        self._mpv_host = QWidget()
        self._mpv_host.setStyleSheet("background-color: #1a1a2e;")
        host_layout = QVBoxLayout(self._mpv_host)
        host_layout.setContentsMargins(0, 0, 0, 0)
        self._screen_label = _ScreenLabel()
        self._screen_label.setAttribute(Qt.WA_NativeWindow)
        host_layout.addWidget(self._screen_label)
        self._mpv_player = None  # MpvPlayer 实例（None=PyAV 回退模式）
        self._mpv_probe = None  # mpv 诊断探针定时器（黑屏排查用）

        self._screen_label.setText("点击「开始」投屏")
        # 初始样式同 apply_colors 的画布样式（主题刷新时统一覆盖）
        # 文本状态（连接中/错误）居中显示；视频帧由 setPixmap +
        # 对齐属性居中，不冲突
        self._screen_label.setAlignment(Qt.AlignCenter)
        self._screen_label.setMinimumHeight(200)
        # QPixmap 派生的 sizeHint 会反向撑大 label（全屏大帧回面板时
        # 表现为"放大裁切"）。sizeHint 已覆写为返回当前尺寸（见
        # _ScreenLabel.sizeHint），Expanding 让 label 占据全部可用空间
        self._screen_label.setSizePolicy(
            QSizePolicy.Expanding, QSizePolicy.Expanding)
        self._screen_label.setMinimumSize(0, 0)
        self._screen_label.touch_tapped.connect(self._on_tap)
        self._screen_label.motion_started.connect(self._on_motion_start)
        self._screen_label.motion_moved.connect(self._on_motion_move)
        self._screen_label.motion_ended.connect(self._on_motion_end)
        self._screen_label.size_changed.connect(self._on_label_resized)
        return self._mpv_host

    # 全屏最后帧缓存（尺寸变化时立即重缩放，不等新帧）
    def _refit_last_frame(self):
        """label 尺寸已变（全屏进出）但车机静止 0 新帧 → 把缓存帧
        按新尺寸重缩放立即显示，消除"旧尺寸残留直到画面变化"的空窗"""
        img = getattr(self, "_last_frame", None)
        if img is None or img.isNull():
            return
        dpr = self._screen_label.devicePixelRatioF()
        lw = self._screen_label.width() * dpr
        lh = self._screen_label.height() * dpr
        dw, dh = self._device_w, self._device_h
        if lw <= 0 or lh <= 0 or dw <= 0 or dh <= 0:
            return
        fit = min(lw / dw, lh / dh)
        # 等比铺满（可缩可放）：与 _recalc_mapping/_on_frame 一致
        exp_w, exp_h = int(dw * fit), int(dh * fit)
        scaled = img.scaled(exp_w, exp_h, Qt.KeepAspectRatio,
                            Qt.SmoothTransformation)
        if scaled.isNull():
            return
        scaled.setDevicePixelRatio(dpr)
        self._screen_label.setPixmap(QPixmap.fromImage(scaled))

    def _on_label_resized(self):
        """画面 label 实际尺寸变化（resizeEvent 事件驱动）→ 同步预缩放目标。

        全屏切换（reparent + showFullScreen）后 label 尺寸在 layout 完成
        时才确定，定时器 two-shot 仍有偶现窗口期；改为事件驱动后必然在
        最终尺寸确定后触发一次。
        """
        self._sync_display_target()
        self._refit_last_frame()

    def _connect_signals(self):
        self._mpv_play_requested.connect(
            lambda fn: fn())  # queued 跨线程派发到 GUI 线程
        self._mpv_guicall.connect(lambda fn: fn())
        for signal, slot in [
            (self._svc.frame_ready, self._on_frame),
            (self._svc.full_frame_ready, self._on_full_frame),
            (self._svc.fps_changed, self._on_fps),
            (self._svc.started, self._on_started),
            (self._svc.stopped, self._on_stopped),
            (self._svc.error, self._on_error),
            (self._svc.resolution_detected, self._on_resolution),
            (self._svc.stats_changed, self._on_stats),
        ]:
            signal.connect(slot)

    # ---- 主题 ----
    def apply_colors(self, colors: dict[str, str]):
        self._colors = colors
        accent = colors.get("accent", "#2196F3")
        accent_pressed = colors.get("accent_pressed", "#1565C0")
        panel_bg = colors.get("panel_bg", "#FFFFFF")
        card_border = colors.get("card_border", "#E0E8F0")

        bg = colors.get("background", "#F5F8FC")
        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        self.setPalette(pal)

        self._apply_start_btn_style()  # 无设备时保持置灰样式
        self._stop_btn.setStyleSheet(sf.stop_button())

        self._fps_label.setStyleSheet(f"font-size:11px; color:{accent_pressed};")

        # StyledComboBox 弹层配色同步主题（screen/codec/size）
        combo_fg = "#263238"
        for combo in (self._screen_combo, self._codec_combo, self._size_combo):
            combo.setStyleSheet(sf.combo_box(colors))
            combo.setPopupColors(panel_bg, card_border, accent, combo_fg)
        # 投屏画布背景：随主题而非固定 #1a1a2e
        canvas_bg = "#1a1a2e"
        self._canvas_bg = canvas_bg
        if hasattr(self, "_mpv_host"):
            self._mpv_host.setStyleSheet(f"background-color:{canvas_bg};")
        if hasattr(self, "_screen_label"):
            self._screen_label.setStyleSheet(
                f"background-color:{canvas_bg};border:2px solid {card_border};"
                f"color:{sf.hint_text(colors)};"
            )
        # 全屏按钮：样式随投屏状态（未投屏置灰）+ 主题
        self._sync_fullscreen_btn_state()


    def set_devices_available(self, available: bool):
        """无设备时"开始"按钮视觉置灰但可点击（点击弹提示）"""
        self._devices_available = available
        # 用属性驱动禁用外观：真禁用（setEnabled False）会吃掉点击事件，
        # 无法给出提示；样式化置灰 + 点击拦截提示更友好
        self._start_btn.setProperty("noDevice", not available)
        self._apply_start_btn_style()
        if not available:
            self._screen_label.setText("未检测到设备，请连接车机后点击「开始」")

    def _apply_start_btn_style(self):
        """开始按钮样式：无设备时降饱和置灰，恢复后正常主色"""
        colors = self._colors or {}
        if self._start_btn.property("noDevice"):
            self._start_btn.setStyleSheet(
                "QPushButton{background-color:#78909C;color:#FFFFFF;border:none;"
                "border-radius:6px;font-size:12px;font-weight:600;padding:0 14px;}"
                "QPushButton:hover{background-color:#90A4AE;}"
            )
        else:
            self._start_btn.setStyleSheet(sf.primary_button(colors))

    def set_device_capabilities(self, sdk: int, has_hevc: bool = False):
        """按设备能力限制编码选择。

        H.265 显示条件：SDK >= 31（v3.2 协议稳定 + 系统层保证 HEVC）。
        SDK < 31 一律隐藏（曾尝试探测 HEVC 编码器放开，但 v3.2 server
        在 Android 11 车机上运行数秒即断流，已回退）。SDK 未知（0）时
        不禁用。通过移除/添加 item 实现（比 model flags 置灰更可靠，
        StyledComboBox 的自定义 model 下 item(1) 可能返回 None 导致
        置灰静默失效）。投屏运行中不切换（下拉框已禁用）。
        """
        self._device_sdk = sdk
        h265_allowed = sdk == 0 or sdk >= 31 or has_hevc
        has_h265 = self._codec_combo.findText("H.265") >= 0
        if not h265_allowed and has_h265:
            # 移除 H.265 并回 H.264（选中态持久化）
            self._codec_combo.blockSignals(True)
            self._codec_combo.setCurrentIndex(0)
            idx = self._codec_combo.findText("H.265")
            if idx >= 0:
                self._codec_combo.removeItem(idx)
            self._codec_combo.blockSignals(False)
            if self._svc._config is not None:
                try:
                    self._svc._config.set_mirror_video_codec("h264")
                except Exception:
                    pass
            self._codec_combo.setToolTip(
                "视频编码：H.264（当前设备不支持 H.265，已锁定 H.264）")
        elif h265_allowed and not has_h265:
            self._codec_combo.blockSignals(True)
            self._codec_combo.addItem("H.265", "h265")
            self._codec_combo.blockSignals(False)
            self._codec_combo.setToolTip(
                "视频编码：H.264 通用兼容；H.265 同码率更清晰（需设备支持）")
        # 只剩 H.264 一种选项时整体置灰（无展开意义）；
        # 投屏运行中保持禁用（_on_start 已禁用，这里不要解禁）
        running = self._svc.is_running()
        single_option = self._codec_combo.count() <= 1
        self._codec_combo.setEnabled(not running and not single_option)

    # ---- 屏幕下拉框 ----
    def refresh_display_ids(self, display_infos):
        """刷新屏幕下拉框"""
        current = self._screen_combo.currentData()
        self._screen_combo.blockSignals(True)
        self._screen_combo.clear()
        if display_infos:
            for info in display_infos:
                self._screen_combo.addItem(info.label, info.display_id)
            # 投屏运行中保持禁用（_on_start 已禁用，此处恢复时兜底再判断）
            self._screen_combo.setEnabled(not self._svc.is_running())
            idx = self._screen_combo.findData(current)
            if idx < 0:
                for i in range(self._screen_combo.count()):
                    if display_infos[i].is_primary:
                        idx = i
                        break
            if idx < 0:
                idx = 0
            self._screen_combo.setCurrentIndex(idx)
        else:
            self._screen_combo.addItem("默认", None)
            self._screen_combo.setEnabled(not self._svc.is_running())
        self._screen_combo.blockSignals(False)

    def _get_selected_display_id(self) -> str | None:
        data = self._screen_combo.currentData()
        return data if data is not None else None

    def _get_selected_device(self) -> str | None:
        if self._device_provider:
            try:
                dev = self._device_provider()
                return dev if dev else None
            except Exception:
                return None
        return None

    # ---- 投屏控制 ----
    # 注：多处直接访问 self._svc._config（ScrcpyService 未提供公开 config
    # 访问方法）。_config 只读语义稳定（编码/帧率持久化的 get/set 已封装在
    # ConfigService 侧），此处仅调用其公开 get/set 方法，风险可控，保留。
    def _on_codec_changed(self, index: int):
        """编码切换持久化（下次启动沿用）"""
        if self._svc._config is not None:
            try:
                self._svc._config.set_mirror_video_codec(
                    self._codec_combo.currentData() or "h264")
            except Exception:
                pass

    def _on_size_changed(self, index: int):
        """分辨率上限切换持久化（下次投屏生效）"""
        if self._svc._config is not None:
            try:
                self._svc._config.set_mirror_max_size(
                    int(self._size_combo.currentData() or 0))
            except Exception:
                pass

    def _try_setup_mpv(self, codec: str = "h264"):
        """GUI 线程创建 MpvPlayer（wid=host 原生窗口）并注入 service。

        mpv 实例必须在首次 start 前创建（worker 启动时读取注入结果）。
        codec 按本次投屏选择的编码传入（h265 流必须配 hevc demuxer，
        错配会探测失败黑屏）。任一环节失败静默回退 PyAV，UI 行为与
        旧路径一致。
        """
        if self._mpv_player is not None:
            return  # 已就绪（复用实例，worker 每次 reset_stream）
        # 本会话已因画面异常回退过 → 不再尝试 mpv（防"重建-再失败"循环）
        if getattr(self, '_mpv_fallback', False):
            return
        try:
            from ...core.services.mpv_player import MpvPlayer, ensure_mpv_dll
            if ensure_mpv_dll() is None:
                logger.warning("未找到 libmpv-2.dll（_mpvdev 目录缺失），"
                             "回退 PyAV 软解")
                return
            # host 必须已实现为 native 窗口才有稳定 winId
            self._mpv_host.setAttribute(Qt.WA_NativeWindow)
            # 会话序号递增：让迟到的 _teardown_mpv（stopped 信号
            # 晚于新 _on_start 到达时）能识别"实例已被新会话接管"
            self._mpv_session = getattr(self, '_mpv_session', 0) + 1
            # demuxer 格式与编码一致：h265 → hevc，其余 h264
            mpv_fmt = 'hevc' if codec == 'h265' else 'h264'
            self._mpv_player = MpvPlayer(
                wid=int(self._mpv_host.winId()),
                codec=mpv_fmt,
                on_hwdec=self._on_mpv_hwdec,
                # play 派发到 GUI 线程（worker 线程 play 时 mpv demuxer
                # 打开不稳定，实测 GUI 线程稳定）
                on_start_play=self._dispatch_mpv_play)
            self._svc.set_mpv_player(self._mpv_player)
            # host 背景清透明：Qt 的 GDI 重绘（背景色/erase 事件）会
            # 持续盖住 mpv 的 D3D 输出 → 黑屏。mpv 模式下 host 不再
            # 自绘任何背景，画面全权交给 mpv 渲染
            self._mpv_host.setAttribute(Qt.WA_OpaquePaintEvent, False)
            self._mpv_host.setAttribute(Qt.WA_NoSystemBackground, True)
            self._mpv_host.setStyleSheet("background: transparent;")
            # 实证（10:58 决定性实验）：色键 label（WS_EX_LAYERED 色键
            # 打孔）在真实 app 中会挡住 mpv D3D 输出 → 黑屏（PoC 里
            # 同结构正常，真实 app 的 Qt 窗口栈下不成立）。正式方案：
            # label 压到 mpv 渲染窗口之下（lower）——mpv 子窗口覆盖
            # host 全区，画面盖住 label 绘制；mpv 窗口带鼠标穿透
            # （WS_EX_TRANSPARENT，实测 exstyle=0x4），点击直达 label，
            # 触控映射/全屏 reparent 全程沿用原逻辑。
            self._screen_label.lower()
            # 兜底健康检查：hwdec 回调不触发（demuxer 失败黑屏/直接
            # 软解）时也保证有检查机会
            self._schedule_mpv_health_check()
        except Exception as e:
            # 覆盖 MpvUnavailableError 及任何 ctypes/GPU 层错误
            self._mpv_player = None
            self._svc.set_mpv_player(None)
            # 标记本会话回退，防止下次 start 再次"重建-再失败"循环
            # （DLL 存在但初始化必失败的永久性故障场景）
            self._mpv_fallback = True
            logger.info(f"libmpv 不可用，回退 PyAV 软解: {e}")

    def _dispatch_mpv_play(self, play_fn):
        """把 mpv play 派发到 GUI 线程执行（MpvPlayer on_start_play 回调）。

        跨线程信号（queued）安全地从 worker 线程转到 GUI 线程；
        QTimer.singleShot 不能跨线程调用（非 GUI 线程无事件循环）。
        """
        self._mpv_play_requested.emit(play_fn)

    def _disable_label_colorkey(self, label):
        """恢复 label 为普通不透明窗口（回退 PyAV 路径）"""
        import ctypes
        try:
            hwnd = int(label.winId())
            GWL_EXSTYLE = -20
            WS_EX_LAYERED = 0x00080000
            user32 = ctypes.windll.user32
            style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            if style & WS_EX_LAYERED:
                user32.SetWindowLongW(hwnd, GWL_EXSTYLE,
                                      style & ~WS_EX_LAYERED)
        except Exception:
            pass
        # 用当前主题画布样式恢复（与 apply_colors 保持一致）
        colors = self._colors or {}
        canvas_bg = "#1a1a2e"
        border = colors.get("card_border", "#E0E8F0")
        label.setStyleSheet(f"""
            QLabel {{
                background-color: {canvas_bg};
                border: 2px solid {border};
                border-radius: 8px;
                color: {sf.hint_text(colors)};
                font-size: 14px;
            }}
        """)

    def _on_mpv_hwdec(self, value):
        """mpv 解码器选定回调（mpv 事件线程）——仅记日志，stats 由
        worker 的 decoder 字段上报（mpv:d3d11va 等）"""
        logger.info(f"mpv 硬解模式: {value}")
        # 投屏健康检查：硬解生效后 5s mpv 自截一帧。未出帧（显卡
        # 驱动异常/D3D 输出坏等）→ 主动终止 mpv 并以 PyAV 软解重启
        # 投屏，保证任何电脑上画面可用。截图多样性正常则放行。
        # QTimer.singleShot 从 mpv 事件线程调用不派发 → 用 queued Signal
        if value:
            def _schedule():
                self._schedule_mpv_health_check(5000)
            try:
                self._mpv_guicall.emit(_schedule)
            except Exception:
                pass

    def _schedule_mpv_health_check(self, delay_ms: int = 8000,
                                   retry: bool = True, seq: int = None):
        """兜底健康检查：hwdec-current 回调不触发（demuxer 探测失败
        黑屏、直接软解等）时也必须有检查机会，否则黑屏不会被自动
        回退。重复调用安全（单定时器）。

        统一走带 parent 的 _mpv_hc_timer 而非 QTimer.singleShot：
        singleShot 无法取消，退出/停止后仍会到点回调到已销毁的 widget
        上（实测退出时 access violation，栈落在本函数）。定时器挂在
        self 上，_teardown_mpv 可 stop，widget 销毁时随 parent 一起回收。
        """
        self._hc_retry = retry
        # 必须在调度时就快照会话号，不能存 None 让超时回调再取值：
        # 定时器等待期间用户可能停止/重启投屏（_mpv_session 递增），
        # 到时回填的是**新**会话号，本次检查会指向并非它所检查的会话，
        # 截图失败就会误杀新会话。
        self._hc_seq = (seq if seq is not None
                        else getattr(self, '_mpv_session', 0))
        if getattr(self, '_mpv_hc_timer', None) is None:
            self._mpv_hc_timer = QTimer(self)
            self._mpv_hc_timer.setSingleShot(True)
            self._mpv_hc_timer.timeout.connect(self._on_hc_timeout)
        # restart 会取消尚未触发的上一次检查：重试不带 seq 快照时以新的
        # 默认值（当前会话）为准，避免旧快照误杀新会话
        self._mpv_hc_timer.start(delay_ms)

    def _on_hc_timeout(self):
        self._mpv_health_check(retry=getattr(self, '_hc_retry', True),
                               seq=getattr(self, '_hc_seq', None))

    def _mpv_health_check(self, retry: bool = True, seq: int = None):
        """mpv 画面健康检查：截图判出帧，失败自动回退 PyAV 重启投屏。

        retry：首次失败先 5s 后重试一次——车机静止画面 5s 内 0 新帧
        是合法的（按内容出帧），首查可能截到尚未渲染的空帧，直接
        回退会误杀正常会话。

        seq：会话序号快照。带 5s 延迟的重试期间用户可能已停止/重启
        投屏，此时新会话的 _mpv_player 已就绪，迟到检查截图失败会
        把 _mpv_fallback 强加给新会话并 stop/restart 掉正常投屏。
        故回退前必须确认会话未切换。
        """
        if seq is None:
            seq = getattr(self, '_mpv_session', 0)
        if getattr(self, '_mpv_session', 0) != seq:
            return  # 会话已切换，本次检查作废
        p = self._mpv_player
        if p is None or p.terminated:
            return
        try:
            img = p.screenshot_raw()
            ok = False
            if img is not None:
                import numpy as _np
                arr = _np.asarray(img)
                uniq = len(_np.unique(
                    _np.ascontiguousarray(arr).reshape(
                        -1, arr.shape[-1] if arr.ndim == 3 else 1)
                    [::max(1, arr.shape[0] * arr.shape[1] // 10000)]))
                logger.info("mpv 健康检查: 截图 %dx%d 唯一色数=%d（>10 即出帧正常）",
                          img.size[0], img.size[1], uniq)
                ok = uniq > 10
            if ok:
                return
            if retry:
                logger.warning("mpv 健康检查首次未通过（可能静止画面未出帧），"
                             "5s 后重试一次")
                self._schedule_mpv_health_check(5000, retry=False, seq=seq)
                return
            logger.warning("mpv 健康检查未通过（无有效画面），自动回退 PyAV 软解")
        except Exception:
            if retry:
                self._schedule_mpv_health_check(5000, retry=False, seq=seq)
                return
            logger.warning("mpv 健康检查异常，自动回退 PyAV 软解", exc_info=True)
        # 重试窗口内可能已切会话（用户手动重启投屏），再复核一次
        if getattr(self, '_mpv_session', 0) != seq:
            return
        # 回退：终止 mpv → 释放 → 以 PyAV 重启投屏。
        # _mpv_fallback 防止重启后 _try_setup_mpv 再次走 mpv 路径循环
        self._mpv_fallback = True
        # 需要记录当前投屏参数（_on_start 里 combo 已禁用，读值仍有效）
        try:
            self._svc.stop()
        except Exception:
            pass
        self._teardown_mpv()
        self._on_start()

    def _teardown_mpv(self):
        """停止投屏后释放 mpv（GPU/解码资源不常驻）。

        会话保护：全屏切换的 stop→start 间隔仅数百 ms，stopped 信号
        （异步）可能晚于新 _on_start 到达——此时 _mpv_player 已是新
        会话实例，迟到的 teardown 不得拆它（与新实例 native 初始化
        竞态 → access violation 闪退，实测）。用会话序号区分：只有
        "teardown 请求时的会话"仍是当前会话才执行。
        """
        if self._mpv_probe is not None:
            self._mpv_probe.stop()
            self._mpv_probe.deleteLater()
            self._mpv_probe = None
        if getattr(self, '_mpv_hc_timer', None) is not None:
            self._mpv_hc_timer.stop()
        # 快照会话序号；_try_setup_mpv 重建实例时递增
        seq = getattr(self, '_mpv_session', 0)
        if self._mpv_player is not None:
            try:
                self._mpv_player.terminate()
            except Exception:
                pass
            if getattr(self, '_mpv_session', 0) != seq:
                return  # 期间新会话已重建实例，让位
            self._mpv_player = None
            # 恢复触控层：label 解除压底（PyAV 路径 pixmap 绘制可见）
            self._screen_label.raise_()
            self._disable_label_colorkey(self._screen_label)
        self._svc.set_mpv_player(None)

    def _on_start(self):
        # 无设备拦截：按钮视觉已置灰，点击给出明确提示而非静默失败
        if not self._devices_available:
            self._screen_label.setText("未检测到设备，请先连接车机（USB/网络）")
            return
        device = self._get_selected_device()
        # 缓存本次投屏的设备：触摸转发期间顶部下拉框可能被切换，
        # 注入必须锁定到投屏启动时的那台设备
        self._mirror_device = device
        display_id = self._get_selected_display_id()
        codec = self._codec_combo.currentData() or "h264"
        # 帧率固定 30（UI 已无选择控件；服务侧 _resolve_start_params
        # 也会把任何更高值夹到 30，这里是同源事实）
        fps_limit = DEFAULT_MIRROR_MAX_FPS
        self._screen_combo.setEnabled(False)
        self._codec_combo.setEnabled(False)
        self._size_combo.setEnabled(False)
        self._start_btn.setEnabled(False)
        self._stop_btn.setEnabled(True)
        self._screen_label.setText("连接中...")
        self._sync_display_target()
        # libmpv 硬解尝试：失败（DLL 缺失等）自动回退 PyAV 路径，
        # label 的 setPixmap 流程完全不变
        self._try_setup_mpv(codec)
        try:
            self._svc.start(
                device=device, display_id=display_id,
                target_fps=fps_limit, use_raw=True,
                video_codec=codec,
            )
        except Exception as e:
            # start() 抛异常时恢复按钮状态，防止 UI 卡死；
            # 同时清缓存（投屏未真正启动，触摸不得再注入该设备）
            self._mirror_device = None
            # mpv 已创建但会话未真正启动：不 teardown 的话下次 start
            # _try_setup_mpv 见实例存活直接复用，黑屏且无从恢复。
            # teardown 自身必须容错：它在 except 块内，抛异常会跳过下面
            # 全部按钮恢复，导致开始/停止按钮永久停在禁用态
            try:
                self._teardown_mpv()
            except Exception:
                logger.exception("启动失败后清理 mpv 失败")
            self._screen_combo.setEnabled(True)
            self._codec_combo.setEnabled(self._codec_combo.count() > 1)
            self._size_combo.setEnabled(True)
            self._start_btn.setEnabled(True)
            self._stop_btn.setEnabled(False)
            self._sync_fullscreen_btn_state()  # 启动失败恢复置灰
            self._screen_label.setText(f"启动失败: {e}")

    def _on_stop(self):
        self._svc.stop()
        self._teardown_mpv()
        if self._fullscreen_win is not None:
            self._exit_fullscreen()

    # ---- 全屏投屏 ----
    def _toggle_fullscreen(self):
        # 仅投屏运行中可全屏；其他状态点击给出提示
        if not self._svc.is_running():
            self._screen_label.setText("投屏未启动，请先点击「开始」投屏后再全屏")
            return
        if self._fullscreen_win is None:
            self._enter_fullscreen()
        else:
            self._exit_fullscreen()

    def _sync_fullscreen_btn_state(self):
        """全屏按钮样式随投屏状态：未投屏=置灰可点击（点击有提示），
        投屏中=正常样式。真禁用会吃点击事件，无法给提示。"""
        colors = self._colors or {}
        if not self._svc.is_running():
            self._fullscreen_btn.setStyleSheet(
                "QPushButton{background-color:#78909C;color:#FFFFFF;border:none;"
                "border-radius:6px;font-size:12px;font-weight:600;padding:0 14px;}"
                "QPushButton:hover{background-color:#90A4AE;}"
            )
        else:
            self._fullscreen_btn.setStyleSheet(sf.secondary_button(colors))

    def _enter_fullscreen(self):
        """全屏 = 主窗口本身全屏化（解除固定尺寸 + 隐藏顶栏/状态栏）。

        旧方案（reparent host 到独立全屏窗口）已被废弃：mpv wid 嵌入
        窗口 reparent 会与 mpv 渲染线程死锁（GUI 冻结）；停投屏再重启
        又有 stop/start/stopped 信号多重竞态（多次实测闪退）。新方案
        host 纹丝不动、mpv 窗口零操作——只有纯 resize，mpv 原生支持。
        """
        if self._fullscreen_win is not None:
            return
        # 找主窗口（MainView）
        win = self.window()
        try:
            self._fs_saved_state = win.saveGeometry()
        except Exception:
            self._fs_saved_state = None
        # 只解除尺寸锁（setFixedSize 限制），绝不改 windowFlags——
        # 已显示窗口改 flags 会触发原生窗口 destroy+recreate，嵌着
        # mpv wid 的窗口树被拆 → native 崩溃（实测退出全屏即闪退）
        win.setMinimumSize(0, 0)
        win.setMaximumSize(16777215, 16777215)
        self._fs_win_ref = win
        self._fullscreen_win = win  # 复用标志位（非 None 表示全屏中）
        # Esc 退出（挂在主窗口上）。先释放旧实例：反复进出全屏会累积
        # 多个 Esc 快捷键挂在 win 上（每次 new），同一按键多实例重复
        # 触发 activated——进全屏前 deleteLater 兜底回收
        if self._fs_esc_sc is not None:
            self._fs_esc_sc.deleteLater()
            self._fs_esc_sc = None
        from PySide6.QtGui import QKeySequence, QShortcut
        self._fs_esc_sc = QShortcut(QKeySequence("Esc"), win)
        self._fs_esc_sc.activated.connect(self._exit_fullscreen)
        # 先切全屏（一次连续的原生拉伸），再隐藏各栏——顺序不可反：
        # 先藏栏=小窗口内重排一次+全屏再拉伸一次（两次可见几何变化，
        # 闪烁明显）；先全屏后藏栏，藏栏只是拉伸完成后一次小幅重排
        win.showFullScreen()
        win.raise_()
        win.activateWindow()
        # 隐藏主窗口的非画面区域（顶栏/分隔线/状态栏）——通过枚举
        # 主窗口 layout 的直接子项（stack 之外全藏）
        # 注：不可用 setUpdatesEnabled(False) 冻结重绘来消除闪烁——
        # Windows 上冻结期间调用 showFullScreen 会偶发不生效（窗口
        # 保持原几何，仅按钮状态翻转，表现为"点击全屏无反应"）
        self._fs_hidden_widgets = []
        lay = win.layout()
        if lay is not None:
            for i in range(lay.count()):
                item = lay.itemAt(i)
                w = item.widget()
                if w is not None and w is not self._mpv_host:
                    # 找 host 所在面板链之外的顶层兄弟（顶栏/状态栏）
                    if not self._is_ancestor_of(w, self._mpv_host):
                        if w.isVisible():
                            w.hide()
                            self._fs_hidden_widgets.append(w)
        # 隐藏投屏面板控制栏（仅留退出全屏按钮），画面区域最大化
        for w in getattr(self, '_fs_hide_ctrl_widgets', []):
            w.hide()
        self._fullscreen_btn.setText("退出全屏")
        # 四字 + 左右 padding 需要 ~76px，固定 72px 会裁掉文字边缘
        self._fullscreen_btn.setFixedWidth(92)
        # label 几何变化后重同步映射（画面区域变大）
        if self._device_w and self._device_h:
            self._screen_label.set_device_resolution(self._device_w,
                                                     self._device_h)
        QTimer.singleShot(0, self._sync_display_target)

    @staticmethod
    def _is_ancestor_of(candidate, widget):
        p = widget
        while p is not None:
            if p is candidate:
                return True
            p = p.parentWidget()
        return False

    def _exit_fullscreen(self):
        if self._fullscreen_win is None:
            return
        win = self._fullscreen_win
        self._fullscreen_win = None
        # 释放 Esc 快捷键（deleteLater 而非仅置 None，防多次切换累积）
        if self._fs_esc_sc is not None:
            self._fs_esc_sc.deleteLater()
            self._fs_esc_sc = None
        # 先恢复窗口几何（一次连续收缩），再恢复各栏——与进入侧对称，
        # 先恢复栏=全屏内重排一次+退出再收缩一次（两次可见几何变化）
        # 恢复固定尺寸 + 原窗口状态（不改 flags，见 _enter_fullscreen）。
        # 顺序不可颠倒：必须先 showNormal（卸载全屏的 native window 样式）
        # 再 setFixedSize——全屏态下先施固定尺寸约束会与全屏样式冲突，
        # 导致标题栏按钮（X）丢失、后续全屏尺寸不落地（实测回归）。
        win.showNormal()
        # 恢复主窗口固定尺寸（常量取 MainView，勿硬编码——改窗口尺寸时
        # 此处自动跟随）
        from .main_view import MainView
        win.setFixedSize(MainView.WINDOW_WIDTH, MainView.WINDOW_HEIGHT)
        if getattr(self, '_fs_saved_state', None) is not None:
            try:
                win.restoreGeometry(self._fs_saved_state)
            except Exception:
                pass
        # 恢复隐藏区域（窗口几何就位后）
        for w in getattr(self, '_fs_hidden_widgets', []):
            w.show()
        self._fs_hidden_widgets = []
        # 恢复投屏控制栏
        for w in getattr(self, '_fs_hide_ctrl_widgets', []):
            w.show()
        self._fullscreen_btn.setText("全屏")
        self._fullscreen_btn.setFixedWidth(72)  # 恢复两字宽度（见进入侧）
        # label 几何变化后重同步映射（画面区域变小）
        if self._device_w and self._device_h:
            self._screen_label.set_device_resolution(self._device_w,
self._device_h)
        QTimer.singleShot(0, self._sync_display_target)

    def _on_started(self):
        self._screen_label.setText("")
        self._sync_fullscreen_btn_state()  # 投屏启动：全屏按钮恢复可用样式
        # mpv 属性读取与流回调并发会崩 mpv 事件循环（实测），探针
        # 已完成排查使命，默认禁用。需要诊断时手动改 DEBUG_PROBE
        if (self.DEBUG_PROBE and self._mpv_player is not None
                and self._mpv_probe is None):
            self._mpv_probe = QTimer(self)
            self._mpv_probe.timeout.connect(self._on_mpv_probe)
            self._mpv_probe.start(2000)

    def _on_mpv_probe(self):
        p = self._mpv_player
        if p is None:
            if self._mpv_probe is not None:
                self._mpv_probe.stop()
            return
        logger.info(
            "mpv 探针: idle=%s vo=%s hwdec=%s paused=%s seekable=%s",
            p.get_property('core-idle'), p.get_property('vo-configured'),
            p.get_property('hwdec-current'), p.get_property('pause'),
            p.get_property('seekable'))

    def _on_stopped(self):
        # 全屏切换的 stop→start 重启路径：stopped 信号（异步）可能
        # 晚于新 _on_start 到达——此时新投屏已在运行，整套停止恢复
        # 逻辑（拆 mpv/恢复按钮）都不得执行，否则拆掉新会话实例
        # （与新 mpv native 初始化竞态 → 闪退，实测）
        if self._svc.is_running():
            return
        # 停止时清空触摸设备缓存（下次启动重新取）
        self._mirror_device = None
        # 错误/意外停止路径也释放 mpv 资源（_on_stop 之外的停止来源）
        self._teardown_mpv()
        if self._fullscreen_win is not None:
            self._exit_fullscreen()
        self._fps_label.setToolTip("")
        # 释放全分辨率帧缓存（~14MB），避免停止后常驻占用
        self._last_frame = None
        self._screen_combo.setEnabled(True)
        # 编码下拉框：只剩 H.264 单选项（老设备）时保持置灰
        self._codec_combo.setEnabled(self._codec_combo.count() > 1)
        self._size_combo.setEnabled(True)
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)
        self._sync_fullscreen_btn_state()  # 未投屏态置灰
        self._fps_label.setText("FPS: --")
        # error→stopped 顺序到达时不覆盖错误提示（正常停止才恢复引导文案）
        if not self._screen_label.text().startswith("错误"):
            self._screen_label.setText("点击「开始」投屏")

    def _on_error(self, msg: str):
        # 停止后过时 error 信号可能到达，不覆盖已恢复的 UI。
        # 组合判断（!is_running 且 start 已解禁）有过时误判窗口（如启动
        # 失败路径 _running=False 但按钮仍禁用），但保守起见宁可漏处理
        # 也不误恢复，保持现状
        if not self._svc.is_running() and self._start_btn.isEnabled():
            return
        # 错误时同步退出全屏（若在全屏中），避免错误后画面停留在全屏窗口
        if self._fullscreen_win is not None:
            self._exit_fullscreen()
        self._mirror_device = None
        # 停止服务。注意启动失败路径（如无设备时 push 失败）下
        # _startup_failed 已置 _running=False，stop() 内 was_running=False
        # 不会 emit stopped → _on_stopped 不执行。若依赖 stopped 恢复按钮，
        # 按钮将永远停留在「连接中」状态（开始置灰、停止无效），这里直接恢复。
        self._svc.stop()
        self._screen_combo.setEnabled(True)
        self._codec_combo.setEnabled(self._codec_combo.count() > 1)
        self._size_combo.setEnabled(True)
        self._start_btn.setEnabled(True)
        self._stop_btn.setEnabled(False)
        self._fps_label.setText("FPS: --")
        self._screen_label.setText(f"错误: {msg}")

    def _on_fps(self, fps: int):
        self._fps_label.setText(f"FPS: {fps}")

    def _on_stats(self, stats: dict):
        """运行统计：重连中提示用户"""
        reconnects = stats.get("reconnects", 0)
        if reconnects > 0 and self._svc.is_running():
            self._fps_label.setText(f"重连中 #{reconnects}")

    def _on_resolution(self, w: int, h: int):
        self._device_w = w
        self._device_h = h
        self._screen_label.set_device_resolution(w, h)
        # 延迟到下一轮事件循环再算，确保 label 已完成 layout（width/height > 0）
        QTimer.singleShot(0, self._sync_display_target)

    def _sync_display_target(self):
        """把 label 当前物理像素尺寸传给 service（worker 线程预缩放目标）"""
        self._screen_label._recalc_mapping()
        dpr = self._screen_label.devicePixelRatioF()
        self._svc.set_display_target(
            int(self._screen_label.width() * dpr),
            int(self._screen_label.height() * dpr))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_display_target()

    def _on_full_frame(self, image: QImage):
        """全分辨率帧低频缓存（worker ~1帧/秒）：尺寸切换时 _refit
        从它向下缩放，保证任意目标尺寸都清晰（无上采样模糊）"""
        if image is not None and not image.isNull():
            self._last_frame = image

    def _on_frame(self, image: QImage):
        # stop() 后仍可能有 queued 信号到达，丢弃过时帧
        if not self._svc.is_running():
            return
        if image.isNull():
            self._svc.notify_frame_consumed()
            return
        # 帧已在 worker 线程按显示目标等比缩放（ScrcpyService._frame_to_qimage），
        # GUI 线程只做 setPixmap（微秒级）——高帧率下不抢占鼠标事件处理。
        # 尺寸一致性校验：worker 缩放用的显示目标与 label 当前尺寸存在
        # 竞态窗口（全屏切换时 resizeEvent/singleShot 读到的可能是过渡态
        # 尺寸），一旦目标过期，帧流会一直按错误尺寸缩放且无机制纠偏
        # （表现为全屏不铺满 / 退出全屏不恢复，偶现）。这里按当前 label
        # 尺寸计算期望帧尺寸（设备分辨率等比铺满，可缩可放），
        # 帧不匹配即丢帧并立即重同步目标——无论竞态时序如何，下一帧自愈
        dpr = self._screen_label.devicePixelRatioF()
        lw = self._screen_label.width() * dpr
        lh = self._screen_label.height() * dpr
        if lw > 0 and lh > 0:
            iw, ih = image.width(), image.height()
            dw, dh = self._device_w, self._device_h
            if dw > 0 and dh > 0:
                fit = min(lw / dw, lh / dh)
                # 等比铺满（可缩可放）：全屏时 label 大于设备分辨率，
                # 只缩不放会让画面停在原始尺寸、四周留白。与
                # _recalc_mapping/_refit_last_frame 保持一致
                exp_w, exp_h = int(dw * fit), int(dh * fit)
                # 容差 8px：swscale 取整 + 旋转 config 切换期
                if abs(iw - exp_w) > 8 or abs(ih - exp_h) > 8:
                    # worker 目标过期（全屏切换竞态）。此前仅丢帧+重同步，
                    # 若重同步链路再被竞态卡住则尺寸永远错误。双保险：
                    # ① 重同步 worker 目标；② 本帧直接在 GUI 侧缩放到
                    # 正确尺寸显示——显示正确性不再依赖 ① 是否生效
                    logger.debug(
                        f"帧尺寸失配重缩放: img={iw}x{ih} exp={exp_w}x{exp_h} "
                        f"label={lw:.0f}x{lh:.0f} dev={dw}x{dh} dpr={dpr}")
                    self._sync_display_target()
                    image = image.scaled(
                        exp_w, exp_h,
                        Qt.KeepAspectRatio if iw and ih else Qt.IgnoreAspectRatio,
                        Qt.SmoothTransformation)
                    if image.isNull():
                        self._svc.notify_frame_consumed()
                        return
            else:
                # 分辨率未知（早期帧）：超界兜底
                if iw > lw * 2 or ih > lh * 2:
                    self._svc.notify_frame_consumed()
                    return
            image.setDevicePixelRatio(dpr)
            self._screen_label.setPixmap(QPixmap.fromImage(image))
            self._svc.notify_frame_consumed()
            return
        self._svc.notify_frame_consumed()

    # ---- 触摸转发 ----
    # 设备取值：优先用启动时缓存的 _mirror_device（锁定注入目标）；
    # 缓存不存在（异常时序）才回退当前选中设备
    def _get_touch_device(self):
        return self._mirror_device if self._mirror_device is not None \
            else self._get_selected_device()

    def _on_tap(self, dx: int, dy: int):
        if self._svc.is_running():
            device = self._get_touch_device()
            self._svc.send_tap(device, dx, dy)

    # ---- 实时拖动（按住即注入，替代两段式 swipe 的延迟感）----
    def _on_motion_start(self, dx: int, dy: int):
        if self._svc.is_running():
            device = self._get_touch_device()
            self._svc.send_motion_start(device, dx, dy)

    def _on_motion_move(self, dx: int, dy: int):
        if self._svc.is_running():
            device = self._get_touch_device()
            self._svc.send_motion_move(device, dx, dy)

    def _on_motion_end(self, dx: int, dy: int):
        if self._svc.is_running():
            device = self._get_touch_device()
            self._svc.send_motion_stop(device, dx, dy)
