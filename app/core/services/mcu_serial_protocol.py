"""MCU 串口私有诊断协议：帧解析与构造

与 UDS over ISO-TP 不同，这是中控 MCU 在串口上使用的私有协议
（UartAssist 工程模式工具同款）：

    帧格式： [LEN][DATA...][XOR]
    LEN     = 其后字节数（DATA + XOR 共 LEN 字节）
    DATA    = 应用层指令，形如 FF 02 FF FF（服务 + 子命令 + 参数 + 填充）
    XOR     = 从 LEN 起到 DATA 末尾全部字节的异或

示例（登陆工程模式）：
    发送  05 FF 02 FF FF F8   LEN=05 data=FF 02 FF FF xor=05^FF^02^FF^FF=F8
    响应  06 FF 02 FF FF 00 FB  LEN=06 data=FF 02 FF FF 00（末字节为结果码）
                               xor=06^FF^02^FF^FF^00=FB

为什么要单独实现而不是复用 UDS：
- MCU 诊断口不识别 UDS（发 10 01 只会被原样回显并继续刷状态日志）
- 该协议无 ISO-TP 分帧概念，长度直接在首字节，最大 255 字节
- 校验是简单 XOR，不是 UDS 的 CRC

MCU 该口同时周期推送文本状态日志（[DtcFault]/[SYSTEM] 等），
所以接收侧必须能从混杂字节流中筛出二进制协议帧。
"""

# 单条响应帧的合理上限（含 LEN 与 XOR 封装）。实测最长 = 读 MAC 地址
# 0x47(71) + 2 = 73 字节。
#
# 为什么要有上限：LEN 是垃圾字节时会形成假帧长，若无限等待会让解析器
# 永久卡死（日志洪水下表现为「响应全部丢失」）。取 128 已给实测最长帧
# 留 1.75 倍余量。不能取协议理论值 255——实测假 LEN=0xFF 紧跟 0xFF
# （帧内填充常见）时会等满 256 字节，静默链路上等于丢帧。
MAX_PLAUSIBLE_FRAME = 128

# 应用层可承载的最大数据字节。与 MAX_PLAUSIBLE_FRAME 保持一致：
# build_frame 若允许更长的数据，用户能发出 200 字节请求，
# 但响应回来时解析器会按超限丢弃——表现为「发送成功但永远无响应」。
MAX_DATA_LEN = MAX_PLAUSIBLE_FRAME - 1

# 应用层服务字节：MCU 私有协议的所有指令/响应都以 0xFF 开头
# （实测 FF 02 / FF 30 / FF 31 / FF 32 / FF 40 / FF B1，16 条用例全部符合）。
#
# 用途有两个：
#   1. 接受判据的一部分——载荷首字节不是 0xFF 的直接跳过。XOR 只有 8 位，
#      不做这条约束时文本日志/二进制残渣凑出的假帧会淹没真帧（实测 39 字节
#      日志行重复 10 次产出 5 个假帧）。
#   2. 判断是否该等待更多字节——文本日志第 2 字节是 ASCII 可打印字符，
#      不可能是 0xFF，所以垃圾构成的假 LEN 可以立刻跳过而不用等。
SERVICE_BYTE = 0xFF

# 文本日志行的典型起始字符。仅用于文档/测试，解析器不再据此切行——
# 0x09/0x0A/0x0D/0x20 与合法 LEN 值重叠，按首字节猜文本必然丢帧。
_TEXT_PREFIXES = (b"[", b"\r", b"\n", b" ", b"\t")


def xor_checksum(data: bytes) -> int:
    """计算 XOR 校验：data 全部字节异或"""
    x = 0
    for b in data:
        x ^= b
    return x


def build_frame(data: bytes) -> bytes:
    """把应用层指令封装成 MCU 协议帧（自动补 LEN 与 XOR）

    data: 应用层字节，如 bytes.fromhex("FF02FFFF")
    返回完整帧，可直接写串口。

    若 data 首字节恰好被误解为 LEN，本函数保证 LEN 与内容一致，
    因此调用方只需传应用层数据，不必自己算长度。
    """
    if not data:
        raise ValueError("MCU 帧数据不能为空")
    if len(data) > MAX_DATA_LEN:
        raise ValueError(f"MCU 帧数据过长：{len(data)} > {MAX_DATA_LEN}")
    body = bytes([len(data) + 1]) + data   # +1 = 校验字节计入 LEN
    return body + bytes([xor_checksum(body)])


def verify_frame(frame: bytes) -> bool:
    """校验一个完整帧：LEN 自洽、载荷以服务字节开头、XOR 匹配

    三项缺一不可。载荷首字节检查是压掉 XOR 假帧的关键——8 位 XOR
    碰撞空间只有 256，只靠 LEN+XOR 时文本日志与二进制残渣都会凑出
    「合法」帧。
    """
    if len(frame) < 3:
        return False
    length = frame[0]
    if length != len(frame) - 1:
        return False
    if frame[1] != SERVICE_BYTE:
        return False
    return xor_checksum(frame[:-1]) == frame[-1]


