"""
串口服务 - pyserial 封装
端口枚举、连接管理、后台接收线程、文本/HEX 发送、快捷指令序列执行
所有 Qt 信号均从工作线程 emit，经 queued connection 回 UI 线程
"""

import logging
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass

from PySide6.QtCore import QObject, Signal

try:
    import serial
    from serial.tools import list_ports
    HAS_PYSERIAL = True
except ImportError:
    serial = None
    list_ports = None
    HAS_PYSERIAL = False

logger = logging.getLogger("超级ADB.SerialService")

# 常用波特率档位
BAUD_RATES = ["9600", "19200", "38400", "57600", "115200",
              "230400", "460800", "921600"]
PARITY_OPTIONS = {"无": "N", "偶": "E", "奇": "O"}
STOPBIT_OPTIONS = {"1": 1, "1.5": 1.5, "2": 2}
DATABIT_OPTIONS = {"8": 8, "7": 7, "6": 6, "5": 5}
# 接收解码方式：auto=尝试 UTF-8 再 GBK，失败字节转 \xNN 转义
ENCODING_OPTIONS = ["auto", "utf-8", "gbk"]
# 发送换行符：设备对行结束符的要求差异极大（U-Boot/多数 AT 固件认 \r，
# Unix CLI 认 \n，部分协议要求 \r\n）。写死 \r 会让后两类设备"发了没反应"
NEWLINE_OPTIONS = {"无": "", "\\r (CR)": "\r", "\\n (LF)": "\n",
                   "\\r\\n (CRLF)": "\r\n"}
# 流控：部分 USB 转串口设备在高速率下必须开硬件流控，否则丢字节
FLOW_OPTIONS = {"无": "none", "RTS/CTS 硬件": "rtscts", "XON/XOFF 软件": "xonxoff"}
# 发送编码：国产设备/ECU 常按 GBK 解析命令，发中文用 UTF-8 会乱码
SEND_ENCODING_OPTIONS = ["utf-8", "gbk"]


@dataclass(frozen=True)
class SerialConfig:
    """串口连接参数（open() 的唯一入参）。

    此前 open() 有 10 个位置/关键字参数，三个调用方各自从配置 dict 手工
    解包，字段名拼写错误只能到运行时才暴露。集中为一个不可变对象后：
    默认值只有一处定义、可整体传递、可比较、可日志化。

    flow: 流控方式 none/rtscts/xonxoff。设备高速率丢字节时须开硬件流控。
    dtr/rts: 打开后 DTR/RTS 引脚电平。多数 USB 转串口设备悬空即为高，
        但部分开发板以 DTR 边沿触发硬复位，需置低才能正常通信。
    """
    port: str
    baudrate: int = 115200
    bytesize: int = 8
    parity: str = "N"
    stopbits: float = 1
    encoding: str = "auto"
    flow: str = "none"
    send_encoding: str = "utf-8"
    dtr: bool = True
    rts: bool = True

    @classmethod
    def from_params(cls, p: dict | None) -> "SerialConfig":
        """从 UI/配置 dict 构造，兼容缺失或脏值（旧版本配置文件）。

        int/float/bool 转换容错：配置被手工编辑坏掉时回退默认值，
        而不是在连接线程里抛 ValueError。
        """
        p = p if isinstance(p, dict) else {}
        defaults = cls(port="")

        def _num(key, cast, fallback):
            try:
                v = p.get(key, fallback)
                return cast(v) if v not in (None, "") else cast(fallback)
            except (TypeError, ValueError):
                return cast(fallback)

        return cls(
            port=str(p.get("port") or ""),
            baudrate=_num("baudrate", int, defaults.baudrate),
            bytesize=_num("bytesize", int, defaults.bytesize),
            parity=str(p.get("parity") or defaults.parity),
            stopbits=_num("stopbits", float, defaults.stopbits),
            encoding=str(p.get("encoding") or defaults.encoding),
            flow=str(p.get("flow") or defaults.flow),
            send_encoding=str(p.get("send_encoding") or defaults.send_encoding),
            dtr=bool(p.get("dtr", defaults.dtr)),
            rts=bool(p.get("rts", defaults.rts)),
        )


def list_serial_ports():
    """枚举串口端口，返回 [(device, description)] 列表；pyserial 不可用返回 []"""
    if not HAS_PYSERIAL:
        return []
    try:
        return [(p.device, p.description or "") for p in list_ports.comports()]
    except Exception as e:
        logger.warning(f"枚举串口失败: {e}")
        return []


