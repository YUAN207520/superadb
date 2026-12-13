"""
诊断测试执行引擎
工作线程按序执行 DiagCase 列表：发送请求帧 → 等待/匹配响应 → 判定 OK/FAIL。

线程模型：
- _run_worker：主执行线程（逐用例）
- _keepalive_thread：会话保持（3E 80 周期发送），执行期间后台并行
- 响应捕获走 rx_bytes 直通通道 + DirectConnection：槽在 reader 线程即时执行，
  绕开主线程事件队列，主线程渲染繁忙也不会让 UDS 响应排队变慢。
- UDP 消息用 IsoTpAssembler 解帧后匹配（支持单帧/首帧+连续帧/裸 hex 透传）。
"""

import logging
import threading
import time
import warnings

from PySide6.QtCore import QObject, Qt, Signal

from ..models.diag_case import (
    MODE_INTERVAL,
    MODE_PERIODIC,
    DiagCase,
    hex_to_bytes,
    is_placeholder_hex,
)
from .isotp import IsoTpAssembler
from .mcu_serial_protocol import McuFrameAssembler, build_frame
from .seedkey_provider import SeedKeyProvider
from .serial_service import SerialService
from .uds_matcher import (
    abort_reason,
    describe_negative,
    is_response_pending,
    match_response_parsed,
    parse_expect_branches,
    prefix_match,
)

logger = logging.getLogger("超级ADB.DiagTestService")

# 单条用例最多容忍多少次 0x78 responsePending 延长等待。
# 正常 ECU 每次请求回 1~3 次；超过这个数说明 ECU 卡死或总线异常，
# 继续无上限延长会让整批执行卡在这一条用例上。
MAX_RESPONSE_PENDING = 10

# 应用层协议模式
PROTO_UDS = "uds"   # 标准 UDS（串口走 ISO-TP 解帧，CAN 由驱动解帧）
PROTO_MCU = "mcu"   # MCU 私有串口协议 [LEN][DATA][XOR]（UartAssist 工程模式同款）
PROTOCOLS = (PROTO_UDS, PROTO_MCU)

# MCU 私有协议响应里结果码的固定下标（实测 FF SS FF FF [00] DATA…）
MCU_RESULT_INDEX = 4


