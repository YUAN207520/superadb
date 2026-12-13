"""UDS ISO-TP 传输层解帧器

车机 UDS over 串口存在两种帧格式：

1. 带 PCI 前缀的 ISO-TP（CAN TP）风格 —— 首字节高 4 位是帧类型，低 4 位是长度
     - 0x0N  单帧(SF)：N 字节有效数据，N ∈ 1..7
     - 0x1N  首帧(FF)：总长度 = (N << 8) | 次字节，后接连续帧
     - 0x2N  连续帧(CF)：N 是序号 SN（0..15 循环）
     - 0x3N  流控帧(FC)：测试端发出，接收侧回显时忽略

2. 裸 hex 透传 —— 设备直接吐应用层字节（如 "50 03 00 32 01 00"），无 PCI

IsoTpAssembler 输入任意切分的字节流（半包 / 粘包均可），输出完整应用层消息。

设计要点：
- auto_detect=True 时，只有首字节的 PCI 长度自洽才按 ISO-TP 解析；
  一旦判定为裸 hex，本次消息累积期间保持透传模式，不再尝试 ISO-TP 解析。
  这样既支持标准 ISO-TP 设备，又不破坏裸 hex 设备（原有的可用场景）。
- 裸 hex 模式下 feed() 返回「累积至今的完整缓冲快照」，调用方做前缀匹配
  时天然兼容分包到达；调用方需在每次新请求前 reset()。
- strict_sn=False（默认）时不校验连续帧序号，只要求 PCI 类型正确。
  产线设备实现质量参差，过度严格的序号校验会造成误判失败。
"""

import logging

logger = logging.getLogger("超级ADB.IsoTp")


