"""周立功（ZLG）CAN 服务：zlgcan (Rust 扩展) 适配层

用 PyPI 的 `zlgcan` 包操作 ZLG 硬件（USBCANFD-100U/200U/800U/MINI 等）。
ISO-TP 收发、线程模型、异步封装全部继承自 BaseCanService，本模块只做适配。

与 TOSUN 的差异：
- 无需 ctypes 结构体/函数签名绑定：zlgcan 已用 ctypes + Rust 封装好
- ZCanBus 本身继承 can.BusABC，`send()` 收 can.Message，`recv()` 返回 can.Message
- bitrate 单位是 bps，本服务对外的 baudrate 是 kbps，需 ×1000
- 没有设备枚举 API（pyd 里无 ScanDevice）：设备由用户在 UI 里选型号 + 通道
- 需要外部 `library/` 目录（含 zlgcan.dll 与 bitrate.cfg.yaml），
  wheel 里不含，需从 rust-can 仓库的 zlg-lib 分支获取并随包分发
- 通道数由型号决定（100U=1/200U=2/800U=8/MINI=1），无需试连探测

驱动常驻策略：与 TOSUN 一致——运行期只 shutdown bus，绝不卸载
zlgcan_driver.pyd。虽然它是 Rust 扩展（理论上卸载比 Delphi VCL 安全），
但运行期卸载收益为零、风险不为零，统一只在 shutdown() 里释放。
"""

import ctypes
import logging
import os
import threading
from ctypes import wintypes
from typing import Any

from .base_can_service import BaseCanService
from .can_models import CanDevice, IsoTpConfig

logger = logging.getLogger("超级ADB.ZlgCanService")


# 型号 -> (device_type, 通道数)
# device_type 取自 zlgcan.ZCANDeviceType；通道数用于 UI 与探测
ZLG_MODELS: dict[str, tuple[int, int]] = {
    "USBCANFD-100U": (42, 1),
    "USBCANFD-200U": (41, 2),
    "USBCANFD-400U": (76, 4),
    "USBCANFD-800U": (59, 8),
    "USBCANFD-MINI": (43, 1),
    "USBCAN-2E-U": (21, 2),       # 经典 CAN，非 FD
}

# UI 下拉展示用（保持插入顺序）
ZLG_MODEL_NAMES = list(ZLG_MODELS)


def model_devices() -> list[CanDevice]:
    """按型号表构造「虚拟」设备条目

    zlgcan 没有设备枚举 API：UI 让用户先选型号再选通道，实际存在性
    在打开设备时才验证。不依赖驱动，因此配置弹窗里切换厂商时可在
    UI 线程同步调用。
    """
    out: list[CanDevice] = []
    for name, (dtype, nch) in ZLG_MODELS.items():
        out.append(CanDevice(
            name=name,
            vendor=ZlgCanService.VENDOR,
            serial="",              # ZLG 无序列号可读
            device_type=dtype,      # 复用字段存 ZCANDeviceType
            hw_index=0,             # 同型号第一台
            extra={"channel_count": nch, "model": name},
        ))
    return out


