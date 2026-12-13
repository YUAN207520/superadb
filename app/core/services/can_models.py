"""CAN 服务厂商无关的数据模型与常量

这些内容在 TOSUN / ZLG 两种硬件驱动之间完全通用：ISO-TP 参数、CAN FD
长度编码规则、设备描述对象。放在独立模块里，避免各厂商服务实现互相
import（也避免 can_models <-> tosun_can_service 的循环依赖）。

FDLC 编码规则属于 ISO 11898-1（CAN FD 协议层），不是某家厂商的约定，
所以 _fd_len_code / _FD_LEN_TO_CODE / _DLCCODE_TO_LEN 放在这里。
"""


# 波特率候选值（单位 kbps）。UI 直接展示为 "500k"，各驱动负责换算成
# 自己 SDK 需要的单位（ZLG 用 bps，需 x1000）。
CANDIDATE_BAUDRATES = [500, 250, 125, 1000, 100]

# ISO-TP 参数
ISOTP_STMIN_DEFAULT = 0.0    # 连续帧最小间隔秒（0 = 不延时）
ISOTP_TIMEOUT = 1.0          # 多帧重组超时秒
ISOTP_MAX_LEN = 4095

# 收到 ECU 连续 WAIT 流控帧超过这个次数就判定为拒绝，中止本次发送。
# 正常 ECU 最多回 1~2 次
MAX_FC_WAIT = 5

# TOSUN TC 系列设备型号 -> 子类型编号（TLIB_TS_Device_Sub_Type）。
# 表本身是纯数据，放在这里便于 CanDevice.subtype() 使用；ZLG 设备不在
# 表中，subtype() 返回 0（ZLG 侧从不调用该方法）。
DEVICE_SUBTYPES = {
    "TC1034": 15, "TC1016": 11, "TC1018": 16, "TC1011": 5, "TC1012": 12,
    "TC1013": 13, "TC1014": 8, "TC1026": 10, "TC1001": 3, "TC1002": 7,
    "TC1113": 20, "TC1114": 21, "TC1034Pro": 43, "TC1034ProPlus": 47,
}

# CAN FD 合法载荷长度（字节）→ DLC 编码值
_FD_LEN_TO_CODE = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 5, 6: 6, 7: 7, 8: 8,
                   12: 9, 16: 10, 20: 11, 24: 12, 32: 13, 48: 14, 64: 15}
# 反向表：DLC 编码值 → 实际字节数（接收侧 FFDLC 异常时回退用）
_DLCCODE_TO_LEN = {v: k for k, v in _FD_LEN_TO_CODE.items()}


def _fd_len_code(n: int):
    """把期望字节数映射到 CAN FD 的 (实际字节数, DLC 编码)

    FD 只支持 0~8、12、16、20、24、32、48、64 这几种长度，其余长度必须
    向上取到最近的合法值，否则硬件拒发。
    """
    if n <= 8:
        return n, n
    for size in (12, 16, 20, 24, 32, 48, 64):
        if n <= size:
            return size, _FD_LEN_TO_CODE[size]
    return 64, 15


class CanDevice:
    """枚举到的 CAN 硬件（厂商无关描述对象）

    字段语义按厂商复用：
    - vendor="tosun"：serial=设备序列号，device_type=TLIBHWInfo.FDeviceType，
      hw_index=硬件通道序号
    - vendor="zlg"：serial=""（ZLG SDK 无枚举接口），device_type=ZCANDeviceType
      常量，hw_index=device_index
    - extra：厂商私有扩展（如 ZLG 的通道数、TOSUN 的 subtype）
    """

    def __init__(self, name: str, vendor: str, serial: str,
                 device_type: int, hw_index: int,
                 extra: dict | None = None):
        self.name = name
        self.vendor = vendor
        self.serial = serial
        self.device_type = device_type
        self.hw_index = hw_index
        self.extra = dict(extra) if extra else {}

    def label(self) -> str:
        if self.serial:
            return f"{self.name} ({self.vendor}) SN:{self.serial}"
        return f"{self.name} ({self.vendor})"

    def subtype(self) -> int:
        """TOSUN 专用：TC 型号 -> TLIB_TS_Device_Sub_Type；其他厂商返回 0"""
        return DEVICE_SUBTYPES.get(self.name, 0)

    def channel_count(self) -> int:
        """该设备可用 CAN 通道数（ZLG 由型号表提供；TOSUN 返回 0 表示未知）"""
        return int(self.extra.get("channel_count", 0) or 0)


class IsoTpConfig:
    """ISO-TP 参数"""

    def __init__(self, req_id: int = 0x725, res_id: int = 0x7A5,
                 func_id: int = 0x7DF, use_fd: bool = False,
                 pad_byte: int = 0x00):
        self.req_id = req_id
        self.res_id = res_id
        self.func_id = func_id
        self.use_fd = use_fd
        self.pad_byte = pad_byte

    @property
    def max_single_frame(self) -> int:
        """单帧 SF 能承载的最大应用层字节数

        经典 CAN：SF 长度只能占 PCI 低 4 位，上限 7 字节。
        CAN FD：ISO 15765-2:2016 新增 Escape 形式（首字节 0x00 +
        长度字节），SF_DL 可到 62（2+62=64，正好顶满 FD 载荷）。
        该范围必须走 SF：标准规定 FF 只用于 FF_DL > 62，16~62 字节
        若用 FF 承载属于协议违规，严格实现的 ECU 会整条拒收。
        另外 FD 的 8~15 字节也**只能**用 Escape SF（低 4 位表达不了），
        所以 ECU 必然已支持该形式，取 62 不引入新的能力要求。
        """
        return 62 if self.use_fd else 7