class IsoTpAssembler:
    """增量式 UDS 消息解帧器

    典型用法（每发一条请求前 reset）::

        asm = IsoTpAssembler()
        asm.reset()
        for chunk in incoming_chunks:
            for msg in asm.feed(chunk):
                if matches(msg, expect):
                    ...
    """

    MAX_MSG_LEN = 4095     # 首帧 12-bit 长度上限，超出视为非法数据
    MAX_BUFFER = 8192      # 内部缓冲上限，防设备持续吐垃圾撑爆内存

    # 本次消息的解析模式
    MODE_UNKNOWN = 0       # 尚未判定
    MODE_ISOTP = 1         # 已按 ISO-TP 解析
    MODE_RAW = 2           # 已判定为裸 hex 透传

    # _try_parse_one 的「本次无消息但缓冲仍可继续解析」哨兵：
    # 与 None（等待更多数据，必须 break）区分。多帧被新消息打断时
    # 已消费掉整段旧载荷，buf[0] 是新消息起点，同轮 feed 就该继续解析。
    _RETRY = object()

    def __init__(self, auto_detect: bool = True, strict_sn: bool = False):
        self._auto_detect = auto_detect
        self._strict_sn = strict_sn
        self._buf = bytearray()
        self._multi_acc = bytearray()
        self._in_multi = False
        self._expect_len = 0
        self._next_sn = 1
        self._mode = self.MODE_UNKNOWN

    # ---- 公共接口 ----

    def reset(self):
        """清空状态。每次发出新请求前必须调用：避免上一条响应的残留
        字节串进新请求的匹配。同时重置模式判定（下一次可重新自动识别）。"""
        self._buf.clear()
        self._multi_acc = bytearray()
        self._in_multi = False
        self._expect_len = 0
        self._next_sn = 1
        self._mode = self.MODE_UNKNOWN

    @property
    def mode(self) -> str:
        """当前判定模式（调试/日志用）"""
        return {self.MODE_UNKNOWN: "unknown",
                self.MODE_ISOTP: "isotp",
                self.MODE_RAW: "raw"}.get(self._mode, "unknown")

    def feed(self, data: bytes) -> list[bytes]:
        """喂入字节，返回本次可判定的完整消息列表"""
        if data:
            self._buf += data
        if len(self._buf) > self.MAX_BUFFER:
            if self._mode == self.MODE_RAW:
                # 裸 hex 用于前缀匹配：超出上限时保留「头部」（匹配只需要开头），
                # 丢弃尾部，避免每次追加都重新裁掉开头导致前缀丢失
                del self._buf[self.MAX_BUFFER:]
            else:
                # ISO-TP 流式解析：丢弃最旧的头部字节，保留尾部新数据
                del self._buf[:len(self._buf) - self.MAX_BUFFER]

        out: list[bytes] = []
        while True:
            msg = self._try_parse_one()
            if msg is self._RETRY:
                # 多帧中断后缓冲里是新消息起点：继续解析而非等待新数据
                continue
            if msg is None:
                break
            out.append(msg)
            if self._mode == self.MODE_RAW:
                # 裸 hex 模式返回的是「缓冲快照」而非消费型消息，
                # 继续循环会得不到新结果 → 每轮 feed 只返回一次快照
                break
        return out

    # ---- 内部解析 ----

    def _try_parse_one(self) -> bytes | object | None:
        """解析一条消息。

        返回 bytes=完整消息；None=数据不足需等待更多字节；
        _RETRY=本次无消息但缓冲已前进，调用方应继续解析。
        """
        buf = self._buf
        if not buf:
            return None

        # 裸 hex 模式：本次消息内不再尝试 ISO-TP，直接返回累积快照
        if self._mode == self.MODE_RAW:
            return bytes(buf)

        # 多帧进行中：只接受连续帧
        if self._in_multi:
            return self._parse_continuation()

        if not self._auto_detect:
            self._mode = self.MODE_ISOTP
            return self._parse_pci()

        if self._looks_like_isotp():
            self._mode = self.MODE_ISOTP
            return self._parse_pci()

        # 判定为裸 hex：切换到透传模式并返回累积快照
        self._mode = self.MODE_RAW
        return bytes(buf)

    def _looks_like_isotp(self) -> bool:
        """根据首字节 PCI 与长度自洽性判定是否 ISO-TP 帧

        只做保守判定：宁可判成裸 hex，也不要把裸数据误当 ISO-TP 拆坏。
        """
        buf = self._buf
        first = buf[0]
        pci_type = (first >> 4) & 0x0F

        if pci_type == 0x0:
            # 单帧：长度 1..7，且缓冲里已经凑够该长度的可能性大
            length = first & 0x0F
            if length == 0:
                # 可能是 Escape SF（0x00 + 长度字节，FD 的 8~62 字节单帧），
                # 也可能只是裸 hex 数据里的一个 0x00。只有长度字节也到齐、
                # 且落在合法区间时才认作 ISO-TP；否则维持「裸 hex」判定，
                # 避免把 0x00 开头的裸数据误拆。
                if len(buf) < 2:
                    return True        # 等长度字节到齐再判定
                esc_len = buf[1]
                if esc_len == 0 or esc_len > 62:
                    return False       # 非法 Escape 长度 → 裸 hex
                return True
            if length > 7:
                return False
            # 数据还没到齐时不能判定为「非 ISO-TP」，先按 ISO-TP 等着
            return True

        if pci_type == 0x1:
            if len(buf) < 2:
                # 只收到 0x1N 一个字节：无法判定，先按 ISO-TP 等待
                return True
            total = ((first & 0x0F) << 8) | buf[1]
            # 首帧长度必须 > 7（否则该用单帧）且不超过上限
            return 7 < total <= self.MAX_MSG_LEN

        if pci_type == 0x2:
            # 孤立的连续帧：无法判定，按 ISO-TP 处理（内部会丢弃）
            return True

        if pci_type == 0x3:
            # 流控帧：可能是设备回显，丢弃该字节
            return True

        return False           # 0x4..0xF 非法 → 裸 hex

    def _parse_pci(self) -> bytes | None:
        """按 ISO-TP PCI 解析（调用方已确认模式）

        用循环跳过非法/孤立帧，不做自递归：线路噪声或裸 hex 误入 ISO-TP
        模式时，缓冲里可能有成千上万个连续非法字节，逐字节递归会加深
        调用栈直至 RecursionError（Python 无尾调用优化），把一次脏数据
        变成整轮诊断失败。
        """
        buf = self._buf
        while buf:
            first = buf[0]
            pci_type = (first >> 4) & 0x0F

            if pci_type == 0x0:
                length = first & 0x0F
                if length == 0:
                    # Escape SF（首字节 0x00，第二字节才是长度）。串口桥接的
                    # FD 设备可能这样发 8~62 字节的单帧。旧实现把 0x00 当
                    # 「长度 0 无意义」逐字节丢弃，后续载荷会被 auto_detect
                    # 判成裸 hex，凭空吐出一条垃圾消息给上层匹配。
                    if len(buf) < 2:
                        return None            # 长度字节未到齐
                    esc_len = buf[1]
                    if esc_len == 0:
                        del buf[:2]            # 长度 0 无意义，跳过这两个字节
                        continue
                    if len(buf) < 2 + esc_len:
                        return None            # 数据未到齐
                    msg = bytes(buf[2:2 + esc_len])
                    del buf[:2 + esc_len]
                    return msg
                if length > 7:
                    del buf[:1]
                    continue
                if len(buf) < length + 1:
                    return None        # 数据未到齐
                msg = bytes(buf[1:1 + length])
                del buf[:1 + length]
                return msg

            if pci_type == 0x1:
                if len(buf) < 2:
                    return None
                total = ((first & 0x0F) << 8) | buf[1]
                if total <= 7 or total > self.MAX_MSG_LEN:
                    # 长度不自洽：丢弃该字节继续
                    del buf[:1]
                    continue
                # 首帧的可用载荷最多 6 字节（首帧 PCI 占 2 字节）
                need = min(6, total)
                if len(buf) < 2 + need:
                    return None        # 首帧载荷未到齐
                self._multi_acc = bytearray(buf[2:2 + need])
                del buf[:2 + need]
                self._expect_len = total - need
                if self._expect_len <= 0:
                    # 长度刚好 6 以内（总长 <= 6 但 > 7 不成立，此处仅兜底）
                    self._in_multi = False
                    return bytes(self._multi_acc)
                self._in_multi = True
                self._next_sn = 1
                return self._parse_continuation()

            if pci_type in (0x2, 0x3):
                # 孤立的连续帧 / 流控帧：整帧丢弃（首字节 + 最多 7 字节载荷）。
                # 只删首字节会让剩余载荷留在缓冲里被当成裸 hex 解析，
                # 从而凭空「造」出一条垃圾消息交给上层。
                del buf[:min(8, len(buf))]
                continue

            del buf[:1]         # 0x4..0xF 非法 PCI
        return None

    def _parse_continuation(self) -> bytes | object | None:
        """拼接连续帧，凑满长度后返回完整消息

        返回 None=数据未到齐；_RETRY=序列被打断但缓冲区已指向新消息
        起点（调用方继续解析）；bytes=完整消息。
        """
        buf = self._buf
        while self._expect_len > 0:
            if len(buf) < 2:
                return None                    # 帧头未到齐
            first = buf[0]
            if ((first >> 4) & 0x0F) != 0x2:
                # 期望连续帧却拿到别的类型：多帧序列被新消息打断。
                # CF 总是整帧消费，buf[0] 必然落在帧边界——此处的首字节
                # 是下一条新消息的起点，不能随已废响应一起清掉（否则
                # 粘包场景下第二条合法消息会丢）。只重置多帧状态，
                # 返回 RETRY 让 feed 同轮继续从 buf[0] 解析新帧。
                self._abort_multi(preserve_buffer=True)
                return self._RETRY
            if self._strict_sn:
                sn = first & 0x0F
                if sn != (self._next_sn & 0x0F):
                    self._abort_multi()
                    return None
            else:
                # 非严格模式也要查序号跳变：丢帧后继续拼接会得到
                # 「长度对得上但内容错位」的数据，比直接丢弃危险得多
                sn = first & 0x0F
                if sn != (self._next_sn & 0x0F):
                    logger.warning(
                        "ISO-TP 连续帧序号跳变：期望 %d 实际 %d，丢弃本次多帧",
                        self._next_sn & 0x0F, sn)
                    self._abort_multi()
                    return None
            need = min(7, self._expect_len)
            if len(buf) < 1 + need:
                return None                    # 数据未到齐
            self._multi_acc += buf[1:1 + need]
            del buf[:1 + need]
            self._expect_len -= need
            self._next_sn = (self._next_sn + 1) & 0x0F
        self._in_multi = False
        msg = bytes(self._multi_acc)
        self._multi_acc = bytearray()
        return msg

    def _abort_multi(self, preserve_buffer: bool = False):
        """放弃当前多帧拼接，清空已收载荷。

        多帧中断意味着已收载荷都属于这条已废响应，必须丢弃；若保留，
        会被后续解析当成合法数据（表现为收到莫名响应）。

        preserve_buffer=True：不清空 _buf 的剩余字节。仅用于「帧类型
        改变」场景——此时 buf[0] 是新消息的帧边界，粘包的第二条消息
        应继续解析。序号跳变场景仍必须清空：丢帧后位置不可信，残留
        载荷被误解析比丢弃更危险。
        """
        self._in_multi = False
        self._expect_len = 0
        self._multi_acc = bytearray()
        if not preserve_buffer:
            self._buf.clear()