def split_rx_lines(buf: bytes):
    """把接收缓冲切分为完整行，返回 (lines, 剩余不完整字节)。

    同时支持 \\r\\n / \\r / \\n：嵌入式 CLI（U-Boot）与多数 AT 固件用 \\r
    作行结束符，Unix 用 \\n，部分协议用 \\r\\n。只认 \\n 会把前两类设备的
    响应全部堆在缓冲里，只能等「行缓冲停滞」超时刷出，表现为反应迟钝或
    干脆不显示。

    末尾孤立 \\r 直接当作行结束符发出，不扣留等待可能的 \\n：扣留会让
    每帧都以 \\r 结尾的设备（裸 CR 固件）最后一行一直等到下一条指令才
    显示。跨包截断的 \\r\\n 会因此先切出一行、下一包开头再切出一个空行，
    但空行在 _flush_rx 里会被 `if text` 过滤掉，代价仅是零字节。
    """
    lines = []
    start = 0
    i = 0
    n = len(buf)
    while i < n:
        ch = buf[i]
        if ch == 0x0A:              # \n
            lines.append(buf[start:i])
            i += 1
            start = i
        elif ch == 0x0D:            # \r：吞掉紧随的 \n（\r\n 视为单个结束符）
            lines.append(buf[start:i])
            i += 2 if (i + 1 < n and buf[i + 1] == 0x0A) else 1
            start = i
        else:
            i += 1
    return lines, buf[start:]


def _escape_bytes(data: bytes) -> str:
    """不可解码字节转 \\xNN：既不丢字节，也不谎报成别的字符"""
    return "".join(
        chr(b) if 32 <= b < 127 else f"\\x{b:02X}" for b in data)


def _utf8_was_truncated(err: UnicodeDecodeError, total: int) -> bool:
    """UTF-8 解码失败是否只是「这段数据末尾把一个字符切开了」。

    只认 'unexpected end of data'：错误必须落在数据末尾，且原因是序列没收全。
    这是唯一能安全判定截断的信号——**不能**用「错误处字节落在 0x80~0xBF」
    来判断：GBK 汉字的 lead byte 恰好也在这个区间（如 '发'=0xB7A2），
    那样会把正常 GBK 数据误判成 UTF-8 截断，整句中文全变成转义。
    """
    return err.end >= total and "unexpected end of data" in err.reason


def _incomplete_utf8_tail(data: bytes) -> int:
    """返回末尾不完整 UTF-8 序列的起始下标；末尾完整则返回 len(data)。

    force 刷出时用它把「被包边界切开的半个字符」留在缓冲里，等下一包补全，
    而不是强行解码——强行解码会产出假汉字，或把续字节丢给下一包，
    造成后续整行错位（'╁害姝ｅ父' 这类乱码的根源）。
    """
    n = len(data)
    # 只需回看至多 3 字节：UTF-8 序列最长 4 字节
    for back in range(1, min(4, n) + 1):
        b0 = data[n - back]
        if 0xC2 <= b0 <= 0xDF:
            need = 2
        elif 0xE0 <= b0 <= 0xEF:
            need = 3
        elif 0xF0 <= b0 <= 0xF4:
            need = 4
        else:
            continue          # 不是首字节（可能是续字节），继续往前找 lead
        tail = data[n - back:]
        if len(tail) < need and all(0x80 <= b <= 0xBF for b in tail[1:]):
            return n - back
        # 找到 lead 但长度已够 / 后续字节不是合法续字节：末尾不是不完整序列
        return n
    return n


def _decode_utf8_partial(data: bytes) -> str:
    """尽量按 UTF-8 解码：能解的前缀正常显示，坏字节转义，不整体丢弃。

    截断前留下的完整字符（如 '温'）保持可读，只把真正解不出的字节转成
    \\xNN，避免"一处坏字节导致整行中文全变转义"。
    """
    out = []
    pos = 0
    n = len(data)
    while pos < n:
        try:
            out.append(data[pos:].decode("utf-8"))
            break
        except UnicodeDecodeError as e:
            start, end = pos + e.start, pos + e.end
            if start > pos:
                out.append(data[pos:start].decode("utf-8"))
            if end >= n:
                out.append(_escape_bytes(data[start:]))
                break
            out.append(_escape_bytes(data[start:end]))
            pos = end
    return "".join(out)


