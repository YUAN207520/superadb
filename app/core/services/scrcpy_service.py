"""
Scrcpy 视频流投屏服务（双协议：v1.25 H.264 / v3.2 H.264+H.265）

方案：
1. adb push scrcpy-server jar 到设备
2. adb forward tcp:local_port localabstract:<socket> 建立隧道
3. adb shell app_process 启动设备端 server（硬件编码屏幕画面）
4. PC 连接 localhost:local_port，按协议版本读握手数据：
   - v1.25: dummy byte + 64B 名 + 4B 分辨率（隧道名固定 scrcpy）
   - v3.2:  dummy byte + 64B 名 + 4B codec 名 + 8B 分辨率(struct >ii)
            （隧道名 scrcpy_<scid>，scid 为 32 位有符号 hex 首位 0-7）
5. 视频流：每帧 12 字节头(8B PTS+flags + 4B size) + payload（两版本相同）
6. PyAV 解码（h264/hevc 按协商结果）→ QImage → frame_ready 信号
7. 触摸通过控制 socket 发送 InjectTouchEvent

协议选择：v3.2（H.265 高效 / H.264）优先，jar 缺失或设备不兼容
（Android < 12 建议 v1.25）时由调用方指定 video_codec 与协议版本。
"""

import hashlib
import logging
import os
import re
import secrets
import socket
import struct
import subprocess
import threading
import time

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage

from ...infrastructure.system.process_utils import terminate_and_wait
from ..constants import (
    DEFAULT_MIRROR_BITRATE,
    DEFAULT_MIRROR_MAX_FPS,
    MAX_PACKET_BYTES,
    VIDEO_STREAM_HEARTBEAT_TIMEOUT,
)
from .adb_service import AdbService

logger = logging.getLogger("超级ADB.ScrcpyService")

_VENDOR = os.path.join(os.path.dirname(__file__), "..", "..", "..", "vendor")
SERVER_CLASSNAME = "com.genymobile.scrcpy.Server"

# v1.25：老设备（Android 11 车机）兼容版，仅 H.264
JAR_V125 = (os.path.join(_VENDOR, "scrcpy-server-v1.25.jar"),
            "/data/local/tmp/scrcpy-server-v1.25.jar", "1.25")
# v3.2：新设备（Android 12+），H.264/H.265，动态帧率 meta
JAR_V32 = (os.path.join(_VENDOR, "scrcpy-server-v3.2.jar"),
           "/data/local/tmp/scrcpy-server-v3.2", "3.2")
# vendor jar 完整性基准（sha256）。jar 会被 push 到设备并以 app_process
# 权限执行（等同设备端任意代码执行），文件被替换即供应链攻击。
# 基准由 certutil/sha256sum 生成；哈希不匹配或读取失败时拒绝启动（fail-closed）。
JAR_SHA256 = {
    "1.25": "ce0306c7bbd06ae72f6d06f7ec0ee33774995a65de71e0a83813ecb67aec9bdb",
    "3.2": "b920e0ea01936bf2482f4ba2fa985c22c13c621999e3d33b45baa5acfc1ea3d0",
}


