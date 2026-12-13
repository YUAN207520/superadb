"""同星（TOSUN）CAN 服务：TSMaster.dll 驱动适配层

用 TSMaster.dll 直接操作 TOSUN 硬件（TC1034 等）。ISO-TP 收发、线程模型、
异步封装全部继承自 BaseCanService，本模块只负责 SDK 适配。

对 DiagTestService 需要提供的接口（由基类实现）：
- is_open() -> bool
- send(text, hex_mode=True, append_newline=False) -> bool
- rx_bytes: Signal(bytes)           收到完整应用层消息时发射
- request_raw_bytes() / release_raw_bytes()

与串口的差异：CAN 的 rx_bytes 发射的是「去掉 ISO-TP 帧头后的应用层负载」，
即 50 03 00 32 01 F4 而不是 06 50 03 00 32 01 F4。这样 IsoTpAssembler 在
auto_detect 模式下会命中裸 hex 透传分支，前缀匹配正常工作。

线程模型（基类负责起线程，本类提供单个轮询体）：
- _poll_thread：后台轮询 tsfifo_receive_can_msgs，负责 ISO-TP 重组、发流控
- send() 由调用线程同步执行（底层 transmit 是异步入队，耗时极短）

**驱动常驻约定**：TSMaster 是 Delphi VCL 实现，finalize + FreeLibrary 后
VCL 残留的窗口类/消息回调/定时器指针仍会被主线程消息泵触发，跳到已卸载
代码段执行 -> DEP 违规（0xc0000005 且 ExceptionInformation[0]=8）或
0xc000041d，进程静默闪退且无 Python 日志。因此：
- 探测结束、连接失败、用户断开  -> 只 disconnect（_release_sdk）
- 进程退出                      -> 才 finalize + 释放（_finalize_sdk）
"""

import logging
import os
from ctypes import (
    POINTER,
    Structure,
    byref,
    c_bool,
    c_char,
    c_char_p,
    c_float,
    c_int16,
    c_int32,
    c_int64,
    c_uint8,
)

from .base_can_service import BaseCanService

# 厂商无关的数据类与常量已迁至 can_models.py，此处 re-export 以保持
# 现有 import 路径（diag_panel / can_config_dialog / 测试）不变
from .can_models import (
    _DLCCODE_TO_LEN,
    _FD_LEN_TO_CODE,
    CANDIDATE_BAUDRATES,
    DEVICE_SUBTYPES,
    ISOTP_MAX_LEN,
    ISOTP_STMIN_DEFAULT,
    ISOTP_TIMEOUT,
    MAX_FC_WAIT,
    CanDevice,
    IsoTpConfig,
    _fd_len_code,
)

# 显式声明 re-export：这些名字本模块内不使用，但对外必须可见
# （diag_panel / can_config_dialog / 测试仍从本模块 import）
__all__ = [
    "APP_CAN",
    "CANDIDATE_BAUDRATES",
    "DEVICE_SUBTYPES",
    "ISOTP_MAX_LEN",
    "ISOTP_STMIN_DEFAULT",
    "ISOTP_TIMEOUT",
    "MAX_FC_WAIT",
    "TLIBCAN",
    "TLIBCANFD",
    "TS_USB_DEVICE",
    "_DLCCODE_TO_LEN",
    "_FD_LEN_TO_CODE",
    "CanDevice",
    "IsoTpConfig",
    "TLIBHWInfo",
    "TosunCanService",
    "_fd_len_code",
]

logger = logging.getLogger("超级ADB.TosunCanService")

# TSMaster SDK 枚举常量（取自官方 TSEnum.py）
APP_CAN = 0
TS_USB_DEVICE = 3


class TLIBHWInfo(Structure):
    """硬件信息（与 SDK 结构一致，_pack_=1）"""

    _pack_ = 1
    _fields_ = [
        ("FDeviceType", c_int32),
        ("FDeviceIndex", c_int32),
        ("FVendorName", c_char * 32),
        ("FDeviceName", c_char * 32),
        ("FSerialString", c_char * 64),
    ]


class TLIBCAN(Structure):
    """CAN 报文结构（与 SDK 一致，_pack_=1）"""

    _pack_ = 1
    _fields_ = [
        ("FIdxChn", c_uint8),
        ("FProperties", c_uint8),
        ("FDLC", c_uint8),
        ("FReserved", c_uint8),
        ("FIdentifier", c_int32),
        ("FTimeUs", c_int64),
        ("FData", c_uint8 * 8),
    ]