def looks_like_text_log(data: bytes) -> bool:
    """判断字节流开头是否是 MCU 文本状态日志（而非二进制协议帧）

    这些前缀与合法 LEN 值重叠（0x09/0x0A/0x0D/0x20），所以解析器
    **不依据此函数做切分决策**，只保留给调用方做展示/诊断判断。
    真正的判别走 _try_parse_one（LEN + 载荷首字节 0xFF + XOR 三重校验）。
    """
    return bool(data) and data[:1] in _TEXT_PREFIXES


class McuFrameAssembler:
    """从混杂字节流中筛出 MCU 协议帧

    接收缓冲里同时有文本日志与二进制响应，不能简单按行切分：
    二进制帧可能包含 0x0A/0x0D 字节，按行切会撕碎。
    策略：不区分「文本段/帧段」，逐字节扫描并按三重判据识别帧——
    LEN 合理、载荷首字节是 0xFF、XOR 校验通过。任何不满足的位置
    都只丢弃 1 字节重试，避免错位字节永久卡住缓冲。
    """

    def __init__(self):
        self._buf = bytearray()
        self.MAX_BUFFER = 8192

    def reset(self):
        self._buf.clear()

    def feed(self, data: bytes) -> list[bytes]:
        """喂入字节，返回本次解析出的完整帧列表（不含 LEN/XOR，已剥离）"""
        if data:
            self._buf += data
        if len(self._buf) > self.MAX_BUFFER:
            # 只保留尾部：日志洪水下旧数据已无意义
            del self._buf[:len(self._buf) - self.MAX_BUFFER]

        out: list[bytes] = []
        while True:
            frame = self._try_parse_one()
            if frame is None:
                break
            out.append(frame)
        return out

    def _try_parse_one(self) -> bytes | None:
        """从缓冲头开始，找第一个通过校验的帧。

        为什么不再「按首字节猜文本/帧」：0x09(Tab)/0x0A(LF)/0x0D(CR)/
        0x20(空格) 既是合法 LEN 又是日志行首，任何基于首字节的分支都会
        在某个输入下丢帧（实测：LEN=0x0A 的读生产日期响应被当换行整行
        丢弃；LEN=0x09 的帧紧跟在一行日志后被一起删掉）。

        判据（三重，与 LEN 字节本身的含义无关）：
          1. LEN 合理（1..MAX_PLAUSIBLE_FRAME）
          2. 载荷首字节 == 0xFF（协议不变式，见下文）
          3. 数据够 → XOR 校验通过即交付

        **为什么要求载荷首字节是 0xFF**：协议的应用层就是
        「FF + 子命令 + 参数 + FF 填充」，实测全部 16 条指令与响应
        无一例外。不加这条约束时，XOR 只有 8 位（碰撞空间 256），
        文本日志里平均每 8 字节就能凑出一个「校验通过」的假帧——
        实测 39 字节日志行重复 10 次产出 5 个假帧，随机二进制残渣
        甚至能凑出把后续真帧整段吃掉的假帧。加上这条之后假帧归零：
        文本日志第 2 字节是可打印 ASCII，不可能是 0xFF。

        注意与「按首字节猜文本」的区别：这里判的是 pos+1 位置，
        不是 pos 位置。LEN 字节可以是 0x09/0x0A/0x0D/0x5B 等任意
        值，只要载荷以 FF 开头就照常解析——那 4 类丢帧不会回来。

        待定（数据不够）处理：只把「像真帧头」的位置记为候选，但
        **不停下扫描**。候选可能是二进制残渣凑出来的（0xFF 本就是
        MCU 的填充字节），一旦就地 break 等它凑满，排在后面的真实帧
        就要等到链路再吐 100 多字节才能被看到；链路静默时等于永久
        丢帧（实测 b"\\x7f\\xff" + 完整真帧 → 真帧再也出不来）。
        所以先记候选继续往后找，找到完整合规帧就以它为准（说明候选
        是残渣）；找不到才回退到候选位置等待后续字节。

        候选待定距离天然有限：LEN ≤ 128 ⇒ 帧总长 ≤ 129，扫描推进到
        「候选 + 129」时必然已进入数据充足分支。缓冲不会无限增长。
        """
        buf = self._buf
        n = len(buf)
        pos = 0
        pending = -1                   # 首个「数据不够但像真帧头」的位置
        while pos < n:
            avail = n - pos
            if avail < 2:
                break                  # 剩 1 字节无法判定
            length = buf[pos]
            total = 1 + length
            # LEN 不合理，或载荷不以服务字节开头：明确不是帧，本地跳过
            if (length == 0 or length > MAX_PLAUSIBLE_FRAME
                    or buf[pos + 1] != SERVICE_BYTE):
                pos += 1
                continue
            if avail >= total:
                frame = bytes(buf[pos:pos + total])
                if verify_frame(frame):
                    # 完整合规帧优先于任何更早的待定候选——候选只是残渣，
                    # 真帧必须立刻交付，否则残渣会把它永久堵在后面
                    del buf[:pos + total]
                    return frame[1:-1]
                pos += 1
                continue
            # 数据不够且像真帧头：记候选（真长帧分批到达要靠它留住）
            if pending < 0:
                pending = pos
            pos += 1
        cut = pending if pending >= 0 else pos
        if cut:
            # 丢弃已确认无用的前导字节（日志正文/垃圾），保留待定尾部
            del buf[:cut]
        return None
