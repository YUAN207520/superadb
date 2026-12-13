"""CAN 服务抽象基类：ISO-TP 收发、线程模型、异步封装

设计目标：把与硬件厂商无关的逻辑集中在这里，各厂商只需实现少数
「钩子」就能获得完整的 CAN 诊断能力。

子类必须实现的钩子（最小集）：
- VENDOR                  类属性，如 "tosun" / "zlg"
- _load_driver()          加载 SDK/DLL（幂等，失败抛 RuntimeError）
- _enumerate_devices()    枚举硬件，返回 List[CanDevice]
- _open_hardware(...)     连接硬件并启动接收
- _close_hardware()       断开硬件（但绝不卸载驱动，见下方说明）
- _finalize_driver()      进程退出时释放驱动（默认空实现）
- _transmit_locked(...)   发一帧原始 CAN 帧（调用方已持 _write_lock）
- _drain_rx()             取走本轮收到的帧，返回 [(channel, payload, is_fd)]

可选覆写：
- _available_channels()   型号自带通道数（默认 0 = 未知）
- probe_channels_sync()   探测通道可用性（默认按通道数返回全 True）

**重要约定：驱动常驻，运行期绝不卸载**
TOSUN 的 TSMaster 是 Delphi VCL 实现，finalize + FreeLibrary 后 VCL 残留的
窗口类/消息回调/定时器指针仍会被主线程消息泵触发，跳到已卸载代码段执行 ->
DEP 违规（0xc0000005 且 ExceptionInformation[0]=8）或 0xc000041d，进程
静默闪退且无 Python 日志。因此 _close_hardware() 只做 disconnect，
真正的驱动释放只在 shutdown() -> _finalize_driver() 里做一次。
ZLG 侧同理（Rust 扩展 + 动态 LoadLibrary），运行期卸载收益为零、风险不为零。

线程模型：
- _poll_thread（daemon）：循环调 _drain_rx()，取到帧交给 _on_raw_frame()
  做 ISO-TP 重组；无帧时 sleep 5ms
- xxx_async：每次操作起一个 daemon 线程，结果通过信号回传 UI 主线程
- send()：调用线程同步执行（底层 transmit 只是入队，耗时极短）
"""

import logging
import threading
import time
from typing import ClassVar

from PySide6.QtCore import QObject, Signal

from .can_models import (
    ISOTP_MAX_LEN,
    ISOTP_STMIN_DEFAULT,
    ISOTP_TIMEOUT,
    MAX_FC_WAIT,
    CanDevice,
    IsoTpConfig,
    _fd_len_code,
)

logger = logging.getLogger("超级ADB.BaseCanService")

# 无帧时的轮询间隔
POLL_IDLE_SLEEP = 0.005
# Poll 线程 join 超时
POLL_JOIN_TIMEOUT = 1.5