class TLIBCANFD(Structure):
    """CAN FD 报文结构（与 SDK 一致，_pack_=1）"""

    _pack_ = 1
    _fields_ = [
        ("FIdxChn", c_uint8),
        ("FProperties", c_uint8),
        ("FDLC", c_uint8),
        ("FFDLC", c_uint8),
        ("FIdentifier", c_int32),
        ("FTimeUs", c_int64),
        ("FData", c_uint8 * 64),
    ]


class TosunCanService(BaseCanService):
    """同星 CAN 硬件服务：TSMaster.dll 适配

    ISO-TP / 锁 / 异步模板由 BaseCanService 提供，本类实现 SDK 钩子。
    """

    VENDOR = "tosun"

    DLL_SUBDIR = os.path.join("bin64", "TSMaster.dll")
    # 兜底安装位置：环境变量 SUPERADB_TSMASTER_HOME 优先（见 _find_dll），
    # 不写死任何机器相关的绝对路径。
    TSMASTER_ENV = "SUPERADB_TSMASTER_HOME"
    PROBE_TIMEOUT = 3.0       # 单通道探测超时秒

    def __init__(self, parent=None):
        super().__init__(parent)
        self._lib = None
        self._dll_error: str | None = None
        self._initialized = False
        self._app_channel = 0
        # 接收缓冲区预分配复用（见 _drain_rx 说明）。不随连接变化，
        # 在构造时一次性分配，轮询线程只做 size 重置。
        self._rx_buf_cc = (TLIBCAN * 200)()
        self._rx_size_cc = c_int32(200)
        self._rx_buf_fd = (TLIBCANFD * 100)()
        self._rx_size_fd = c_int32(100)
        # 异常 FDLC 日志限流：这是接收热路径，结构体不匹配时会每帧触发，
        # 不限流会瞬间刷爆日志文件（掩盖真正有用的信息）
        self._fdcl_warn_left = 5
        # 异常回填 count 的日志限流（同上，接收热路径）
        self._count_warn_left = 5

    # ---- DLL 加载 ----

    def _find_dll(self) -> str | None:
        """按注册表 -> 已知安装目录 -> 同目录 的顺序定位 TSMaster.dll"""
        try:
            import winreg
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                 r"Software\TOSUN\TSMaster")
            i = 0
            while True:
                try:
                    name, val, _ = winreg.EnumValue(key, i)
                except OSError:
                    break
                if name == "bin64":
                    winreg.CloseKey(key)
                    cand = os.path.join(val, "TSMaster.dll")
                    if os.path.exists(cand):
                        return cand
                    break
                i += 1
            else:
                winreg.CloseKey(key)
        except Exception:
            pass

        env_home = os.environ.get(self.TSMASTER_ENV)
        if env_home:
            cand = os.path.join(env_home, self.DLL_SUBDIR)
            if os.path.exists(cand):
                return cand
        local = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "TSMaster.dll")
        if os.path.exists(local):
            return local
        return None

    def _load_driver(self) -> None:
        """基类钩子：确保 SDK 已加载（幂等，失败抛 RuntimeError）"""
        self._load_lib()

    def _load_lib(self):
        """懒加载 DLL 并绑定函数签名，返回 CDLL 对象"""
        if self._lib is not None:
            return self._lib
        if self._dll_error:
            raise RuntimeError(self._dll_error)

        path = self._find_dll()
        if not path:
            self._dll_error = ("未找到 TSMaster.dll。请确认已安装 TSMaster，"
                               "或把 TSMaster.dll 放到程序目录")
            raise RuntimeError(self._dll_error)

        try:
            import ctypes
            d = os.path.dirname(path)
            if hasattr(os, "add_dll_directory"):
                try:
                    os.add_dll_directory(d)
                except Exception:
                    pass
            os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            lib = ctypes.WinDLL(path)
        except Exception as e:
            self._dll_error = f"加载 TSMaster.dll 失败: {e}"
            raise RuntimeError(self._dll_error) from e

        self._bind(lib)
        self._lib = lib
        logger.info("TSMaster.dll 已加载: %s", path)
        return lib

    def _bind(self, lib):
        """绑定本服务用到的所有 API 签名"""

        def R(name, restype, argtypes):
            fn = getattr(lib, name)
            fn.restype = restype
            fn.argtypes = argtypes
            return fn

        R("initialize_lib_tsmaster", c_int32, [c_char_p])
        R("finalize_lib_tsmaster", None, [])
        R("tsapp_set_can_channel_count", c_int32, [c_int32])
        R("tsapp_set_mapping_verbose", c_int32,
          [c_char_p, c_int32, c_int32, c_char_p, c_int32, c_int32,
           c_int32, c_int32, c_bool])
        R("tsapp_del_mapping_verbose", c_int32, [c_char_p, c_int32, c_int32])
        R("tsapp_configure_baudrate_can", c_int32,
          [c_int32, c_float, c_bool, c_bool])
        R("tsapp_configure_baudrate_canfd", c_int32,
          [c_int32, c_float, c_float, c_int16, c_int16, c_bool])
        R("tsapp_connect", c_int32, [])
        R("tsapp_disconnect", c_int32, [])
        R("tsapp_get_error_description", c_int32,
          [c_int32, POINTER(c_char_p)])
        R("tsapp_enumerate_hw_devices", c_int32, [POINTER(c_int32)])
        R("tsapp_get_hw_info_by_index", c_int32,
          [c_int32, POINTER(TLIBHWInfo)])
        R("tsfifo_enable_receive_fifo", None, [])
        R("tsfifo_clear_can_receive_buffers", c_int32, [c_int32])
        R("tsfifo_receive_can_msgs", c_int32,
          [POINTER(TLIBCAN), POINTER(c_int32), c_int32, c_int32])
        R("tsfifo_receive_canfd_msgs", c_int32,
          [POINTER(TLIBCANFD), POINTER(c_int32), c_int32, c_int32])
        R("tsapp_transmit_can_async", c_int32, [POINTER(TLIBCAN)])
        R("tsapp_transmit_canfd_async", c_int32, [POINTER(TLIBCANFD)])

    def _ensure_initialized(self, lib):
        """初始化 SDK（幂等）。返回是否成功"""
        if self._initialized:
            return True
        rc = lib.initialize_lib_tsmaster(b"SuperADB")
        if rc != 0:
            self._fail(f"SDK 初始化失败 (rc={rc}): {self._errdesc(rc)}")
            return False
        self._initialized = True
        return True

    # ---- 设备枚举 ----

    def _enumerate_devices(self) -> list[CanDevice]:
        """基类钩子：枚举 TOSUN USB 硬件"""
        lib = self._load_lib()
        out: list[CanDevice] = []
        # 枚举前必须先初始化 SDK，否则返回 0 个设备
        if not self._ensure_initialized(lib):
            return out

        count = c_int32(0)
        rc = lib.tsapp_enumerate_hw_devices(byref(count))
        if rc != 0:
            self._fail(f"枚举设备失败 (rc={rc}): {self._errdesc(rc)}")
            return out
        for i in range(count.value):
            info = TLIBHWInfo()
            if lib.tsapp_get_hw_info_by_index(i, byref(info)) != 0:
                continue
            name = self._decode(info.FDeviceName)
            # 只保留 TOSUN USB 设备（排除 Vector / 虚拟设备）
            if info.FDeviceType != TS_USB_DEVICE:
                continue
            out.append(CanDevice(
                name=name,
                vendor=self.VENDOR,
                serial=self._decode(info.FSerialString),
                device_type=info.FDeviceType,
                hw_index=info.FDeviceIndex,
            ))
        return out

    @staticmethod
    def _decode(raw: bytes) -> str:
        data = raw.split(b"\x00")[0]
        for enc in ("utf-8", "gbk", "latin-1"):
            try:
                return data.decode(enc)
            except Exception:
                continue
        return repr(data)

    # ---- 硬件通道探测 ----

    def _available_channels(self, device: CanDevice) -> int:
        """TOSUN 通道数未知（需真实试探），返回探测上限"""
        return self.MAX_PROBE_CHANNELS

    def probe_channels_sync(self, device: CanDevice, max_channel: int = 8,
                            baudrate: int | None = None) -> list[bool]:
        """真实试探每个通道是否可用作 CAN（排除 FlexRay）

        为什么要探测：TOSUN 设备（如 4 通道的 TC1034）里部分通道是
        FlexRay。SDK 没有「查询硬件通道类型」的 API，只能试映射 +
        connect，看是否返回 81（Invalid application channel mapping）。
        connect 本身可能阻塞（驱动层等待），必须在工作线程调用。

        调用方（基类 probe_can_channels）已持生命周期锁并检查未连接。
        """
        lib = self._load_lib()
        baud = int(baudrate if baudrate else self._baudrate)
        results = [False] * max_channel
        if not self._ensure_initialized(lib):
            return results

        subtype = device.subtype()
        if subtype <= 0:
            self._fail(f"不支持的设备型号: {device.name}")
            return results

        try:
            for ch in range(max_channel):
                results[ch] = self._probe_one_channel(
                    lib, device, subtype, ch, baud)
        except Exception as e:
            logger.exception("探测 CAN 通道异常")
            self._fail(f"探测 CAN 通道异常: {e}")
        finally:
            # 探测过程会 connect，必须断开并清理映射，否则后续正式连接
            # 会因"已连接"失败
            try:
                lib.tsapp_disconnect()
                lib.tsapp_del_mapping_verbose(b"SuperADB", APP_CAN, 0)
            except Exception:
                pass
        # 探测只 disconnect，绝不 finalize/卸载 DLL：Delphi VCL 运行时
        # 残留的回调指针在 DLL 被卸载后会被消息泵触发导致进程闪退
        # （详见模块 docstring）。SDK 保持 initialized，open() 直接复用
        return results

    def _probe_one_channel(self, lib, device: "CanDevice", subtype: int,
                           hw_channel: int, baudrate: int) -> bool:
        """单通道探测（需在带超时的工作线程里跑）"""
        try:
            lib.tsapp_set_can_channel_count(1)
            lib.tsapp_del_mapping_verbose(b"SuperADB", APP_CAN, 0)
            rc = lib.tsapp_set_mapping_verbose(
                b"SuperADB", APP_CAN, 0,
                device.name.encode("utf-8"), TS_USB_DEVICE,
                subtype, device.hw_index, hw_channel, True)
            if rc != 0:
                return False
            rc = lib.tsapp_configure_baudrate_can(
                0, float(baudrate), False, True)
            if rc != 0:
                return False
            rc = lib.tsapp_connect()
            if rc != 0:
                return False
            lib.tsapp_disconnect()
            return True
        except Exception as e:
            logger.debug("探测通道 %d 异常: %s", hw_channel, e)
            return False

    # ---- 连接管理 ----

    def _open_hardware(self, device: CanDevice, hw_channel: int,
                       baudrate_kbps: int, config: IsoTpConfig) -> None:
        """基类钩子：映射通道 + 配波特率 + connect + 启用接收 FIFO

        失败抛 RuntimeError（基类负责 emit error 与清理）。
        """
        lib = self._load_lib()
        self._app_channel = 0
        app_channel = self._app_channel

        if not self._ensure_initialized(lib):
            raise RuntimeError(self.last_error or "SDK 初始化失败")

        lib.tsapp_set_can_channel_count(app_channel + 1)
        lib.tsapp_del_mapping_verbose(b"SuperADB", APP_CAN, app_channel)

        subtype = device.subtype()
        if subtype <= 0:
            raise RuntimeError(
                f"不支持的设备型号: {device.name}。"
                f"已知型号: {', '.join(DEVICE_SUBTYPES)}")

        rc = lib.tsapp_set_mapping_verbose(
            b"SuperADB", APP_CAN, app_channel,
            device.name.encode("utf-8"), TS_USB_DEVICE,
            subtype, device.hw_index, hw_channel, True)
        if rc != 0:
            raise RuntimeError(
                f"通道映射失败 (rc={rc}): {self._errdesc(rc)}")

        if config.use_fd:
            rc = lib.tsapp_configure_baudrate_canfd(
                app_channel, float(baudrate_kbps),
                float(baudrate_kbps * 4), 0, 0, True)
        else:
            rc = lib.tsapp_configure_baudrate_can(
                app_channel, float(baudrate_kbps), False, True)
        if rc != 0:
            raise RuntimeError(
                f"波特率配置失败 (rc={rc}): {self._errdesc(rc)}")

        rc = lib.tsapp_connect()
        if rc != 0:
            raise RuntimeError(
                f"连接硬件失败 (rc={rc}): {self._errdesc(rc)}")

        lib.tsfifo_enable_receive_fifo()
        lib.tsfifo_clear_can_receive_buffers(app_channel)

    def _close_hardware(self) -> None:
        """基类钩子：断开硬件，但让 SDK 与 DLL 常驻进程（见模块 docstring）"""
        self._release_sdk()

    def _finalize_driver(self) -> None:
        """基类钩子：进程退出专用，finalize SDK 并彻底释放 DLL"""
        self._finalize_sdk()

    def _release_sdk(self):
        """断开硬件连接，但让 SDK 与 DLL 常驻进程

        为什么这里绝不 finalize、绝不清 _lib：见模块 docstring 的
        「驱动常驻约定」。中间态只 disconnect，复用已有初始化。
        """
        lib = self._lib
        if lib is None:
            return
        try:
            lib.tsapp_disconnect()
        except Exception:
            pass

    def _finalize_sdk(self):
        """进程退出专用：finalize SDK 并彻底释放 DLL

        只允许在 shutdown() 里调用——此刻应用即将终止，即使 VCL 残留
        回调指针失效也不会再有消息泵去触发它。
        """
        lib = self._lib
        if lib is None:
            return
        if self._initialized:
            try:
                lib.finalize_lib_tsmaster()
            except Exception:
                pass
            self._initialized = False
        # 清引用让 ctypes 释放 DLL。必须在 finalize 之后、且此后不再
        # 调用任何 tsapp_*/tsfifo_* 接口。
        self._lib = None

    # ---- 发送 ----

    def _transmit_locked(self, can_id: int, frame: bytes) -> bool:
        lib = self._lib
        cfg = self._config
        # SDK 未加载（close 后残留调用/初始化失败后误触发）时 lib 为 None，
        # 直接调 lib.tsapp_* 会抛 AttributeError 冒到调用方，掩盖真实原因
        if lib is None:
            self._fail("CAN SDK 未加载，无法发送")
            return False
        if cfg.use_fd:
            msg = TLIBCANFD()
            msg.FIdxChn = self._app_channel
            msg.FProperties = 0x01   # bit0=1 => TX
            msg.FIdentifier = can_id
            # FD 的 FFDLC(实际字节数) 与 FDLC(DLC 编码 0~15) 是两个字段。
            # 之前把 FDLC 直接写成 64 属于非法编码值，硬件会拒发或发出畸形帧。
            n_bytes, dlc_code = _fd_len_code(len(frame))
            padded = frame + bytes([cfg.pad_byte]) * (n_bytes - len(frame))
            msg.FFDLC = n_bytes
            msg.FDLC = dlc_code
            for i, b in enumerate(padded[:n_bytes]):
                msg.FData[i] = b
            rc = lib.tsapp_transmit_canfd_async(byref(msg))
        else:
            msg = TLIBCAN()
            msg.FIdxChn = self._app_channel
            msg.FProperties = 0x01
            msg.FIdentifier = can_id
            # 经典 CAN 载荷上限 8 字节。上层 ISO-TP 切帧不会超过它（SF≤7+1、
            # CF≤7+1、FC=3），但若是别处误传超长帧，静默截断会把尾部数据
            # 无声丢掉，比直接报错难排查得多
            if len(frame) > 8:
                self._fail(
                    f"经典 CAN 帧超长（{len(frame)} > 8 字节），已拒绝发送")
                return False
            padded = frame + bytes([cfg.pad_byte]) * (8 - len(frame))
            msg.FDLC = 8
            for i, b in enumerate(padded):
                msg.FData[i] = b
            rc = lib.tsapp_transmit_can_async(byref(msg))

        if rc != 0:
            self._fail(f"发送失败 (rc={rc}): {self._errdesc(rc)}")
            return False
        return True

    # ---- 接收 ----

    def _drain_rx(self) -> list[tuple[int, bytes, bool]]:
        """基类钩子：从接收 FIFO 取走本轮所有帧

        返回 [(can_id, payload, is_tx)]。is_tx 来自 SDK 的 FProperties
        bit0——TOSUN 会把自发帧也放进 FIFO，必须靠它过滤。

        缓冲区在实例上预分配复用：轮询线程 5ms 一轮（约 200 轮/秒），
        每轮新建 ctypes 数组会产生可观的分配压力（TLIBCAN 200 个结构体
        约 20KB，FD 侧再 100 个）。数组只作为 SDK 的写入目标，每轮都会被
        size 覆盖实际长度，复用不会串味。
        """
        lib = self._lib
        if lib is None:
            return []

        out: list[tuple[int, bytes, bool]] = []
        app_channel = self._app_channel

        buf = self._rx_buf_cc
        size = self._rx_size_cc
        size.value = len(buf)
        if lib.tsfifo_receive_can_msgs(
                buf, byref(size), app_channel, 1) == 0:
            # SDK 若异常回填超出容量的数量，clamp 后再遍历，避免 buf[i] 越界。
            # 下界必须显式夹到 0：size 是 c_int32，驱动/SDK 版本不匹配时可能
            # 回填负数，此时 range(负数) 为空 → 所有帧被静默丢弃，
            # 表现为「CAN 一直无数据」却查不出原因。
            count = self._clamp_count(size.value, len(buf), "CAN")
            for i in range(count):
                m = buf[i]
                if m.FProperties & 0x80:
                    continue          # 错误帧
                is_tx = bool(m.FProperties & 0x01)
                # FDLC 理论范围 0~8；SDK 结构不匹配时可能读到
                # 未初始化值，clamp 避免 FData 越界崩溃接收线程。
                # 但静默 clamp 会掩盖结构体/驱动版本不匹配，表现为
                # "载荷莫名被截断"，这里留一条 warning 便于诊断
                n = m.FDLC if 0 <= m.FDLC <= 8 else 8
                if not (0 <= m.FDLC <= 8) and self._fdcl_warn_left > 0:
                    self._fdcl_warn_left -= 1
                    logger.warning(
                        "TOSUN 回填异常 FDLC=%s（应在 0~8），已按 8 字节处理；"
                        "可能是驱动/SDK 结构体版本不匹配（此提示最多 5 条）",
                        m.FDLC)
                out.append((m.FIdentifier & 0x1FFFFFFF,
                            bytes(m.FData[:n]), is_tx))

        if self._config.use_fd:
            buf_fd = self._rx_buf_fd
            size_fd = self._rx_size_fd
            size_fd.value = len(buf_fd)
            if lib.tsfifo_receive_canfd_msgs(
                    buf_fd, byref(size_fd), app_channel, 1) == 0:
                count_fd = self._clamp_count(
                    size_fd.value, len(buf_fd), "CANFD")
                for i in range(count_fd):
                    m = buf_fd[i]
                    if m.FProperties & 0x80:
                        continue
                    is_tx = bool(m.FProperties & 0x01)
                    # FFDLC = 真实字节数(0~64)，FDLC = DLC 编码值(0~15)。
                    # 优先 FFDLC；异常值回退到 DLC 码换算表
                    n = m.FFDLC
                    if not (0 <= n <= 64):
                        code = m.FDLC & 0x0F
                        n = (code if code <= 8
                             else _DLCCODE_TO_LEN.get(code, 8))
                    out.append((m.FIdentifier & 0x1FFFFFFF,
                                bytes(m.FData[:n]), is_tx))
        return out

    # ---- 工具 ----

    def _clamp_count(self, raw: int, capacity: int, tag: str) -> int:
        """把 SDK 回填的帧数夹到 [0, capacity]。

        SDK 结构体版本不匹配时可能回填负数或超大值：
        - 超大值：直接 range() 会 buf[i] 越界 -> 崩溃接收线程
        - 负数：range(负数) 为空 -> 所有帧被静默丢弃，
          表现为「CAN 一直无数据」却查不到原因（最隐蔽的一种）
        因此下界与上界都要夹，并对异常值留一条限流告警。
        """
        if raw < 0 or raw > capacity:
            if self._count_warn_left > 0:
                self._count_warn_left -= 1
                logger.warning(
                    "%s SDK 回填异常帧数=%s（应在 0~%s），已 clamp；"
                    "可能是驱动/SDK 结构体版本不匹配（此提示最多 5 条）",
                    tag, raw, capacity)
            return 0 if raw < 0 else capacity
        return raw

    def _errdesc(self, code: int) -> str:
        lib = self._lib
        if lib is None:
            return f"code {code}"
        try:
            s = c_char_p()
            lib.tsapp_get_error_description(c_int32(code), byref(s))
            return (s.value or b"").decode("utf-8", "replace") or f"code {code}"
        except Exception:
            return f"code {code}"