class DiagTestService(QObject):
    """诊断用例序列执行引擎"""

    case_started = Signal(str)                 # 用例 id
    case_finished = Signal(str, bool, str)     # (id, ok, rx_text)
    progress = Signal(int, int)                # (已完成, 总数)
    finished = Signal()                        # 全部完成（含停止/中断）
    stopped = Signal()                         # 手动停止
    error = Signal(str)

    KEEPALIVE_DEFAULT_PERIOD = 2.0

    def __init__(self, serial_service: SerialService, parent=None):
        super().__init__(parent)
        self._svc = serial_service
        self._running = False
        self._stop_flag = threading.Event()
        self._thread: threading.Thread | None = None
        self._keepalive_thread: threading.Thread | None = None
        self._state_lock = threading.Lock()
        # 响应捕获：rx_bytes 回调写入 _rx_chunks，_run_worker 轮询消费
        self._rx_chunks: list[bytes] = []
        self._rx_event = threading.Event()
        self._rx_lock = threading.Lock()
        self._bound = False   # rx_bytes 是否已绑定到本引擎
        # 绑定状态锁：_bind/_unbind 可能被主线程（shutdown）与工作线程
        # （_run_worker 的 finally）并发调用。若无锁，两线程都能通过
        # `if not self._bound` 检查并各自 release_raw_bytes() 一次，把
        # SerialService 的订阅计数多减，导致 HEX 显示/后续诊断收不到
        # rx_bytes（表现为「HEX 不刷新、诊断无响应」且逐次恶化）。
        # 与 _state_lock 分开：绑定流程内部会 disconnect 信号，可能触发
        # Qt 回调，持 _state_lock 会与 is_running() 等热路径互锁。
        self._bind_lock = threading.Lock()
        self._assembler = IsoTpAssembler()   # 每条用例 reset 一次
        # MCU 私有协议解帧器（协议模式为 mcu 时用，替代 _assembler）
        self._mcu_assembler = McuFrameAssembler()
        self._protocol = PROTO_UDS
        # 0x27 链式安全访问：请求种子后自动算 key 并发送
        self._seedkey: SeedKeyProvider | None = None   # 由 UI 注入
        self._auto_security = False   # 是否启用自动 seed-key 链式执行
        # 记录最近一次 27 0N 的 seed，供紧随其后的 27 0(N+1) 使用
        self._last_seed: bytes | None = None
        self._last_seed_level: int | None = None

    # ---- 生命周期 ----

    def is_running(self) -> bool:
        with self._state_lock:
            return self._running

    def set_transport(self, transport) -> None:
        """运行期更换底层传输（厂商切换时用）

        为什么需要：CAN 诊断支持同星与周立功两个厂商，用户在设置里
        切换厂商后，diag_panel 会拿到另一个服务实例。执行引擎若继续
        引用旧实例，请求会发到已经 disconnect 的旧驱动上，表现为
        「切换厂商后全部无响应」。

        绑定策略与现有设计一致：信号只在 run() 时绑定（_bind_signals），
        这里只做「解绑旧的 + 换引用」。若当前已绑定（例如上一次执行过），
        立刻给新链路补绑，保证切换后第一次执行就通。

        必须先在未运行状态调用：执行中换链路会让在途用例把 A 厂商的
        响应匹配到 B 厂商的请求上，产生难以复现的错配。
        """
        if self.is_running():
            raise RuntimeError("诊断执行中不能切换传输链路，请先停止")
        # 绑定状态迁移必须整体在 _bind_lock 内：先读 was_bound 再解绑
        # 之间存在窗口，期间并发的 _bind 会让 was_bound 与实际状态不符，
        # 导致新链路没有补绑（切换后全部无响应）
        with self._bind_lock:
            was_bound = self._bound
            self._unbind_locked()
            self._svc = transport
            if was_bound:
                self._bind_locked()

    def _bind_signals(self):
        """订阅串口字节直通通道（线程安全，幂等）

        用 DirectConnection：槽在 SerialService 的 reader 线程内同步执行，
        不进主线程事件队列。槽内只做「追加缓冲 + 置事件」两件事，极轻量，
        不会拖慢 reader 循环，也避免了主线程繁忙导致的响应延迟。

        整个流程持 _bind_lock：与 _unbind_signals 互斥，保证
        request/release_raw_bytes 严格成对（详见 __init__ 内注释）。
        """
        with self._bind_lock:
            self._bind_locked()

    def _unbind_signals(self):
        """释放 rx_bytes 订阅（线程安全，幂等）"""
        with self._bind_lock:
            self._unbind_locked()

    def _bind_locked(self):
        """_bind_signals 的实现体；调用方必须已持有 _bind_lock"""
        if self._bound:
            return
        # 防重复连接的 disconnect-then-connect。
        # PySide6 的 SignalInstance 无 receivers() 可查，且未连接时
        # disconnect 只打 RuntimeWarning 不抛异常 → 用 warnings 上下文
        # 抑制这条无害告警
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            try:
                self._svc.rx_bytes.disconnect(self._on_raw_bytes)
            except (TypeError, RuntimeError):
                pass
        self._svc.rx_bytes.connect(self._on_raw_bytes, Qt.DirectConnection)
        self._svc.request_raw_bytes()   # 声明需要字节流（无订阅方时服务端不发射）
        self._bound = True

    def _unbind_locked(self):
        """_unbind_signals 的实现体；调用方必须已持有 _bind_lock"""
        if not self._bound:
            return
        # 先清标志再 release：即使 disconnect 抛异常，也不会重复 release
        self._bound = False
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            try:
                self._svc.rx_bytes.disconnect(self._on_raw_bytes)
            except (TypeError, RuntimeError):
                pass
        self._svc.release_raw_bytes()

    def _on_raw_bytes(self, data: bytes):
        """串口字节流回调（DirectConnection：在 reader 线程执行）

        这里必须保持极简：只入缓冲 + 唤醒，任何耗时操作都会拖慢串口读取。
        ISO-TP 解帧与匹配全部在 _run_worker 线程完成。
        """
        if not data:
            return
        with self._rx_lock:
            self._rx_chunks.append(data)
        self._rx_event.set()

    def set_security_provider(self, provider: SeedKeyProvider | None,
                             auto: bool = True):
        """注入 seed-key 提供者并启用/关闭自动链式安全访问

        auto=True 时，执行 `27 0N`（N 为奇数，请求种子）会自动提取响应中的
        seed 并计算 key，然后立即发送 `27 0(N+1)`（发送密钥）。
        """
        self._seedkey = provider
        self._auto_security = bool(auto)
        self._last_seed = None
        self._last_seed_level = None

    def _security_available(self) -> bool:
        return (self._auto_security and self._seedkey is not None
                and self._seedkey.is_loaded())

    # ---- 应用层协议 ----

    def set_protocol(self, protocol: str) -> None:
        """切换应用层协议（uds / mcu）。

        MCU 私有协议与 UDS 的差别：
        - 发送：应用层指令要封装 [LEN][DATA][XOR]，不是裸 HEX
        - 接收：每帧自带长度边界，不用 ISO-TP 分帧；同时要能跳过
          MCU 周期推送的文本状态日志
        执行中禁止切换，避免在途用例两端协议不一致。
        """
        if protocol not in PROTOCOLS:
            raise ValueError(f"未知协议: {protocol!r}")
        if self.is_running():
            raise RuntimeError("诊断执行中不能切换协议，请先停止")
        self._protocol = protocol

    def protocol(self) -> str:
        return self._protocol

    def _is_mcu_protocol(self) -> bool:
        return self._protocol == PROTO_MCU

    def _link_name(self) -> str:
        """传输链路名称（串口 / CAN），避免错误文案误导"""
        return "CAN " if hasattr(self._svc, "description") else "串口 "

    def _is_can_transport(self) -> bool:
        """当前传输是否为 CAN（CAN 的 rx_bytes 已是完整应用层消息）"""
        return hasattr(self._svc, "description")

    # ---- 执行入口 ----

    def run(self, cases: list[DiagCase]):
        """按序执行用例列表（主线程调用，工作线程执行）"""
        with self._state_lock:
            if self._running:
                self.error.emit("已有诊断测试在执行，请先停止")
                return
            self._running = True
            self._stop_flag.clear()

        self._bind_signals()
        self._thread = threading.Thread(
            target=self._run_worker, args=(list(cases),),
            daemon=True, name="DiagTestWorker")
        self._thread.start()

    def run_single(self, case: DiagCase):
        """执行单个用例"""
        self.run([case])

    def stop(self):
        # 检查与置位必须同临界区：run() 在锁内清 _stop_flag 并置 _running，
        # 若 set() 在锁外执行，迟到的 stop 可能夹在"看到 _running=True"
        # 与 set() 之间，被新一轮 run() 的状态重置覆盖后仍然置位，
        # 把刚开始的新一轮误停
        with self._state_lock:
            if not self._running:
                return
            self._stop_flag.set()

    # ---- 主执行循环 ----

    def _run_worker(self, cases: list[DiagCase]):
        keepalive: DiagCase | None = None
        try:
            if not self._svc.is_open():
                self.error.emit(
                    f"{self._link_name()}未连接，请先完成连接")
                return

            # 找出周期用例（会话保持）作为后台保活
            periodic = [c for c in cases if c.send_mode == MODE_PERIODIC]
            run_once = [c for c in cases if c.send_mode != MODE_PERIODIC]
            if periodic:
                keepalive = periodic[0]
                if is_placeholder_hex(keepalive.request):
                    self.error.emit(
                        f"保活用例「{keepalive.name}」含占位符，已跳过")
                else:
                    self._start_keepalive(keepalive)

            total = len(run_once)
            for i, case in enumerate(run_once):
                if self._stop_flag.is_set():
                    self.stopped.emit()
                    return
                self.case_started.emit(case.id)
                try:
                    ok, rx_text = self._execute_case(case)
                except Exception as e:
                    # 单个用例的意外异常不得中断整批：否则该用例收不到
                    # case_finished、剩余用例全部不执行，而 finished 照常
                    # 发出——界面上看似"测试正常结束"，报告却被静默截断，
                    # 未执行的用例会被误认为无需关注（诊断场景风险高）。
                    # 记为 FAIL 继续下一条，异常结果对用户仍然可见。
                    logger.exception(f"诊断用例「{case.name}」执行异常")
                    ok, rx_text = False, f"(用例执行异常) {e}"
                self.case_finished.emit(case.id, ok, rx_text)
                # progress 语义 = 已完成用例数
                self.progress.emit(i + 1, total)
        except Exception as e:
            logger.exception("诊断测试执行异常")
            self.error.emit(f"诊断测试异常: {e}")
        finally:
            if keepalive is not None:
                # 显式置位停止标志：正常跑完路径 stop() 未被调用，
                # 否则保活线程 join 必超时且继续周期发送（泄漏+串扰）
                self._stop_flag.set()
                self._stop_keepalive()
            self._unbind_signals()
            with self._state_lock:
                self._running = False
                self._thread = None
            self.finished.emit()

    def _execute_case(self, case: DiagCase) -> tuple:
        """执行单个用例：发送 → 等响应 → 前缀匹配。返回 (ok, rx_text)。
        MODE_INTERVAL：按 send_interval 间隔重复发送请求，直到匹配/超时"""
        # 占位符用例无法直接发送：标记为 FAIL，由 UI 引导用户填值
        if is_placeholder_hex(case.request):
            # 27 0(N+1) 送 key 的用例：若刚拿到 seed 且已加载密钥，自动填充并发送
            auto = self._try_auto_key_send(case)
            if auto is not None:
                return auto
            return False, "请求含占位符(XX/YY)，请编辑用例填入实际值"

        # 发前预校验：给出比 send() 更精确的失败原因，且不向总线发出任何无效帧
        if hex_to_bytes(case.request) is None:
            return False, "请求 HEX 格式非法"
        fc = None
        if case.flow_control and not self._is_mcu_protocol():
            fc = hex_to_bytes(case.flow_control)
            if fc is None:
                # 填了流控帧却非法：静默当「没填」会让多帧响应永远收不全，
                # 最终误报成超时无响应，掩盖配置错误
                return False, f"流控帧 HEX 格式非法: {case.flow_control!r}"

        # 清空接收缓冲，只匹配本次响应
        with self._rx_lock:
            self._rx_chunks.clear()
        self._rx_event.clear()
        self._assembler.reset()   # 丢弃上一条响应的解帧残留
        self._mcu_assembler.reset()

        # 首帧发送失败必须立即 FAIL：继续等只会空等满 timeout，
        # 并把原因误报成「超时无响应」，掩盖真实故障（未连接/HEX 非法/SDK 未加载）
        if not self._send_case_request(case.request):
            return False, f"发送失败：{self._link_name()}未就绪或请求非法"

        deadline = time.monotonic() + case.timeout
        got_fc = False
        rx_all = bytearray()
        negative_msg = ""          # 记录最后一次负响应的说明（用于 FAIL 原因）
        pending_count = 0          # 已收到的 0x78 responsePending 次数
        # 间隔发送：上次发送后经过 send_interval 秒仍未匹配则重发
        interval = case.send_interval if case.send_mode == MODE_INTERVAL \
            and case.send_interval > 0 else None
        next_send_at = time.monotonic() + interval if interval else None
        expect_empty = not case.expect   # 无期望响应：只发不判
        # 期望分支与请求 SID 在循环外解析一次：同一条用例可能收到十几条
        # 消息（多帧/0x78/总线周期报文），每帧重新做正则切分与字符串
        # 拆分是纯重复劳动
        exp_branches = None if expect_empty else parse_expect_branches(case.expect)
        req_sid = self._request_sid(case.request)
        # 无期望响应的单次用例不需要等超时：发出去就算完成。
        # 之前每条都空等满 timeout（默认 2s），跑几百条用例时纯浪费。
        # 间隔发送模式仍需进入循环重发，不能提前返回。
        if expect_empty and next_send_at is None:
            return True, ""

        while time.monotonic() < deadline:
            if self._stop_flag.is_set():
                # 手动停止不算用例 FAIL：ok=True 且 rx_text 带 [ABORT] 前缀，
                # 与注释"手动停止不算 FAIL"语义一致
                return True, "[ABORT] 已手动停止 " + self._hex_str(rx_all)
            if not self._svc.is_open():
                # 链路断开后总线上已无法收发，继续执行只会让剩余用例
                # 逐条报"已断开"，且每条都要空等满 timeout。置位停止标志
                # 让外层循环立即收尾，异常原因通过 error 信号明确告知。
                self._stop_flag.set()
                self.error.emit(f"{self._link_name()}已断开，本次执行已中止")
                return False, f"{self._link_name()}已断开"

            # 间隔重发必须先于等待判断：总线上若有周期报文（如 0x618），
            # _rx_event 会被持续置位，wait() 一直返回 True，
            # 若把重发放在 wait() 超时分支里会导致永不重发。
            if next_send_at is not None and time.monotonic() >= next_send_at:
                if not self._send_case_request(case.request):
                    return False, (f"发送失败：{self._link_name()}"
                                   "未就绪或请求非法")
                next_send_at = time.monotonic() + interval

            # 等新数据（100ms 粒度，及时响应 stop）
            if not self._rx_event.wait(timeout=0.1):
                continue
            # 先 clear 再 swap（同一锁内）：解锁后 clear 会把窗口期新到
            # 的事件误清，该数据被搁置到下一帧/超时，响应漏判 FAIL
            with self._rx_lock:
                self._rx_event.clear()
                chunks = self._rx_chunks
                self._rx_chunks = []
            for chunk in chunks:
                rx_all += chunk
                # 多帧场景：收到首帧后需补发流控帧（30 00 32）才能收到后续帧。
                # 仅串口需要：CAN 侧由 BaseCanService._on_raw_frame 收到首帧时
                # 自动回 CTS，这里再发会把 "30 00 32" 当应用层消息打包成
                # 单帧请求（03 30 00 32）送上总线——那是服务 0x03，非法，
                # 会诱发 ECU 回 NRC 并干扰其他 ECU 的诊断。
                if (fc is not None and not got_fc and len(chunk) > 0
                        and not self._is_can_transport()):
                    got_fc = True
                    # 流控帧发不出去 => ECU 不会发后续 CF，多帧响应必然残缺。
                    # 与其空等超时误报「无响应」，不如立即给出准确原因
                    if not self._svc.send(case.flow_control, hex_mode=True,
                                          append_newline=False):
                        return False, (f"流控帧发送失败："
                                       f"{self._link_name()}异常")
                if expect_empty:
                    continue
                # CAN 侧 _emit 交给我们的已经是剥离 ISO-TP 头后的完整应用层
                # 消息，再喂给 IsoTpAssembler 会按串口语义二次解帧：
                # 上一条 7F xx 78 会把 assembler 锁进 RAW 模式且不消费缓冲，
                # 下一条正响应就被粘成 "7F xx 78 50 03" 而永远匹配不上。
                # 串口才是按字节流分包的，只有它需要 assembler。
                if self._is_can_transport():
                    msgs = [chunk]
                elif self._is_mcu_protocol():
                    # MCU 私有协议：字节流里混着文本日志，用专用解帧器
                    msgs = self._mcu_assembler.feed(chunk)
                else:
                    msgs = self._assembler.feed(chunk)
                for msg in msgs:
                    if self._is_mcu_protocol():
                        ok, why = self._match_mcu(msg, exp_branches)
                    else:
                        ok, why = match_response_parsed(msg, exp_branches)
                    if ok:
                        # 27 0N 请求种子成功：记录 seed 供后续 27 0(N+1) 用
                        # （UDS 专属概念，MCU 私有协议没有安全访问服务）
                        if not self._is_mcu_protocol():
                            sub = self._security_pair(case.request)
                            if sub is not None and sub % 2 == 1:
                                self._capture_seed(msg, sub)
                        return True, self._hex_str(msg)
                    if why == "mcu_error":
                        # MCU 私有协议的结果码在固定偏移 MCU_RESULT_INDEX，
                        # 没有 0x78 挂起机制，非 0 即最终失败，直接判 FAIL。
                        # 带上结果码数值，便于对照 MCU 侧的错误定义排查
                        code = (f"0x{msg[MCU_RESULT_INDEX]:02X}"
                                if len(msg) > MCU_RESULT_INDEX else "?")
                        return False, (f"MCU 返回失败结果码 {code} | "
                                       f"{self._hex_str(msg)}")
                    if why == "negative":
                        # 负响应第 2 字节是被拒绝请求的 SID：与当前请求不符时
                        # 说明这是上一条用例的迟到响应（上一轮提前返回后 ECU
                        # 才回），拿它判定当前用例会张冠李戴——最坏情况是把
                        # 别条用例的 0x36 当成自己的而误中止。直接忽略。
                        if req_sid is not None and msg[1] != req_sid:
                            continue
                        # 0x36/0x37/0x33：ECU 已进入不允许继续的状态。
                        # 必须立刻中止，绝不能等超时或按间隔重发——安全访问
                        # 锁定期间反复送 key 会把锁定时间滚雪球式延长。
                        abort = abort_reason(msg)
                        if abort:
                            return False, (
                                f"{describe_negative(msg)} | {abort}"
                                f" | {self._hex_str(rx_all)}")
                        # 0x78 responsePending 表示 ECU 已收到请求、正在处理，
                        # 稍后才给最终响应。ISO 14229 要求主端延长等待而不是
                        # 判失败——0x10 会话切换、0x31 例程控制、0x2E 写入等
                        # 长耗时服务普遍先回 0x78。此时重置等待窗口继续等。
                        if is_response_pending(msg):
                            pending_count += 1
                            if pending_count <= MAX_RESPONSE_PENDING:
                                deadline = (time.monotonic()
                                            + case.timeout)
                                # 间隔重发必须一并推后：ECU 明确说「还在算」，
                                # 此时按原节奏再发一遍只会让它重复执行例程
                                # （0x31 例程控制尤其危险），也会刷出更多 0x78
                                if interval:
                                    next_send_at = time.monotonic() + interval
                                negative_msg = ""
                                continue
                            negative_msg = (
                                f"响应挂起次数超限（0x78 已收 {pending_count} 次）")
                            # 用 break 只能跳出内层 for，外层 while 会继续空等
                            # 到 deadline 才返回；直接终止等待循环
                            deadline = 0.0
                            break
                        # 记录负响应但不立即 FAIL：设备可能先回 0x7F 再回正响应，
                        # 继续等到超时才最终判定（保持原有的宽容语义）
                        negative_msg = describe_negative(msg)

        # 超时
        if expect_empty:
            # 无期望响应的用例：发出即算过
            return True, self._hex_str(rx_all)
        if negative_msg:
            return False, f"{negative_msg} | {self._hex_str(rx_all)}"
        return False, (self._hex_str(rx_all) or "(超时无响应)")

    @staticmethod
    def _hex_str(data: bytes) -> str:
        return " ".join(f"{b:02X}" for b in data)

    @staticmethod
    def _match_mcu(msg: bytes,
                   branches: list[tuple[list[int | None], bool]] | None
                   ) -> tuple[bool, str]:
        """MCU 私有协议响应匹配

        实测响应布局（COM14 真实抓包）::

            FF 31 FF FF 00 54 31 4E 5F 49 43 ...   ← MCU 版本
            │  │  │  │  └─ 结果码（0x00 = 成功）
            │  │  └──┴──── 固定 FF 填充
            └──┴────────── 服务 + 子命令回显

        与 UDS 的关键差异（直接套用 UDS 匹配器会误判）：
        - 没有 7F 负响应语义
        - 结果码在**固定偏移 4**，不在末字节——带数据的响应（读版本/
          零件号）末字节是 ASCII 内容，按末字节判定会把成功当失败

        规则：
        1. 期望为空 → 收到数据即通过
        2. 前缀不命中 → mismatch，继续等后续帧
        3. 前缀命中：结果码位置 == 0x00 通过；非 0 报 mcu_error
        4. 响应过短（不足结果码位置）→ 按通过处理（部分指令无结果码）
        """
        if not branches:
            return True, "accept"
        for pattern, tail_wild in branches:
            if not prefix_match(msg, pattern, tail_wild):
                continue
            if len(msg) <= MCU_RESULT_INDEX:
                return True, "ok"
            if msg[MCU_RESULT_INDEX] == 0x00:
                return True, "ok"
            return False, "mcu_error"
        if all(len(msg) < len(p) for p, _ in branches):
            return False, "short"
        return False, "mismatch"

    def _send_case_request(self, request: str) -> bool:
        """按当前协议发送应用层请求。返回 False 表示发送失败。

        MCU 私有协议需要自己补 [LEN][DATA][XOR] 封装——直接写裸 HEX
        只会被 MCU 当作日志回显，永远等不到应答。
        """
        if not self._is_mcu_protocol():
            return self._svc.send(request, hex_mode=True, append_newline=False)
        raw = hex_to_bytes(request)
        if raw is None:
            return False
        return self._svc.send(build_frame(raw).hex(" "), hex_mode=True,
                              append_newline=False)

    # ---- 0x27 安全访问链式执行 ----

    @staticmethod
    def _security_pair(request: str) -> int | None:
        """识别 27 0N 请求，返回 N（sub-function）；非安全访问返回 None

        只看前两个 token：送 key 用例形如 `27 02 XX XX`，后两个是占位符。
        """
        tokens = request.replace(",", " ").split()
        if len(tokens) < 2:
            return None

        def _hex(tok: str) -> int:
            t = tok
            if t[:2] in ("0x", "0X"):
                t = t[2:]
            return int(t, 16)

        try:
            sid = _hex(tokens[0])
            sub = _hex(tokens[1])
        except ValueError:
            return None
        if sid != 0x27:
            return None
        return sub

    @staticmethod
    def _request_sid(request: str) -> int | None:
        """取请求首字节（服务 ID），非法返回 None"""
        tokens = request.replace(",", " ").split()
        if not tokens:
            return None
        t = tokens[0]
        if t[:2] in ("0x", "0X"):
            t = t[2:]
        try:
            v = int(t, 16)
        except ValueError:
            return None
        return v if 0 <= v <= 0xFF else None

    def _try_auto_key_send(self, case: DiagCase) -> tuple | None:
        """27 0(N+1) 送 key：用最近一次 seed 计算 key，替换占位符后发送

        返回 (ok, rx_text)；无法自动处理时返回 None 交给原有占位符失败路径。
        """
        # 0x27 安全访问是 UDS 概念，MCU 私有协议没有这个服务。
        # 不加这道判断，只要加载过 seedkey 且请求恰好是「27 02 XX XX」，
        # 就会把封装好的 27 02 ... 发给不认识的 MCU，白等一个超时。
        if self._is_mcu_protocol():
            return None
        if not self._security_available():
            return None
        sub = self._security_pair(case.request)
        if sub is None or sub % 2 != 0:
            return None      # 只有偶数子功能（送 key）能自动填充
        if self._last_seed is None or self._last_seed_level != sub - 1:
            return None      # 没有对应的 seed 请求在前，无法计算

        try:
            key = self._seedkey.compute(self._last_seed, sub - 1)
        except Exception as e:
            return False, f"seed-key 计算失败: {e}"
        if not key:
            return False, (f"密钥未命中：seed={self._hex_str(self._last_seed)} "
                           f"level={sub - 1}")

        # 用 "27 02 <key hex>" 覆盖占位符请求
        req_text = "27 %02X %s" % (sub, self._hex_str(key))
        patched = DiagCase(
            id=case.id, group=case.group, name=case.name,
            request=req_text, expect=case.expect,
            send_mode=case.send_mode, send_interval=case.send_interval,
            periodic_period=case.periodic_period,
            flow_control=case.flow_control, note=case.note,
            project=case.project, timeout=case.timeout)
        ok, rx = self._execute_case(patched)
        hint = f" [自动 key: {self._hex_str(key)}]"
        return ok, rx + hint

    def _capture_seed(self, msg: bytes, sent_sub: int):
        """从 67 0N 正响应中提取 seed（跳过 2 字节响应头）"""
        if len(msg) <= 2 or msg[0] != 0x67:
            return
        if msg[1] != sent_sub:
            return
        seed = bytes(msg[2:])
        if not seed or all(b == 0 for b in seed):
            # 全 0 seed = 已解锁，无需再送 key
            return
        self._last_seed = seed
        self._last_seed_level = sent_sub

    # ---- 会话保持（3E 80 周期发送） ----

    def _start_keepalive(self, case: DiagCase):
        period = max(0.1, case.periodic_period)

        def _loop():
            fail_streak = 0
            while (not self._stop_flag.is_set() and self._svc.is_open()):
                # 必须走 _send_case_request：MCU 模式下要补 [LEN][DATA][XOR]
                # 封装。直接发裸 HEX 的话 MCU 只当垃圾丢弃，保活形同虚设，
                # 会话到期后所有用例开始大面积误报超时。
                if self._send_case_request(case.request):
                    fail_streak = 0
                else:
                    # 保活连续发不出去说明链路已坏：继续空转只会在日志里
                    # 刷屏，用例判定也会因会话掉线而大面积误 FAIL
                    fail_streak += 1
                    if fail_streak >= 3:
                        self.error.emit(
                            f"会话保持发送连续失败 {fail_streak} 次，"
                            f"已停止保活")
                        return
                # 分段睡眠响应 stop
                end = time.monotonic() + period
                while time.monotonic() < end and not self._stop_flag.is_set():
                    time.sleep(0.1)

        self._keepalive_thread = threading.Thread(
            target=_loop, daemon=True, name="DiagKeepalive")
        self._keepalive_thread.start()

    def _stop_keepalive(self):
        t = self._keepalive_thread
        self._keepalive_thread = None
        # stop_flag 已在 stop() 置位或主循环退出前由调用方保证；
        # 这里等待线程自然退出（周期 sleep 0.1 粒度，最长一个周期）
        if t is not None and t.is_alive():
            t.join(timeout=3.0)

    def shutdown(self):
        """应用退出时清理"""
        self.stop()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)
        self._unbind_signals()