def decode_bytes(data: bytes, encoding: str = "auto") -> str:
    """按配置解码接收字节。

    auto：UTF-8 优先，仅当数据明显不是 UTF-8 时才回退 GBK。
    两条铁律：
      1. 不谎报——UTF-8 末尾被包边界截断时绝不回退 GBK，否则会解出假汉字
      2. 不丢字节——无法解码的字节一律转成 \\xNN 可见形式
    """
    if encoding in ("utf-8", "gbk"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            return _escape_bytes(data)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        if _utf8_was_truncated(e, len(data)):
            return _decode_utf8_partial(data)
    try:
        return data.decode("gbk")
    except UnicodeDecodeError:
        pass
    return _escape_bytes(data)


class SerialService(QObject):
    """串口连接与读写服务"""

    # 后台接收线程 -> UI（queued）
    # 原始字节流直通：不切分/rstrip/攒批。UDS 诊断用 DirectConnection 即时
    # 消费；HEX 显示也走这里——按行通道会吃掉 \r 和行边界，看不到真实字节
    rx_bytes = Signal(bytes)
    data_received = Signal(str)        # 已解码的接收文本
    send_done = Signal(str)            # 单条指令发送完成（原文）
    connected = Signal(str)            # 连接成功（端口名）
    disconnected = Signal()            # 已断开（主动或异常）
    error = Signal(str)                # 错误消息
    sequence_started = Signal(str)     # 快捷指令序列开始（名称）
    sequence_output = Signal(str)      # 快捷指令序列过程输出
    sequence_finished = Signal()       # 快捷指令序列结束（含异常终止）

    def __init__(self, parent=None):
        super().__init__(parent)
        self._serial = None            # serial.Serial 实例（仅在工作线程外由锁保护）
        self._lock = threading.Lock()  # 状态锁：保护 _serial 引用/缓冲/计数
        self._write_lock = threading.Lock()   # 写锁：串行化多线程 write()，避免帧交错
        self._running = False          # 接收线程存活标志
        self._reader_gen = 0           # reader 代次：旧 reader join 超时未死时，
                                       # 新连接的 reader 通过代次区分，旧 reader
                                       # 即使被"复活"也会因代次失配立即退出
        self._reader_thread = None
        self._rx_buffer = b""          # 跨读轮次的行缓冲
        self._rx_encoding = "auto"     # 接收解码方式
        self._rx_idle_rounds = 0       # 连续无数据读周期数（行缓冲停滞判定用）
        # force 刷出时为「被切开的半个 UTF-8 字符」保留尾部的次数计数：
        # 只给一次机会。若下一轮 force 仍是半字符，说明设备真的发出了孤立
        # lead 字节，必须转义显示——绝不能永久扣留，否则该字节永远不可见
        self._rx_partial_held = 0
        self._pending_lines = []       # 攒批待发文本行（UI 卡顿防护）
        self._seq_stop = threading.Event()   # 当前活跃序列的停止标志
        self._seq_thread = None        # 当前活跃序列线程
        self._bytes_demand = 0         # rx_bytes 订阅方计数（0 时不发射）
        # 发送换行符：由 UI 的「追加换行」选择决定（无/\r/\n/\r\n）
        self._send_newline = "\r"
        # 发送编码：open() 会按参数覆盖；这里给默认值，避免未走 open()
        # 的路径（如注入式测试、异常恢复）访问属性时静默失败
        self._send_encoding = "utf-8"
        # 异步发送：UI 线程只入队，SerialWriter 线程负责真正 write()，
        # 避免 write_timeout=2s 阻塞主线程
        self._tx_queue = queue.Queue(maxsize=1000)
        self._tx_thread = None
        self._tx_stop = threading.Event()
        # 连接生命周期锁：open/close 互斥。防止 shutdown() 的 close() 与
        # SerialOpen 线程的 open() 交错，导致退出后仍打开串口并遗留 reader
        self._lifecycle_lock = threading.RLock()
        self._closed_perm = False      # 永久关闭标记：shutdown 后拒绝再 open
        self._closing = False          # 正在执行 close()：期间拒绝新发送
        # 回显抑制：设备端 tty 会把收到的字符原样回显（telnet/串口 CLI 默认
        # ECHO 开启），表现为发完一条指令立刻收到一模一样的 RX 行。记录
        # 最近发送的文本与时刻，RX 行在窗口内且完全相同则视为回显丢弃。
        # 用 deque 记录而非单个值：序列连发时多条 TX 的 echo 可能交错到达
        self._echo_history = deque(maxlen=16)
        self._echo_window = 0.5        # 秒；超过此时长的同名 RX 视为真实响应

    # ---- rx_bytes 按需发射 ----
    # rx_bytes 是高频率信号（每轮 read 一次）。无订阅方时仍构造并 emit
    # 会白白消耗主线程事件队列，故由订阅方显式 request_raw_bytes()/
    # release_raw_bytes() 控制开关；用计数而非布尔量，支持多订阅方。
    # 订阅方有两类：HEX 显示（queued）与 UDS 诊断（DirectConnection）。
    # rx_bytes 不做行切分、不 rstrip、不攒批，读到什么就原样投递什么——
    # UDS 二进制响应不含换行符，走行通道会被拖到「行缓冲停滞」才刷出。

    def request_raw_bytes(self):
        """订阅方声明需要 rx_bytes（引用计数 +1，线程安全）"""
        with self._lock:
            self._bytes_demand += 1

    def release_raw_bytes(self):
        """订阅方释放 rx_bytes 需求（引用计数 -1，触底归零）"""
        with self._lock:
            if self._bytes_demand > 0:
                self._bytes_demand -= 1

    # ---- 连接管理 ----

    def is_open(self) -> bool:
        with self._lock:
            return self._serial is not None and self._serial.is_open

    def open(self, cfg: SerialConfig | str, **overrides) -> bool:
        """打开串口连接（在调用线程执行，通常由 UI 线程经后台线程调用）。

        cfg 推荐传 SerialConfig；也接受裸端口字符串（等价于
        SerialConfig(port=...)），并为既有调用方保留 **overrides
        关键字覆盖（baudrate= 等）——新代码不要再用它。
        """
        if not isinstance(cfg, SerialConfig):
            cfg = SerialConfig(port=str(cfg or ""), **overrides)
        port = cfg.port
        if not HAS_PYSERIAL:
            self.error.emit("未安装 pyserial 库，请先执行: pip install pyserial")
            return False
        if not port:
            self.error.emit("请选择串口端口")
            return False
        flow = cfg.flow if cfg.flow in ("none", "rtscts", "xonxoff") else "none"
        with self._lifecycle_lock:
            if self._closed_perm:
                # shutdown() 已执行：拒绝迟到的 SerialOpen 线程重新打开，
                # 否则退出流程结束后仍会遗留串口句柄与 reader 线程
                logger.warning("串口服务已关闭，忽略迟到的打开请求: %s", port)
                return False
            self.close()  # 幂等：关闭可能存在的旧连接（无连接时静默返回）
            try:
                # inter_byte_timeout 关键：不设它时 Windows 的 ReadFile 会
                # 一直等到凑满 read() 请求的字节数或等满 timeout(200ms) 才
                # 返回，小包交互每条响应固定延迟 200ms，且延迟大小取决于
                # 各机器的 USB 转串口驱动实现。设为 20ms 表示"字节间空闲
                # 超过 20ms 即返回已收到的数据"，延迟降一个数量级且行为一致。
                ser = serial.Serial(
                    port=port, baudrate=cfg.baudrate, bytesize=cfg.bytesize,
                    parity=cfg.parity, stopbits=cfg.stopbits,
                    timeout=0.2, write_timeout=2.0,
                    inter_byte_timeout=0.02,
                    xonxoff=(flow == "xonxoff"), rtscts=(flow == "rtscts"),
                    dsrdtr=False,
                )
                # 流控引脚电平：pyserial 默认两者皆高。显式设置以便兼容
                # 以 DTR 触发复位、或要求 RTS 拉低才应答的设备。
                try:
                    ser.dtr = bool(cfg.dtr)
                    ser.rts = bool(cfg.rts)
                except Exception as e:
                    logger.debug("设置 DTR/RTS 电平失败（部分驱动不支持）: %s", e)
            except Exception as e:
                self.error.emit(f"打开 {port} 失败: {e}")
                return False
            self._rx_encoding = (cfg.encoding
                                 if cfg.encoding in ENCODING_OPTIONS else "auto")
            self._send_encoding = (cfg.send_encoding
                                   if cfg.send_encoding in SEND_ENCODING_OPTIONS
                                   else "utf-8")
            with self._lock:
                self._serial = ser
                self._rx_buffer = b""
                self._rx_idle_rounds = 0
                self._rx_partial_held = 0
                self._pending_lines = []
                # 跨会话不能沿用上一条连接的 TX 历史：新设备可能恰好输出
                # 与旧指令相同的文本，会被误判成回显而吞掉
                self._echo_history.clear()
            self._start_reader()
        self.connected.emit(port)
        return True

    def close(self):
        """关闭串口（幂等，任何线程可调）。
        顺序：先停接收线程再关串口——若先关串口，reader 的 read() 会
        抛异常并误报「读取串口失败」给用户

        关闭期间置 _closing 标志：send_async 在生命周期锁内检查它，
        避免「_stop_tx_writer 已返回、串口尚未置 None」的窗口里重新起
        写线程入队，对正在关闭的句柄写入并刷出误导性的「发送失败」。
        """
        with self._lifecycle_lock:
            # 置位必须在锁内：send_async 的检查也在此锁内，两者互斥
            self._closing = True
        try:
            # 序列/写线程的停止在生命周期锁之外做：stop_sequence(wait=True)
            # 最长 join 3s，写线程 join 3s，持锁会让并发的 open() 白等。
            # _closing 已置位，此时 send_async 无法再入队，锁外停写安全。
            self.stop_sequence(wait=True)
            self._stop_tx_writer()
            with self._lifecycle_lock:
                with self._lock:
                    has_serial = self._serial is not None
                if not has_serial:
                    # 无活动连接，但线程可能因异常断开路径残留：仍须回收，
                    # 否则 open() 前遗留的写线程会一直挂在队列上
                    self._stop_reader()
                    return
                self._stop_reader()          # reader 退出后再关串口
                with self._lock:
                    ser = self._serial
                    self._serial = None
                    if ser is not None:
                        try:
                            ser.close()
                        except Exception:
                            pass
        finally:
            with self._lifecycle_lock:
                self._closing = False
        self.disconnected.emit()

    def shutdown(self):
        """应用退出时永久关闭服务：拒绝后续 open，回收全部后台线程"""
        with self._lifecycle_lock:
            self._closed_perm = True
        self.close()

    def _stop_reader(self):
        self._running = False
        # 代次自增：即使旧 reader 因 join 超时仍阻塞在 read()，它醒来后
        # 会因代次失配直接退出，不会与新 reader 并发读同一串口
        self._reader_gen += 1
        t = self._reader_thread
        self._reader_thread = None
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=1.0)

    # ---- 接收线程 ----

    def _start_reader(self):
        self._running = True
        gen = self._reader_gen
        self._reader_thread = threading.Thread(
            target=self._read_loop, args=(gen,), daemon=True, name="SerialReader")
        self._reader_thread.start()

    def _read_loop(self, gen: int):
        """后台接收循环：按行（\\n/\\r\\n）分发，行缓冲停滞时强制刷出。
        gen 为本次连接的代次：_stop_reader 后被唤醒的旧 reader 代次失配，
        直接静默退出（不误报断开、不与新 reader 抢数据）"""
        while self._running and self._reader_gen == gen:
            with self._lock:
                ser = self._serial
            if ser is None or not ser.is_open:
                # 串口被主动关闭或意外拔出（代次失配的旧 reader 走这里）
                if self._running and self._reader_gen == gen:
                    self._handle_port_disconnect("串口已断开（可能被拔出或占用）", gen)
                return
            try:
                data = ser.read(4096)
            except Exception as e:
                if self._running and self._reader_gen == gen:
                    self._handle_port_disconnect(f"串口已断开: {e}", gen)
                return
            if not data:
                # 本轮无新数据 = 响应已收完。此时必须把已切好的完整行
                # 立即显示（flush_batch），并尽早把无换行结尾的残留
                # （如 shell 提示符）强制刷出（force）。
                # 早期实现只在 _rx_buffer 非空时才进 force 分支，而响应
                # 完整以换行结尾时切分后 _rx_buffer 恰为 b""，条件不成立
                # → 单行响应永久卡在 _pending_lines 里不显示（P0）。
                #
                # 提示符残留必须"一轮就刷"而不是等 idle==2：设备发完提示符
                # 就静默等输入，第二轮 idle 可能要再等一个 read timeout；
                # 若期间有零散数据到达把计数清零，force 永远等不到，
                # 界面就一直停在占位符上（真实故障：dtach 切换后第一次
                # 不显示 $，再发一次才出现）。
                with self._lock:
                    self._rx_idle_rounds += 1
                    idle = self._rx_idle_rounds
                    buffered = len(self._rx_buffer)
                if idle == 1:
                    self._flush_rx(flush_batch=True, gen=gen)
                    if buffered:
                        # 有未成行的残留：一轮就强制刷出，不等下一轮。
                        # _incomplete_utf8_tail 仍会保护被切开的多字节字符
                        self._flush_rx(force=True, gen=gen)
                else:
                    self._flush_rx(force=True, gen=gen)
                continue
            self._rx_idle_rounds = 0
            # rx_bytes 直通：立即原样投递，不经行缓冲（UDS 诊断零延迟）。
            # 订阅计数同样要在锁内读，否则与 release_raw_bytes 存在竞态
            with self._lock:
                want_bytes = self._bytes_demand > 0
                self._rx_buffer += data
                self._rx_partial_held = 0    # 有新数据：保留机会重新计
                overflow = len(self._rx_buffer) > self.MAX_RX_BUFFER
            if want_bytes:
                self.rx_bytes.emit(data)
            self._flush_rx(gen=gen)
            # 无换行长数据流：行缓冲超上限则强制刷出，防止无限增长
            if overflow:
                self._flush_rx(force=True, gen=gen)

    def _handle_port_disconnect(self, reason: str, gen: int | None = None):
        """reader 线程检测到意外断开：清理串口引用并通知 UI（仅一次）

        gen 为调用方 reader 的代次。必须二次校验：从「reader 判定断开」
        到「这里真正执行」之间，主线程可能已完成 close()+open()（用户
        点重连），此时若照旧把 _running 置 False、_serial 置 None，会把
        刚建立的新连接直接废掉，表现为"刚连上就断"且查不出原因。
        """
        with self._lock:
            if gen is not None and self._reader_gen != gen:
                return          # 旧 reader 迟到：新会话已就位，什么都不做
            self._running = False
            ser = self._serial
            self._serial = None
        if ser is not None:
            try:
                ser.close()
            except Exception as e:
                logger.debug("关闭断开的串口句柄失败: %s", e)
        # 留痕：断开原因仅靠 UI 提示无法事后追溯，日志里必须有一份
        logger.error("串口断开: %s", reason)
        self.error.emit(reason)
        self.disconnected.emit()

    def _flush_rx(self, force: bool = False, gen: int | None = None,
                  flush_batch: bool = False):
        """把接收缓冲按行切分发出；force 时无条件发出剩余字节。

        UI 卡顿防护：不逐行 emit（高波特率日志刷屏时每行一次信号 +
        面板端 QTextEdit 多次光标操作会淹没主线程），改为攒批：
        行先入 _pending_lines，仅当累计 BATCH_LINES 行、flush_batch 或
        force 时一次性合并 emit —— 面板端一次 append 处理整批。

        三级刷出语义（调用方按时机选择）：
          - 默认：只把完整行入批，不足 BATCH_LINES 行时压着（高吞吐刷屏）
          - flush_batch：立即发出已切好的完整行。行已由换行符确认完整，
            不存在半包风险，空闲时应当立即显示
          - force：连末尾无换行的残留字节也发出（响应已结束）

        gen 非空时校验代次：close() 的 join 超时后旧 reader 可能仍阻塞
        在 read()，醒来后会走到这里。此时新会话已 open() 并重置了
        _rx_buffer，旧 reader 若继续处理会把它的残余字节串进新会话。
        """
        if gen is not None and self._reader_gen != gen:
            return
        # 整个缓冲切分+游标推进在锁内完成：与 open() 的重置互斥
        with self._lock:
            if gen is not None and self._reader_gen != gen:
                return
            buf = self._rx_buffer
            enc = self._rx_encoding
            lines, rest = split_rx_lines(buf)
            for ln in lines:
                text = decode_bytes(ln, enc)
                if text and not self._is_echo_locked(text):
                    self._pending_lines.append(text)
            self._rx_buffer = rest
            # force（停滞/超上限）：把末尾无换行的残余也刷出，
            # 否则残缺行会一直滞留到下次换行或断开，与 docstring 承诺不符。
            # 但若末尾恰好是「被包边界切开的半个 UTF-8 字符」，必须留在
            # 缓冲里等下一包补全——强行解码会产生假汉字，或把孤立续字节
            # 丢给下一包导致后续整行错位（乱码根源）。
            # 残留超过 MAX_RX_BUFFER 时不再指望补全，直接转义刷出。
            if force and rest:
                keep_start = len(rest)
                if enc != "gbk" and self._rx_partial_held < 1:
                    keep_start = _incomplete_utf8_tail(rest)
                if keep_start < len(rest):
                    # 保留半个字符等下一包补全；只给一次机会，下轮强制转义
                    emit_part, rest = rest[:keep_start], rest[keep_start:]
                    self._rx_partial_held += 1
                else:
                    emit_part, rest = rest, b""
                    self._rx_partial_held = 0
                text = decode_bytes(emit_part, enc)
                if text:
                    self._pending_lines.append(text)
                self._rx_buffer = rest
            # 批阈值判定与清空必须在锁内完成：若放到锁外，close→open 的
            # 重置窗口会让旧 reader 的清空动作抹掉新会话已攒的行
            batch = []
            if force or flush_batch or len(self._pending_lines) >= self.RX_BATCH_LINES:
                batch = self._pending_lines
                self._pending_lines = []
        if batch:
            # emit 在锁外：避免 queued 槽回调再抢锁造成死锁
            self.data_received.emit("\n".join(batch))

    # ---- 发送 ----

    def send(self, text: str, hex_mode: bool = False, append_newline: bool = True,
             newline: str | None = None) -> bool:
        """发送单条数据（同步，在调用线程执行）。
        仅用于已经是后台线程的调用方（序列/保活）。UI 线程请用 send_async()，
        否则 write_timeout=2s 会让界面冻结。

        newline 为 None 时用连接级默认值（UI「追加换行」选择持久化的值）。
        """
        if not self.is_open():
            self.error.emit("串口未连接，请先连接")
            return False
        try:
            nl = self._send_newline if newline is None else newline
            enc = self._send_encoding
            data = self._encode(text, hex_mode, append_newline,
                                newline=nl, encoding=enc)
            with self._write_lock:
                with self._lock:
                    ser = self._serial
                if ser is None:
                    return False
                # write() 返回值为实际写入字节数。Windows 下 write_timeout>0
                # 时 wrote < len(data) 会抛 SerialTimeoutException（已捕获），
                # 但 POSIX/非阻塞路径可能返回不足长度而不抛异常——此时剩余
                # 数据被静默丢弃，用户只会看到"设备没响应"。这里显式补写。
                written = ser.write(data)
                if written is not None and written < len(data):
                    remaining = data[written:]
                    logger.warning("串口部分写入 %d/%d 字节，补写剩余",
                                   written, len(data))
                    written2 = ser.write(remaining)
                    if written2 is not None and written2 < len(remaining):
                        raise OSError(
                            f"串口写入不完整（已写 {written + written2}，"
                            f"应为 {len(data)}）")
            # 先记录再 emit：emit 是同步回调，UI 槽里若再次触发发送、