class BaseCanService(QObject):
    """CAN 服务基类：厂商无关的 ISO-TP / 线程 / 异步框架"""

    # ---- 信号（与 SerialService 对齐，DiagTestService 依赖）----
    rx_bytes = Signal(bytes)        # 完整应用层消息（已剥离 ISO-TP 头）
    connected = Signal(str)         # 连接成功（描述）
    disconnected = Signal()
    error = Signal(str)
    # 异步操作（连接/断开/探测）：UI 主线程不阻塞
    connect_finished = Signal(bool, str)      # (成功, 失败原因)
    channels_probed = Signal(list)            # List[bool]
    devices_enumerated = Signal(list)         # List[CanDevice]
    disconnect_finished = Signal()
    bus_frame = Signal(list)      # 总线监视：[(can_id, data, is_tx), ...] 一批帧

    VENDOR: ClassVar[str] = "base"
    MAX_FC_WAIT = MAX_FC_WAIT
    # 探测上限，防止无限循环
    MAX_PROBE_CHANNELS = 16

    def __init__(self, parent=None):
        super().__init__(parent)
        # _lock 只保护「短小的状态读写」（is_open / 配置快照 / 引用替换）。
        # 绝不能把 SDK 调用放进来：底层 connect 在驱动层可能阻塞数秒，
        # 而 UI 线程每刷新按钮都要调 is_open()，持锁阻塞会直接冻结界面。
        self._lock = threading.Lock()
        # 连接生命周期锁：open/close 互斥（可重入，close 会在 open 失败
        # 路径里被回调）。驱动调用只允许在持有此锁时执行。
        self._lifecycle_lock = threading.RLock()
        self._write_lock = threading.Lock()
        # ISO-TP 会话锁：一次应用层请求的 FF+CF 序列必须独占总线发送权。
        # 只靠 _write_lock（单帧粒度）不够——两个并发 send() 会交错成
        # 「A 的 FF、B 的 FF、A 的 CF、B 的 CF」，ECU 侧两条重组同时被
        # 打断，都收不完整；且 _fc_event/_fc_block_size/_fc_overflow 是
        # 共享状态，会被对方清掉（表现为偶发"长请求无响应"）。
        # 注意不能用 _write_lock 承担此职责：_send_isotp 等 CTS 期间若持
        # 写锁，轮询线程回送流控帧的路径会被阻塞，双方互等死锁。
        self._isotp_lock = threading.Lock()
        # _busy 的检查-置位必须原子：两个并发调用都读到 False 会同时
        # 执行 open 与 close，驱动收到并发 connect/disconnect 后状态
        # 错乱（表现为"已连接却收不到响应"）。独立小锁，不与 _lock 混用。
        self._busy_lock = threading.Lock()

        self._open = False
        self._poll_thread: threading.Thread | None = None
        # close() join 超时后仍卡在驱动内的残留轮询线程。open() 的补关闭
        # 路径必须确认它已退出，否则两个线程并发操作同一驱动句柄
        # （ZLG/TOSUN 上表现为 access violation 崩溃）。
        self._stuck_poll_thread: threading.Thread | None = None
        # 轮询停止标志：每次 open 换一个新 Event（见 open 内注释）。
        # 这里保存的是「当前会话」的 Event，供发送线程判断链路是否在关闭。
        self._poll_stop = threading.Event()
        # 轮询代次：close 时 join 超时残留的旧线程醒来后凭代次判断自己已过期，
        # 必须退出。否则它会把新会话 clear 掉的新 Event 当成「继续运行」，
        # 与新轮询线程并发 _drain_rx，破坏 ISO-TP 重组状态。
        self._poll_gen = 0
        self._shutdown_done = False
        # 上次 close 因轮询线程卡死而跳过了 _close_hardware：驱动层仍认为
        # 硬件处于连接状态，下次 open 前必须补一次关闭，否则重复 connect
        self._hw_dirty = False
        self._bytes_demand = 0
        self.last_error = ""
        self._busy = False        # 异步操作互斥标记（读写须持 _busy_lock）
        self.bus_monitor = False  # 总线监视开关：为 True 时每帧都 emit bus_frame
        # 异步工作线程登记表：shutdown 释放驱动前必须等它们退出。
        # 这些线程在 _load_driver/_enumerate_devices 里直接调 DLL，
        # 若 _finalize_driver 先卸载了库，线程跳到已卸载代码段执行
        # → access violation（实测：进程退出时偶发崩溃，栈落在
        # list_devices）。daemon 属性保证极端情况下不阻塞进程退出。
        self._worker_threads: list[threading.Thread] = []
        self._worker_lock = threading.Lock()

        self._hw_channel = 0
        self._device: CanDevice | None = None
        self._baudrate = 500
        self._config = IsoTpConfig()

        # ISO-TP 接收状态（仅 _poll_thread 内读写）
        self._multi_buf = bytearray()
        self._multi_expect = 0
        self._multi_next_sn = 1
        self._multi_deadline = 0.0

        # ISO-TP 发送流控（跨线程：_poll_thread 写，发送线程读）
        self._fc_event = threading.Event()
        self._fc_block_size = 0     # 0 = ECU 未限制块大小
        self._fc_stmin = 0.0        # 秒
        self._fc_overflow = False   # ECU 回 OVFLW / WAIT 超限：本次发送必须中止
        self._fc_wait_count = 0     # 连续 WAIT 计数（收到 CTS 时清零）

    # ================= 子类必须实现 =================

    def _load_driver(self) -> None:
        """加载驱动/SDK（幂等）。失败抛 RuntimeError"""
        raise NotImplementedError

    def _enumerate_devices(self) -> list[CanDevice]:
        """枚举硬件设备"""
        raise NotImplementedError

    def _open_hardware(self, device: CanDevice, hw_channel: int,
                       baudrate_kbps: int, config: IsoTpConfig) -> None:
        """连接硬件。失败抛 RuntimeError"""
        raise NotImplementedError

    def _close_hardware(self) -> None:
        """断开硬件，但绝不卸载驱动（见模块 docstring）"""
        raise NotImplementedError

    def _finalize_driver(self) -> None:
        """进程退出时释放驱动。默认空实现（驱动常驻策略）"""
        return

    def _transmit_locked(self, can_id: int, frame: bytes) -> bool:
        """发一帧原始 CAN 帧。调用方已持 _write_lock

        返回是否成功。失败时应通过 _fail() 广播原因。
        """
        raise NotImplementedError

    def _drain_rx(self) -> list[tuple[int, bytes, bool]]:
        """取走本轮收到的所有帧，返回 [(can_id, payload, is_tx)]

        payload 是该帧的原始数据字节（真实长度由驱动决定）。
        is_tx 区分「本机发出的回显帧」与「总线收到的帧」——部分驱动
        会把自发帧也放进 FIFO，必须靠它过滤，否则流控帧会被误判。
        """
        raise NotImplementedError

    # ================= 可选覆写 =================

    def _available_channels(self, device: CanDevice) -> int:
        """该设备可用 CAN 通道数。0 表示未知（走探测流程）"""
        return 0

    def probe_channels_sync(self, device: CanDevice, max_channel: int = 8,
                            baudrate: int | None = None) -> list[bool]:
        """探测通道可用性，返回长度 = max_channel 的布尔列表

        默认实现：按型号自带通道数返回（不触碰硬件）。适用于通道数已知
        的厂商（如 ZLG）。需要真实试探的厂商（如 TOSUN 的 FlexRay 排查）
        应覆写本方法。
        """
        n = self._available_channels(device)
        if n <= 0:
            return [False] * max_channel
        return [i < n for i in range(max_channel)]

    # ================= 通用工具 =================

    def _fail(self, msg: str):
        """记录并广播错误（last_error 供无信号订阅方/测试读取）"""
        self.last_error = msg
        self.error.emit(msg)

    def _emit(self, payload: bytes):
        """交付完整应用层消息（无订阅方时不发射，省开销）"""
        if self._has_demand():
            self.rx_bytes.emit(payload)

    def _parse_hex(self, text) -> bytes | None:
        """'10 03' / '1003' / '0x10 0x03' -> bytes；非法返回 None"""
        if text is None:
            return None
        s = str(text).strip()
        if not s:
            return b""
        s = s.replace("0x", "").replace("0X", "")
        s = s.replace(" ", "").replace(",", "").replace("\t", "")
        s = s.replace("\r", "").replace("\n", "")
        if len(s) % 2 != 0:
            return None
        try:
            return bytes.fromhex(s)
        except ValueError:
            return None

    def _thread_name(self, kind: str) -> str:
        return f"{self.VENDOR}Can{kind}"

    # ================= 状态查询 =================

    def is_open(self) -> bool:
        with self._lock:
            return self._open

    def response_id(self) -> int:
        """当前响应 ID（UI 总线监视过滤用，公共接口替代私有 _config 访问）"""
        with self._lock:
            return self._config.res_id

    def is_busy(self) -> bool:
        with self._busy_lock:
            return self._busy

    def description(self) -> str:
        """连接描述。取值走 _lock：open() 在 _lock 内写这几个字段，
        无锁读取可能看到「新设备 + 旧通道号」的撕裂组合"""
        with self._lock:
            dev = self._device
            if dev is None:
                return ""
            hw_channel = self._hw_channel
            baudrate = self._baudrate
        return f"{dev.name} CAN{hw_channel + 1} @{baudrate}kbps"

    # ---- rx_bytes 需求引用计数（对齐 SerialService 语义）----

    def request_raw_bytes(self):
        with self._lock:
            self._bytes_demand += 1

    def release_raw_bytes(self):
        with self._lock:
            if self._bytes_demand > 0:
                self._bytes_demand -= 1

    def _has_demand(self) -> bool:
        with self._lock:
            return self._bytes_demand > 0

    # ================= 设备枚举 =================

    def list_devices(self) -> list[CanDevice]:
        """枚举在线硬件

        持生命周期锁：内部会初始化 SDK，与 open/probe 并发会撞车。
        可能阻塞数秒（SDK 初始化 + 枚举），UI 线程请用
        list_devices_async()。
        """
        with self._lifecycle_lock:
            try:
                self._load_driver()
            except Exception as e:
                self._fail(str(e))
                return []
            try:
                return self._enumerate_devices()
            except Exception as e:
                logger.exception("枚举 CAN 设备失败")
                self._fail(f"枚举 CAN 设备失败: {e}")
                return []

    def list_devices_async(self) -> None:
        """后台枚举硬件，结果通过 devices_enumerated(list) 通知

        与 list_devices() 的区别只是线程：枚举要初始化 SDK，首次调用
        可能耗时数秒，在 UI 线程同步调用会卡住界面。

        不占用 _busy 标记：枚举是只读操作，与连接/探测可以并发排队
        （真正互斥由 list_devices 内部的 _lifecycle_lock 保证）。
        用独立 _busy 会让「打开弹窗即枚举」把连接按钮误置灰。
        """
        def _work():
            try:
                self.devices_enumerated.emit(self.list_devices())
            except Exception as e:
                logger.exception("异步枚举设备异常")
                self._fail(f"枚举设备异常: {e}")
                self.devices_enumerated.emit([])

        self._start_worker(_work, "Enumerate")

    # ================= 通道探测 =================

    def probe_can_channels(self, device: CanDevice,
                           max_channel: int = 8,
                           baudrate: int | None = None) -> list[bool]:
        """探测设备哪些硬件通道可用作 CAN

        持生命周期锁：探测内部会调 connect/disconnect，与正式连接并发
        会在 SDK 上撞车。connect 本身可能阻塞（驱动层等待），必须在
        工作线程调用。
        """
        with self._lifecycle_lock:
            with self._lock:
                if self._open:
                    # 已连接时探测会 disconnect 掉正在用的会话
                    self._fail("CAN 已连接，请先断开再探测通道")
                    return [False] * max_channel
            try:
                self._load_driver()
            except Exception as e:
                self._fail(str(e))
                return [False] * max_channel

            if baudrate:
                self._baudrate = int(baudrate)
            try:
                return self.probe_channels_sync(device, max_channel, baudrate)
            except Exception as e:
                logger.exception("探测 CAN 通道异常")
                self._fail(f"探测 CAN 通道异常: {e}")
                return [False] * max_channel

    # ================= 连接管理 =================

    def open(self, device: CanDevice, hw_channel: int = 0,
             baudrate: int = 500, config: IsoTpConfig | None = None,
             app_channel: int = 0) -> bool:
        """连接硬件。返回是否成功（失败时 emit error）

        用生命周期锁而非 _lock：内部驱动调用都可能长时间阻塞，
        持 _lock 会让并发的 is_open()（UI 线程）一起卡住。
        """
        with self._lifecycle_lock:
            with self._lock:
                already = self._open
                hw_dirty = self._hw_dirty
                stuck = self._stuck_poll_thread
            if already:
                self._fail("CAN 已连接，请先断开")
                return False
            if hw_dirty:
                # 上次 close 没能真正关闭硬件（轮询线程卡死）。此时直接
                # connect 会让驱动拿到一个"已连接"的句柄并失败，所以先
                # 补一次关闭。补关闭失败不阻断后续，交给 connect 报错。
                #
                # 关键前提：必须确认那个卡死的线程真的退出了。close() 特意
                # 跳过关闭就是为了避免与它并发操作驱动——若这里在它仍卡于
                # _drain_rx 内部时断开硬件，等于把 close() 规避的竞态原样
                # 制造出来（ZLG/TOSUN 上表现为 access violation）。
                if stuck is not None and stuck.is_alive():
                    stuck.join(timeout=POLL_JOIN_TIMEOUT)
                    if stuck.is_alive():
                        logger.warning(
                            "上次卡死的 CAN 轮询线程仍未退出，本次不补关闭"
                            "硬件（避免并发访问驱动），驱动侧可能仍认为已连接")
                        self._fail("上次的 CAN 接收线程尚未退出，请稍后重试")
                        return False
                logger.info("检测到上次未完成的硬件关闭，先补一次关闭")
                try:
                    self._close_hardware()
                    with self._lock:
                        self._hw_dirty = False
                        self._stuck_poll_thread = None
                except Exception:
                    logger.exception("补关闭上次残留的硬件连接失败")
            try:
                self._load_driver()
            except Exception as e:
                self._fail(str(e))
                return False

            with self._lock:
                self._device = device
                self._hw_channel = hw_channel
                self._baudrate = baudrate
                self._config = config or IsoTpConfig()

            try:
                self._open_hardware(device, hw_channel, baudrate,
                                    self._config)
            except Exception as e:
                logger.exception("连接 CAN 设备异常")
                self._fail(f"连接 CAN 设备异常: {e}")
                try:
                    self._close_hardware()
                except Exception:
                    # 清理失败不能掩盖上面的原始错误（那才是用户要看的）
                    logger.exception("连接失败后的硬件清理异常")
                # 回滚已写入的会话参数，否则下次连接会带着本次的
                # 残留设备/配置（UI 显示的也是错的）
                with self._lock:
                    self._device = None
                    self._hw_channel = 0
                    self._baudrate = 500
                    self._config = IsoTpConfig()
                return False

            self._reset_isotp_state()
            # 每次 open 换新的停止 Event 并递增代次：close() 的 join 超时后
            # 可能残留旧 poll 线程卡在驱动里。若沿用同一个 Event 并 clear()，
            # 旧线程醒来看到「未停止」就会恢复轮询，与新线程并发操作同一
            # 硬件句柄，重组结果错乱甚至崩溃。旧线程持有的是它自己的 Event
            # （始终保持 set）与旧代次，醒来后必定退出。
            with self._lock:
                self._poll_gen += 1
                gen = self._poll_gen
                self._poll_stop = threading.Event()
                poll_stop = self._poll_stop
            # 先置 _open 再起线程：poll 线程启动即检查停止标志，
            # 反过来会让它在 _open 仍为 False 时白跑一轮
            with self._lock:
                self._open = True
            # 轮询线程同样要登记：_drain_rx 直接调 DLL，shutdown 释放
            # 驱动前必须等它退出，否则跳进已卸载代码段（access violation）
            self._poll_thread = self._start_worker(
                lambda: self._poll_loop(gen, poll_stop), "Poll")

        use_fd = self._config.use_fd
        self.connected.emit(
            f"{device.name} CAN{hw_channel + 1} @{baudrate}kbps"
            + (" (CAN FD)" if use_fd else ""))
        return True

    def close(self):
        """断开连接并释放硬件（驱动保持常驻）

        用生命周期锁串行化：close 内的 join + disconnect 都可能耗时，
        而 UI 线程的 is_open() 只取 _lock，不会因此卡住。
        """
        with self._lifecycle_lock:
            with self._lock:
                was_open = self._open
                self._open = False
                # 代次自增 + 换新 Event：让本次会话的旧线程无论卡多久，
                # 醒来后都因 gen 失配而退出（详见 _poll_loop docstring）
                self._poll_gen += 1
                self._poll_stop.set()
                self._poll_stop = threading.Event()
                self._poll_stop.set()      # 新 Event 也置 set，防止未 open 时被误判为运行中
                thread = self._poll_thread
                self._poll_thread = None

            if thread is not None and thread.is_alive():
                thread.join(timeout=POLL_JOIN_TIMEOUT)
                if thread.is_alive():
                    # 轮询线程仍卡在 SDK 的 _drain_rx 里（驱动层无超时）。
                    # 此时立刻 disconnect 会让两个线程并发操作同一硬件句柄，
                    # 在部分驱动上表现为崩溃或句柄泄漏。宁可让线程成为
                    # 泄漏的 daemon（进程退出时由 OS 回收），也不破坏驱动状态。
                    # 记下"硬件尚未真正关闭"：下次 open 前必须先补上，
                    # 否则驱动层仍是已连接状态，重复 connect 会失败。
                    logger.warning(
                        "CAN 轮询线程未在 %.1fs 内退出（可能卡在驱动 "
                        "接收调用中），跳过本次硬件关闭以避免并发访问",
                        POLL_JOIN_TIMEOUT)
                    with self._lock:
                        self._hw_dirty = True
                        # 记下卡死的线程：open() 补关闭前必须确认它已退出，
                        # 否则会与它并发访问同一驱动句柄
                        self._stuck_poll_thread = thread
                    if was_open:
                        self.disconnected.emit()
                    return
            try:
                self._close_hardware()
            except Exception:
                logger.exception("断开 CAN 硬件异常")
            with self._lock:
                self._hw_dirty = False
            if was_open:
                self.disconnected.emit()

    def shutdown(self):
        """程序退出时调用：断开连接 + 释放驱动

        驱动释放只在这里发生一次（见模块 docstring 的常驻约定）。
        幂等：重复调用只生效第一次。退出流程在某些路径上会同时被
        closeEvent 与 aboutToQuit 触发，没有这层保护会重复 finalize
        驱动（ZLG 侧 sys.exit 前再 FreeLibrary 有崩溃先例）。
        """
        with self._lifecycle_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True
        self.close()
        # 先等后台工作线程退出，再卸载驱动：线程可能在 DLL 内执行
        # （_load_driver / _enumerate_devices），释放库后跳转即崩溃
        self._join_workers()
        # _join_workers 有超时：仍有线程活着说明它卡在驱动内部，
        # 此时卸载库等于把线程的返回地址变成野指针（实测退出崩溃就
        # 是这条路径）。跳过 finalize，让 OS 在进程退出时回收 DLL
        # ——代价只是库常驻到进程结束，比崩溃好
        with self._worker_lock:
            alive = [w.name for w in self._worker_threads if w.is_alive()]
        if alive:
            logger.warning(
                "CAN 后台线程仍在驱动内执行 %s，跳过驱动卸载"
                "（由操作系统在进程退出时回收）", alive)
            return
        with self._lifecycle_lock:
            try:
                self._finalize_driver()
            except Exception:
                logger.exception("释放 CAN 驱动失败")

    def _start_worker(self, target, name: str) -> threading.Thread:
        """启动一个受跟踪的后台工作线程

        与裸 threading.Thread(...).start() 的区别：线程登记到
        _worker_threads，shutdown() 释放驱动前会 join 它们。
        否则「线程正在 DLL 内执行时驱动被卸载」→ access violation。
        已结束的线程在登记时顺带清理，避免长期运行时列表无限增长。
        """
        t = threading.Thread(target=target, daemon=True,
                             name=self._thread_name(name))
        with self._worker_lock:
            self._worker_threads = [w for w in self._worker_threads
                                    if w.is_alive()]
            self._worker_threads.append(t)
        t.start()
        return t

    def _join_workers(self, timeout: float = 3.0):
        """等待后台工作线程结束（释放驱动前必须调用）"""
        with self._worker_lock:
            workers = list(self._worker_threads)
        deadline = time.monotonic() + timeout
        for t in workers:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            t.join(remaining)

    # ================= 异步封装（UI 主线程只调这些）=================

    def _try_acquire_busy(self) -> bool:
        """原子地「检查空闲并占用」；已被占用时返回 False。

        三个异步入口（connect / probe / disconnect）共享此互斥，
        避免 TOCTOU：分两步读-写会让两个调用同时通过检查。
        """
        with self._busy_lock:
            if self._busy:
                return False
            self._busy = True
            return True

    def _release_busy(self):
        with self._busy_lock:
            self._busy = False

    def open_async(self, device: CanDevice, hw_channel: int = 0,
                   baudrate: int = 500,
                   config: IsoTpConfig | None = None) -> None:
        """后台线程连接硬件，结果通过 connect_finished(bool, str) 通知

        connect 在驱动层等待时可能长时间阻塞（实测映射到 FlexRay 通道
        或设备异常时会卡住），绝不能在 UI 线程直接调用。
        """
        if not self._try_acquire_busy():
            self.connect_finished.emit(False, "上一次操作尚未完成")
            return

        def _work():
            try:
                ok = self.open(device, hw_channel=hw_channel,
                               baudrate=baudrate, config=config)
                reason = "" if ok else (self.last_error or "连接失败")
                self.connect_finished.emit(ok, reason)
            except Exception as e:
                logger.exception("异步连接异常")
                self.connect_finished.emit(False, f"连接异常: {e}")
            finally:
                self._release_busy()

        self._start_worker(_work, "Connect")

    def probe_channels_async(self, device: CanDevice,
                             max_channel: int = 8,
                             baudrate: int | None = None) -> None:
        """后台探测可用 CAN 通道，结果通过 channels_probed(list) 通知"""
        if not self._try_acquire_busy():
            self.channels_probed.emit([])
            return

        def _work():
            try:
                result = self.probe_can_channels(device, max_channel, baudrate)
                self.channels_probed.emit(result)
            except Exception as e:
                logger.exception("异步探测异常")
                self._fail(f"探测异常: {e}")
                self.channels_probed.emit([])
            finally:
                self._release_busy()

        self._start_worker(_work, "Probe")

    def close_async(self) -> None:
        """后台断开，结果通过 disconnect_finished() 通知

        与 open_async / probe_channels_async 共享 _busy 互斥：若正在连接
        或探测，此时再断开会在驱动上产生并发 initialize/finalize，
        导致"已连接却收不到响应"的隐性故障。
        """
        if not self._try_acquire_busy():
            self.disconnect_finished.emit()
            return

        def _work():
            try:
                self.close()
            except Exception as e:
                logger.exception("异步断开异常")
                self._fail(f"断开异常: {e}")
            finally:
                self._release_busy()
                self.disconnect_finished.emit()

        self._start_worker(_work, "Disconnect")

    # ================= 发送 =================

    def send(self, text, hex_mode: bool = True,
             append_newline: bool = False) -> bool:
        """发送一条 UDS 应用层消息（自动切成 ISO-TP 帧）

        调用线程同步执行：底层 transmit 只是入队，耗时极短。
        """
        if not self.is_open():
            self._fail("CAN 未连接，请先连接设备")
            return False

        payload = self._parse_hex(text) if hex_mode else str(text).encode("utf-8")
        if payload is None:
            self._fail(f"请求 HEX 格式非法: {text!r}")
            return False
        if not payload:
            self._fail("请求内容为空")
            return False
        if len(payload) > ISOTP_MAX_LEN:
            self._fail(f"请求过长 ({len(payload)} > {ISOTP_MAX_LEN})")
            return False

        try:
            return self._send_isotp(payload)
        except Exception as e:
            logger.exception("CAN 发送异常")
            self._fail(f"CAN 发送异常: {e}")
            return False

    def _wait_flow_control(self, timeout: float) -> bool:
        """等 ECU 流控帧，链路关闭时可提前返回

        直接 _fc_event.wait(timeout) 会白等满 ISOTP_TIMEOUT：用户点「断开」
        或测试被中止时，驱动已停轮询、流控帧永远不会再来，发送线程却要
        再空转 1 秒，界面表现为「点停止后迟钝」。分段等待 poll_stop。
        """
        end = time.monotonic() + timeout
        while True:
            if self._poll_stop.is_set():
                return False
            remain = end - time.monotonic()
            if remain <= 0:
                return False
            if self._fc_event.wait(timeout=min(remain, 0.05)):
                return True

    def _send_isotp(self, payload: bytes) -> bool:
        """按 ISO-TP 把应用层负载切成帧发出

        多帧发送必须等 ECU 的流控帧（CTS）：盲目连发 CF 会让 ECU 的
        接收缓冲溢出并丢弃后续帧，表现为长请求永远无响应。
        流控帧由 _poll_loop 收到后写入 _fc_event（见 _parse_flow_control）。

        锁纪律（三层）：
        - _isotp_lock：独占整个请求（FF→CF→FC 协调），防并发 send 交错
          成畸形序列、防共享流控状态被对方改写。**不含**底层写驱动。
        - _write_lock：单帧粒度，保证一帧的字节不与其他帧交错。
        - 等 CTS 期间**不持任何锁**：轮询线程要在此时回送流控帧，
          持锁会让收发双方互等死锁。
        """
        with self._isotp_lock:
            return self._send_isotp_locked(payload)

    def _send_isotp_locked(self, payload: bytes) -> bool:
        """_send_isotp 的实现体，调用方已持 _isotp_lock"""
        cfg = self._config
        # 是否多帧取决于「单帧能装多少」（SF 长度只占低 4 位，上限 15），
        # 与多帧分片大小（max_payload）无关
        multi = len(payload) > cfg.max_single_frame
        # 只有多帧才需要协调流控，此时清残留信号后才发首帧
        if multi:
            self._fc_event.clear()
            self._fc_block_size = 0
            self._fc_stmin = 0.0
            self._fc_overflow = False
            self._fc_wait_count = 0

        if not multi:
            # 单帧 SF。PCI 低 4 位能直接表达 1~7 字节；更大长度用
            # Escape 形式（首字节 0x00，第二字节才是 SF_DL），
            # FD 下可承载 8~62 字节。若把 0x0A 这类首字节直接写出，
            # ECU 会读成「长度 10 但帧里只有 9 字节」的畸形帧。
            n = len(payload)
            if n <= 7:
                frame = bytes([n]) + payload
            else:
                frame = bytes([0x00, n]) + payload
            return self._transmit(cfg.req_id, frame)

        # 首帧 FF：经典 CAN 载荷 6 字节，FD 可用到 62 字节
        total = len(payload)
        ff_payload = 62 if cfg.use_fd else 6
        frame = (bytes([0x10 | (total >> 8), total & 0xFF])
                 + payload[:ff_payload])
        if not self._transmit(cfg.req_id, frame):
            return False

        # 等 ECU 的首个 CTS 再发 CF：ECU 收到 FF 后要准备缓冲，
        # 立刻连发 CF 会被丢弃。部分 ECU/网关不回流控帧，此时靠
        # ISOTP_TIMEOUT 超时后降级为直接发送（兼容这类实现）。
        if not self._wait_flow_control(ISOTP_TIMEOUT):
            if self._poll_stop.is_set():
                # 链路已关：不是「ECU 不回流控」，不该降级强发
                self._fail("CAN 已断开，长请求发送中止")
                return False
            logger.warning(
                "未收到 ECU 流控帧，%.1fs 后按无流控继续发送",
                ISOTP_TIMEOUT)
        elif self._fc_overflow:
            # ECU 明确回 OVFLW 或持续 WAIT：不能继续发 CF，
            # 否则会把废帧刷上总线并可能干扰其他 ECU 的诊断
            self._fail("ECU 拒绝接收（流控溢出/持续等待），长请求发送中止")
            return False
        self._fc_event.clear()

        # 连续帧 CF：FD 载荷 63 字节（+1 字节 PCI = 64，正好是合法 DLC 上限），
        # 经典 CAN 载荷 7 字节（+1 = 8）
        cf_payload = 63 if cfg.use_fd else 7
        offset = ff_payload
        sn = 1
        sent_in_block = 0
        while offset < total:
            # BlockSize > 0 时每发满一个块要等新的 CTS，0 表示无需再等
            if (self._fc_block_size > 0
                    and sent_in_block >= self._fc_block_size):
                if not self._wait_flow_control(ISOTP_TIMEOUT):
                    if self._poll_stop.is_set():
                        self._fail("CAN 已断开，长请求发送中止")
                    else:
                        self._fail("等待 ECU 流控帧超时，长请求发送中止")
                    return False
                if self._fc_overflow:
                    self._fail("ECU 拒绝接收（流控溢出/持续等待），长请求发送中止")
                    return False
                self._fc_event.clear()
                sent_in_block = 0
            chunk = payload[offset:offset + cf_payload]
            frame = bytes([0x20 | (sn & 0x0F)]) + chunk
            if not self._transmit(cfg.req_id, frame):
                return False
            offset += len(chunk)
            sn += 1
            sent_in_block += 1
            # STmin 由 ECU 在流控帧里指定，未收到前用保守默认值
            stmin = self._fc_stmin or ISOTP_STMIN_DEFAULT
            if stmin > 0:
                self._sleep_precise(stmin)
        return True

    @staticmethod
    def _sleep_precise(seconds: float):
        """精确到微秒级的等待（用于 ISO-TP 的 STmin）

        Windows 上 time.sleep 的最小实际间隔约 15.6ms（系统时钟粒度），
        而 ECU 常指定 0xF1~0xF9（100~900 微秒）的 STmin。用 sleep 会让
        每条 CF 多等十几毫秒，一次 100 字节的长请求白等 0.2 秒以上。
        STmin 是「最小」间隔，超时不影响正确性但明显拖慢，因此短间隔
        用忙等保证精度；超过 5ms 的部分仍交给 sleep（此时忙等不划算）。
        发送不是高频操作，短时间忙等对 CPU 影响可忽略。
        """
        if seconds > 0.005:
            time.sleep(seconds - 0.003)
            seconds = 0.003
        deadline = time.perf_counter() + seconds
        while time.perf_counter() < deadline:
            pass

    def _transmit(self, can_id: int, frame: bytes) -> bool:
        """发出一个原始 CAN 帧

        加锁在这里而不是调用方：诊断发送线程与轮询线程（回送流控帧）
        都会调用本方法，驱动的发送队列非线程安全，必须逐帧串行。
        锁粒度只覆盖单帧，等待 ECU 流控的间隙不持锁（否则与轮询线程互等）。

        CAN FD 的长度补齐放在这里：FD 只接受 0~8、12、16、20、24、32、48、64
        这几种载荷长度，而 ISO-TP 切出来的帧长度是任意的（例如 CF 尾部短帧、
        SF 装 9~15 字节时帧长 10~16）。不补齐会被硬件拒发或发出畸形帧。
        这里按 pad_byte 向上取到最近的合法长度；≤8 字节不补齐（天然合法）。
        """
        cfg = self._config
        # 超长帧必须在这里拦下：_fd_len_code 对 >64 返回 (64, 15)，
        # n_bytes(64) 不大于 len(frame)(65)，下面的补齐分支不会执行，
        # 最终把 65 字节原样交给驱动——TOSUN 侧按 FFDLC=64 只取前 64 字节
        # （尾部数据静默丢失），ZLG 侧被 python-can 的 check 拦下报错。
        # 两种表现都不好排查，统一在入口拒绝。
        limit = 64 if cfg.use_fd else 8
        if len(frame) > limit:
            self._fail(
                f"CAN 帧超长（{len(frame)} > {limit} 字节），已拒绝发送")
            return False
        if cfg.use_fd and len(frame) > 8:
            n_bytes, _ = _fd_len_code(len(frame))
            if n_bytes > len(frame):
                frame = frame + bytes([cfg.pad_byte]) * (n_bytes - len(frame))
        with self._write_lock:
            return self._transmit_locked(can_id, frame)

    # ================= 接收 =================

    def _poll_loop(self, gen: int, poll_stop: threading.Event):
        """后台轮询接收，做 ISO-TP 重组（厂商无关外壳）

        总线监视按「轮」批量交付：FD 网络每秒上千帧，逐帧 emit 会让
        UI 线程的 Qt 事件队列严重积压（每帧一次排队 + 一次 HTML 追加）。
        攒够一批再发一次，UI 侧一次渲染多条。

        gen/poll_stop 为本次会话专属：close 的 join 超时后残留的旧线程
        持有旧 gen 与始终保持 set 的旧 Event，退出条件必成立，不会与新
        会话的轮询线程并发操作硬件。
        """
        while not poll_stop.is_set() and self._poll_gen == gen:
            try:
                frames = self._drain_rx()
                monitor: list[tuple[int, bytes, bool]] = []
                for can_id, payload, is_tx in frames:
                    if self.bus_monitor and payload:
                        monitor.append((can_id, payload, is_tx))
                    self._on_raw_frame(can_id, payload, is_tx)
                if monitor:
                    self.bus_frame.emit(monitor)
                if not frames:
                    time.sleep(POLL_IDLE_SLEEP)
                self._check_multi_timeout()
            except Exception:
                if poll_stop.is_set() or self._poll_gen != gen:
                    break
                logger.exception("CAN 接收循环异常")
                # 异常可能发生在 _on_raw_frame 中途（多帧重组到一半），
                # 残留的 _multi_buf 会在恢复后被当成同一条响应的前缀拼接，
                # 产生「长度对得上但内容错位」的数据。这里主动复位。
                try:
                    self._reset_isotp_state()
                except Exception:
                    pass
                time.sleep(0.05)

    def _on_raw_frame(self, can_id: int, data: bytes, is_tx: bool = False):
        """处理单个 CAN 帧：ISO-TP 解帧后 emit rx_bytes

        总线监视不在这里做——_poll_loop 按轮批量收集后统一 emit，
        避免高频网络下逐帧发信号压垮 UI 队列。
        """
        cfg = self._config
        if not data:
            return

        # 只处理两个方向的诊断帧，其余一律丢弃：
        # - res_id：ECU 回给本测试仪的应用层响应（单帧/首帧/连续帧）
        # - req_id：ECU 回给本测试仪发送长请求时的流控帧（CTS/WAIT/OVFLW）。
        #   ISO 15765-2 中 FC 由接收方发给发送方，方向与数据帧相反：
        #   测试仪发 FF 到 req_id，ECU 的 FC 就回到 req_id。若只认 res_id，
        #   req_id != res_id（默认 0x725/0x7A5）时 FC 会被整条丢弃，
        #   _fc_event 永不置位 → 多帧发送只能靠 1s 超时降级强发，
        #   表现为「长请求偶发无响应」或 ECU 收不全。
        if is_tx or (can_id != cfg.res_id and can_id != cfg.req_id):
            return

        pci = data[0] >> 4
        if pci == 0x3:
            # 流控帧：多帧发送时 ECU 回给请求 ID 的 CTS，
            # 携带 BlockSize(低 4 位 = data[1]) 与 STmin(data[2])
            self._parse_flow_control(data)
            return
        if can_id != cfg.res_id:
            # 非 res_id 上的非流控帧：多半是 req_id 方向的总线噪声/回显，
            # 按数据帧解帧会污染重组状态（SN 跳变会丢弃在途多帧）。
            # FC 已在上面处理，这里直接忽略。
            return
        if pci == 0x0:
            # 单帧：低 4 位是长度。CAN FD 的 8~15 字节用 Escape 形式：
            # 低 4 位为 0 且帧内还有后续字节时，第二字节才是 SF_DL。
            # 若不区分，0x00 起始的合法长单帧会被 length==0 整条丢掉，
            # 表现为「ECU 明明回了但界面显示超时无响应」。
            length = data[0] & 0x0F
            if length == 0:
                if len(data) < 2:
                    return
                length = data[1]
                payload = data[2:2 + length]
                if len(payload) < length:
                    # 声明长度超过实收：残缺帧，交付出去只会误导匹配
                    return
            else:
                payload = data[1:1 + length]
            if payload:
                self._reset_isotp_state()
                self._emit(payload)
        elif pci == 0x1:
            # 首帧：12 位总长度
            if len(data) < 2:
                return
            total = ((data[0] & 0x0F) << 8) | data[1]
            if total <= 0 or total > ISOTP_MAX_LEN:
                return
            # 按声明长度截断：FF 帧常被填充到固定帧长（经典 CAN 8 字节 /
            # FD 合法 DLC），data[2:] 可能远超 total。ISO 15765-2 规定接收
            # 方忽略超出声明长度的字节，不截断会让 _finish_multi 因
            # got > expect 把有效响应整条丢弃。
            self._multi_buf = bytearray(data[2:2 + total])
            self._multi_expect = total
            self._multi_next_sn = 1
            self._multi_deadline = time.monotonic() + ISOTP_TIMEOUT
            # 主动发流控帧（CTS，块大小 0 = 不限，STmin 0）
            self._send_flow_control()
            if len(self._multi_buf) >= total:
                self._finish_multi()
        elif pci == 0x2:
            # 连续帧
            if not self._multi_expect:
                return
            sn = data[0] & 0x0F
            if sn != (self._multi_next_sn & 0x0F):
                # 序号跳变说明中间丢帧，继续拼接会得到"长度对得上但内容错位"
                # 的数据，比直接丢弃更危险。must 丢弃整条重组。
                logger.warning(
                    "ISO-TP 连续帧序号跳变: 期望 %d 实际 %d，丢弃本次多帧",
                    self._multi_next_sn & 0x0F, sn)
                self._reset_isotp_state()
                return
            self._multi_buf += data[1:]
            self._multi_next_sn = sn + 1
            self._multi_deadline = time.monotonic() + ISOTP_TIMEOUT
            if len(self._multi_buf) >= self._multi_expect:
                self._finish_multi()
        else:
            # PCI 0x4~0xF 是 ISO-TP 未定义的帧类型。若此时正在重组多帧，
            # 说明响应流已混乱（ECU 复位/线束干扰），继续等待只会白等到
            # 超时；立即复位让上层尽快拿到「无响应」而不是延迟判定。
            if self._multi_expect:
                logger.warning(
                    "ISO-TP 收到未知 PCI 0x%X，丢弃正在重组的多帧响应", pci)
                self._reset_isotp_state()

    def _parse_flow_control(self, data: bytes):
        """解析 ECU 回的流控帧（CTS/WAIT/OVFLW）

        首字节高 4 位 0x3，低 4 位是流控状态：
        0 = ContinueToSend（继续发），1 = Wait（暂停），2 = Overflow（溢出）
        BlockSize 与 STmin 只在 CTS 时有意义。
        """
        flow_status = data[0] & 0x0F
        if flow_status == 0x0:
            if len(data) < 3:
                # 短 FC 帧：BlockSize/STmin 缺失时只能按「不限块、零间隔」处理，
                # 否则会带着上一次的旧值继续发
                logger.debug("ISO-TP CTS 帧过短（%d 字节），按默认参数继续",
                             len(data))
                self._fc_block_size = 0
                self._fc_stmin = 0.0
                self._fc_event.set()
                return
            self._fc_block_size = data[1]
            raw_stmin = data[2]
            # STmin 编码：0x00-0x7F = 毫秒；0xF1-0xF9 = 100~900 微秒
            if raw_stmin <= 0x7F:
                self._fc_stmin = raw_stmin / 1000.0
            elif 0xF1 <= raw_stmin <= 0xF9:
                self._fc_stmin = (raw_stmin - 0xF0) / 10000.0
            else:
                # 0x80-0xF0 及 0xFA-0xFF 是保留值：ISO 15765-2 规定接收方
                # 应视为 0x7F（最长毫秒值），取 0 会让发送快于 ECU 承受能力
                self._fc_stmin = 0x7F / 1000.0
            self._fc_overflow = False
            self._fc_wait_count = 0      # 收到 CTS：WAIT 连续计数归零
            self._fc_event.set()
        elif flow_status == 0x1:
            # Wait：ECU 还没准备好。必须记录次数，否则 ECU 持续回 WAIT 时
            # 发送方会一直等到 ISOTP_TIMEOUT 才降级为「无流控发送」，
            # 反而在 ECU 明确说「别发」的时候强发
            self._fc_wait_count += 1
            logger.debug("ISO-TP 收到 WAIT 流控帧（第 %d 次）",
                         self._fc_wait_count)
            if self._fc_wait_count >= self.MAX_FC_WAIT:
                self._fc_overflow = True
                self._fc_event.set()
        elif flow_status == 0x2:
            # Overflow：ECU 缓冲溢出，本次多帧发送已无法继续。
            # 必须让发送方明确中止，而不是当作正常 CTS 继续连发
            logger.warning("ISO-TP 收到 Overflow 流控帧，ECU 缓冲溢出")
            self._fc_overflow = True
            self._fc_block_size = 0
            self._fc_event.set()

    def _send_flow_control(self):
        """收到首帧后回一个流控帧（CTS，块大小 0 = 不限，STmin 0）

        加锁由 _transmit 内部负责，此处不再套锁（会重入死锁）。
        """
        self._transmit(self._config.req_id, bytes([0x30, 0x00, 0x00]))

    def _finish_multi(self):
        """多帧拼接完成：交付前按首帧声明长度截断

        为什么截断而不是要求「实收 == 声明」：经典 CAN 的 DLC 无法表达
        真实字节数，最后一帧 CF 通常被填充到 8 字节（TOSUN 自己发送时
        就强制填满 8 字节，见 tosun_can_service._transmit_locked），
        因此实收字节数几乎总是大于声明长度。ISO 15765-2 明确规定接收方
        忽略超出声明长度的字节。若按「不等就丢」处理，大量有效长响应
        会被整条丢弃。

        防错位由连续帧序号校验负责（见 _on_raw_frame 的 SN 跳变分支），
        不依赖长度相等：帧丢失/错位会在 SN 上暴露，长度校验挡不住。
        """
        got = len(self._multi_buf)
        expect = self._multi_expect
        payload = bytes(self._multi_buf[:expect])
        self._reset_isotp_state()
        if got < expect:
            # 不足声明长度：必然是丢帧，继续交付会把残缺数据当有效响应
            logger.warning(
                "ISO-TP 多帧长度不足：声明 %d 实际 %d，丢弃本次响应",
                expect, got)
            self._fail(
                f"ISO-TP 多帧长度不足（声明 {expect} 字节，实收 {got} 字节），"
                "已丢弃该响应")
            return
        if got > expect:
            logger.debug(
                "ISO-TP 多帧尾部填充 %d 字节已忽略（声明 %d 实收 %d）",
                got - expect, expect, got)
        if payload:
            self._emit(payload)

    def _check_multi_timeout(self):
        if self._multi_expect and time.monotonic() > self._multi_deadline:
            logger.warning("ISO-TP 多帧重组超时，丢弃 %d 字节",
                           len(self._multi_buf))
            self._reset_isotp_state()

    def _reset_isotp_state(self):
        self._multi_buf = bytearray()
        self._multi_expect = 0
        self._multi_next_sn = 1
        self._multi_deadline = 0.0