def _check_jar_integrity(version: str) -> bool:
    """校验 vendor jar 的 sha256 是否与记录的基准一致。
    基准未记录（None）视为配置错误，拒绝启动（fail-closed——此前 None
    放行导致校验形同虚设）；不匹配或读取失败同样拒绝。"""
    jar_local = JAR_V125[0] if version == "1.25" else JAR_V32[0]
    expected = JAR_SHA256.get(version)
    if not expected:
        logger.error(f"scrcpy-server v{version} 未记录 sha256 基准，"
                     "拒绝启动（fail-closed，请在 JAR_SHA256 补录哈希）")
        return False
    try:
        h = hashlib.sha256()
        with open(jar_local, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        actual = h.hexdigest()
    except OSError as e:
        logger.error(f"读取 server jar 失败: {e}")
        return False
    if actual != expected:
        logger.error(f"scrcpy-server v{version} 完整性校验失败: "
                     f"期望 {expected} 实际 {actual}，jar 可能被替换")
        return False
    return True

TYPE_INJECT_TOUCH_EVENT = 2
# 控制 socket 读写超时（秒）。控制消息都很小（<64B），写入本地 loopback
# 隧道是微秒级，1s 已极宽松；设超时的唯一目的是给 adb 隧道单边死亡兜底——
# 否则 sendall 会永久阻塞调用它的 GUI 线程（拖动投屏时界面假死）。
# keepalive 排空线程也以此为 recv 超时周期（超时=无回包，继续循环）。
CTRL_IO_TIMEOUT = 1.0
# 帧头（v1.25/v3.x 相同）：PTS 高位做标志位
PACKET_FLAG_CONFIG = 1 << 63
PACKET_FLAG_KEY_FRAME = 1 << 62


def _gen_scid() -> str:
    """生成 v3.x scid：8 位 hex，符号位为 0（首位 0-7）"""
    while True:
        v = secrets.randbits(32) & 0x7FFFFFFF
        if v > 0:
            return f"{v:08x}"


class _DecodeState:
    """_video_worker 会话内的解码器与统计状态

    存在的原因是把主循环体拆出 _pump_pyav 时不依赖闭包赋值；
    字段语义与原局部变量一一对应。
    """

    def __init__(self, hw_probe_left: int = 0):
        self.codec = None              # 当前解码器（None=未就绪）
        self.hw_enabled = True         # 会话级硬解开关（失败后永久关闭）
        self.hw_probe_left = hw_probe_left  # 硬解输出看门狗剩余探测包数
        self.pending_meta = b""        # 累积 config（SPS/PPS）
        self.frame_count = 0           # fps/缓存帧共用计数（见 _display_decoded_frames）
        self.fps_timer = time.monotonic()


class ScrcpyService(QObject):
    """scrcpy 协议客户端：视频流投屏 + 控制注入（支持 v1.25 / v3.2 双协议）

    - start(device, display_id, ...) / stop(wait) / is_running()
      启动参数含 max_size / bitrate / video_codec / target_fps（详见 start 签名）
    - send_tap / send_swipe / notify_frame_consumed
    - 信号: frame_ready / full_frame_ready / fps_changed / started / stopped /
      error / resolution_detected / stats_changed
    """

    frame_ready = Signal(QImage)
    full_frame_ready = Signal(QImage)  # 全分辨率帧（低频，GUI 缓存用于尺寸切换重绘）
    fps_changed = Signal(int)
    started = Signal()
    stopped = Signal()
    error = Signal(str)
    resolution_detected = Signal(int, int)  # width, height
    stats_changed = Signal(dict)  # 跳帧数/解码器/重连次数等运行统计

    def __init__(self, adb_service: AdbService, parent=None,
                 config_service=None):
        super().__init__(parent)
        self._adb = adb_service
        self._config = config_service  # 可选：读取持久化投屏参数
        self._running = False
        self._generation = 0
        self._start_lock = threading.Lock()
        self._frame_lock = threading.Lock()
        self._frame_pending = True
        self._skipped_count = 0
        self._active_device: str | None = None

        # 视频链路
        self._server_proc: subprocess.Popen | None = None
        self._video_sock: socket.socket | None = None
        self._ctrl_sock: socket.socket | None = None
        self._local_port = 0
        self._dev_w = 0
        self._dev_h = 0
        self._res_lock = threading.Lock()
        # server stderr 尾部缓冲锁：_do_launch_server/_drain_server_stderr/
        # _do_connect 共用（此处提前初始化，避免每次 getattr 兜底新建
        # 无共享意义的锁）
        self._stderr_lock = threading.Lock()
        self._threads: list = []
        self._sock_lock = threading.Lock()  # 保护 _ctrl_sock 的写并发
        self._reconnect_count = 0
        self._last_start_ctx = None  # (device, display_id, fps, max_size, bitrate)
        # 代次 → 本会话分配的本地端口。失败清理必须按代次取端口，
        # 不能用 self._local_port（可能已被新会话覆盖，删错隧道）
        self._gen_ports: dict = {}
        # 显示目标尺寸（物理像素，worker 线程预缩放用，0=不缩放）
        self._disp_w = 0
        self._disp_h = 0

        # 模式切换重入保护由 panel 侧处理
        self._touch_inject = self._inject_touch_bytes
        # 触摸注入延迟测量：注入时刻 → 下一视频帧到达时刻的间隔。
        # 用于客观评估点击反馈延迟（tap 后首帧间隔），DEBUG 级输出
        self._tap_ts = None
        # Android 16+ 注入保护（InputVerifier Rust panic 缺陷）：已改为
        # 按 SDK 修正触摸消息语义，不再禁用注入（见 _inject_touch_bytes）
        # 协议协商结果（_try_start_protocol 设置，取值 "1.25"/"3.2"）
        self._proto = None
        self._codec = "h264"    # 协商出的视频编码（h264/h265→hevc）
        self._scid = _gen_scid()
        # libmpv 硬解播放器（panel 在 GUI 线程创建后注入；None=PyAV 回退路径）
        self._mpv_player = None

    def set_mpv_player(self, player):
        """注入 libmpv 播放器（GUI 线程调用，wid 已嵌入面板容器）。

        注入后视频流走 libmpv 硬解渲染（frame_ready 不再发射，
        mpv 直接绘制）；置 None 恢复 PyAV 软解路径。运行中切换在
        下一次 start 生效（worker 启动时读取）。
        """
        self._mpv_player = player

    # ------------------------------------------------------------------ start/stop
    def _resolve_start_params(self, target_fps, max_size, bitrate):
        """解析启动参数：显式传参 > ConfigService 持久化 > 默认值

        判断用 None 而非具体数值：调用方显式传 bitrate=16000000 与"未传"
        无法区分（默认值就是这个数），所以 panel 的 _on_start 不传 bitrate、
        这里 None 视为未指定 → 读配置。

        返回 (target_fps, max_size, bitrate)。
        """
        if self._config is not None:
            if bitrate is None:  # 未显式指定 → 读配置
                try:
                    bitrate = self._config.get_mirror_bitrate()
                except Exception:
                    pass
            if target_fps is None:
                try:
                    target_fps = self._config.get_mirror_max_fps()
                except Exception:
                    pass
            if max_size is None:
                try:
                    max_size = self._config.get_mirror_max_size()
                except Exception:
                    pass
        bitrate = int(bitrate or DEFAULT_MIRROR_BITRATE)
        target_fps = int(target_fps or DEFAULT_MIRROR_MAX_FPS)
        max_size = int(max_size or 0)
        # 固定 30 帧：60 帧下点击响应/画面跟进反而更慢（设备编码器与
        # 呈现链路积压），实测体验劣于 30 帧，故不再接受更高帧率。
        # 配置里遗留的 60 会在这里被夹回 30，无需迁移旧配置
        target_fps = min(target_fps, DEFAULT_MIRROR_MAX_FPS)
        return target_fps, max_size, bitrate

    def _validate_codec(self, video_codec: str) -> tuple[str, str | None]:
        """校验编码选择与 jar 可用性，返回 (codec, 错误消息)

        校验通过时错误消息返回 None（不是空串）：调用方用
        `if err_msg is not None` 决定是否 emit error 信号，返回空串会被
        当成"有错误"发射一个空消息，槽里的 _on_error 随即调 stop()，
        把刚启动的会话代次作废（表现为每次点开始都失败在
        "端口分配阶段发现会话过期"）。
        """
        video_codec = (video_codec or "h264").lower()
        if video_codec not in ("h264", "h265"):
            return video_codec, f"不支持的编码: {video_codec}（可选 h264/h265）"
        has_v32 = os.path.isfile(JAR_V32[0])
        has_v125 = os.path.isfile(JAR_V125[0])
        if video_codec == "h265" and not has_v32:
            return video_codec, ("H.265 需要 scrcpy-server v3.2（vendor 缺失），"
                                 "请改用 H.264")
        if not has_v32 and not has_v125:
            return video_codec, "scrcpy-server 缺失（vendor/ 下无 v1.25/v3.2）"
        return video_codec, None

    def start(self, device: str | None = None, display_id: str | None = None,
              target_fps: int | None = None, use_raw: bool = True,
              max_size: int | None = None, bitrate: int | None = None,
              video_codec: str = "h264") -> None:
        """启动 scrcpy 投屏。

        target_fps 传给 server 的 max_fps，由设备端编码器控制帧率上限；
        设备端按内容动态出帧（静止 0 帧、动画满帧），上限值不等于恒定帧率。
        use_raw 忽略（视频流模式无轮询）。
        max_size=0 表示原始分辨率（触摸坐标换算最简单：视频尺寸==主屏尺寸）。
        video_codec: "h264" 或 "h265"。h265 需要 v3.2 server + 设备 HEVC
        编码器（新设备）；老设备（Android 11 车机）自动回退 v1.25 + H.264。
        参数持久化到 ConfigService（key: mirror_*），下次启动自动复用。
        """
        # error 必须锁外发射：槽 _on_error 会同步回调 stop()，而 stop()
        # 要拿同一把非重入 _start_lock —— 锁内 emit 即自锁死（面板卡在
        # "连接中"，停止按钮无效）。统一用 err_msg 收集，finally 里锁外发。
        err_msg = None
        # ADB 探测必须在 _start_lock 之外：find_adb 在首次调用时会启动
        # 子进程试跑（注释见 adb_executor.find_adb：「_adb_runs 最坏 8s x2」），
        # 持锁执行会让 UI 线程冻结十几秒，且此时用户点「停止」的 stop()
        # 同样要拿 _start_lock —— 停止按钮会完全无响应。
        # 该探测纯查询、无副作用，锁外执行不影响并发正确性。
        # 合并为一次 resolve（is_available 内部就是 resolve 后判 None）：
        # 首次调用最坏会试跑子进程 8s x2，重复调用纯浪费。
        if not self._adb.resolve_adb_path():
            self.error.emit(
                "ADB 不可用：系统 PATH 无可用 adb，内置 adb 也无法运行"
                "（可能被杀毒软件/EDR 拦截）。请将 adb.exe 加入杀软白名单，"
                "或在设置中手动配置 adb 路径")
            return
        try:
            with self._start_lock:
                if self._running:
                    return
                # 注：display_id 存在性校验（get_mirror_display_ids，同步
                # adb 最长 15s）移到 _startup_worker 后台线程执行，
                # 避免冻结 UI 线程
                if display_id is not None:
                    try:
                        int(display_id)
                    except (ValueError, TypeError):
                        err_msg = f"无效的屏幕 ID: {display_id}"
                        return

                # 编码选择 + 协议/jar 协商：
                # - h265 → 必须 v3.2（v1.25 无 video_codec 参数）
                # - h264 → 优先 v3.2（新协议），无 v3.2 jar 回退 v1.25（老设备）
                video_codec, err_msg = self._validate_codec(video_codec)
                if err_msg:
                    return
                self._codec = video_codec

                target_fps, max_size, bitrate = self._resolve_start_params(
                    target_fps, max_size, bitrate)

                self._running = True
                self._generation += 1
                self._active_device = device
                self._dev_w = 0
                self._dev_h = 0
                self._reconnect_count = 0
                with self._frame_lock:
                    self._frame_pending = True
                    self._skipped_count = 0

                gen = self._generation
                t = threading.Thread(
                    target=self._startup_worker,
                    args=(device, display_id, target_fps, max_size, bitrate,
                          video_codec, gen),
                    daemon=True, name="ScrcpyStartup",
                )
                self._threads.append(t)
                t.start()
        finally:
            # 判真而非 is not None：空串绝不该当成错误发射——error 槽会
            # 同步调 stop()，凭空作废刚启动的会话（参见 _validate_codec 注释）
            if err_msg:
                self.error.emit(err_msg)


    def _teardown_remote_server(self, proc, port: int, scid: str, proto: str):
        """终止本地 server 进程并清理车机端残留 server 与 forward

        stop 后设备端 app_process 不会自退（会一直占住 MediaCodec 编码器
        与 socket，长期泄漏车机内存），必须主动清理，不能等下次启动。
        v3.x 按 scid 精确匹配本会话进程（不误杀并行 scrcpy 实例）；
        v1.25 无 scid 只能按类名匹配。
        """
        if proc is not None:
            self._kill_server_proc(proc, port)
        try:
            if proto != "1.25" and scid:
                pat = f"com.genymobile.scrcpy.Server.*scid={scid}"
            else:
                pat = "com.genymobile.scrcpy.Server"
            r = self._adb_cmd(["shell", f"pkill -f {pat}"], timeout=8)
            if r.returncode == 0:
                logger.debug("stop: 已清理车机端 server 进程")
        except Exception as e:
            # 设备已拔出时 pkill 失败属正常（车机端 server 会随 adb
            # 连接断开自杀——scrcpy server 检测到 EOF 即退出）
            logger.debug(f"stop: 清理车机端 server 失败（设备已断开?）: {e}")
        # 清理 forward（_kill_server_proc 已做过一次，这里兜底重复删除无害）
        if port:
            try:
                self._adb_cmd(["forward", "--remove", f"tcp:{port}"], timeout=5)
            except Exception:
                pass

    def _spawn_bg(self, target, *args, name: str):
        """启动后台守护线程（不登记：stop 内部的一次性清理线程）"""
        t = threading.Thread(target=target, args=args, daemon=True, name=name)
        t.start()
        return t

    def stop(self, wait: bool = False) -> None:
        """停止投屏（非阻塞：socket 立即关闭，进程/adb 清理按需后台执行）
        wait=True 同步完成清理（应用退出 on_close 场景，防 daemon 线程被杀
        导致车机端 server 进程泄漏）"""
        with self._start_lock:
            was_running = self._running
            self._running = False
            self._generation += 1
            self._teardown_sockets_locked()
            proc = self._server_proc
            self._server_proc = None
            # 锁内快照本会话端口并重置：锁外（新 start 的 worker）可能已把
            # _local_port 改写为新会话端口，直接用会误删活会话的 forward 隧道
            port = self._local_port
            self._local_port = 0
            # 本会话端口已快照，按 gen 的登记表同步清空（防长期运行累积）
            self._gen_ports.clear()
            # 同理快照 scid/proto：_try_start_protocol 每次重新生成 _scid，
            # 用实例值 pkill 匹配不到本会话（残留进程泄漏 MediaCodec）
            scid = self._scid
            proto = self._proto
            # _threads 快照与清空必须在锁内：锁外执行与 _register_thread
            # （持 _start_lock 追加）竞态，stop 后 start 注册的新线程句柄
            # 会被锁外的 self._threads = [] 丢掉，join/回收失效
            threads = list(self._threads)
            self._threads = []
            # stop 屏障：start 在拉起新 server 前必须等本清理完成——
            # 否则清理线程的 pkill（v1.25 无 scid，匹配所有 server 进程）
            # 会杀掉新会话刚启动的 server（全屏切换 stop→start 间隔仅
            # 数百 ms，实测每会话 2s 即断流循环）
            barrier = threading.Event()
            self._teardown_barrier = barrier

        def _teardown():
            try:
                self._teardown_remote_server(proc, port, scid, proto)
            finally:
                # 放行 start 屏障：此后新会话拉起 server 不会再被
                # 本次清理的 pkill 误杀
                barrier.set()

        if wait:
            _teardown()
        else:
            # pkill/forward 是同步 adb 子进程调用（最多 ~17s），放后台避免
            # 冻结 UI 线程（停止按钮/空闲超时定时器都在 UI 线程触发）
            self._spawn_bg(_teardown, name="ScrcpyStop")
        if threads:
            # 后台回收线程句柄，避免 GUI 线程 join 阻塞
            self._spawn_bg(self._join_threads, threads, name="ScrcpyJoin")
        # stopped 在锁外发射：_start_lock 非 RLock，Qt 信号槽若直接连接
        # （同线程同步回调），槽内再调 stop/start 等 API 会死锁；
        # 顺序语义不变（仍是 stop() 的最后一步，晚于状态清理）
        if was_running:
            self.stopped.emit()


    @staticmethod
    def _join_threads(threads):
        for t in threads:
            if t.is_alive():
                t.join(timeout=3)

    def _register_thread(self, t: threading.Thread):
        """登记线程并清理已退出的句柄，防止 _threads 列表随自动重连无限增长"""
        with self._start_lock:
            if not self._running:
                t.daemon = True  # 已 stop，标记 daemon 后不保留
            self._threads = [x for x in self._threads if x.is_alive()]
            self._threads.append(t)
        t.start()

    def is_running(self) -> bool:
        return self._running

    def set_display_target(self, w: int, h: int):
        """设置显示目标尺寸（物理像素）。worker 线程按此预缩放帧，
        GUI 线程只做 setPixmap——60 帧高负载时缩放不再占用 GUI 线程，
        鼠标事件即时响应。"""
        self._disp_w = max(0, int(w))
        self._disp_h = max(0, int(h))

    def notify_frame_consumed(self):
        with self._frame_lock:
            self._frame_pending = True
            self._skipped_count = 0

    # ------------------------------------------------------------------ 启动流程
    def _startup_worker(self, device, display_id, target_fps, max_size,
                        bitrate, video_codec, gen):
        """后台完成 push/forward/启动 server/连接/首帧握手，成功后 emit started

        v3.2 失败（老设备不兼容）且请求的是 h264 时自动降级 v1.25 重试。
        """
        try:
            # stop→start 屏障：等上一次 stop 的后台清理（pkill/forward，
            # v1.25 的 pkill 无 scid 会匹配所有 server 进程）完成再拉
            # 新 server——全屏切换 stop→start 仅间隔数百 ms，迟到的
            # pkill 会杀掉新会话 server → 每会话 2s 即断流循环（实测）
            barrier = getattr(self, '_teardown_barrier', None)
            if barrier is not None and not barrier.is_set():
                logger.info("startup: 等待上一次 stop 的清理完成…")
                barrier.wait(timeout=20)
            # 屏幕 ID 存在性校验（同步 adb 最长 15s）在后台线程执行，
            # 不阻塞 UI。scrcpy 用 DisplayManager ID（0/2/...），SF HWC
            # 编号（0/1）会导致 server 端 InvalidDisplayIdException 启动
            # 即崩，提前校验并给出可操作的错误提示
            if display_id is not None:
                try:
                    valid = self._adb.get_mirror_display_ids(device=device)
                    valid_ids = {d.display_id for d in valid}
                    if valid_ids and str(display_id) not in valid_ids and \
                            int(display_id) not in {int(x) for x in valid_ids}:
                        names = ", ".join(f"{d.display_id}({d.width}x{d.height})"
                                          for d in valid)
                        raise RuntimeError(
                            f"屏幕 {display_id} 不存在。设备可用屏幕: {names}")
                except RuntimeError:
                    raise
                except Exception:
                    pass  # 校验失败不阻塞启动，交给 server 端报错
            self._try_start_protocol(device, display_id, target_fps, max_size,
                                     bitrate, video_codec, gen=gen)
        except Exception as e:
            self._startup_failed(gen, e)
            return
        self._startup_succeeded(gen, device, display_id, target_fps,
                                 max_size, bitrate)

    def _wait_teardown_barrier(self):
        """stop→start/reconnect 屏障

        上一次 stop 的后台清理（pkill/forward，最长 ~17s）完成前不拉新
        server——迟到的 pkill 会杀掉新会话 server（v1.25 pkill 无 scid
        匹配所有进程）。
        """
        barrier = getattr(self, '_teardown_barrier', None)
        if barrier is not None and not barrier.is_set():
            logger.info("start/reconnect: 等待上一次 stop 的清理完成…")
            barrier.wait(timeout=20)

    def _select_protocol(self, video_codec: str, force_v125: bool):
        """选协议：h265 必须 v3.2；h264 优先 v3.2，无 jar（或降级重试）用 v1.25

        返回 (jar_local, jar_device, version, use_v32)。_proto/_scid 写入
        持 _start_lock：stop() 锁内快照这两值用于 pkill，无锁写可能读到
        撕裂/中途值导致车机端 server 进程泄漏。
        """
        use_v32 = not force_v125 and (
            video_codec == "h265"
            or (video_codec == "h264" and os.path.isfile(JAR_V32[0])))
        jar_local, jar_device, version = JAR_V32 if use_v32 else JAR_V125
        with self._start_lock:
            self._proto = version
            self._scid = _gen_scid()
        # 供应链防护：jar 将以 app_process 权限在设备端执行，
        # 哈希与基准不符（被替换/篡改）时拒绝启动
        if not _check_jar_integrity(version):
            raise RuntimeError(
                f"scrcpy-server v{version} 完整性校验失败，"
                "vendor jar 可能被篡改，已拒绝启动")
        return jar_local, jar_device, version, use_v32

    def _query_device_sdk(self) -> int:
        """查设备 SDK 版本（失败返回 0，不阻塞启动）"""
        try:
            r = self._adb_cmd(["shell", "getprop ro.build.version.sdk"], timeout=8)
            return int(r.stdout.decode("utf-8", "replace").strip() or 0)
        except Exception as e:
            logger.debug(f"查询设备 SDK 版本失败，按未知处理: {e}")
            return 0

    def _downgrade_for_old_sdk(self, use_v32: bool, video_codec: str,
                               force_v125: bool, sdk: int) -> bool:
        """SDK < 31 且请求 h264 时降级 v1.25，返回是否已降级

        v3.2 server 实测在 Android 11 车机（SDK 30）上运行数秒即断流
        （server 端自杀 → socket EOF，反复重连循环），客户端无法修复。
        h265 请求在 UI 层已按 SDK 隐藏（老设备不可选），此处不强制它降
        v1.25（v1.25 无 video_codec 参数，强行降级只会输出 H.264 而客户端
        按 hevc 解码 → 花屏），保持报错更明确。
        """
        if not (use_v32 and video_codec == "h264" and 0 < sdk < 31
                and not force_v125 and os.path.isfile(JAR_V125[0])):
            return False
        logger.info(f"SDK {sdk}（老设备）：v3.2 兼容性差，直接使用 v1.25")
        return True

    def _try_start_protocol(self, device, display_id, target_fps, max_size,
                            bitrate, video_codec, force_v125: bool = False,
                            gen: int | None = None):
        """按协商结果选定 jar/协议，执行 push/forward/launch/connect

        v3.2 失败且请求 h264 且有 v1.25 jar 时自动降级重试（老设备兼容），
        启动与自动重连共用此逻辑。
        """
        if gen is None:
            gen = self._generation  # 兜底（重连等路径未传时）
        self._wait_teardown_barrier()
        jar_local, jar_device, version, use_v32 = self._select_protocol(
            video_codec, force_v125)
        sdk = self._query_device_sdk()
        if sdk >= 36:
            # Android 16 InputVerifier 曾有注入触摸 → system_server crash
            # （SIGABRT 框架软重启）缺陷，此前一直禁用。经用户确认改为
            # 受控放开实测：若复现 crash 再回退（adb input 方案兜底）
            logger.info(f"Android 16+ (SDK {sdk})：触摸注入已放开（实测模式）")
        self._dev_sdk = sdk  # _inject_touch_bytes 按语义分支用
        if self._downgrade_for_old_sdk(use_v32, video_codec, force_v125, sdk):
            use_v32 = False
            jar_local, jar_device, version = JAR_V125
            with self._start_lock:
                self._proto = version
                self._scid = _gen_scid()
        try:
            self._do_cleanup_stale_server(device)
            self._do_push(jar_local, jar_device)
            self._do_forward(gen)
            self._do_launch_server(device, version, jar_device, display_id,
                                   target_fps, max_size, bitrate, video_codec,
                                   gen=gen)
            self._do_connect(gen)
        except Exception as e:
            # v3.2 在老设备上可能原生崩溃（无 stderr）→ h264 降级 v1.25
            if (use_v32 and video_codec == "h264"
                    and not force_v125 and os.path.isfile(JAR_V125[0])):
                # 降级重试前必须复核会话仍有效：本次失败很可能正是
                # stop() 用 pkill/关 socket 打断造成的，此时再 push+
                # 启动 server 是在已停止会话上拉进程，既白费 adb 操作，
                # 又会在车机端留下无人接管的 server（占住 MediaCodec）
                if self._generation != gen or not self._running:
                    raise
                logger.warning(f"v3.2 启动失败({e})，降级 v1.25 重试")
                self._cleanup()
                self._try_start_protocol(device, display_id, target_fps,
                                         max_size, bitrate, "h264",
                                         force_v125=True, gen=gen)
                return
            raise


    def _startup_failed(self, gen, e):
        logger.warning(f"scrcpy 启动失败: {e}")
        # 泄漏防护：stop() 与启动竞态时 gen/_running 已变，若按条件
        # 跳过 cleanup 会导致 PC 端 adb 进程 + forward + 车机端 server
        # 进程（占住 MediaCodec 编码器）泄漏，长期运行累积内存占用。
        # 但 gen 失配且 _running=True 说明**新会话已在跑**——共享属性
        # （server_proc/sockets）已归属新会话，此时 cleanup 会无声杀掉
        # 活会话（实测：视频流 WinError 10038 后无声假活、无重连无报错）。
        # 仅在"本启动即最后一次"（gen 匹配）或"已停止"（stop 竞态，
        # 无活会话可杀）时才清理
        if self._generation == gen or not self._running:
            self._cleanup()
        else:
            # 过期会话：不动新会话的 socket/进程，但本会话占用的
            # adb forward 条目（tcp:port，新会话用新端口不会回收旧的）
            # 会残留在 adb 转发表，反复快速 stop→start 会缓慢累积。
            # 关键：必须删**本会话**的端口（按 gen 查），不能读
            # self._local_port——它此刻已被新会话改写，删它等于把新会话
            # 的隧道拆掉（表现为新会话黑屏且无任何报错）。
            stale_port = self._gen_ports.pop(gen, 0)
            if stale_port:
                try:
                    self._adb_cmd(
                        ["forward", "--remove", f"tcp:{stale_port}"],
                        timeout=5)
                except Exception:
                    pass
            logger.info(f"启动失败属于过期会话(gen={gen}<当前{self._generation})，"
                        "不动当前活会话资源（已清本会话 forward: %s）",
                        stale_port or "无")
        if self._generation == gen and self._running:
            self._running = False
            self.error.emit(f"scrcpy 启动失败: {e}")

    def _startup_succeeded(self, gen, device, display_id, target_fps,
                           max_size, bitrate):
        if self._generation != gen or not self._running:
            # 过期启动成功：共享资源已归属新会话，cleanup 反而会杀掉
            # 活会话（与 _startup_failed 同源问题），只记录不清理
            logger.info(f"过期启动成功信号(gen={gen}<当前{self._generation})，忽略")
            return
        # 记录重连上下文（视频流意外中断时自动重连用）
        self._last_start_ctx = (device, display_id, target_fps, max_size,
                                bitrate, self._codec)
        self.started.emit()
        # 视频接收线程
        tv = threading.Thread(target=self._video_worker, args=(gen,),
                              daemon=True, name="ScrcpyVideo")
        self._register_thread(tv)
        tc = threading.Thread(target=self._ctrl_keepalive_worker, args=(gen,),
                              daemon=True, name="ScrcpyCtrl")
        self._register_thread(tc)

    _DEVICE_SERIAL_RE = re.compile(r'^[a-zA-Z0-9._:\-]+$')
    # 与 AdbService.build_command 相同的设备序列号白名单校验：
    # 序列号含空格/引号/-- 时可注入 adb 参数（-s 覆盖、转发指向等）
    @classmethod
    def _validate_device(cls, device: str | None):
        if device and not cls._DEVICE_SERIAL_RE.match(device):
            raise RuntimeError(f"设备序列号包含非法字符: {device}")

    def _adb_cmd(self, args: list, timeout: int = 15):
        """执行 adb 子命令，返回未解码结果（stdout/stderr 为 bytes）。

        拼装与校验交给 AdbService.run_args_raw——它已内含设备序列号
        白名单校验与 EDR 拦截时经 cmd.exe 中转的降级重试。此前本方法
        自行拼 [adb] + ["-s", dev] + args 并重复实现降级，与截图/查询
        走 AdbService 的路径行为不一致（同一台机器上可能投屏可用但
        截图失败）。
        """
        return self._adb.run_args_raw(
            args, device=self._active_device, timeout=timeout)

    def _do_cleanup_stale_server(self, device):
        """杀设备端残留 scrcpy server 进程。

        v1.25 socket 名固定为 localabstract:scrcpy——上次会话若未正常退出
        （PC 端被强杀/USB 拔插），设备端 app_process 会残留并占住 socket
        与 MediaCodec 编码器，导致下次启动 bind 冲突/编码器申请失败而崩溃。

        v3.x 按 scid 精确匹配（本客户端会话独有），不误杀设备上其他
        scrcpy 实例；v1.25 无 scid，只能按类名匹配（接受此副作用——
        v1.25 socket 名固定，并行实例本就互斥）。
        """
        if self._proto != "1.25" and getattr(self, "_scid", ""):
            pat = f"com.genymobile.scrcpy.Server.*scid={self._scid}"
        else:
            pat = "com.genymobile.scrcpy.Server"
        r = self._adb_cmd(["shell", f"pkill -f {pat}"], timeout=8)
        # pkill 无匹配时返回 1，属正常（无残留）
        if r.returncode not in (0, 1):
            logger.debug(f"清理残留 server: rc={r.returncode} "
                         f"{r.stderr.decode('utf-8', 'replace')[:100]}")
        if r.returncode == 0:
            # 确有残留被杀：给设备端释放 socket/编码器一点时间
            time.sleep(0.5)

    def _do_push(self, jar_local, jar_device):
        r = self._adb_cmd(["push", jar_local, jar_device], timeout=30)
        if r.returncode != 0:
            # adb 无设备时可能把错误写到 stdout 或 stderr（版本差异），都带上
            detail = (r.stderr or r.stdout).decode("utf-8", "replace")[:200].strip()
            raise RuntimeError(f"push server 失败: {detail or '无已连接设备'}")

    def _socket_name(self) -> str:
        """隧道名：v1.25 固定 scrcpy；v3.x 为 scrcpy_<scid>"""
        return "scrcpy" if self._proto == "1.25" else f"scrcpy_{self._scid}"

    def _do_forward(self, gen: int | None = None) -> int:
        """建 localabstract 隧道，返回本会话实际使用的本地端口。

        _local_port 写入必须持 _start_lock 并校验代次：本方法跑在启动
        worker 里，用户快速 stop→start 时旧 worker 可能晚于新 worker 到达
        这里，无条件写 _local_port 会把**新会话**的端口覆盖成旧会话的，
        后续 _do_connect 连错端口（表现为"启动成功但黑屏"）。

        端口同时按代次登记到 _gen_ports：失败清理必须按**本会话**的端口
        删除 forward，不能用 self._local_port——它可能已被新会话改写，
        那样清理会删掉新会话的隧道。
        """
        # 找一个空闲本地端口，避免多实例冲突
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with self._start_lock:
            if gen is not None and (self._generation != gen or not self._running):
                raise RuntimeError("已停止（端口分配阶段发现会话过期）")
            self._local_port = port
            if gen is not None:
                self._gen_ports[gen] = port
        r = self._adb_cmd(
            ["forward", f"tcp:{port}",
             f"localabstract:{self._socket_name()}"], timeout=15)
        if r.returncode != 0:
            raise RuntimeError(f"adb forward 失败: {r.stderr.decode('utf-8', 'replace')[:200]}")
        return port

    def _build_server_args(self, adb_path: str, device, version: str,
                           jar_device: str, display_id,
                           target_fps, max_size, bitrate,
                           video_codec) -> list[str]:
        """构造 app_process 启动 server 的命令行（含 adb 前缀）

        参数格式（v1.25/v3.x 一致）：args[0]=版本号，其余 key=value。
        v1.25 不支持 I 帧间隔类参数（jar dex 常量池已验证），传入未知
        key 会导致 server 启动即退出 → dummy byte 超时。
        """
        args = [adb_path]
        if device:
            args += ["-s", device]
        params = [version]
        params.append("log_level=info")
        params.append(f"max_size={max_size}")          # 0 = 原始分辨率
        if version == "1.25":
            params.append(f"bit_rate={bitrate}")
        else:
            # v2.x+ 参数改名 video_bit_rate，且需 scid（32 位 hex，符号位 0）
            params.append(f"video_bit_rate={bitrate}")
            params.append(f"scid={self._scid}")
            params.append(f"video_codec={video_codec}")
            params.append("video=true")
            params.append("audio=false")
            params.append("video_source=display")
            params.append("send_codec_meta=true")       # meta 含 4B codec 名
        if target_fps > 0:
            # 与 _resolve_start_params 的 30 帧夹取保持一致：这里再夹一次
            # 是防直接调用 _build_server_args 的路径（测试/未来入口）绕过
            params.append(f"max_fps={min(int(target_fps), DEFAULT_MIRROR_MAX_FPS)}")
        params.append("tunnel_forward=true")
        params.append("send_device_meta=true")
        params.append("send_frame_meta=true")           # 12 字节帧头（PTS+size）
        params.append("send_dummy_byte=true")
        params.append("clipboard_autosync=false")       # 无剪贴板同步需求
        params.append("stay_awake=false")
        if display_id is not None:
            params.append(f"display_id={int(display_id)}")
        shell_cmd = (f"CLASSPATH={jar_device} app_process / "
                      f"{SERVER_CLASSNAME} " + " ".join(params))
        return [*args, "shell", shell_cmd]

    def _do_launch_server(self, device, version, jar_device, display_id,
                          target_fps, max_size, bitrate, video_codec,
                          gen: int | None = None):
        adb_path = self._adb.resolve_adb_path()
        if not adb_path:
            raise RuntimeError("ADB 路径未配置")
        if device:
            self._validate_device(device)
        args = self._build_server_args(
            adb_path, device, version, jar_device, display_id,
            target_fps, max_size, bitrate, video_codec)
        popen_kwargs = dict(
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        def _proc_or_none(proc_args=None, **kwargs):
            """Popen 启动 server 进程；gen 失配（快速 stop→start 会话已
            被覆盖）时杀掉刚启动的进程并返回 None，不写 self._server_proc
            ——否则会覆盖新会话的进程引用，stop 时旧进程泄漏成孤儿"""
            p = subprocess.Popen(proc_args if proc_args is not None else args,
                                  **kwargs)
            if gen is not None and self._generation != gen:
                try:
                    p.kill()
                    p.wait(timeout=2)
                except Exception:
                    pass
                logger.info(f"server 进程启动时 gen 已失配({gen}<当前"
                            f"{self._generation})，已丢弃该进程")
                return None
            return p

        try:
            proc = _proc_or_none(**popen_kwargs)
        except PermissionError:
            # EDR 父进程策略拦截直接拉起 adb 时，经 cmd.exe 中转重试
            # （与 _adb_cmd 同一降级策略）。cmd 包装进程退出后 adb 继续存活
            logger.warning("直接拉起 server 进程被拒，尝试 cmd.exe 中转")
            try:
                # % → %%：防 cmd 二次展开 %VAR%（安装路径含 % 时命令被篡改）
                proc = _proc_or_none(
                    ["cmd", "/s", "/c",
                     subprocess.list2cmdline(args).replace("%", "%%")],
                    **popen_kwargs)
            except Exception as e2:
                raise RuntimeError(
                    f"启动 server 进程失败({e2})\n"
                    f"安全软件拦截了本程序调用 adb,\n"
                    f"请将 超级ADB.exe 加入杀毒软件白名单") from e2
        except Exception as e:
            raise RuntimeError(f"启动 server 进程失败: {e}") from e
        if proc is None:
            raise RuntimeError("已停止（会话已过期）")
        self._server_proc = proc
        # 排空 stderr 防止管道满阻塞；server 早退时（参数非法/设备拒绝）
        # 捕获其报错文本，供握手超时异常携带给用户
        self._server_stderr_tail: list = []
        # _stderr_lock 已在 __init__ 初始化（每会话共享同一把锁）
        threading.Thread(target=self._drain_server_stderr, args=(self._server_proc,),
                         daemon=True, name="ScrcpySrvErr").start()

    def _drain_server_stderr(self, proc):
        try:
            for line in iter(proc.stderr.readline, b""):
                text = line.decode("utf-8", errors="replace").strip()
                if text:
                    logger.debug(f"[scrcpy-server] {text}")
                    lock = getattr(self, "_stderr_lock", None)
                    if lock is None:
                        continue
                    # 留最后 16 行（Java 堆栈约 10-14 行）；
                    # 锁保证与 _do_connect 的读取端不交错
                    with lock:
                        tail = getattr(self, "_server_stderr_tail", None)
                        if tail is None:
                            continue
                        tail.append(text)
                        del tail[:-16]
        except Exception as e:
            # server stderr 排空线程退出：异常会丢失 server 侧诊断信息
            logger.debug(f"server stderr 排空线程退出: {e}")

    def _close_stale_sockets(self):
        """关闭上一会话残留 socket

        过期会话（gen 失配跳过 _cleanup）的 socket 若只靠 GC 回收，
        快速启停/重连循环下句柄会堆积。持 _sock_lock 与
        _teardown_sockets_locked/_inject_touch_bytes 锁纪律一致。
        """
        with self._sock_lock:
            for attr in ("_video_sock", "_ctrl_sock"):
                old = getattr(self, attr, None)
                if old is not None:
                    try:
                        old.close()
                    except OSError:
                        pass
                    setattr(self, attr, None)

    def _server_stderr_error(self) -> str:
        """从 server stderr 尾巴提取最有价值的报错文本

        server 早退（如参数非法）时 stderr 已有报错，带上它而非干等超时。
        Java 堆栈首行是异常类型+消息（最关键），优先保留。
        """
        with self._stderr_lock:
            tail = list(getattr(self, "_server_stderr_tail", None) or [])
        if not tail:
            return ""
        # 首行含异常关键字（或仅此一行）时保留首行，否则只要末尾摘要
        if len(tail) == 1 or any(
                c in tail[0] for c in ("Exception", "Error", "error")):
            head = tail[0]
        else:
            head = ""
        body = " | ".join(tail[-4:])
        return " | ".join(x for x in (head, body) if x)[:400]

    def _connect_video_socket(self, gen):
        """阶段 1：连视频 socket 并读 dummy byte（EOF 属就绪竞态，可重试）

        adb forward 代理特性：TCP connect 总是立即成功（即使设备端
        abstract socket 未监听），设备端连接失败时 adb 关闭 TCP →
        客户端读到 EOF。所以 dummy byte 阶段的 EOF 必须重试。
        """
        self._close_stale_sockets()
        deadline = time.monotonic() + 8.0
        sock = None
        while time.monotonic() < deadline:
            if self._generation != gen or not self._running:
                raise RuntimeError("已停止")
            try:
                s = socket.create_connection(
                    ("127.0.0.1", self._local_port), timeout=2)
            except OSError:
                time.sleep(0.15)
                continue
            try:
                s.settimeout(3)
                d = s.recv(1)
            except OSError:
                # adb 代理中断/超时：关闭重试
                try:
                    s.close()
                except OSError:
                    pass
                time.sleep(0.15)
                continue
            if d == b"\x00":
                sock = s
                break
            # EOF（b''）或异常数据：server 未就绪，关闭重试
            try:
                s.close()
            except OSError:
                pass
            time.sleep(0.15)
        if sock is None:
            server_err = self._server_stderr_error()
            if server_err:
                raise RuntimeError(f"scrcpy-server 启动即退出: {server_err}")
            raise RuntimeError("视频 socket 握手超时（dummy byte 未到达）")
        sock.settimeout(None)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._video_sock = sock
        return sock

    def _connect_ctrl_socket(self, gen):
        """阶段 2：连控制 socket（此时 server 正阻塞在第二个 accept 上）"""
        ctrl = None
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if self._generation != gen or not self._running:
                raise RuntimeError("已停止")
            try:
                ctrl = socket.create_connection(
                    ("127.0.0.1", self._local_port), timeout=2)
                break
            except OSError:
                time.sleep(0.1)
        if ctrl is None:
            raise RuntimeError("控制 socket 连接超时")
        # 控制 socket 必须有超时：sendall 在 adb 隧道单边死亡（本地转发
        # 进程还在但设备端已断）时会永久阻塞。触摸注入是在 GUI 线程调用
        # 的，无超时 = 拖动过程中界面直接假死。超时值取 2s：正常写入是
        # 几十字节，2s 足够，异常时最多卡 2s 且立即判失败。
        # 同一 sock 的 recv（keepalive 排空线程）也会按此周期超时，
        # 该线程把超时视为"无回包"继续循环，不影响功能。
        ctrl.settimeout(CTRL_IO_TIMEOUT)
        ctrl.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._ctrl_sock = ctrl
        return ctrl

    def _read_device_meta(self, sock):
        """阶段 3：读设备 meta（控制 socket 连上后才发，布局按协议分）

        v1.25: 64B 名 + 4B 分辨率（>HH 两个 short）
        v3.2:  64B 名 + 12B codec meta（4B codec id + 4B 宽 + 4B 高，均 int）
               （writeCodecMeta 字节码核对：putInt×3；codec id 的 4 字节即
                ASCII "h264"/"h265" 的同字节大端表示。此后紧跟帧流，
                无任何尾随字段——多读 4B 会吞掉首帧帧头导致流错位）
        """
        sock.settimeout(5)
        try:
            device_name = self._recv_exact(sock, 64).split(b"\x00", 1)[0].decode(
                "utf-8", "replace")
            if self._proto != "1.25":
                codec_name = self._recv_exact(sock, 4).split(b"\x00", 1)[0].decode(
                    "ascii", "replace")
                # 以 server 实际上报为准（请求 h264 但 server 回退 h265 等
                # 场景），不同步会导致用 h264 解码器解 hevc 流 → 花屏/失败
                if codec_name in ("h264", "h265") and codec_name != self._codec:
                    logger.warning(f"server 编码与请求不符: 请求 {self._codec} "
                                   f"实际 {codec_name}，按实际值解码")
                    self._codec = codec_name
                w, h = struct.unpack(">ii", self._recv_exact(sock, 8))
            else:
                w, h = struct.unpack(">HH", self._recv_exact(sock, 4))
        finally:
            sock.settimeout(None)
        if w <= 0 or h <= 0:
            raise RuntimeError(f"设备分辨率异常: {w}x{h}")
        logger.info(f"scrcpy 已连接: {device_name!r} {w}x{h} "
                    f"proto={self._proto} codec={self._codec}")
        with self._res_lock:
            self._dev_w, self._dev_h = w, h
        self.resolution_detected.emit(w, h)

    def _do_connect(self, gen, retries: int = 50):
        """连接视频 socket + 控制 socket，读取握手数据

        时序（核对自 v1.25 DesktopConnection.open() + Server.scrcpy()）：
        1. server: accept 视频 socket → 写 dummy byte → accept 控制 socket
        2. server: 两个 socket 都 accept 后才 sendDeviceMeta（64B 名 + 4B
           分辨率，写在视频 socket 上）
        因此客户端顺序必须：连视频 → 读 dummy → 连控制 → 再读 meta。
        """
        sock = self._connect_video_socket(gen)
        self._connect_ctrl_socket(gen)
        self._read_device_meta(sock)


    @staticmethod
    def _recv_exact(sock: socket.socket, n: int) -> bytes:
        """精确读取 n 字节，EOF 抛 ConnectionError"""
        buf = bytearray()
        while len(buf) < n:
            chunk = sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError(f"socket EOF，期望 {n} 字节已读 {len(buf)}")
            buf.extend(chunk)
        return bytes(buf)

    # ------------------------------------------------------------------ 视频流
    def _terminate_session(self, gen: int, error_msg: str) -> bool:
        """终止当前会话并通知 UI：作废代次、释放资源、报错 + 停止

        会话终止的四条路径（PyAV 缺失 / 解码器致命错误 / 无重连上下文 /
        重连次数耗尽）此前各自内联同一段逻辑，容易漏掉某一步——
        尤其 stopped 漏发会让 UI 状态机停在"运行中"。收敛到一处。

        代次校验在 _start_lock 内完成：只有本会话仍是当前会话时才动手，
        避免误杀用户已重新 start() 的新会话。

        返回是否真的终止了本次会话（代次已过期时返回 False）。
        """
        with self._start_lock:
            ok = self._running and self._generation == gen
            if ok:
                self._running = False
                self._generation += 1
                proc, port = self._cleanup_locked_state()
        if not ok:
            return False
        # 锁外执行 kill：其中含同步 adb 调用，持锁会阻塞 start/stop
        if proc is not None:
            self._kill_server_proc(proc, port)
        self.error.emit(error_msg)
        self.stopped.emit()
        return True

    def _hw_decoder_names(self) -> set[str]:
        """全部候选硬解名（判断当前解码器是否为硬解）"""
        return {hw for names in self.HW_DECODER_CANDIDATES.values()
                for hw in names}

    def _fallback_to_sw_codec(self, codec, pending_meta: bytes,
                              av_codec_name: str):
        """硬解失败/无输出：关闭当前解码器并按软解重建

        返回新解码器。调用方负责置 hw_enabled=False 封禁本会话硬解。
        """
        self._close_codec(codec)
        codec = self._open_codec(pending_meta, av_codec_name, hw_first=False)
        self._emit_stats(decoder=codec.name)
        return codec

    def _handle_config_packet(self, payload: bytes, codec, pending_meta: bytes):
        """处理 config 包（SPS/PPS），返回 (codec, pending_meta)

        设备旋转/分辨率变化时 server 会重发 config → 关闭旧解码器
        迫使主循环按新分辨率重建（热旋转）。codec 返回 None 表示需重建。
        """
        if codec is not None and payload != pending_meta:
            logger.info("检测到新 config 包（旋转/分辨率变化），重建解码器")
            self._close_codec(codec)
            codec = None
            pending_meta = b""
        if codec is None and pending_meta and payload == pending_meta:
            # 解码器未就绪时同一 config 重复到达（server 重发）：
            # 重置而非追加，防止 pending_meta 无限增长
            pending_meta = payload
        else:
            # 上限保护：解码器迟迟无法初始化时 config 反复累积
            # （SPS 异常等），截断保留最新一份防止 MB 级膨胀
            if len(pending_meta) + len(payload) > 1 << 20:
                logger.warning(
                    "config 累积超过 1MB（SPS 解析异常？），重置缓冲")
                pending_meta = payload
            else:
                pending_meta += payload
        return codec, pending_meta

    def _display_decoded_frames(self, dframes, frame_count: int,
                                fps_timer: float):
        """显示解码帧并做 fps 统计，返回 (frame_count, fps_timer)

        丢帧只丢昂贵的像素转换+emit（解码本身必须执行：P 帧依赖
        前一帧，跳过会破坏参考链导致后续帧花屏）。
        """
        for dframe in dframes:
            with self._frame_lock:
                should_show = self._frame_pending
                if should_show:
                    self._frame_pending = False
                    self._skipped_count = 0
                else:
                    self._skipped_count += 1
                    if self._skipped_count >= 30:
                        # GUI 长期未消费（可能冻结），强制显示一帧保活
                        self._frame_pending = True
                        self._skipped_count = 0
                        should_show = True
            if not should_show:
                continue
            img = self._frame_to_qimage(dframe)
            if img is None:
                continue
            # 注意：frame_count 同时承担两个计数职责（满 30 帧发全分辨率
            # 缓存帧、每秒 fps 统计），且在 fps 统计处被清零——其值依赖
            # "上一秒窗口内未被清零"的时序，% 30 的相位在每次清零后偏移，
            # 属已知近似行为
            frame_count += 1
            # 全分辨率关键帧低频缓存（约 1 帧/秒）：全屏切换时 GUI 侧
            # _refit_last_frame 从它向下缩放（清晰），而非从小尺寸
            # 显示帧向上放大（模糊）
            if frame_count % 30 == 1:
                try:
                    self.full_frame_ready.emit(
                        self._frame_to_qimage(dframe, raw=True))
                except Exception:
                    pass
            self.frame_ready.emit(img)
            now = time.monotonic()
            if now - fps_timer >= 1.0:
                fps = int(frame_count / (now - fps_timer))
                self.fps_changed.emit(fps)
                self._emit_stats(fps=fps)
                frame_count = 0
                fps_timer = now
        return frame_count, fps_timer

    def _read_packet(self, sock):
        """读一个完整帧包，返回 (pts, payload)

        帧头 12 字节（两协议版本相同）：8B PTS+flags + 4B size。
        连接异常统一转 ConnectionError（触发既有重连自愈）。
        """
        try:
            # 心跳超时：车机静止画面合法地长时间 0 帧（设备按内容出帧），
            # 但 adb forward 隧道两端死亡时 TCP 可能不通知（无 FIN），
            # recv 永久阻塞 → 投屏"假活"（画面停住、点击无声失败）。
            header = self._recv_exact(sock, 12)
        except TimeoutError:
            logger.warning("视频流 30s 无数据（连接假死），触发重连")
            raise ConnectionError("视频流心跳超时（30s 无数据）") from None
        except ConnectionError:
            # _recv_exact 半包中断（前次超时后续读）——同按断流处理
            raise ConnectionError("视频流读取中断（半包）") from None
        pts, size = struct.unpack(">QI", header)
        if size <= 0 or size > MAX_PACKET_BYTES:
            raise ConnectionError(f"异常包长: {size}")
        try:
            payload = self._recv_exact(sock, size)
        except TimeoutError:
            # 帧体半包超时：连接异常，按断流处理（帧头已丢，无法续读）
            raise ConnectionError("视频流读取中断（帧体超时）") from None
        return pts, payload

    def _pump_mpv(self, mpv_player, payload: bytes, av_codec_name: str,
                  frame_count: int, fps_timer: float):
        """mpv 路径处理单包，返回 (frame_count, fps_timer)

        config（SPS/PPS）与帧数据均转 Annex-B 后 push（config 重复 push
        无害——demuxer 逐包解析）。mpv 内部 lavf/demuxer 处理热旋转
        （新 SPS 触发重建解码器），无需 worker 干预。
        """
        mpv_player.push(self._avcc_to_annexb(payload, av_codec_name))
        # fps 统计：按解码帧近似（mpv 帧不回流，用包计数）
        frame_count += 1
        now = time.monotonic()
        if now - fps_timer >= 1.0:
            fps = int(frame_count / (now - fps_timer))
            self.fps_changed.emit(fps)
            self._emit_stats(
                fps=fps, decoder=f"mpv:{mpv_player.hwdec or 'auto'}")
            frame_count = 0
            fps_timer = now
        return frame_count, fps_timer

    def _pump_pyav(self, av, st, payload: bytes, is_config: bool,
                   av_codec_name: str):
        """PyAV 路径处理单包，就地更新 st（_DecodeState）

        返回 True 表示本包已处理完毕（调用方 continue），False 表示
        需跳出本次循环（正常路径不会返回 False，保留扩展位）。
        """
        if is_config:
            st.codec, st.pending_meta = self._handle_config_packet(
                payload, st.codec, st.pending_meta)
            return True

        # 延迟初始化解码器：MediaCodec 输出即 AVCC/hvcC 格式
        # （长度前缀 NAL），PyAV 解码器按 Annex-B 喂包更稳，转换处理。
        # SPS 的 NAL type：H.264=7，H.265=33
        if st.codec is None:
            sps_type = 33 if self._codec == "h265" else 7
            if self._find_nal_type(st.pending_meta, sps_type) is None:
                if not st.pending_meta:
                    logger.warning(f"等待 config 包（codec={self._codec}）...")
                return True  # 还没拿到 SPS，无法初始化
            st.codec = self._open_codec(st.pending_meta, av_codec_name,
                                        hw_first=st.hw_enabled)
            self._emit_stats(decoder=st.codec.name)
            logger.info(f"解码器就绪: {st.codec.name} "
                        f"(config {len(st.pending_meta)}B)")

        # AVCC 单包 → Annex-B（所有帧必须解码：P 帧依赖前一帧，
        # 跳过解码会破坏参考链导致后续帧花屏）
        annexb = self._avcc_to_annexb(payload, av_codec_name)
        packet = av.Packet(annexb)
        try:
            dframes = st.codec.decode(packet)
        except av.error.InvalidDataError:
            # 偶发坏包：跳过等下一个 I 帧
            return True
        except av.error.PermissionError as e:
            # 硬解（cuvid/qsv）运行期失败（open 验证通过但流中遇到
            # 不支持的 profile/分辨率变化）。重建为软解继续投屏，而非
            # 终止会话；会话级封禁硬解防旋转重建时重复抖动
            if st.hw_enabled and st.codec.name in self._hw_decoder_names():
                logger.warning(
                    f"硬解 {st.codec.name} 运行期失败({e})，"
                    "本会话回退软解（后续不再尝试硬解）")
                st.hw_enabled = False
                st.codec = self._fallback_to_sw_codec(
                    st.codec, st.pending_meta, av_codec_name)
                return True
            raise RuntimeError(
                f"解码器打开失败（硬解不可用）: {e}") from e
        # 硬解输出看门狗：喂满探测包数仍 0 帧 0 错 → "半可用"
        # 硬解（open 过但无输出），封禁并软解重建。软解/已回退后不
        # 触发（hw_probe_left 归零）。I 帧通常前几包即出帧，8 包余量
        # 足够；重建后从头喂 P 帧到下个 I 帧才恢复出图，短暂停顿可接受
        if st.hw_probe_left > 0:
            st.hw_probe_left -= 1
            if not dframes and st.hw_probe_left == 0:
                logger.warning(
                    f"硬解 {st.codec.name} 喂入 8 包无解码输出"
                    "（半可用状态），回退软解")
                st.hw_enabled = False
                st.codec = self._fallback_to_sw_codec(
                    st.codec, st.pending_meta, av_codec_name)
                return True
            if dframes:
                st.hw_probe_left = 0  # 出帧即验证通过，停止探测
        st.frame_count, st.fps_timer = self._display_decoded_frames(
            dframes, st.frame_count, st.fps_timer)
        return True

    def _video_worker(self, gen: int):
        """接收视频流（12B 帧头）→ PyAV 解码 → frame_ready

        帧格式（v1.25/v3.x 相同）：12 字节头 + payload
        header = PTS(8B, 高位为 flags: bit63=config, bit62=keyframe) + size(4B)
        config 包（H.264: SPS/PPS；H.265: VPS/SPS/PPS）payload 为
        AVCDecoderConfigurationRecord（hvcC）或原始 NAL
        """
        try:
            import av
        except ImportError:
            logger.error("PyAV 未安装，无法解码视频流")
            self._terminate_session(
                gen, "视频解码库 PyAV 未安装，请执行: pip install av")
            return

        # 解码器名按协商结果：h265 → hevc，否则 h264
        av_codec_name = "hevc" if self._codec == "h265" else "h264"
        # 会话级硬解开关：运行期 PermissionError 回退软解后置 False，
        # 本会话内（含旋转换 config 重建解码器）不再重试硬解——
        # "open 验证通过但 decode 失败"型的硬解（profile 不支持等）
        # 每次重建都会重复"硬解→失败→软解"抖动，一次失败即封禁
        st = _DecodeState(hw_probe_left=8)

        # libmpv 硬解路径：worker 只收包转推（Annex-B），解码渲染全在
        # libmpv（d3d11va）。不可用（未注入/初始化失败）自动回退 PyAV。
        mpv_player = None
        if self._mpv_player is not None and not self._mpv_player.terminated:
            mpv_player = self._mpv_player
            # 传入本会话实际编码（hevc 流配 h264 demuxer 会探测失败）
            mpv_player.reset_stream(av_codec_name)
            logger.info("视频链路: libmpv 硬解渲染")
        else:
            logger.info("视频链路: PyAV 解码（mpv 不可用，回退）")

        sock = None
        try:
            sock = self._video_sock
            sock.settimeout(VIDEO_STREAM_HEARTBEAT_TIMEOUT)
            while self._running and self._generation == gen:
                pts, payload = self._read_packet(sock)

                # 点击→画面变化延迟测量（注入后首个到达帧；mpv/PyAV
                # 两分支公共段，DEBUG 级——热路径不高频落盘）
                ts = self._tap_ts
                if ts is not None:
                    self._tap_ts = None
                    logger.debug(f"[tap延迟] 注入→本帧到达 {int((time.monotonic()-ts)*1000)}ms")

                if mpv_player is not None:
                    st.frame_count, st.fps_timer = self._pump_mpv(
                        mpv_player, payload, av_codec_name,
                        st.frame_count, st.fps_timer)
                    continue

                self._pump_pyav(av, st, payload,
                                bool(pts & PACKET_FLAG_CONFIG), av_codec_name)
        except (ConnectionError, OSError) as e:
            logger.info(f"视频流结束: {e}")
        except RuntimeError as e:
            # 解码器级错误：重连无意义，直接报错停止
            logger.warning(f"视频流异常: {e}")
            # 与 PyAV 缺失路径同模式：error 后必须补发 stopped，
            # 否则 UI 状态机会停留在"运行中"
            self._terminate_session(gen, str(e))
            return
        except Exception as e:
            # 未知异常不能只记一句 warning 就当「断流」重连：重连会成功，
            # 但根因（例如 QImage 构造非法尺寸、解码帧属性错乱）被彻底
            # 掩盖，表现为"每隔几秒画面卡一下/重连一次"却查不到原因。
            # 记完整栈到日志，同时保持走重连路径（不中断用户使用）。
            logger.exception(f"视频流未知异常（将按断流处理）: {e}")
        finally:
            # 释放解码器上下文（cuvid/qsv 持 GPU 资源，软解持 ffmpeg 堆，
            # 均不能等 GC 兜底——长期运行多次重连/旋转会累积）
            self._close_codec(st.codec)
            if mpv_player is not None:
                # 结束本次流（EOF 让 mpv generator 返回；实例保留复用，
                # 重连后 worker 会 reset_stream + 重新 play）
                mpv_player.push_eof()
            # 只有「本 worker 仍是当前视频 socket 的持有者」才调度重连。
            # 自动重连成功后 _do_connect 已换上新 socket（旧的被
            # _close_stale_sockets 关闭），旧 worker 此时抛 WinError 10038
            # 退出——若照样调度重连，会再起一条重连线程关掉新 socket，
            # 新 worker 又抛 10038 …… 形成 ~11s 一次的断流-重连无限循环。
            superseded = sock is not self._video_sock
            if superseded:
                logger.debug("视频流结束（本 worker 的 socket 已被重连替换）")
            elif self._running and self._generation == gen:
                # 意外中断（设备断连/server 退出）→ 自动重连（指数退避）
                self._schedule_reconnect(gen)


    def _emit_stats(self, **kwargs):
        """合并当前统计并发 stats_changed（背压/解码器/重连对 UI 可见）"""
        with self._frame_lock:
            skipped = self._skipped_count
        stats = {
            "skipped_frames": skipped,
            "reconnects": self._reconnect_count,
        }
        stats.update(kwargs)
        self.stats_changed.emit(stats)

    @staticmethod
    def _close_codec(codec):
        """显式关闭解码器上下文，立即释放底层 ffmpeg/驱动资源"""
        if codec is None:
            return
        try:
            codec.close()
        except Exception:
            pass

    def _schedule_reconnect(self, gen: int):
        """视频流意外中断后的自动重连（指数退避 1s→16s，最多 5 次）"""
        if not self._running or self._generation != gen:
            return
        ctx = getattr(self, "_last_start_ctx", None)
        if ctx is None:
            self._terminate_session(gen, "视频流中断（无重连上下文）")
            return

        def _reconnect():
            while (self._running and self._generation == gen
                   and self._reconnect_count < 5):
                self._reconnect_count += 1
                delay = min(2 ** (self._reconnect_count - 1), 16)
                logger.info(f"视频流中断，{delay}s 后自动重连 "
                            f"(第 {self._reconnect_count}/5 次)")
                self._emit_stats()
                # 分段睡眠以便 stop() 立即打断
                for _ in range(int(delay * 10)):
                    if not self._running or self._generation != gen:
                        return
                    time.sleep(0.1)
                if not self._running or self._generation != gen:
                    return
                try:
                    self._cleanup()
                    device, display_id, target_fps, max_size, bitrate, codec = ctx
                    self._try_start_protocol(device, display_id, target_fps,
                                             max_size, bitrate, codec, gen=gen)
                    # 重连成功：计数归零——下轮断连重新获得完整 5 次额度
                    # （否则上一轮耗掉的额度永久残留，下次断连直接耗尽）
                    self._reconnect_count = 0
                    logger.info("自动重连成功")
                    self._emit_stats()
                    self._restart_video_worker(gen)
                    return
                except Exception as e:
                    logger.warning(f"自动重连失败: {e}")
            # 重连耗尽 → 真正报错停止
            self._terminate_session(
                gen, "视频流中断且自动重连失败（设备已断连？）")

        t = threading.Thread(target=_reconnect, daemon=True,
                            name="ScrcpyReconnect")
        self._register_thread(t)   # 纳入线程管理：stop 时 join，防非受管线程访问已关 socket

    def _restart_video_worker(self, gen: int):
        """重连成功后重新拉起视频/控制线程"""
        tv = threading.Thread(target=self._video_worker, args=(gen,),
                              daemon=True, name="ScrcpyVideo")
        self._register_thread(tv)
        tc = threading.Thread(target=self._ctrl_keepalive_worker, args=(gen,),
                              daemon=True, name="ScrcpyCtrl")
        self._register_thread(tc)

    # 硬解候选（按优先级，按编码）：NVIDIA cuvid → Intel QSV → 软解
    HW_DECODER_CANDIDATES = {
        "h264": ["h264_cuvid", "h264_qsv"],
        "hevc": ["hevc_cuvid", "hevc_qsv"],
    }

    @classmethod
    def _open_codec(cls, config: bytes, codec_name: str = "h264",
                    hw_first: bool = True):
        """用 SPS/PPS 配置数据打开解码器（优先硬解，失败回退软解）

        codec_name: "h264" / "hevc"（H.265 的 PyAV 解码器名）。
        hw_first=False 跳过硬解直接软解（硬解已运行期失败的场景，
        再试硬解大概率重复失败）。
        硬解仅加速解码；reformat(format="bgra") 时 PyAV 自动做
        硬解帧→内存拷贝（hw frames 会自动 transfer 到 sw），上层无感知。
        """
        import av

        # scrcpy 的 config 包是 AVCC/hvcC（长度前缀格式），转换成 Annex-B
        annexb = cls._avcc_to_annexb(config, codec_name)

        # 先试硬解：cuvid/qsv 解码器输出直接是 NV12 系统内存帧。
        # 可用性验证用显式 open()（同为强制 avcodec_open2）：不能用空包
        # decode——QSV 的 avcodec_receive_frame 在无已提交数据时返回
        # EINVAL（API 特性，非不可用），空包法会把可用的 QSV 误杀
        # （实测 Intel UHD：create/open 均 OK，空包 decode 抛
        # ArgumentError errno 22）。cuvid 无硬件时 open 抛
        # PermissionError，与原空包法同样被此路径捕获
        if hw_first:
            for hw_name in cls.HW_DECODER_CANDIDATES.get(codec_name, []):
                try:
                    codec = av.CodecContext.create(hw_name, "r")
                    codec.extradata = annexb
                    codec.open()  # 强制 avcodec_open2 并验证
                    logger.info(f"解码器: {hw_name}（硬件）")
                    return codec
                except Exception as e:
                    logger.debug(f"硬解 {hw_name} 不可用: {e}")

        codec = av.CodecContext.create(codec_name, "r")
        codec.extradata = annexb
        # 不开 flags2=+fast：它跳过部分环内去块滤波，会引入块效应
        # （马赛克感）；解码延迟靠丢帧机制兜底已足够
        logger.info(f"解码器: {codec_name}（软件）")
        return codec

    @staticmethod
    def _is_hvcC(data: bytes) -> bool:
        """识别 HEVC hvcC 配置头（MediaCodec csd-0 输出的一种形态）。
        22B 固定头 + numOfArrays 计数 + NAL 数组，且结构必须完整走完
        恰好覆盖全部数据（全结构校验——AVCC 裸序列的 4B 长度前缀首字节
        也可能为 0x01，仅凭前两字节会误判）"""
        if len(data) <= 23 or data[0] != 1 or data[1] not in (1, 2, 3, 4):
            return False
        try:
            pos = 22
            num_arrays = data[pos]
            pos += 1
            for _ in range(num_arrays):
                _nal_t, num_nalus = struct.unpack(">BH", data[pos:pos + 3])
                pos += 3
                for _ in range(num_nalus):
                    (nlen,) = struct.unpack(">H", data[pos:pos + 2])
                    pos += 2 + nlen
            # 完整解析且无剩余字节才是真正的 hvcC
            return pos == len(data)
        except (struct.error, IndexError):
            return False

    @classmethod
    def _avcc_to_annexb(cls, data: bytes, codec_name: str = "h264") -> bytes:
        """AVCC/hvcC（4字节长度前缀）→ Annex-B（起始码 00 00 00 01）
        输入已是 Annex-B（含起始码）时原样返回。
        codec_name="hevc" 时识别 hvcC 配置头（22B 头 + NAL 数组）。"""
        if data.startswith(b"\x00\x00\x00\x01") or data.startswith(b"\x00\x00\x01"):
            return data
        # hvcC（HEVC 配置头）：22B 头后是 numOfArrays 计数字节 + NAL 数组
        # （每数组：NAL type 1B + numNalus 2B + (2B len + NAL)×n）
        if codec_name == "hevc" and cls._is_hvcC(data):
            parts: list = []
            pos = 22
            try:
                num_arrays = data[pos]
                pos += 1
                for _ in range(num_arrays):
                    # 数组头：NAL unit type(1) + numNalus(2)
                    _nal_t, num_nalus = struct.unpack(">BH", data[pos:pos + 3])
                    pos += 3
                    for _ in range(num_nalus):
                        (nlen,) = struct.unpack(">H", data[pos:pos + 2])
                        pos += 2
                        # join 而非 bytearray +=：避免大帧逐 NAL 反复扩展拷贝
                        # （压测 469KB 帧 74µs→22µs，60fps 下累计可观）
                        parts.append(b"\x00\x00\x00\x01")
                        parts.append(data[pos:pos + nlen])
                        pos += nlen
                if parts:
                    return b"".join(parts)
            except (struct.error, IndexError):
                pass
            # 解析失败按未知格式继续走通用分支
        parts = []
        pos = 0
        while pos + 4 <= len(data):
            (size,) = struct.unpack(">I", data[pos:pos + 4])
            pos += 4
            if size <= 0 or pos + size > len(data):
                break
            parts.append(b"\x00\x00\x00\x01")
            parts.append(data[pos:pos + size])
            pos += size
        if not parts and data:
            # 无长度前缀结构，当作已是 Annex-B
            return data
        return b"".join(parts)

    @staticmethod
    def _find_nal_type(data: bytes, nal_type: int) -> int | None:
        """在 AVCC/hvcC/Annex-B 混合数据中查找指定类型的 NAL，返回偏移或 None

        NAL type 解码按标准区分：
        - H.264（type ≤ 31）：首字节低 5 位 & 0x1F
        - H.265（type ≥ 32，如 VPS=32/SPS=33/PPS=34）：首字节 bit1-6，
          (b >> 1) & 0x3F
        """

        def _type_of(b0: int) -> int:
            return (b0 & 0x1F) if nal_type < 32 else (b0 >> 1) & 0x3F

        # Annex-B：遍历所有 4 字节起始码（config 常是 VPS+SPS+PPS 多 NAL
        # 串，SPS 在第 2 个——只查第一个 NAL 会漏掉导致解码器不初始化）
        pos = 0
        while True:
            idx = data.find(b"\x00\x00\x00\x01", pos)
            if idx < 0:
                break
            if idx + 4 < len(data) and _type_of(data[idx + 4]) == nal_type:
                return idx
            pos = idx + 4
        # AVCC 长度前缀
        pos = 0
        while pos + 8 <= len(data):
            (size,) = struct.unpack(">I", data[pos:pos + 4])
            if size <= 0 or pos + 4 + size > len(data):
                break
            if _type_of(data[pos + 4]) == nal_type:
                return pos
            pos += 4 + size
        return None

    def _frame_to_qimage(self, frame, raw: bool = False) -> QImage | None:
        """av.VideoFrame → QImage（单次拷贝：av plane → Python bytes）

        在 worker 线程完成 BGRA 转换与等比缩放（QImage 操作线程安全），
        GUI 线程只 setPixmap——避免高帧率下缩放占满 GUI 线程导致
        鼠标事件排队（点击响应变慢）。

        QImage 不拥有 buffer，bytes(plane) 的引用挂在 img 上保活，
        避免第二次全量 copy（1080p BGRA ~8MB/帧）。
        """
        try:
            # Qt 无 YUV420P 直显格式，转 BGRA（Qt 原生字节序）；
            # 同时等比缩放到显示目标（libswscale 一次完成，worker 线程执行，
            # 避免高帧率下 GUI 线程做缩放导致鼠标事件排队）
            tw, th = (0, 0) if raw else (self._disp_w, self._disp_h)
            # 等比铺满（可缩可放）：全屏时显示目标大于设备分辨率，
            # 若只在缩小时缩放，画面会停在原始尺寸居中留白（全屏失效）。
            # 期望尺寸与 MirrorPanel._on_frame 的失配校验完全一致。
            kwargs = {}
            if tw > 0 and th > 0:
                scale = min(tw / frame.width, th / frame.height)
                w2 = max(1, int(frame.width * scale))
                h2 = max(1, int(frame.height * scale))
                if (w2, h2) != (frame.width, frame.height):
                    kwargs = dict(width=w2, height=h2)
            try:
                bgra = frame.reformat(format="bgra", **kwargs)
            except OSError:
                # 车机 HEVC 编码器输出的帧带非默认色彩空间标记
                # （实测 smpte170m/2/6），FFmpeg 7 swscale 无法自动
                # 推导该组合的转换（EINVAL -129）→ 显式指定源色彩空间
                # 重试。H.264 流无此问题（默认 bt709 组合自动转换成功）
                try:
                    bgra = frame.reformat(format="bgra", **kwargs,
                                          src_colorspace="smpte170m")
                except OSError:
                    bgra = frame.reformat(format="bgra", **kwargs,
                                          src_colorspace="bt709")
            plane = bgra.planes[0]
            stride = plane.line_size
            w, h = bgra.width, bgra.height
            buf = bytes(plane)
            img = QImage(buf, w, h, stride, QImage.Format_ARGB32)
            if img.isNull():
                return None
            # 引用挂到 img 属性上，防止 buf 被 GC 后 QImage 指向已释放内存
            img._buf_ref = buf
            return img
        except Exception as e:
            logger.warning(f"帧转换失败: {type(e).__name__}: {e}")
            return None

# ------------------------------------------------------------------ 控制通道
    def _ctrl_keepalive_worker(self, gen: int):
        """控制 socket 保活读线程：持续读空消息（v1.25 server 会回 device clipboard 等）
        不读会导致 server 端写阻塞 → 控制通道卡死

        超时语义：socket 在连接时已设 CTRL_IO_TIMEOUT（见 _do_connect），
        这里的 recv 每次超时都是**正常现象**（server 本就很少回包），
        超时后继续循环。退出只靠三个条件：会话已停（_running/代次失配）、
        EOF、或 socket 已被关闭（OSError）。
        """
        try:
            sock = self._ctrl_sock
            while self._running and self._generation == gen and sock is not None:
                try:
                    chunk = sock.recv(4096)
                except TimeoutError:
                    continue      # 无回包：正常，继续排空
                except OSError:
                    break         # socket 已关闭或真断
                if not chunk:
                    break         # 对端关闭
                # v1.25 设备→客户端消息（类型1剪贴板等）当前不处理，仅排空
        except Exception as e:
            # 控制 socket 保活线程退出（连接断开属正常路径，异常需留痕）
            logger.debug(f"控制通道保活线程退出: {e}")

    def _inject_touch_bytes(self, action: int, x: int, y: int,
                            pointer_id: int = -1, buttons: int = 1,
                            pressure: float = 1.0) -> bool:
        """发送 TYPE_INJECT_TOUCH_EVENT 控制消息（布局按协议区分！）

        官方 v1.25（24B payload）：无 buttons 字段——
          type(1)+action(1)+pointerId(8)+x(4)+y(4)+screenWidth(2)
          +screenHeight(2)+pressure(2)
        v2.0+（28B payload）：buttons(4) 加在末尾。

        **vendor 的 scrcpy-server-v1.25.jar 是 v2.x 代码构建的魔改版**
        （dex 字符串表含 Buttons/buttons 类，官方 v1.25 无此类；实测
        24B 消息导致控制流永久错位——server 报 "Unknown event type: -1"
        且后续所有触摸失效，28B 含 buttons 才正常注入）。因此 1.25
        也必须发 28B——**给该 jar 发 24B 会残留 1 字节 → 控制流错位
        → 后续所有触摸消息解析失败（表现为完全不响应）**。

        Android 16（SDK 36+）注释保留：注入语义已按 SDK 分支修正
        （pointerId 非负 + buttons=0 + UP 时 pressure=0），无需禁注入。

        screenWidth/screenHeight 是事件坐标系（主屏尺寸）。server 用
        position/videoSize 比例映射到注入坐标——max_size=0 时
        videoSize == 主屏尺寸，传设备实际分辨率即为 1:1 映射。
        """
        with self._sock_lock:
            sock = self._ctrl_sock
            if sock is None:
                return False
            try:
                # 坐标限幅（防越界）
                with self._res_lock:
                    w, h = self._dev_w, self._dev_h
                if w > 0:
                    x = max(0, min(x, w - 1))
                if h > 0:
                    y = max(0, min(y, h - 1))
                # 指针语义修正：pointerId=-1 在 scrcpy 协议中是"虚拟鼠标"
                # 指针（SVR pointerId==ID_MOUSE 分支走 MotionEvent 鼠标
                # 路径），buttons=1 是 AMOTION_EVENT_BUTTON_PRIMARY（鼠标
                # 主键）——组合成"触摸事件带鼠标按键状态"的矛盾消息。
                # Android 16 InputVerifier 校验 button state 与事件类型
                # 一致性，矛盾即 native panic（"conversion of button
                # state failed" → system_server SIGABRT 框架软重启）。
                # 官方 scrcpy 手指注入：非负 pointerId + buttons=0。
                # SDK>=36 用正确语义；老设备保留已验证组合不动
                if getattr(self, "_dev_sdk", 0) >= 36:
                    pointer_id = max(0, pointer_id)
                    buttons = 0
                    # v3.x server UP 语义：ACTION_UP 时 pressure=0
                    # （官方 scrcpy Controller.actionUp: reset pointerId、
                    # pressure=0），带压力的 UP 在 MotionEvent 构造上
                    # 异常 → server 端连接死亡（实测注入后 3s 断流）
                    if action == 1:  # ACTION_UP
                        pressure = 0.0
                # pressure 定点值必须在 SDK36 语义修正之后计算：
                # 若提前计算，UP 时 pressure=0 的调整不会反映到打包字节，
                # 带 0xFFFF 压力的 UP 消息会导致 v3.x server 连接死亡
                p = max(0, min(int(pressure * 0xFFFF), 0xFFFF))
                # 逐字段手动打包：单格式串 struct 会按 I/q 对齐补 padding，必须避免
                msg = b"".join([
                    struct.pack(">B", TYPE_INJECT_TOUCH_EVENT),
                    struct.pack(">B", action),
                    struct.pack(">q", pointer_id),
                    struct.pack(">i", x),
                    struct.pack(">i", y),
                    struct.pack(">H", w if w > 0 else 0),  # screenWidth（事件坐标系）
                    struct.pack(">H", h if h > 0 else 0),  # screenHeight
                    struct.pack(">H", p),                  # pressure（u16 定点）
                ])
                # 消息尾巴按协议严格区分（实测错配必致 server 端解析错位退出）：
                # - v1.25 vendor 魔改 jar：v2.x 代码但只读 28B（buttons 4B），
                #   发 32B 同样错位——车机已实测验证 28B
                # - v3.2 官方 server：v2.0 起触摸消息为 32B，buttons 之前
                #   还有 actionButton(4B)（鼠标 DOWN 的按键位，手指注入=0），
                #   只发 28B → 控制流每条错位 4B → server 解析垃圾后
                #   System.exit 主动退出（vivo 手机实测，注入后 3s 断流）
                if self._proto != "1.25":
                    msg += struct.pack(">i", 0)  # actionButton（手指注入=0）
                msg += struct.pack(">I", buttons)
                sock.sendall(msg)
                # 点击延迟测量打点（DOWN 时记录；UP 背靠背到达不影响）。
                # 注：任何 DOWN（tap/motion_start/swipe 首包）都会打点，
                # 测量语义="注入后首个视频帧到达"，非完整 tap 闭环；
                # _tap_ts 跨线程读写（GUI 写/worker 读）依赖 GIL 原子性，
                # 最坏丢一次测量，不影响功能
                if action == 0:
                    self._tap_ts = time.monotonic()
                return True
            except TimeoutError:
                # 2s 写不完几十字节 = 隧道已死（或对端不读）。危险的是
                # sendall 可能已经写出半条消息：控制流从此错位，后续所有
                # 消息都会被 server 解析成垃圾。因此这里必须废弃整个
                # 控制连接，让上层走重连，而不是继续往错位流里写。
                logger.warning("控制消息发送超时（%ss），废弃控制通道",
                               CTRL_IO_TIMEOUT)
                self._invalidate_ctrl_sock(sock)
                return False
            except (OSError, ValueError) as e:
                # 控制通道死了但视频可能还"假活"（adb 隧道单边死亡），
                # warning 级让用户能在日志里看到点击失败的真实原因
                logger.warning(f"控制消息发送失败: {e}")
                return False

    def _invalidate_ctrl_sock(self, sock) -> None:
        """丢弃已不可信的控制 socket（调用方持 _sock_lock）

        写超时意味着 sendall 可能已写出半条消息，字节流边界不可恢复，
        只能整条连接废弃。置 None 让后续注入立即返回 False。

        同时**关闭视频 socket**：控制通道是触摸注入的唯一通路，它废了
        但视频继续"正常播放"会误导用户（画面动、点击无反应）。关掉视频
        让 worker 走既有断流重连路径，一次性重建两条连接，恢复完整功能。
        """
        if self._ctrl_sock is sock:
            self._ctrl_sock = None
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass
        vsock = self._video_sock
        if vsock is not None:
            try:
                vsock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    # ------------------------------------------------------------------ 公共输入接口
    def send_tap(self, device: str | None, x: int, y: int) -> None:
        """点击：DOWN + UP 两个事件（AmotionEvent ACTION_DOWN=0/UP=1）"""
        x, y = int(x), int(y)
        if not self._running:
            return
        self._touch_inject(0, x, y)   # ACTION_DOWN
        self._touch_inject(1, x, y)   # ACTION_UP

    def send_motion_start(self, device: str | None, x: int, y: int) -> None:
        """拖动开始：ACTION_DOWN（GUI 按下时调用）"""
        if not self._running:
            return
        self._touch_inject(0, int(x), int(y))

    def send_motion_move(self, device: str | None, x: int, y: int) -> None:
        """拖动过程：ACTION_MOVE（GUI 拖动中实时调用）"""
        if not self._running:
            return
        self._touch_inject(2, int(x), int(y))

    def send_motion_stop(self, device: str | None, x: int, y: int) -> None:
        """拖动结束：ACTION_UP（GUI 松开时调用）"""
        if not self._running:
            return
        self._touch_inject(1, int(x), int(y))

    def send_swipe(self, device: str | None,
                   x1: int, y1: int, x2: int, y2: int, duration_ms: int = 300) -> None:
        """滑动：DOWN + 若干 MOVE + UP（按 duration 插值，16ms 步进 ≈ 60Hz 触摸率）"""
        if not self._running:
            return
        duration_ms = max(0, min(int(duration_ms), 10000))
        steps = max(2, duration_ms // 16 + 1)
        delay = duration_ms / steps / 1000.0
        x1, y1, x2, y2 = int(x1), int(y1), int(x2), int(y2)
        # 后台执行 MOVE 序列，避免 sleep 阻塞 GUI；登记进 _threads 使
        # stop 时可 join，防 stop 后仍向已关 socket 发送整个滑动序列
        t = threading.Thread(
            target=self._swipe_worker,
            args=(x1, y1, x2, y2, steps, delay),
            daemon=True, name="ScrcpySwipe",
        )
        self._register_thread(t)
        t.start()

    def _swipe_worker(self, x1, y1, x2, y2, steps, delay):
        try:
            self._touch_inject(0, x1, y1)  # ACTION_DOWN
            for i in range(1, steps):
                t = i / steps
                self._touch_inject(2, int(x1 + (x2 - x1) * t), int(y1 + (y2 - y1) * t))  # MOVE
                time.sleep(delay)
            self._touch_inject(1, x2, y2)  # ACTION_UP
        except Exception as e:
            logger.debug(f"swipe 中断: {e}")

    # ------------------------------------------------------------------ 清理
    def _teardown_sockets_locked(self):
        """关闭两个 socket（调用方持 _start_lock）"""
        with self._sock_lock:
            for attr in ("_ctrl_sock", "_video_sock"):
                sock = getattr(self, attr)
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass
                    setattr(self, attr, None)

    def _kill_server_proc(self, proc, port: int = 0):
        """杀 server 进程并清理 adb forward（port=0 时回退当前实例端口）"""
        terminate_and_wait(proc, timeout=2, kill_timeout=2)
        # 关闭 stderr 管道：drain 线程读到 EOF 退出后句柄不再靠 GC 回收
        # （反复启停会话会累积句柄）
        stderr = getattr(proc, "stderr", None)
        if stderr is not None:
            try:
                stderr.close()
            except Exception:
                pass
        # 清理 forward（显式传端口，避免误删新会话隧道）
        port = port or self._local_port
        if not port:
            return
        try:
            self._adb_cmd(["forward", "--remove", f"tcp:{port}"], timeout=5)
        except Exception:
            pass

    def _cleanup(self):
        with self._start_lock:
            proc, port = self._cleanup_locked_state()
        if proc is not None:
            self._kill_server_proc(proc, port)

    def _cleanup_locked_state(self):
        """锁内状态清理（调用方持 _start_lock）：teardown socket、摘除
        server 进程引用与端口，返回需要锁外终止的进程引用与端口元组。
        kill/adb 调用必须锁外执行（_start_lock 非 RLock，锁内同步 adb
        会与 stop() 阻塞互卡）"""
        self._teardown_sockets_locked()
        proc = self._server_proc
        self._server_proc = None
        port = self._local_port
        self._local_port = 0
        self._gen_ports.clear()
        return (proc, port)