# 或设备回显恰在 emit 期间被 reader 线程读到，顺序一旦颠倒
# 就会漏抑制（回显已进 _pending_lines，但历史里还没有这条 TX）
            if not hex_mode:
                self._remember_echo(text)
            self.send_done.emit(text)
            return True
        except Exception as e:
            self.error.emit(f"发送失败: {e}")
            return False

    def _remember_echo(self, text: str):
        """记录刚发送的指令文本，供 RX 端识别设备回显。

        只记录非空、非 HEX 的文本指令：HEX 模式发的是二进制帧，设备不会
        逐字节回显成可读文本，记下来只会误伤后续同名文本响应。
        """
        if text:
            with self._lock:
                self._echo_history.append((time.monotonic(), text))

    def _is_echo_locked(self, text: str) -> bool:
        """判断一条 RX 行是否是刚发送指令的回显（**调用方必须持有 self._lock**）。

        _flush_rx 整个切分流程都在锁内，此处不能再次 acquire——
        threading.Lock 不可重入，会直接死锁。

        规则刻意保守——宁可漏判（多显示一行回显）也不能误判（吞掉真实响应）：
          - 必须与某条仍在窗口内的 TX 完全相等（不去空白、不做大小写折叠）
          - 命中后从历史中移除该条：连发两条相同指令时各自消费一次，
            不会出现「第一条的回显吞掉第二条的真实响应」
        """
        now = time.monotonic()
        # 先清掉过期项，避免 deque 被长期占满
        while self._echo_history and now - self._echo_history[0][0] > self._echo_window:
            self._echo_history.popleft()
        for i, (_, sent) in enumerate(self._echo_history):
            if sent == text:
                del self._echo_history[i]
                return True
        return False

    def send_async(self, text: str, hex_mode: bool = False,
                   append_newline: bool = True,
                   newline: str | None = None) -> bool:
        """异步发送（任何线程可调，UI 线程安全）：仅入队由 SerialWriter 落盘。
        返回是否成功入队（不代表已写出，写出结果由 send_done/error 通知）"""
        if not self.is_open():
            self.error.emit("串口未连接，请先连接")
            return False
        nl = self._send_newline if newline is None else newline
        try:
            # 提前校验，尽早反馈格式错误
            self._encode(text, hex_mode, append_newline,
                         newline=nl, encoding=self._send_encoding)
        except Exception as e:
            self.error.emit(f"发送失败: {e}")
            return False
        # 起线程与入队必须在生命周期锁内：若 close() 恰好插在两者之间，
        # _stop_tx_writer 已返回而这里又起一个无人回收的写线程
        with self._lifecycle_lock:
            if self._closed_perm or self._closing:
                # close() 正在进行：此时起写线程会与 _stop_tx_writer 交错，
                # 对已关闭的句柄写入并刷出误导性的发送失败
                return False
            self._ensure_tx_thread()
            try:
                self._tx_queue.put_nowait(
                    (text, hex_mode, append_newline, nl))
            except queue.Full:
                self.error.emit("发送队列已满（对端可能未读取），请稍后重试")
                return False
        return True

    def set_send_options(self, newline: str | None = None,
                         encoding: str | None = None):
        """更新发送选项（UI 切换「追加换行」类型/发送编码时调用，线程安全）"""
        with self._lock:
            if newline is not None:
                self._send_newline = newline
            if encoding is not None and encoding in SEND_ENCODING_OPTIONS:
                self._send_encoding = encoding

    def _ensure_tx_thread(self):
        t = self._tx_thread
        if t is not None and t.is_alive():
            return
        self._tx_stop.clear()
        self._tx_thread = threading.Thread(
            target=self._tx_loop, daemon=True, name="SerialWriter")
        self._tx_thread.start()

    def _tx_loop(self):
        """写线程：阻塞取队列并发送，直到 _tx_stop 置位"""
        while not self._tx_stop.is_set():
            try:
                item = self._tx_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if item is None:      # 兼容哨兵退出
                break
            text, hex_mode, append_newline, nl = item
            if not self.is_open():
                continue          # 已断开：丢弃积压，不刷错误风暴
            self.send(text, hex_mode=hex_mode, append_newline=append_newline,
                      newline=nl)

    def _stop_tx_writer(self):
        """停止写线程。先置停止标志，避免队列积压时逐条写到超时（每条 2s）"""
        t = self._tx_thread
        self._tx_thread = None
        self._tx_stop.set()
        try:
            self._tx_queue.put_nowait(None)   # 立即唤醒阻塞在 get() 上的线程
        except queue.Full:
            pass
        if t is not None and t.is_alive() and threading.current_thread() is not t:
            t.join(timeout=3.0)
        # 清空积压：重连后不应把上一条连接的陈旧指令补发出去
        try:
            while True:
                self._tx_queue.get_nowait()
        except queue.Empty:
            pass

    @staticmethod
    def _encode(text: str, hex_mode: bool, append_newline: bool,
                newline: str = "\r", encoding: str = "utf-8") -> bytes:
        """把指令文本编码为发送字节。

        newline: 追加的行结束符（无/\\r/\\n/\\r\\n）。不同设备要求不同，
            写死 \\r 会让认 \\n 的设备完全无响应。
        encoding: 文本编码。国产设备/ECU 常按 GBK 解析命令。
        append_newline 保留为开关：False 时忽略 newline（HEX 与 UDS 用）。
        """
        if hex_mode:
            # 逐 token 解析（空格/逗号分隔），杜绝 "A,,B" 被静默合并成单字节
            tokens = [t for t in text.replace(",", " ").split()]
            out = bytearray()
            for t in tokens:
                payload = t[2:] if t[:2] in ("0x", "0X") else t
                # "0x" 的 payload 为空：bytes.fromhex("") 返回 b""，
                # 会让整条指令静默变成零字节写入（false success）
                if not payload:
                    raise ValueError(f"HEX token 为空: {t!r}")
                out += bytes.fromhex(payload)
            if not out:
                raise ValueError("HEX 内容为空")
            return bytes(out)
        data = text.encode(encoding)
        if append_newline and newline:
            data += newline.encode("ascii")
        return data

    # ---- 快捷指令序列 ----

    # 序列发送最小间隔：即使 UI 配置 0 也保留极短间隔，
    # 避免指令以毫秒级连发导致设备输入缓冲丢行
    MIN_SEQ_INTERVAL = 0.05
    RX_BATCH_LINES = 8   # 接收攒批阈值：8 行合并一次 data_received（防 UI 重排风暴）
    # 行缓冲上限：设备持续输出无换行数据（如二进制/超长行）时，
    # 仅靠“连续 2 轮无数据才 force 刷出”会让 _rx_buffer 无限增长。
    # 超过此值即无条件刷出，防止长期运行内存膨胀
    MAX_RX_BUFFER = 256 * 1024

    def run_sequence_with_loop(self, name: str, commands, loop_count: int = 1,
                               interval: float = 0.0, hex_mode: bool = False,
                               append_newline: bool = True):
        """循环展开后执行序列（供快捷指令的「循环次数」配置使用）。

        循环间也按 interval 间隔——序列内部每条之间已按 interval 等待，
        展开成一条长序列后自然满足该语义。loop_count < 1 按 1 处理，
        避免「0 次」被理解成不执行（用户意图是至少跑一遍）。
        """
        full = list(commands) * max(1, int(loop_count))
        self.run_sequence(name, full, interval=interval, hex_mode=hex_mode,
                          append_newline=append_newline)

    def run_sequence(self, name: str, commands, interval: float = 0.0,
                     hex_mode: bool = False, append_newline: bool = True):
        """在工作线程顺序发送指令序列（供 controller 调起）。
        同一时间只允许一个序列：已有活跃序列时直接拒绝并提示

        忙判与创建必须同一临界区：分两步会让两个并发调用（快捷键连点、
        脚本批量触发）都读到「空闲」，随后各起一个序列线程，两条序列
        交错发送到同一串口，设备侧看到的指令顺序完全乱掉。
        """
        interval = max(interval, self.MIN_SEQ_INTERVAL)
        # 每个序列独立代次：旧线程只能看到自己的 stop 标志，
        # 避免新序列 clear 共享 Event 导致旧序列复活
        my_stop = threading.Event()
        with self._lock:
            t = self._seq_thread
            if t is not None and t.is_alive():
                busy = True
            else:
                busy = False
                self._seq_stop = my_stop
                self._seq_thread = threading.Thread(
                    target=self._seq_worker,
                    args=(name, commands, interval, hex_mode,
                          append_newline, my_stop),
                    daemon=True, name="SerialSequence")
                thread = self._seq_thread
        if busy:
            # emit 在锁外：避免跨线程 queued connection 回调再抢锁导致死锁
            self.sequence_output.emit(
                "[错误] 已有指令序列在执行，请先停止或等待完成")
            return
        # start 也在锁外：_seq_worker 首行即 emit（queued），若在锁内 start
        # 且事件循环恰好在别的线程，仍有持锁回调的窗口
        thread.start()

    def _seq_worker(self, name, commands, interval, hex_mode,
                    append_newline, my_stop: threading.Event):
        self.sequence_started.emit(name)
        try:
            for i, cmd in enumerate(commands):
                if my_stop.is_set():
                    self.sequence_output.emit(
                        f"[提示] 序列已停止（第 {i+1} 条后中断）")
                    return
                self.sequence_output.emit(f">>> [{i+1}/{len(commands)}] {cmd}")
                if not self.send(cmd, hex_mode=hex_mode, append_newline=append_newline):
                    # 单条发送失败（如 HEX 格式非法）：终止序列，
                    # 避免后续指令基于错误前提继续执行
                    self.sequence_output.emit(
                        f"[错误] 第 {i+1} 条指令发送失败，序列终止")
                    return
                if not self.is_open():
                    self.sequence_output.emit("[错误] 串口已断开，序列终止")
                    return
                if i < len(commands) - 1:
                    # 分段等待，保证 stop 能及时中断
                    remain = interval
                    while remain > 0 and not my_stop.is_set():
                        step = min(0.1, remain)
                        time.sleep(step)
                        remain -= step
        finally:
            self.sequence_finished.emit()

    def stop_sequence(self, wait: bool = False):
        """停止当前序列。wait=True 时等待序列线程退出（串口即将关闭时用）"""
        # 锁内快照 stop 事件：与 run_sequence 锁内替换 _seq_stop 互斥，
        # 防止 set() 落在旧事件上、新序列停不掉
        with self._lock:
            stop = self._seq_stop
        if stop is not None:
            stop.set()
        if wait:
            with self._lock:
                t = self._seq_thread
            if t is not None and t.is_alive() and \
                    threading.current_thread() is not t:
                t.join(timeout=3.0)
