"""
ADB 服务
路径解析、设备探测、命令执行
封装 AdbExecutor，向其他服务提供统一接口
"""

import logging
import re
import shlex
import subprocess
import threading
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ...infrastructure.system.adb_executor import AdbExecutor, CompletedResult, RawResult
from .config_service import ConfigService

if TYPE_CHECKING:
    from .adb_backend import AdbBackend

logger = logging.getLogger("超级ADB.AdbService")


@dataclass
class DisplayInfo:
    """屏幕信息"""
    display_id: str
    width: int = 0
    height: int = 0
    is_primary: bool = False
    is_secure: bool = False

    @property
    def resolution(self) -> str:
        if self.width and self.height:
            return f"{self.width}x{self.height}"
        return "未知"

    @property
    def label(self) -> str:
        """下拉框显示文本"""
        if self.is_primary:
            tag = "主屏"
        else:
            tag = "副屏"
        secure = " [安全]" if self.is_secure and not self.is_primary else ""
        res = f"  {self.resolution}" if self.width and self.height else ""
        return f"{tag} {self.display_id}{secure}{res}"


class AdbService:
    """ADB 命令执行与设备探测服务"""

    def __init__(self, config_service: ConfigService,
                 backend: "AdbBackend | None" = None):
        """backend 为空时用默认的 AdbExecutor；测试可注入 fake 后端"""
        self._config_service = config_service
        self._executor: AdbBackend = backend or AdbExecutor()

    def resolve_adb_path(self) -> str | None:
        """
        解析 adb 可执行文件路径
        优先：配置中保存的路径
        其次：系统 PATH
        找不到返回 None
        """
        custom = self._config_service.get_adb_path()
        return self._executor.find_adb(custom)

    def is_available(self) -> bool:
        """ADB 是否可用"""
        return self.resolve_adb_path() is not None

    def validate_path(self, path: str) -> bool:
        """校验 ADB 路径是否可用"""
        return self._executor.validate_path(path)

    # 前置校验的统一文案：各服务（截图/录屏/monkey/内存写入/控制台）共用，
    # 避免同一含义的错误提示散落成多种措辞
    MSG_NO_ADB = "ADB 不可用，请在设置中配置 adb 路径"
    MSG_NO_DEVICE = "未检测到已连接的 ADB 设备，请检查 USB 连接"

    def ensure_ready(self, device: str | None = None,
                     timeout: int = 10) -> str | None:
        """检查 ADB 与设备是否就绪。

        返回错误文案（可直接 emit 给用户）；一切就绪返回 None。
        把「is_available → get_devices → 目标设备在线」三步样板集中到一处，
        各服务只需 `err = self._adb.ensure_ready(device); if err: ... return`。
        注意：本方法会起 adb 子进程，必须在工作线程调用。
        """
        if not self.is_available():
            return self.MSG_NO_ADB
        devices = self.get_devices(timeout=timeout)
        if not devices:
            return self.MSG_NO_DEVICE
        if device and device not in devices:
            return f"设备 {device} 不在线，请重新选择"
        return None

    def get_devices(self, timeout: int = 30) -> list[str]:
        """
        获取已连接设备序列号列表
        执行 `adb devices`，解析输出去掉头部与 offline 行
        """
        adb = self.resolve_adb_path()
        if not adb:
            return []

        result = self._executor.run([adb, "devices"], timeout=timeout)
        if result.returncode != 0:
            logger.warning(f"adb devices 失败: {result.stderr}")
            return []

        devices = []
        for line in result.stdout.splitlines():
            line = line.strip()
            # 跳过头部 "List of devices attached" 和空行
            if not line or line.startswith("List of devices"):
                continue
            parts = line.split()
            # 格式： serial  device/unauthorized/offline
            if len(parts) >= 2 and parts[1] == "device":
                devices.append(parts[0])
        return devices

    def parse_command_text(self, command_text: str) -> list[str]:
        """
        将用户输入的指令文本解析为参数列表
        支持引号包裹包含空格的参数
        """
        try:
            # Windows 路径兼容：POSIX 模式 shlex 会把非引号前的 \ 当转义符吞掉，
            # `push C:\Users\a\b.apk` 被静默解析成 C:Usersab.apk。
            # 改用 posix=False 分词（\ 保持字面量），再剥除成对的外层引号，
            # 使带引号参数与原 POSIX 行为一致（如 shell "pm grant ..." 整体传参）
            tokens = shlex.split(command_text, posix=False)

            def _strip_quotes(tok: str) -> str:
                if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
                    return tok[1:-1]
                return tok

            return [_strip_quotes(t) for t in tokens]
        except ValueError as e:
            # 引号不配对等输入错误：转为 RuntimeError，与 build_command 的
            # 其他错误类型一致，调用方（run_command 等）已有 except RuntimeError 分支
            raise RuntimeError(
                f"指令格式错误（检查引号是否配对）: {e}") from e

    def build_command(self, command_text: str, device: str | None = None) -> list[str]:
        """
        从用户输入指令文本构建完整 adb 调用参数列表
        若文本已以 adb 开头，则去掉 adb 前缀重新拼装（保证用配置路径）
        安全：使用 shlex.split + Popen(shell=False) 避免 PC 端 shell 注入；
              adb shell 子命令的参数由设备端 shell 执行，属于用户预期行为
        """
        adb = self.resolve_adb_path()
        if not adb:
            raise RuntimeError("ADB 路径未配置")

        # 校验设备序列号合法性（仅允许字母、数字、点、连字符、冒号、下划线）
        if device and not re.match(r'^[a-zA-Z0-9._:\-]+$', device):
            raise RuntimeError(f"设备序列号包含非法字符: {device}")

        args = self.parse_command_text(command_text)
        # 去掉用户输入中可能自带的 adb 前缀
        if args and args[0].lower() in ("adb", "adb.exe"):
            args = args[1:]

        # 防止用户通过 adb 级别的 -s 参数绕过设备选择
        # 只剥离 shell 子命令之前出现的 -s（adb 选项层），不剥离 shell 后的参数
        # （shell 后的 -s 可能是设备端命令参数，如 pm list packages -s 表示系统包）
        adb_opts_end = len(args)
        for i, a in enumerate(args):
            if a == "shell" or a == "exec-out":
                adb_opts_end = i
                break
        adb_opts = args[:adb_opts_end]
        sub_cmd = args[adb_opts_end:]

        if device and "-s" in adb_opts:
            # 逐个校验所有 -s：只检查第一个是不够的——adb 自身以**最后
            # 一个** -s 为准，若用户写了 `-s <已选> -s <别的>`，逐项剥离
            # 会把后者悄悄去掉，实际操作对象变成已选设备，与用户输入
            # 语义不符且完全无提示。宁可报错让用户改，也不猜意图。
            i = 0
            while i < len(adb_opts):
                if adb_opts[i] != "-s":
                    i += 1
                    continue
                if i + 1 >= len(adb_opts):
                    raise RuntimeError("-s 后缺少设备序列号")
                val = adb_opts[i + 1]
                if val != device:
                    raise RuntimeError(
                        f"命令中的 -s {val} 与已选设备 {device} 冲突，"
                        "请移除命令里的 -s 或改用该设备")
                # 等于已选设备：剥离（后面统一由 device 补 -s）
                adb_opts = adb_opts[:i] + adb_opts[i + 2:]
                # 不递增 i：删除后同一位置可能是下一个 -s

        args = adb_opts + sub_cmd

        # 组装 [adb_path, [-s device], args...]
        full = [adb]
        if device:
            full += ["-s", device]
        full += args
        return full

    def run_command(self, command_text: str, device: str | None = None,
                    timeout: int | None = None,
                    tag: str | None = None) -> CompletedResult:
        """
        同步执行一条 ADB 指令文本
        timeout 为 None 时取设置页的「ADB 命令超时」（默认 30s）
        tag 标记进程归属，调用 adb_executor.terminate_tag(tag) 可定向中断阻塞中的命令
        """
        if timeout is None:
            timeout = self._config_service.get_adb_timeout()
        try:
            full_args = self.build_command(command_text, device)
        except RuntimeError as e:
            return CompletedResult(returncode=-2, stdout="", stderr=str(e))
        return self._executor.run(full_args, timeout=timeout, tag=tag)

    def execute_async(self, command_text: str, device: str | None,
                      on_done, thread_name: str = "AdbConsole"):
        """在后台线程执行一条 ADB 指令文本，完成后回调 on_done(returncode, output)。

        on_done 必传（无默认值）：静默丢弃执行结果比抛 TypeError 更难排查。

        ensure_ready / run_command 都是同步 adb 子进程（最长数十秒），
        放 UI 线程会冻结界面，故统一在此起线程。on_done 在工作线程调用，
        UI 层应在回调里 emit 信号（跨线程 queued）而非直接改控件。

        output 已格式化：stdout 去尾换行；有 stderr 时加 "[stderr] " 前缀
        另起一行；两者皆空为 "(无输出)"。returncode=-1 表示前置检查失败
        或抛异常（此时 output 以 "[错误] " / "[异常] " 开头）。
        """
        def _worker():
            try:
                err = self.ensure_ready()
                if err:
                    on_done(-1, f"[错误] {err}")
                    return
                # 不传 timeout：由 AdbService 取设置页的「ADB 命令超时」
                result = self.run_command(command_text, device=device)
                parts = []
                if result.stdout:
                    parts.append(result.stdout.rstrip())
                if result.stderr:
                    parts.append(f"[stderr] {result.stderr.rstrip()}")
                on_done(result.returncode, "\n".join(parts) if parts else "(无输出)")
            except Exception as e:
                logger.exception("执行 ADB 指令失败")
                on_done(-1, f"[异常] {e}")

        t = threading.Thread(target=_worker, daemon=True, name=thread_name)
        t.start()
        return t

    def run_command_popen(self, command_text: str, device: str | None = None, drain: bool = True) -> subprocess.Popen | None:
        """
        异步执行（用于长任务如录屏、bugreport）
        drain=False 时调用方需自行读取 stdout 管道
        adb 可执行文件缺失时（build_command 失败）抛出 RuntimeError；
        Popen 本身失败（如 FileNotFoundError）时由 executor.popen 返回 None
        """
        try:
            full_args = self.build_command(command_text, device)
        except RuntimeError as e:
            raise RuntimeError(f"ADB 命令构建失败: {e}") from e
        return self._executor.popen(full_args, drain=drain)

    def run_command_args(self, args: list[str], device: str | None = None,
                         timeout: int | None = None,
                         tag: str | None = None) -> CompletedResult:
        """同步执行一条已拆分好的 adb 参数列表（args 不含 adb 前缀与 -s）。

        与 run_command 的区别：参数已是列表，不做 shlex 拆分——本地路径
        含空格时不受 POSIX/Windows 引号语义差异影响（shlex.quote 在
        Windows 下会破坏含空格路径）。设备序列号同样做白名单校验。
        timeout 为 None 时取设置页的「ADB 命令超时」。
        """
        if timeout is None:
            timeout = self._config_service.get_adb_timeout()
        adb = self.resolve_adb_path()
        if not adb:
            raise RuntimeError("ADB 路径未配置")
        if device and not re.match(r'^[a-zA-Z0-9._:\-]+$', device):
            raise RuntimeError(f"设备序列号包含非法字符: {device}")
        full = [adb]
        if device:
            full += ["-s", device]
        full += args
        return self._executor.run(full, timeout=timeout, tag=tag)

    def run_args_raw(self, args: list[str], device: str | None = None,
                     timeout: int | None = 30) -> RawResult:
        """同步执行已拆分的 adb 参数列表，返回未解码输出。

        与 run_command_args 的差别仅在于不解码 stdout/stderr：调用方
        需要自行控制解码方式时使用（如 scrcpy 查询 SDK 版本、提取
        push 失败详情）。设备序列号同样做白名单校验。
        """
        adb = self.resolve_adb_path()
        if not adb:
            raise RuntimeError("ADB 路径未配置")
        if device and not re.match(r'^[a-zA-Z0-9._:\-]+$', device):
            raise RuntimeError(f"设备序列号包含非法字符: {device}")
        full = [adb]
        if device:
            full += ["-s", device]
        full += args
        return self._executor.run_raw(full, timeout=timeout)

    def get_display_ids(self, device: str | None = None, timeout: int = 15) -> list[DisplayInfo]:
        """
        获取设备屏幕 ID 列表（screencap -d 使用此编号）
        screencap -d 需要的是 SurfaceFlinger display ID，不是 dumpsys display 的 displayId
        通过 dumpsys SurfaceFlinger --display-id 获取可用 ID
        通过 dumpsys display 获取分辨率和类型信息做映射
        返回 DisplayInfo 列表，按 display_id 去重保序
        """
        # 1. 从 SurfaceFlinger 获取 screencap -d 可用的 display ID
        result_sf = self.run_command("shell dumpsys SurfaceFlinger --display-id", device=device, timeout=timeout)
        sf_ids = []  # [(sf_id, hwc_idx), ...]
        if result_sf.returncode == 0 and result_sf.stdout:
            # 格式: "Display 129 (HWC display 0): invalid EDID"
            for line in result_sf.stdout.splitlines():
                line = line.strip()
                m = re.match(r'Display\s+(\d+)\s*\(HWC display (\d+)\)', line)
                if m:
                    sf_ids.append((m.group(1), int(m.group(2))))

        if not sf_ids:
            # SurfaceFlinger 不输出时不能回退到 dumpsys display 的 ID——
            # 那是 DisplayManager 编号体系，与 screencap -d 需要的 SF ID 不同，
            # 传错会导致截图失败。返回空列表，调用方（main_controller
            # _worker 的 sf_ids=[] 分支）已按空列表处理
            return []

        # 2. 从 dumpsys display 获取分辨率和主屏标记
        result_dp = self.run_command("shell dumpsys display", device=device, timeout=timeout)
        dp_infos = {}
        if result_dp.returncode == 0 and result_dp.stdout:
            dp_infos = self._parse_display_info_dict(result_dp.stdout)

        # 3. 合并：只保留在 dumpsys display 中存在物理对应关系的屏幕
        # SF 返回的所有 display（含虚拟），dp_infos 只含物理屏幕（INTERNAL/EXTERNAL）
        result = []
        for sf_id, hwc_idx in sf_ids:
            # 只有 dumpsys display 中有对应 displayId 的才是物理屏幕
            info = dp_infos.get(str(hwc_idx))
            if info is None:
                continue  # 虚拟显示器，跳过
            result.append(DisplayInfo(
                display_id=sf_id,
                width=info.get('width', 0),
                height=info.get('height', 0),
                is_primary=info.get('is_primary', hwc_idx == 0),
                is_secure=info.get('is_secure', False),
            ))

        # 主屏排第一位
        result.sort(key=lambda d: (0 if d.is_primary else 1, d.display_id))
        return result

    def get_mirror_display_ids(self, device: str | None = None,
                               timeout: int = 15) -> list['DisplayInfo']:
        """获取投屏（scrcpy）可用的屏幕列表。

        scrcpy v1.25 的 display_id 参数是 DisplayManager 的 displayId
        （dumpsys display 的 displayId N），不是 SurfaceFlinger 的 HWC
        编号——两者编号体系不同（如车机 DM: 0/2，SF HWC: 0/1）。
        传错体系会导致 server 端 InvalidDisplayIdException 启动即崩。
        直接解析 dumpsys display 的 DisplayManager ID，确保可用。
        """
        result = self.run_command("shell dumpsys display", device=device,
                                  timeout=timeout)
        if result.returncode != 0 or not result.stdout:
            return []
        ids = self._parse_display_info(result.stdout)
        ids.sort(key=lambda d: (0 if d.is_primary else 1, d.display_id))
        return ids

    @staticmethod
    def _parse_display_info_dict(text: str) -> dict:
        """从 dumpsys display 输出解析为 {displayId: {width, height, is_primary, is_secure}} dict"""
        viewport_block = re.compile(r'DisplayViewport\{([^}]*)\}', re.DOTALL)
        secure_re = re.compile(
            r'mBaseDisplayInfo=DisplayInfo\{[^}]*displayId\s+(\d+)[^}]*\}',
            re.DOTALL
        )
        viewports = {}
        for m in viewport_block.finditer(text):
            block = m.group(1)
            did_m = re.search(r'displayId=(\d+)', block)
            if not did_m:
                continue
            did = did_m.group(1)
            dw_m = re.search(r'deviceWidth=(\d+)', block)
            dh_m = re.search(r'deviceHeight=(\d+)', block)
            type_m = re.search(r'type=(\w+)', block)
            vtype = type_m.group(1) if type_m else ''
            if vtype and vtype not in ('INTERNAL', 'EXTERNAL'):
                continue
            if did not in viewports:
                viewports[did] = {
                    'width': int(dw_m.group(1)) if dw_m else 0,
                    'height': int(dh_m.group(1)) if dh_m else 0,
                    'is_primary': vtype == 'INTERNAL',
                    'is_secure': False,
                }

        for m in secure_re.finditer(text):
            did = m.group(1)
            flags = m.group(0)
            if did in viewports:
                if 'FLAG_SECURE' in flags:
                    viewports[did]['is_secure'] = True
                if 'FLAG_DEFAULT_DISPLAY' in flags:
                    viewports[did]['is_primary'] = True

        return viewports

    @classmethod
    def _parse_display_info(cls, text: str) -> list['DisplayInfo']:
        """从 dumpsys display 输出解析屏幕信息（复用 dict 解析，仅做结果转换）"""
        viewports = cls._parse_display_info_dict(text)
        return [
            DisplayInfo(
                display_id=did,
                width=info['width'],
                height=info['height'],
                is_primary=info['is_primary'],
                is_secure=info['is_secure'],
            )
            for did, info in viewports.items()
        ]

    def test_connection(self, path: str | None = None) -> tuple[bool, str]:
        """
        测试 ADB 连接（执行 adb version）
        path: 指定要测试的 adb 路径；为 None 时用已配置的路径
        返回 (是否成功, 输出文本)
        """
        if path:
            adb = self._executor.find_adb(path)
        else:
            adb = self.resolve_adb_path()
        if not adb:
            return False, "未找到 adb，请在设置中配置路径"
        result = self._executor.run([adb, "version"])
        if result.returncode == 0:
            return True, result.stdout.strip()
        return False, result.stderr.strip()

    def terminate_all(self):
        """终止所有由本服务启动、仍在运行的 adb 子进程（用于退出清理）"""
        self._executor.terminate_all()

    def terminate_tag(self, tag: str):
        """终止所有属于指定 tag 的运行中子进程（定向中断，不影响其他服务的进程）"""
        self._executor.terminate_tag(tag)

    def register_process(self, proc):
        """将外部启动的 adb 子进程注册到进程表（用于退出时统一清理）"""
        self._executor.register(proc)

    def unregister_process(self, proc):
        """从进程注册表移除已结束的进程（由调用方在收尾时调用，防列表累积）"""
        self._executor.unregister(proc)