class ZlgCanService(BaseCanService):
    """周立功 CAN 硬件服务：zlgcan 包适配"""

    VENDOR = "zlg"

    # library 根目录搜索顺序：环境变量 -> 程序目录/library -> 已知安装位置
    # 目录布局必须是 zlgcan Rust 驱动要求的 library 结构（见 _is_valid_library）。
    # 注意：不能指向 ZCANPRO 安装目录——那是 32 位官方 DLL 与 Rust 驱动
    # 的加载方式不兼容，会导致打开设备时报 os error 126。
    LIBRARY_ENV = "SUPERADB_ZLGCAN_LIBRARY"
    # 额外的已知安装位置。默认留空：优先走环境变量与程序目录，
    # 不写死任何机器相关的绝对路径。
    KNOWN_LIBRARY_PATHS: tuple[str, ...] = ()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._zlgcan = None            # 懒加载的 zlgcan 模块
        self._import_error: str | None = None
        self._bus: Any = None          # ZCanBus 实例
        self._bus_device_type: int | None = None
        self._bus_hw_index: int = 0
        self._rx_lock = threading.Lock()

    # ================= 驱动加载 =================

    def _is_valid_library(self, path: str) -> bool:
        """判断是否是 zlgcan Rust 驱动所需的 library 根目录

        目录布局（见 zlgcan 包 README）：
            library/
              bitrate.cfg.yaml
              windows/x86_64/zlgcan.dll

        **不能**指向 ZCANPRO 安装目录：那套库是 32 位的官方 DLL，
        与 zlgcan 的 Rust 驱动加载方式不兼容，误用会在打开设备时抛
        「Could not open library ... os error 126」。因此以
        bitrate.cfg.yaml 是否存在作为判据（它是 Rust 驱动独有且必需的
        配置文件），再校验当前平台的 zlgcan.dll 确实存在。
        """
        if not os.path.isdir(path):
            return False
        if not os.path.isfile(os.path.join(path, "bitrate.cfg.yaml")):
            return False
        return self._platform_dll(path) is not None

    @staticmethod
    def _platform_dll(path: str) -> "str | None":
        """返回该 library 根目录下当前平台对应的 zlgcan 动态库路径"""
        import sys
        if sys.platform == "win32":
            bits = "x86_64" if sys.maxsize > 2 ** 32 else "x86"
            sub = ("windows", bits, "zlgcan.dll")
        elif sys.platform == "darwin":
            return None
        else:
            import platform
            machine = platform.machine().lower()
            bits = "aarch64" if machine in ("aarch64", "arm64") else "x86_64"
            sub = ("linux", bits, "libzlgcan.so")
        p = os.path.join(path, *sub)
        return p if os.path.isfile(p) else None

    def _project_roots(self) -> list[str]:
        """可能存放随包 library 的根目录（按优先级）

        打包后的路径差异：PyInstaller onedir 把 datas 放在 _internal 下，
        而 sys._MEIPASS 指向该目录；onefile 则解压到临时目录。两种都用
        sys._MEIPASS 兜底，否则打包后永远找不到随包分发的 library。
        单独成方法是为了测试能把「项目里真实存在的 library」屏蔽掉。
        """
        import sys
        roots = []
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            roots.append(meipass)
        # 源码运行时的项目根（services -> core -> app -> proj）
        here = os.path.dirname(os.path.abspath(__file__))
        roots.append(os.path.dirname(os.path.dirname(os.path.dirname(here))))
        if getattr(sys, "frozen", False):
            roots.append(os.path.dirname(os.path.abspath(sys.executable)))
        return roots

    def _find_library(self) -> str | None:
        """定位 zlgcan Rust 驱动所需的 library 根目录

        该目录必须包含 bitrate.cfg.yaml 与 windows|linux/<arch>/zlgcan.dll
        （布局见 _is_valid_library）。优先用环境变量显式指定，其次程序目录
        下的 library，最后是已知安装位置。
        """
        env = os.environ.get(self.LIBRARY_ENV)
        if env and self._is_valid_library(env):
            return env

        for root in self._project_roots():
            for sub in (("library",), ("_internal", "library")):
                path = os.path.join(root, *sub)
                if self._is_valid_library(path):
                    return path
        for path in self.KNOWN_LIBRARY_PATHS:
            if self._is_valid_library(path):
                return path
        return None

    def _load_driver(self) -> None:
        """基类钩子：导入 zlgcan（幂等，失败抛 RuntimeError）

        只导入模块，不打开设备——设备打开在 _open_hardware 里。
        """
        if self._zlgcan is not None:
            return
        if self._import_error:
            raise RuntimeError(self._import_error)
        try:
            import zlgcan
        except Exception as e:
            self._import_error = (
                f"导入 zlgcan 失败: {e}。请执行 "
                f"pip install zlgcan python-can 并准备 library 目录")
            raise RuntimeError(self._import_error) from e
        self._zlgcan = zlgcan
        logger.info("zlgcan 模块已加载")

    # ================= 设备枚举 =================

    def _enumerate_devices(self) -> list[CanDevice]:
        """zlgcan 没有设备枚举 API，按型号表返回「虚拟」设备条目

        UI 让用户先选型号，再选通道。这里返回全部已知型号，
        由 UI 侧选择后传回 open()。hardware 上的实际存在性在
        _open_hardware 打开设备时才验证。
        """
        return model_devices()

    def _available_channels(self, device: CanDevice) -> int:
        """通道数由型号决定，无需试连探测"""
        n = device.channel_count()
        if n > 0:
            return n
        # 兜底：按 device_type 反查型号表
        for _name, (dtype, nch) in ZLG_MODELS.items():
            if dtype == device.device_type:
                return nch
        return 0

    # ================= 连接管理 =================

    # USBCANFD.dll 在 OpenDevice 入口先 CreateMutexW 一个按 device_type
    # 命名的互斥体，若已存在（ERROR_ALREADY_EXISTS=183）就直接返回 0，
    # 既不打开设备也不打日志。该互斥体在「重复打开」等异常路径上不会被
    # 释放，导致本进程此后永远打不开设备（表现为 ZCAN_OpenDevice 恒返回 0，
    # 耗时 0.x ms）。这里在打开前后主动清理本进程残留的同名句柄。
    # 值取自 DLL 内的格式串；未列出的型号（800U 等 USBCANFD 系列）走默认名。
    _MUTEX_NAMES: dict[int, str] = {
        85: "ZLGUSBCANFD800_%d",
        86: "ZLGBG_%d", 87: "ZLGBG_%d",
        77: "ZLGCANFDDTU_%d", 81: "ZLGCANFDDTU_%d",
        80: "ZLGCANFDBRIDGE_%d",
    }
    _DEFAULT_MUTEX_NAME = "ZLGUSBCANFD_%d"

    @staticmethod
    def _release_stale_mutex(device_type: int, hw_index: int) -> None:
        """关闭本进程内 USBCANFD.dll 遗留的命名互斥体句柄

        DLL 只在正常 Close 路径释放该互斥体；一旦出现过「互斥体已存在」
        的重复打开，后续 Open 会永久失败。这里枚举自身句柄，把同名句柄
        关掉再重试，无需重启进程。失败静默——清理不了就按原逻辑报错。
        """
        tmpl = ZlgCanService._MUTEX_NAMES.get(
            device_type, ZlgCanService._DEFAULT_MUTEX_NAME)
        target = tmpl % hw_index
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            ntdll = ctypes.WinDLL("ntdll")
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            k32.CreateMutexW.argtypes = [
                ctypes.c_void_p, wintypes.BOOL, ctypes.c_wchar_p]
            k32.CreateMutexW.restype = wintypes.HANDLE
            k32.DuplicateHandle.argtypes = [
                wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD,
                wintypes.BOOL, wintypes.DWORD]
            k32.DuplicateHandle.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            ntdll.NtQueryObject.argtypes = [
                wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p,
                wintypes.ULONG, ctypes.POINTER(wintypes.ULONG)]
            me = wintypes.HANDLE(k32.GetCurrentProcess())
        except OSError:
            return

        # 快速路径：互斥体没被占用就无需扫描句柄表。CreateMutexW 返回
        # ERROR_ALREADY_EXISTS 才说明本进程确实残留了同名句柄。
        # 设备不在线时 Open 同样返回 0，此时无残留，省掉数万次系统调用。
        ctypes.set_last_error(0)
        probe = k32.CreateMutexW(None, False, target)
        already = ctypes.get_last_error() == 183
        if probe:
            k32.CloseHandle(probe)
        if not already:
            return

        class _UNICODE_STRING(ctypes.Structure):
            _fields_ = [("Length", wintypes.USHORT),
                        ("MaximumLength", wintypes.USHORT),
                        ("Buffer", ctypes.c_void_p)]

        class _OBJECT_NAME_INFORMATION(ctypes.Structure):
            _fields_ = [("Name", _UNICODE_STRING)]

        class _OBJECT_TYPE_INFORMATION(ctypes.Structure):
            _fields_ = [("TypeName", _UNICODE_STRING)]

        closed = 0
        for handle_value in range(4, 0x40000, 4):
            src = wintypes.HANDLE(handle_value)
            dup = wintypes.HANDLE()
            if not k32.DuplicateHandle(me, src, me, ctypes.byref(dup),
                                       0, False, 0x00000002):
                continue
            try:
                nbuf = ctypes.create_string_buffer(1024)
                nret = wintypes.ULONG(0)
                # 先查对象类型（ObjectTypeInformation=2）：NtQueryObject 对
                # 同步命名管道句柄会永久阻塞（内核等待管道状态），只有
                # Mutant 才值得再查名字
                if ntdll.NtQueryObject(dup, 2, nbuf, 1024,
                                       ctypes.byref(nret)) != 0:
                    continue
                otype = _OBJECT_TYPE_INFORMATION.from_address(
                    ctypes.addressof(nbuf))
                if not otype.TypeName.Buffer or not otype.TypeName.Length:
                    continue
                if ctypes.wstring_at(
                        otype.TypeName.Buffer,
                        otype.TypeName.Length // 2) != "Mutant":
                    continue

                nret = wintypes.ULONG(0)
                if ntdll.NtQueryObject(dup, 1, nbuf, 1024,
                                       ctypes.byref(nret)) != 0:
                    continue
                info = _OBJECT_NAME_INFORMATION.from_address(
                    ctypes.addressof(nbuf))
                if not info.Name.Buffer or not info.Name.Length:
                    continue
                name = ctypes.wstring_at(info.Name.Buffer, info.Name.Length // 2)
                if name.rsplit("\\", 1)[-1] != target:
                    continue
            finally:
                k32.CloseHandle(dup)
            k32.CloseHandle(src)
            closed += 1

        if closed:
            logger.info("已清理 %d 个残留互斥体句柄: %s", closed, target)

    @staticmethod
    def _usb_device_present() -> bool:
        """USB 总线上是否存在 ZLG 设备（VID_3068）

        设备不在线时 ZCAN_OpenDevice 同样返回 0，与「互斥体残留」表现
        完全一样，DLL 不给任何区分性提示。这里查 PnP 让错误信息能指明
        真实原因，避免用户反复怀疑代码。
        """
        try:
            import subprocess
            ps = ("(Get-CimInstance Win32_PnPEntity | "
                  "Where-Object { $_.DeviceID -like '*VID_3068*' } | "
                  "Measure-Object).Count")
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps],
                capture_output=True, text=True, timeout=8,
                creationflags=0x08000000)  # CREATE_NO_WINDOW
            return int((out.stdout or "0").strip() or 0) > 0
        except Exception:
            return True   # 查不出来就不要误导用户

    def _describe_open_failure(self, exc: Exception) -> str:
        """把 DLL 的裸 ret=0 翻译成可操作的原因"""
        msg = f"打开 ZLG 设备失败: {exc}"
        if "ret = 0" not in str(exc):
            return msg
        if not self._usb_device_present():
            return (msg + "。USB 总线上未检测到 ZLG 设备"
                    "（VID_3068），请确认设备已插好、驱动已安装")
        return (msg + "。设备在线但打开被拒绝，通常是本进程或其它进程"
                "（如 ZCANPRO）仍占用设备，请关闭其它 CAN 工具后重试")

    def _open_hardware(self, device: CanDevice, hw_channel: int,
                       baudrate_kbps: int, config: IsoTpConfig) -> None:
        """基类钩子：构造 ZCanBus 打开设备

        失败抛 RuntimeError。ZCanBus 的 configs 是「每通道一条配置」，
        列表下标即硬件通道号（zlgcan 内部按 enumerate(configs) 建通道），
        因此必须按 hw_channel 补齐前面的占位配置——只传 [cfg] 会让配置
        永远绑定到通道 1，选 CAN2/CAN3 时收发都落在通道 1 上。
        """
        zlgcan = self._zlgcan
        if zlgcan is None:
            raise RuntimeError("zlgcan 模块未加载")

        libpath = self._find_library()
        if not libpath:
            raise RuntimeError(
                "未找到 zlgcan 的 library 目录（需含 zlgcan.dll 与 "
                "bitrate.cfg.yaml）。\n"
                "目录布局要求：\n"
                "  library/\n"
                "    bitrate.cfg.yaml\n"
                "    windows/x86_64/zlgcan.dll\n"
                f"可用环境变量 {self.LIBRARY_ENV} 显式指定该目录；"
                "注意不要指向 ZCANPRO 安装目录（那是 32 位官方 DLL，"
                "与本驱动不兼容）")

        device_type = device.device_type
        if not device_type:
            raise RuntimeError(f"未知的 ZLG 型号: {device.name}")

        nch = self._available_channels(device)
        if nch > 0 and hw_channel >= nch:
            raise RuntimeError(
                f"{device.name} 只有 {nch} 个 CAN 通道，"
                f"无法使用 CAN{hw_channel + 1}")

        # kbps -> bps。ZCanChlCfgPy 的 bitrate 单位是 bps，
        # 传 500 会被当成 500bps 导致通信完全失败且无明确报错
        bitrate_bps = int(baudrate_kbps) * 1000

        cfg: dict[str, Any] = {
            "bitrate": bitrate_bps,
            "resistance": 1,      # 启用内置终端电阻
        }
        if config.use_fd:
            cfg["chl_type"] = zlgcan.ZCanChlType.CANFD_ISO
            # 数据域波特率 = 仲裁域 × 4（500k 仲裁 / 2M 数据，ISO CAN FD
            # 最通用的组合）。倍率必须与 TOSUN 侧和 UI 文案一致：同一份
            # 配置在不同适配器上跑出不同实际速率，会让"能连不能通信"的
            # 故障极难定位（用户以为是驱动问题）。
            cfg["dbitrate"] = bitrate_bps * 4

        # 下标 = 硬件通道号：目标通道前的占位也必须给合法配置，
        # 否则 zlgcan 在 enumerate(configs) 时就少建了通道
        configs = [dict(cfg) for _ in range(hw_channel)] + [cfg]

        # 打开前先清掉本进程可能残留的同名互斥体（上次异常退出/重复打开遗留）
        self._release_stale_mutex(device_type, device.hw_index)

        try:
            bus = zlgcan.ZCanBus(
                device_type=device_type,
                device_index=device.hw_index,
                libpath=libpath,
                configs=configs,
            )
        except Exception:
            # DLL 抛错时不会释放已创建的互斥体，清掉后再试一次，
            # 否则本次失败会让后续所有重连永久返回 0
            self._release_stale_mutex(device_type, device.hw_index)
            try:
                bus = zlgcan.ZCanBus(
                    device_type=device_type,
                    device_index=device.hw_index,
                    libpath=libpath,
                    configs=configs,
                )
            except Exception as e2:
                self._release_stale_mutex(device_type, device.hw_index)
                raise RuntimeError(self._describe_open_failure(e2)) from e2

        with self._rx_lock:
            self._bus = bus
            self._bus_device_type = device_type
            self._bus_hw_index = device.hw_index
        logger.info("ZLG 设备已打开: %s ch%d @%dkbps",
                    device.name, hw_channel + 1, baudrate_kbps)

    def _close_hardware(self) -> None:
        """基类钩子：关闭 bus，但保留 zlgcan 模块常驻（见模块 docstring）"""
        with self._rx_lock:
            bus = self._bus
            self._bus = None
            device_type = self._bus_device_type
            hw_index = self._bus_hw_index
            self._bus_device_type = None
            self._bus_hw_index = 0
        if bus is not None:
            try:
                bus.shutdown()
            except Exception:
                logger.exception("关闭 ZLG 设备异常")
            # Close 后 DLL 未必释放命名互斥体，不清理会导致无法重连
            if device_type:
                self._release_stale_mutex(device_type, hw_index or 0)

    # ================= 发送 =================

    def _transmit_locked(self, can_id: int, frame: bytes) -> bool:
        """发一帧原始 CAN 帧（调用方已持 _write_lock）"""
        with self._rx_lock:
            bus = self._bus
        if bus is None:
            self._fail("ZLG 设备未打开，无法发送")
            return False

        try:
            import can
        except Exception as e:
            self._fail(f"导入 python-can 失败: {e}")
            return False

        is_fd = self._config.use_fd
        try:
            msg = can.Message(
                arbitration_id=can_id,
                data=frame,
                is_extended_id=can_id > 0x7FF,
                is_fd=is_fd,
                # 必须显式指定通道：zlgcan 的 send() 从 msg.channel 取通道号，
                # 默认 None 会被驱动当成通道 0，选 CAN2/CAN3 时帧发到错误通道
                channel=self._hw_channel,
                check=True,      # 让 python-can 校验 dlc/长度一致性
            )
            bus.send(msg)
            return True
        except Exception as e:
            self._fail(f"ZLG 发送失败: {e}")
            return False

    # ================= 接收 =================

    def _drain_rx(self) -> list[tuple[int, bytes, bool]]:
        """基类钩子：从 ZCanBus 取走本轮所有帧

        用公开 API `recv(timeout=0)` 而非私有 rx_queue/poll_received_messages：
        timeout=0 时 ZCanBus 会先轮询一次硬件 FIFO，队列仍空就立刻返回 None，
        不会阻塞——基类的轮询线程自己控制节奏（无帧时 sleep 5ms）。
        依赖私有成员的话，zlgcan 一升级内部结构就会静默失效。

        is_tx 恒为 False：ZCanBus 默认不把自发帧放进接收队列
        （ZCanTxMode.NORMAL，非 SELF_SR），因此无需过滤回显。

        只交付本机所用通道的帧：ZCanBus 的接收队列汇总所有已配置通道，
        不过滤会把其他通道的报文当作本通道诊断响应（ID 恰好匹配时尤甚）。
        """
        with self._rx_lock:
            bus = self._bus
        if bus is None:
            return []

        target = self._hw_channel
        out: list[tuple[int, bytes, bool]] = []
        # 单轮上限防止驱动异常时死循环（正常一轮远少于 1000 帧）
        for _ in range(1000):
            try:
                msg = bus.recv(timeout=0)
            except Exception:
                break
            if msg is None:
                break
            if msg.is_error_frame:
                continue
            # 通道过滤只针对显式带通道号的帧：channel 为 None（部分驱动
            # 版本不填）或属性缺失时按本通道处理，避免整轮接收被吞掉
            msg_ch = getattr(msg, "channel", None)
            if msg_ch is not None and int(msg_ch) != target:
                continue
            data = bytes(msg.data) if msg.data else b""
            out.append((int(msg.arbitration_id), data, False))
        return out
