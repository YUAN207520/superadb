"""
内存写入服务
三大功能：
1. 往车机指定分区写入零/随机数据占满分区空间（设备端 dd 直接写入）
2. 往 PC 本地/U盘快速写入大文件占用磁盘空间
3. 制作压缩炸弹文件（ZIP / BZIP2 / 7Z）
后台线程执行 + 信号驱动进度更新，支持中断
"""
import bz2
import io
import logging
import math
import os
import shutil
import threading
import time
import uuid
import zipfile
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from ..constants import (
    HEAVY_SHELL_TIMEOUT,
    QUICK_SHELL_TIMEOUT,
    SHELL_QUERY_TIMEOUT,
    TRANSFER_TIMEOUT,
)
from .adb_service import AdbService
from .config_service import ConfigService

logger = logging.getLogger("超级ADB.MemoryWriteService")

# 写入块大小：4MB，平衡内存占用与系统调用开销
CHUNK_SIZE = 4 * 1024 * 1024
# 进度更新间隔（秒）
PROGRESS_INTERVAL = 0.1

# "全部分区"选项的哨兵值（UI 下拉框专用，不是真实分区路径）
ALL_PARTITIONS_OPTION = "全部分区（自动检测）"

# 允许写入的设备端分区白名单（公开常量，供 UI 面板对齐展示/校验）
ALLOWED_PARTITIONS = frozenset({
    "/data", "/sdcard", "/cache", "/dev/null", "/storage/emulated/0",
    "/data_extra", "/data_fota",
})
# "全部分区"模式实际枚举的候选分区（白名单的子集，去掉 /dev/null 与别名）
ALL_FILL_PARTITIONS = ("/data", "/data_extra", "/data_fota", "/cache", "/sdcard")


def _shell_quote(s: str) -> str:
    """对 shell 参数做单引号转义，防止命令注入"""
    if not s:
        return "''"
    # 单引号内除了单引号本身外都是字面量，单引号用 '\'' 转义
    return "'" + s.replace("'", "'\\''") + "'"


class _ZeroStream(io.BufferedIOBase):
    """动态生成零数据的只读流，不占用磁盘/内存。

    py7zr 通过 seek/tell 获取大小、read 读取数据，
    因此无需真实文件即可压缩全零数据。
    """

    def __init__(self, size: int):
        self._size = size
        self._pos = 0

    def tell(self):
        return self._pos

    def seek(self, offset, whence=0):
        if whence == 0:
            self._pos = offset
        elif whence == 1:
            self._pos += offset
        elif whence == 2:
            self._pos = self._size + offset
        # 边界钳制，防止越界导致下游异常
        self._pos = max(0, min(self._pos, self._size))
        return self._pos

    # 单次 read 返回的零块上限：py7zr 可能一次请求超大块（如剩余全部），
    # 无上限时 b'\x00' * size 会瞬时生成超大对象
    _READ_CHUNK_MAX = 16 * 1024 * 1024

    def read(self, size=-1):
        if size == -1:
            size = self._size - self._pos
        size = min(size, self._size - self._pos)
        if size <= 0:
            return b''
        # 分块钳制：每次最多返回 16MB，调用方会继续 read 直到 EOF
        size = min(size, self._READ_CHUNK_MAX)
        self._pos += size
        return b'\x00' * size

    def readable(self):
        return True

    def seekable(self):
        return True


class MemoryWriteService(QObject):
    """内存写入服务：ADB分区写入 / 磁盘填充 / 压缩炸弹制作"""

    # 各格式压缩比物理极限（公开常量，供 UI 面板预检共用，避免两处硬编码漂移）
    FORMAT_RATIO_LIMITS = {"zip": 1000, "bzip2": 1000000, "7z": 6800}

    # 本服务 adb 子进程的归属标签：stop() 用它定向终止阻塞中的命令
    PROC_TAG = "memwrite"

    # 进度更新：(百分比, 速度文本, 预估剩余时间文本)
    progress = Signal(int, str, str)
    # 任务完成（消息）
    finished = Signal(str)
    # 任务失败（消息）
    failed = Signal(str)
    # 日志输出
    log = Signal(str)

    def __init__(self, adb_service: AdbService, config_service: ConfigService, parent=None):
        super().__init__(parent)
        self._adb = adb_service
        self._config = config_service
        self._running = False
        self._running_lock = threading.Lock()  # 保护 _running 标志的原子性
        self._stop_flag = threading.Event()
        self._thread: threading.Thread | None = None
        # adb root 提权状态（每个任务周期最多提权一次，防反复重启 adbd）
        self._root_lock = threading.Lock()
        self._root_requested = False
        # 当前任务的设备序列号（_start_thread 记录，_rollback_root 用）
        self._task_device: str | None = None
        # 本任务是否涉及设备端写入（stop 时据此决定是否 pkill 设备端 dd）
        self._task_device_started = False

    def is_running(self) -> bool:
        with self._running_lock:
            return self._running

    def _run(self, command: str, device=None, timeout: int = 30):
        """统一的 adb 执行入口：所有写入相关命令都带 tag，
        供 stop() 调 terminate_tag 立即中断阻塞中的 dd（否则最坏等满 timeout）"""
        return self._adb.run_command(command, device=device, timeout=timeout,
                                     tag=self.PROC_TAG)

    def stop(self, wait: bool = False, timeout: float = 5.0):
        """中断当前任务"""
        self._stop_flag.set()
        # 进程定向终止：dd 等长命令阻塞在 communicate 时，仅置标志要等满
        # timeout（dd 为 600s）。tags 只作用于本服务，不影响 monkey/录屏
        try:
            self._adb.terminate_tag(self.PROC_TAG)
        except Exception:
            logger.exception("终止内存写入 adb 进程失败")
        # 只杀本地 adb 不够：adb shell 被强杀后，设备端的 dd 进程仍会继续
        # 向分区写数据（adb 只是管道）。用户点「停止」后磁盘还在被占满，
        # 与预期完全相反。这里补一条设备端 pkill（尽力而为，失败不影响本地清理）。
        self._kill_device_writer()
        # 锁内快照线程引用：与 _start_thread/_finish_task 的赋值互斥，防漏 join
        with self._running_lock:
            t = self._thread
        if wait and t is not None:
            if t.is_alive():
                t.join(timeout=timeout)
                # join 超时后返回但 worker 线程可能仍在运行：线程为
                # daemon，进程退出时由系统回收兜底（_stop_flag 已置位，
                # worker 在下一个检查点会自行退出），此处不做额外处理

    def _kill_device_writer(self):
        """终止设备端 dd/memfill 写入进程（stop 的补充动作）

        只杀本服务确实会启动的写入进程，不做宽匹配——设备端 shell 里
        可能还有用户自己的 dd 命令在跑，误杀代价高。两个 pkill 模式都
        限定到「本服务独有的目标文件名」而非笼统的 `dd if=/dev/zero`：
        - 填充分区写到 <partition>/memfill/fillpart_*.dat
        - 内存填充进程名为 memfill
        这样用户自己 `dd if=/dev/zero of=/sdcard/xx.img` 不会被误杀。

        方括号技巧（fillp[a]rt_ / memf[i]ll）：pkill -f 会把**执行它的
        shell 自身**也纳入匹配范围，而该 shell 的命令行里正含着模式字面
        串。写成 fillp[a]rt_ 后，命令行里的字面量是 "fillp[a]rt_"，与
        正则 fillpart_ 不匹配，它只匹配真正的 dd/内存填充进程——否则
        shell 会先把自己杀掉，后面的 pkill 命令根本不执行。
        """
        if not getattr(self, "_task_device_started", False):
            return      # 纯 PC 端任务，设备端没有需要清理的进程
        patterns = (
            r"pkill -f 'dd .*of=.*fillp[a]rt_'",
            r"pkill -f 'memf[i]ll'",
        )
        try:
            # 走 _run 而非直调 run_command：pkill 也带 PROC_TAG，
            # 否则再次 stop 时这条阻塞命令无法被 terminate_tag 中断
            self._run("adb shell " + " ; ".join(patterns),
                      device=self._task_device, timeout=QUICK_SHELL_TIMEOUT)
        except Exception as e:
            logger.debug(f"终止设备端写入进程失败（设备可能已断开）: {e}")

    def _start_thread(self, target, name, *args):
        """统一线程启动封装。
        检查+置位合并到同一 _running_lock 块内消除 TOCTOU 双启窗口；
        旧线程 join 用锁外已保存的引用（join 在锁内会阻塞 is_running 等）

        约定：设备类任务的第一个位置参数是 device（可为 None=默认设备），
        这里记下来供 _rollback_root 在收尾时定位同一台设备——否则 adb root
        提权后可能对另一台（或多台中的默认）执行 unroot。
        """
        with self._running_lock:
            if self._running:
                logger.warning(f"已有任务正在运行，拒绝新任务: {name}")
                self.failed.emit("已有任务正在执行")
                return False
            self._running = True
            # clear 必须在 _running=True 之后，防止 stop() 在中间设置 flag 被清除
            self._stop_flag.clear()
            # 新任务周期重置提权状态
            self._root_requested = False
            self._task_device = args[0] if args and isinstance(args[0], str) else None
            # 设备端写入才会起 dd/memfill：按任务类型标记（PC 端任务为 False）
            self._task_device_started = name in (
                "DeviceMemFillAll", "DeviceMemFill",
                "DeviceCleanAll", "DeviceClean")
        # 注：不 join 旧线程——_running 检查已保证并发任务被拒绝，
        # 走到此处说明旧任务已结束（旧线程由 _finish_task 置 _running=False）
        t = threading.Thread(target=target, args=args, daemon=True, name=name)
        with self._running_lock:
            # 持锁赋值：与 _finish_task 的置 None 及 stop 的读取互斥，
            # 防止 stop() 在锁外读到 None 漏 join
            self._thread = t
        t.start()
        return True

    def _finish_task(self, msg: str, is_error: bool = False,
                     exc: Exception | None = None):
        """任务结束统一收尾

        exc 非空时记录完整异常栈——调用方不必再单独 logger.exception，
        避免「日志文案」与「UI 文案」在两处各自维护而漂移。
        """
        if exc is not None:
            logger.exception(msg)
        # 任务结束后必须把设备退回非 root：本服务为了写系统分区会 adb root，
        # 而 root 是设备级持久状态（adbd 以 root 身份运行）。不回滚的话，
        # 用户拔掉 USB 后车机仍长期处于 root 态，安全边界被无声放开，
        # 且下次别的工具连上来会看到意料之外的权限。所有异常/取消路径
        # 都经由本方法收尾，放在这里才不会有漏网分支。
        self._rollback_root()
        with self._running_lock:
            self._running = False
            self._thread = None
        if is_error:
            self.failed.emit(msg)
        else:
            self.finished.emit(msg)

    def _rollback_root(self):
        """若本次任务提过权，执行 adb unroot 恢复原状（尽力而为）"""
        if not getattr(self, "_root_requested", False):
            return
        self._root_requested = False
        try:
            # 任务已结束，_stop_flag 可能已置位；unroot 属清理动作，
            # 不受取消影响，必须执行
            r = self._run("adb unroot", device=self._task_device, timeout=SHELL_QUERY_TIMEOUT)
            if getattr(r, "returncode", -1) == 0:
                logger.info("已撤销 adb root，设备恢复非 root 状态")
            else:
                logger.warning("撤销 adb root 失败（可能需要手动 adb unroot）")
        except Exception as e:
            logger.warning(f"撤销 adb root 异常: {e}")

    # ======================== ADB分区写入 ========================

    def write_to_device(self, device: str | None, partition: str,
                        percent: int, mode: str = "zero"):
        """往车机指定分区写入零/随机数据占满分区空间
        device: 设备序列号（None=默认设备）
        partition: 目标分区路径（如 /data, /sdcard）
        percent: 目标占用百分比（1-99）
        mode: "zero"=零字节（快） / "random"=随机数据（不可压缩）
        """
        if self.is_running():
            self.failed.emit("已有任务正在执行")
            return
        if not (1 <= percent <= 99):
            self.failed.emit(f"目标占用百分比无效: {percent}（仅支持 1-99）")
            return
        if partition == ALL_PARTITIONS_OPTION:
            if mode not in ("zero", "random"):
                self.failed.emit(f"无效的写入模式: {mode}（仅支持 zero/random）")
                return
            # ensure_ready 起 adb 子进程（最长 10s），不能在 UI 线程同步跑；
            # 移到 worker 内（见 _write_device_all_worker）
            if not self._start_thread(self._write_device_all_worker, "DeviceMemFillAll",
                                      device, percent, mode):
                return
            return
        if mode not in ("zero", "random"):
            self.failed.emit(f"无效的写入模式: {mode}（仅支持 zero/random）")
            return
        # 校验分区白名单，防止写入系统关键分区
        if partition not in ALLOWED_PARTITIONS:
            self.failed.emit(f"不允许的分区路径: {partition}，仅支持 {', '.join(sorted(ALLOWED_PARTITIONS))}")
            return
        self._start_thread(self._write_device_worker, "DeviceMemFill",
                           device, partition, percent, mode)

    def _write_device_all_worker(self, device, percent, mode):
        """"全部分区"后台线程：枚举设备上实际存在的候选分区，
        逐个调用单分区写入逻辑填到目标百分比。单个分区失败不影响其余分区。"""
        try:
            # 前置校验放在 worker 内：UI 线程调用入口不得同步跑 adb
            err = self._adb.ensure_ready(device)
            if err:
                self._finish_task(err, True)
                return
            self.log.emit(f"开始全部分区写入，目标 {percent}%")
            partitions = self._detect_partitions(device)
            if not partitions:
                self._finish_task("未检测到任何可写入分区", True)
                return
            self.log.emit(f"检测到 {len(partitions)} 个分区: {', '.join(partitions)}")
            if "/data_fota" in partitions:
                self.log.emit(
                    "警告: /data_fota 为 OTA 升级预留分区，写满将导致车机无法做 "
                    "系统升级，测试完成后请务必用清理按钮恢复")

            total_written = 0
            done, skipped, failed = [], [], []
            for idx, part in enumerate(partitions):
                if self._stop_flag.is_set():
                    self.log.emit("已取消，已完成分区的块保留在设备上")
                    break
                self.log.emit(f"===== 分区 {idx+1}/{len(partitions)}: {part} =====")
                # 复用单分区写入；单分区内部会 _finish_task，这里手动执行核心
                # 逻辑而不走线程封装
                ok, written, skip_reason = self._fill_single_partition(
                    device, part, percent, mode, idx, len(partitions))
                total_written += written
                # 先判 skip_reason：填充分区返回 (True, 0, reason) 表示
                # 目标已满足无需写入，若先判 ok 会把它误报成"完成"
                if skip_reason:
                    skipped.append(f"{part}（{skip_reason}）")
                elif ok:
                    done.append(part)
                else:
                    failed.append(part)

            parts_msg = f"完成: {', '.join(done)}" if done else "无分区完成"
            if skipped:
                parts_msg += f"；跳过: {', '.join(skipped)}"
            if failed:
                parts_msg += f"；失败: {', '.join(failed)}"
            self.progress.emit(100, "", "")
            if self._stop_flag.is_set():
                # 用户取消不是失败：按正常结束汇报，避免误报"写入失败"
                self._finish_task(
                    f"全部分区写入已取消（{parts_msg}），共写入 {total_written/1024/1024:.1f}MB",
                    False)
            elif failed and not done:
                self._finish_task(
                    f"全部分区写入失败（{parts_msg}），共写入 {total_written/1024/1024:.1f}MB",
                    True)
            elif failed:
                # 部分分区失败：走 failed 信号（界面标红），文案不能写"完成"
                self._finish_task(
                    f"全部分区写入部分失败（{parts_msg}），共写入 {total_written/1024/1024:.1f}MB",
                    True)
            else:
                self._finish_task(
                    f"全部分区写入完成（{parts_msg}），共写入 {total_written/1024/1024:.1f}MB",
                    False)
        except Exception as e:
            self._finish_task(f"全部分区写入异常: {e}", True, exc=e)

    def _detect_partitions(self, device):
        """枚举候选分区中设备上真实存在的分区（df 可解析）。
        不可探测的分区记日志，最终结果里体现，避免静默遗漏。"""
        found, undetected = [], []
        for part in ALL_FILL_PARTITIONS:
            r = self._run(
                f"adb shell df -k {_shell_quote(part)}", device=device, timeout=SHELL_QUERY_TIMEOUT
            )
            if r.returncode != 0:
                undetected.append(part)
                continue
            total_kb, _ = self._parse_df(r.stdout.strip().splitlines())
            if total_kb > 0:
                found.append(part)
            else:
                undetected.append(part)
        if undetected:
            self.log.emit(
                f"以下候选分区无法探测（不存在或权限受限，已跳过）: "
                f"{', '.join(undetected)}")
        return found

    def _ensure_root(self, device):
        """执行 adb root 并等待 adbd 重启就绪（探测循环，最多 10s）。
        返回 True=已 root/无需等待。线程内调用，受 _stop_flag 影响。"""
        r_root = self._run("adb root", device=device, timeout=SHELL_QUERY_TIMEOUT)
        if r_root.returncode != 0:
            return False
        # adbd 重启期间连接断开：轮询探测就绪，而非固定 sleep
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if self._stop_flag.is_set():
                return False
            time.sleep(0.5)
            r = self._run(
                "adb shell echo ok", device=device, timeout=QUICK_SHELL_TIMEOUT
            )
            if r.returncode == 0 and "ok" in (r.stdout or ""):
                return True
        return False

    def _ensure_mkdir(self, device, q_target_dir, partition_label):
        """mkdir 目标目录；shell 用户权限不足时（车机 userdebug 构建）
        尝试 adb root 提权重试一次。返回 (ok, err_msg)"""
        r = self._run(
            f"adb shell mkdir -p {q_target_dir}", device=device, timeout=QUICK_SHELL_TIMEOUT
        )
        if r.returncode == 0:
            return True, None
        err = r.stderr or r.stdout or f"返回码 {r.returncode}"
        if "Permission denied" not in err:
            return False, err
        if self._stop_flag.is_set():
            return False, "已取消"
        # 提权重试（仅 userdebug 车机生效；量产版 adb root 被禁则保持失败）
        # 每个 worker 只提权一次：已在 root 会话则直接重试，避免反复重启 adbd
        with self._root_lock:
            if not self._root_requested:
                if not self._ensure_root(device):
                    return False, err
                self._root_requested = True
                self.log.emit(
                    f"[{partition_label}] shell 权限不足，已 adb root 提权重试")
            else:
                # 之前已提权，本次失败应另有原因，直接重试一次
                pass
        r = self._run(
            f"adb shell mkdir -p {q_target_dir}", device=device, timeout=QUICK_SHELL_TIMEOUT
        )
        if r.returncode == 0:
            return True, None
        return False, r.stderr or r.stdout or f"返回码 {r.returncode}"

    @staticmethod
    def _reserve_kb(total_kb):
        """按分区大小计算 ENOSPC 安全余量：除最后一块的 dd 裕度外，
        极满状态下文件系统元数据分配也可能失败，大分区需更大裕度"""
        if total_kb > 32 * 1024 * 1024:      # >32GB
            return 256 * 1024
        if total_kb > 2 * 1024 * 1024:       # 2GB~32GB
            return 64 * 1024
        return 4 * 1024                       # <2GB

    def _fill_single_partition(self, device, partition, percent, mode,
                               part_idx, part_count):
        """单分区填充核心（"全部分区"模式的子步骤）。
        返回 (ok, written_bytes, skip_reason)：
        ok=True 完全成功；skip_reason 非空表示无需写入（已满/目标满足）；
        ok=False 且 skip_reason=None 表示失败（含已写部分量的失败）。"""
        q_partition = _shell_quote(partition)
        r = self._run(
            f"adb shell df -k {q_partition}", device=device, timeout=SHELL_QUERY_TIMEOUT
        )
        if r.returncode != 0:
            self.log.emit(f"[{partition}] 查询空间失败: {r.stderr}")
            return False, 0, None
        total_kb, avail_kb = self._parse_df(r.stdout.strip().splitlines())
        if total_kb == 0:
            self.log.emit(f"[{partition}] 无法解析空间信息")
            return False, 0, None

        target_free_kb = int(avail_kb * (100 - percent) / 100)
        write_kb = max(avail_kb - target_free_kb
                      - self._reserve_kb(total_kb), 0)
        if write_kb <= 0:
            reason = (f"可用 {avail_kb/1024:.1f}MB 已低于目标剩余 "
                      f"{target_free_kb/1024:.1f}MB")
            self.log.emit(f"[{partition}] {reason}，无需写入")
            return True, 0, reason
        write_bytes = write_kb * 1024
        self.log.emit(
            f"[{partition}] 总 {total_kb/1024:.1f}MB，可用 {avail_kb/1024:.1f}MB，"
            f"需写入 {write_kb/1024:.1f}MB"
        )

        target_dir = f"{partition}/memfill"
        q_target_dir = _shell_quote(target_dir)
        ok, err = self._ensure_mkdir(device, q_target_dir, partition)
        if not ok:
            self.log.emit(f"[{partition}] 创建目录失败: {err}")
            return False, 0, None

        BLOCK_SIZE_MB = 100
        block_bytes = BLOCK_SIZE_MB * 1024 * 1024
        num_blocks = (write_bytes + block_bytes - 1) // block_bytes
        source = "/dev/urandom" if mode == "random" else "/dev/zero"
        timestamp = int(time.time_ns() // 1000)  # 微秒：同秒并发任务文件名不冲突
        written_bytes = 0
        base_pct = int(part_idx * 100 / part_count)
        # 最后一个分区吃到整数除法的余数，保证写满时进度精确到 100
        span = 100 - base_pct if part_idx == part_count - 1 \
            else max(int(100 / part_count), 1)

        for i in range(num_blocks):
            if self._stop_flag.is_set():
                self.log.emit(f"[{partition}] 已取消，已完成块保留")
                return False, written_bytes, None
            this_size = min(block_bytes, write_bytes - written_bytes)
            fname = f"fillpart_{timestamp}_{i:04d}.dat"
            q_fname = _shell_quote(f"{target_dir}/{fname}")
            full_mb = this_size // (1024 * 1024)
            rem = this_size % (1024 * 1024)
            r_dd = self._run(
                f"adb shell dd if={source} of={q_fname} bs=1M count={full_mb}",
                device=device, timeout=TRANSFER_TIMEOUT
            )
            if r_dd.returncode == 0 and rem > 0:
                # 补写余数必须 seek 到已写位置之后：dd 默认从偏移 0 覆写，
                # 缺 seek 会把前 rem 字节覆盖而非追加，文件比预期少 rem 字节
                r_dd = self._run(
                    f"adb shell dd if={source} of={q_fname} bs=1 count={rem}"
                    f" seek={full_mb * 1024 * 1024} conv=notrunc",
                    device=device, timeout=TRANSFER_TIMEOUT
                )
            if r_dd.returncode != 0:
                err = r_dd.stderr or r_dd.stdout or f"返回码 {r_dd.returncode}"
                self.log.emit(f"[{partition}] 块 {i+1} 写入失败: {err}")
                try:
                    self._run(
                        f"adb shell rm -f {q_fname}", device=device, timeout=SHELL_QUERY_TIMEOUT
                    )
                except Exception:
                    pass
                return False, written_bytes, None
            written_bytes += this_size
            pct = base_pct + min(int(written_bytes * span / write_bytes), span)
            self.progress.emit(pct, "", "")

        r2 = self._run(
            f"adb shell df -k {q_partition}", device=device, timeout=SHELL_QUERY_TIMEOUT
        )
        if r2.returncode == 0:
            total_after, avail_after = self._parse_df(r2.stdout.strip().splitlines())
            if total_after > 0:
                self.log.emit(
                    f"[{partition}] 完成，当前占用率 "
                    f"{int((total_after - avail_after) * 100 / total_after)}%，"
                    f"剩余可用 {avail_after/1024:.1f}MB")
        return True, written_bytes, None

    def _write_device_worker(self, device, partition, percent, mode):
        """ADB分区写入后台线程
        直接在设备端用 dd 写入零/随机数据，分块多文件便于进度跟踪与中断
        不再依赖 PC 生成压缩炸弹 + push + 设备端解压（受 unzip 权限限制）"""
        try:
            # 前置校验放在 worker 内：UI 线程调用入口不得同步跑 adb
            err = self._adb.ensure_ready(device)
            if err:
                self._finish_task(err, True)
                return
            self.log.emit(f"开始 ADB 分区写入：分区 {partition}，目标 {percent}%")

            # 对用户输入做 shell 转义
            q_partition = _shell_quote(partition)

            # 1. 查询分区空间（-k 强制 1K 块输出，防 OEM 定制 df 列数不一致）
            self.log.emit("查询分区空间...")
            r = self._run(
                f"adb shell df -k {q_partition}", device=device, timeout=SHELL_QUERY_TIMEOUT
            )
            if r.returncode != 0:
                self._finish_task(f"查询分区空间失败: {r.stderr}", True)
                return

            lines = r.stdout.strip().splitlines()
            total_kb, avail_kb = self._parse_df(lines)
            if total_kb == 0:
                self._finish_task(f"无法解析分区空间信息: {r.stdout}", True)
                return

            # 目标计算基于 avail 反推而非 total：ext4/f2fs 默认有 ~5% root 保留块，
            # 计入 total 但不在 avail 中，若用 total*percent 推导，99% 目标会被
            # min(write_kb, avail_kb) 钳制到 ~95% 永远不可达。
            # 语义改为"把当前可用空间消耗 (100-percent)%"
            target_free_kb = int(avail_kb * (100 - percent) / 100)
            write_kb = avail_kb - target_free_kb
            # 保留余量，避免最后一块 dd 踩到 ENOSPC（按分区大小动态计算）
            write_kb = max(write_kb - self._reserve_kb(total_kb), 0)
            if write_kb <= 0:
                # 目标已达成（如 percent=1 时可用余量本身小于保留值）：
                # 属"无需写入"的正常完成，与全部分区模式的 skip 语义对齐，
                # 不应误报为失败
                self._finish_task(
                    f"分区可用空间 {avail_kb/1024:.1f}MB 已低于目标剩余 "
                    f"{target_free_kb/1024:.1f}MB，无需写入", False
                )
                return
            write_bytes = write_kb * 1024
            if write_bytes <= 0:
                self._finish_task("分区可用空间不足，无需写入", True)
                return
            self.log.emit(
                f"分区总空间: {total_kb/1024:.1f}MB，可用: {avail_kb/1024:.1f}MB，"
                f"目标消耗可用空间至 {target_free_kb/1024:.1f}MB，"
                f"需写入: {write_kb/1024:.1f}MB"
            )

            # 2. 创建目标目录（权限不足时自动 adb root 提权重试）
            target_dir = f"{partition}/memfill"
            q_target_dir = _shell_quote(target_dir)
            self.log.emit(f"创建写入目录: {target_dir}")
            ok, err = self._ensure_mkdir(device, q_target_dir, partition)
            if not ok:
                self._finish_task(f"创建目录失败: {err}", True)
                return

            # 3. 分块 dd 写入，每块 100MB 独立文件
            # 随机模式用 /dev/urandom，零字节用 /dev/zero
            # 分块而非一次性写，便于：
            #   - 每块耗时可控，UI 可实时报告进度
            #   - 中断时已完成文件不丢失，清理时按 fillpart_*.dat 删除即可
            BLOCK_SIZE_MB = 100
            block_bytes = BLOCK_SIZE_MB * 1024 * 1024
            num_blocks = (write_bytes + block_bytes - 1) // block_bytes
            source = "/dev/urandom" if mode == "random" else "/dev/zero"
            timestamp = int(time.time_ns() // 1000)  # 微秒：同秒并发任务文件名不冲突
            written_bytes = 0
            failed_block = None
            start_time = time.monotonic()

            self.log.emit(
                f"开始写入（共 {num_blocks} 块，每块 {BLOCK_SIZE_MB}MB，源 {source}）"
            )

            for i in range(num_blocks):
                if self._stop_flag.is_set():
                    self.log.emit("已取消，已完成块保留在设备上")
                    break

                this_size = min(block_bytes, write_bytes - written_bytes)
                this_mb = this_size / (1024 * 1024)
                fname = f"fillpart_{timestamp}_{i:04d}.dat"
                q_fname = _shell_quote(f"{target_dir}/{fname}")

                self.log.emit(f"写入块 {i+1}/{num_blocks} ({this_mb:.0f}MB)...")
                # 整 MB 部分用 bs=1M，末块余数用 bs=1 精确补齐，
                # 避免向上取整导致最多多写 1MB
                full_mb = this_size // (1024 * 1024)
                rem = this_size % (1024 * 1024)
                r_dd = self._run(
                    f"adb shell dd if={source} of={q_fname} bs=1M count={full_mb}",
                    device=device, timeout=TRANSFER_TIMEOUT
                )
                if r_dd.returncode == 0 and rem > 0:
                    r_dd = self._run(
                        f"adb shell dd if={source} of={q_fname} bs=1 count={rem}"
                        f" seek={full_mb * 1024 * 1024} conv=notrunc",
                        device=device, timeout=TRANSFER_TIMEOUT
                    )
                if r_dd.returncode != 0:
                    failed_block = fname
                    err = r_dd.stderr or r_dd.stdout or f"返回码 {r_dd.returncode}"
                    self.log.emit(f"块 {i+1} 写入失败: {err}")
                    # 删除失败的（可能不完整的）块，保留此前已写完整的块
                    try:
                        self._run(
                            f"adb shell rm -f {q_fname}",
                            device=device, timeout=SHELL_QUERY_TIMEOUT
                        )
                    except Exception:
                        pass
                    break

                written_bytes += this_size
                # write_bytes 在写入前已确保 > 0（见上方 early-return）
                pct = int(written_bytes * 100 / write_bytes)
                # 按块计时：用累计已写数据量/累计耗时估算速度与剩余时间
                elapsed = time.monotonic() - start_time
                speed_mb = (written_bytes / 1024 / 1024) / elapsed if elapsed > 0 else 0
                remaining = write_bytes - written_bytes
                eta_sec = remaining / (speed_mb * 1024 * 1024) if speed_mb > 0 else 0
                eta_str = self._format_eta(eta_sec)
                speed_str = f"{speed_mb:.1f} MB/s"
                self.progress.emit(pct, speed_str, eta_str)

            # 4. 汇总结果
            # 写入中途失败：只删失败块（上面已删），保留已写完整的块，
            # 已达成的高占用不应随失败回退。清理入口由 UI"清理设备"按钮提供。
            if failed_block:
                self._finish_task(
                    f"写入失败（块 {failed_block}），已写入 {written_bytes/1024/1024:.1f}MB"
                    f"（完整块已保留在 {target_dir}，可用清理按钮删除）", True
                )
                return

            if self._stop_flag.is_set():
                self._finish_task(
                    f"已取消，已写入 {written_bytes/1024/1024:.1f}MB"
                )
                return

            # 5. 验证占用（重新 df，向用户汇报真实占用而非计划内进度）
            r2 = self._run(
                f"adb shell df -k {q_partition}", device=device, timeout=SHELL_QUERY_TIMEOUT
            )
            used_pct_str = ""
            if r2.returncode == 0:
                lines2 = r2.stdout.strip().splitlines()
                total_after, avail_after = self._parse_df(lines2)
                if total_after > 0:
                    used_pct_str = f"，当前占用率 {int((total_after - avail_after) * 100 / total_after)}%"
                self.log.emit(f"写入完成，分区剩余可用: {avail_after/1024:.1f}MB")

            self.progress.emit(100, "", "")
            self._finish_task(
                f"ADB 分区写入完成: {partition} 已写入 {written_bytes/1024/1024:.1f}MB"
                + used_pct_str
            )

        except Exception as e:
            self._finish_task(f"ADB分区写入异常: {e}", True, exc=e)

    @staticmethod
    def _parse_df(lines):
        """解析 df 输出，返回 (total_kb, avail_kb)
        兼容传统 df 和 df -h（数字带单位）"""
        if not lines:
            return 0, 0
        # 过滤 df 警告/提示行：只认以 "/" 开头的挂载点数据行，
        # 取最后一个匹配行（防 lines[-1] 恰好是警告行导致解析失败）
        data_lines = [ln for ln in lines if ln.strip().startswith("/")]
        if not data_lines:
            return 0, 0
        parts = data_lines[-1].split()
        if len(parts) < 4:
            return 0, 0

        def parse_size(s):
            s = s.strip()
            if not s:
                return 0
            try:
                if s.endswith('K'):
                    return int(float(s[:-1]))
                elif s.endswith('M'):
                    return int(float(s[:-1]) * 1024)
                elif s.endswith('G'):
                    return int(float(s[:-1]) * 1024 * 1024)
                elif s.endswith('T'):
                    return int(float(s[:-1]) * 1024 * 1024 * 1024)
                else:
                    return int(float(s))
            except (ValueError, IndexError):
                return 0

        total = parse_size(parts[1])
        avail = parse_size(parts[3])
        return total, avail

    # ======================== 磁盘填充 ========================

    def write_to_pc(self, target_dir: str, size_gb: float, mode: str = "zero"):
        """往 PC 指定目录写入大文件占用磁盘空间"""
        if self.is_running():
            self.failed.emit("已有任务正在执行")
            return
        if not target_dir:
            self.failed.emit("请选择目标目录")
            return
        if mode not in ("zero", "random"):
            self.failed.emit(f"无效的写入模式: {mode}（仅支持 zero/random）")
            return
        if not math.isfinite(size_gb) or size_gb <= 0:
            self.failed.emit("写入大小必须为有效正数")
            return
        if size_gb > 2048:
            self.failed.emit("写入大小不能超过 2048GB")
            return
        # 预检磁盘可用空间，防止写满导致系统异常
        import shutil
        try:
            target_path = Path(target_dir)
            target_path.mkdir(parents=True, exist_ok=True)
            disk_free = shutil.disk_usage(str(target_path)).free
            needed_bytes = int(size_gb * 1024 * 1024 * 1024)
            if disk_free < needed_bytes:
                free_gb = disk_free / (1024 * 1024 * 1024)
                self.failed.emit(f"磁盘可用空间不足：需要 {size_gb:.1f}GB，可用 {free_gb:.1f}GB")
                return
        except Exception as e:
            self.failed.emit(f"目标目录不可用: {e}")
            return
        self._start_thread(self._write_pc_worker, "PCMemFill",
                           target_dir, size_gb, mode)

    def _write_pc_worker(self, target_dir, size_gb, mode):
        """磁盘填充后台线程"""
        try:
            target = Path(target_dir)
            target.mkdir(parents=True, exist_ok=True)

            total_bytes = int(size_gb * 1024 * 1024 * 1024)
            # uuid 后缀防同秒双启文件名冲突（后一次覆盖前一次的文件）
            timestamp = time.strftime("%Y%m%d_%H%M%S")
            filename = f"memfill_{timestamp}_{uuid.uuid4().hex[:8]}.dat"
            filepath = target / filename

            self.log.emit(f"开始磁盘填充: {filepath}")
            self.log.emit(
                f"目标大小: {size_gb:.2f}GB ({total_bytes/1024/1024:.0f}MB)，模式: {mode}"
            )

            chunk = b'\x00' * CHUNK_SIZE if mode != "random" else None

            written = 0
            start_time = time.monotonic()
            last_update = start_time

            with open(str(filepath), 'wb') as f:
                while written < total_bytes:
                    if self._stop_flag.is_set():
                        f.flush()
                        break
                    to_write = min(CHUNK_SIZE, total_bytes - written)
                    if mode == "random":
                        f.write(os.urandom(to_write))
                    else:
                        f.write(chunk[:to_write])
                    written += to_write

                    now = time.monotonic()
                    if now - last_update >= PROGRESS_INTERVAL:
                        pct = int(written * 100 / total_bytes)
                        elapsed = now - start_time
                        speed_mb = (written / 1024 / 1024) / elapsed if elapsed > 0 else 0
                        remaining = total_bytes - written
                        eta_sec = remaining / (speed_mb * 1024 * 1024) if speed_mb > 0 else 0
                        eta_str = self._format_eta(eta_sec)
                        speed_str = f"{speed_mb:.1f} MB/s"
                        self.progress.emit(pct, speed_str, eta_str)
                        last_update = now

            if self._stop_flag.is_set():
                actual_size = os.path.getsize(str(filepath))
                self.log.emit(f"已取消，实际写入: {actual_size/1024/1024:.1f}MB")
                self._finish_task(
                    f"已取消，已写入 {actual_size/1024/1024:.1f}MB 到 {filepath}"
                )
            else:
                self.progress.emit(100, "", "")
                self._finish_task(
                    f"磁盘填充完成: {filepath} ({size_gb:.2f}GB)"
                )

        except Exception as e:
            self._finish_task(f"磁盘填充异常: {e}", True, exc=e)

    # ======================== 压缩炸弹制作 ========================

    def create_bomb(self, output_path: str, decompressed_size_mb: float,
                    compressed_size_mb: float, fmt: str = "zip"):
        """制作压缩炸弹"""
        if self.is_running():
            self.failed.emit("已有任务正在执行")
            return
        if not output_path:
            self.failed.emit("请选择输出路径")
            return
        if decompressed_size_mb <= 0 or compressed_size_mb <= 0:
            self.failed.emit("大小必须大于 0")
            return
        if compressed_size_mb >= decompressed_size_mb:
            self.failed.emit("压缩后大小应小于解压后大小")
            return
        # 校验压缩比是否在该格式物理极限内
        ratio = decompressed_size_mb / compressed_size_mb
        limit = self.FORMAT_RATIO_LIMITS.get(fmt, 1000)
        if ratio > limit:
            self.failed.emit(
                f"{fmt.upper()} 格式压缩比上限约 {limit}:1，"
                f"当前请求 {ratio:.0f}:1 超出物理极限，"
                f"请降低压缩比或换用 BZIP2 格式"
            )
            return
        self._start_thread(self._create_bomb_worker, "BombMaker",
                           output_path, decompressed_size_mb, compressed_size_mb, fmt)

    def _create_bomb_worker(self, output_path, decompressed_size_mb,
                            compressed_size_mb, fmt):
        """压缩炸弹制作后台线程"""
        try:
            total_decomp = int(decompressed_size_mb * 1024 * 1024)
            target_comp = int(compressed_size_mb * 1024 * 1024)

            self.log.emit(f"开始制作压缩炸弹: {fmt.upper()}")
            self.log.emit(
                f"解压后: {decompressed_size_mb:.1f}MB，"
                f"压缩后: {compressed_size_mb:.1f}MB，"
                f"压缩比: {decompressed_size_mb/compressed_size_mb:.1f}:1"
            )

            # 磁盘空间预检：压缩炸弹是「先写解压数据再压缩」，峰值占用
            # 可能超过最终文件大小（7z/bzip2 的临时流），磁盘写满会让
            # 其他程序（含本程序配置库）写入失败。宁可提前拒绝并说明
            # 所需空间，也不要写到一半报一个 ENOSPC 让用户以为程序坏了。
            # 系数取 2.0：高压缩比（bzip2/7z 可达数百:1）时打包器的临时
            # 缓冲远大于最终压缩包；1.2 倍的余量在这种场景下不够
            need_bytes = int(compressed_size_mb * 1024 * 1024 * 2.0) + 256 * 1024 * 1024
            out_dir = os.path.dirname(os.path.abspath(output_path)) or "."
            try:
                free = shutil.disk_usage(out_dir).free
            except OSError as e:
                self._finish_task(f"无法检测输出目录可用空间: {e}", True)
                return
            if free < need_bytes:
                self._finish_task(
                    f"磁盘空间不足：需要约 {need_bytes/1024/1024:.0f}MB，"
                    f"输出目录剩余 {free/1024/1024:.0f}MB（{out_dir}）", True)
                return

            if fmt == "zip":
                result_path = self._create_zip_bomb(
                    output_path, total_decomp, target_comp
                )
            elif fmt == "7z":
                result_path = self._create_7z_bomb(
                    output_path, total_decomp, target_comp
                )
            elif fmt == "bzip2":
                result_path = self._create_bzip2_bomb(
                    output_path, total_decomp, target_comp
                )
            else:
                self._finish_task(f"不支持的格式: {fmt}", True)
                return

            if self._stop_flag.is_set():
                self._finish_task("已取消", False)
                return

            actual_size = os.path.getsize(result_path)
            self.progress.emit(100, "", "")
            self.log.emit(f"压缩炸弹已生成: {result_path}")
            self.log.emit(f"实际大小: {actual_size/1024/1024:.1f}MB")
            self._finish_task(f"压缩炸弹制作完成: {result_path}")

        except Exception as e:
            logger.exception("压缩炸弹制作异常")
            # 清理异常路径留下的半成品文件（磁盘满等场景下 zip/7z 只写了部分）
            try:
                if os.path.exists(output_path):
                    os.remove(output_path)
                    self.log.emit(f"已清理半成品文件: {output_path}")
            except Exception:
                pass
            self._finish_task(f"压缩炸弹制作异常: {e}", True)

    def _create_zip_bomb(self, output_path, total_decompressed, target_compressed):
        """创建 ZIP 压缩炸弹：全零数据最高压缩 + 追加随机数据补体积"""
        self.log.emit("正在生成 ZIP 压缩炸弹...")
        chunk = b'\x00' * CHUNK_SIZE
        written_decomp = 0
        start_time = time.monotonic()
        last_update = start_time

        with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED, compresslevel=9, allowZip64=True) as zf:
            with zf.open("bomb.dat", 'w', force_zip64=True) as entry:
                while written_decomp < total_decompressed:
                    if self._stop_flag.is_set():
                        break
                    to_write = min(CHUNK_SIZE, total_decompressed - written_decomp)
                    entry.write(chunk[:to_write])
                    written_decomp += to_write

                    now = time.monotonic()
                    if now - last_update >= PROGRESS_INTERVAL:
                        # 主压缩阶段封顶 90%，剩余 90-99 留给 padding 阶段
                        pct = min(int(written_decomp * 100 / total_decompressed), 90)
                        elapsed = now - start_time
                        speed_mb = (written_decomp / 1024 / 1024) / max(elapsed, 0.001)
                        self.progress.emit(pct, f"{speed_mb:.1f} MB/s", "")
                        last_update = now

        actual_compressed = os.path.getsize(output_path)
        if actual_compressed < target_compressed:
            deficit = target_compressed - actual_compressed
            self.log.emit(
                f"压缩后 {actual_compressed/1024/1024:.1f}MB < 目标 "
                f"{target_compressed/1024/1024:.1f}MB，追加随机数据..."
            )
            self._append_random_to_zip(output_path, deficit, start_time)

        return output_path

    def _append_random_to_zip(self, zip_path, deficit_bytes, start_time):
        """向已有 zip 追加随机数据条目（ZIP_STORED 不压缩）增大体积"""
        chunk_size = min(CHUNK_SIZE, deficit_bytes)
        remaining = deficit_bytes
        part_idx = 0
        last_update = time.monotonic()
        # padding 速度单独计时：不含主压缩阶段的耗时，避免速度值被稀释
        pad_start = last_update
        with zipfile.ZipFile(zip_path, 'a', zipfile.ZIP_STORED, allowZip64=True) as zf:
            while remaining > 0:
                if self._stop_flag.is_set():
                    break
                to_write = min(chunk_size, remaining)
                zf.writestr(f"padding_{part_idx}.bin", os.urandom(to_write))
                remaining -= to_write
                part_idx += 1

                now = time.monotonic()
                if now - last_update >= PROGRESS_INTERVAL:
                    # padding 阶段：90 -> 99 按比例推进
                    done = deficit_bytes - remaining
                    pct = 90 + int(done * 9 / deficit_bytes)
                    elapsed = now - pad_start
                    speed_mb = (done / 1024 / 1024) / max(elapsed, 0.001)
                    self.progress.emit(min(pct, 99), f"{speed_mb:.1f} MB/s", "")
                    last_update = now

    def _create_bzip2_bomb(self, output_path, total_decompressed, target_compressed):
        """创建 BZIP2 压缩炸弹：全零数据最高压缩 + 多流追加随机数据补体积

        bzip2 对全零数据压缩比可达 100万:1 以上（BWT 变换对全零数据极高效），
        且支持多流拼接（类似 GZIP），可用随机数据流补足目标体积。
        """
        self.log.emit("正在生成 BZIP2 压缩炸弹...")
        chunk = b'\x00' * CHUNK_SIZE
        written_decomp = 0
        start_time = time.monotonic()
        last_update = start_time

        # bzip2 压缩全零数据（主炸弹流）
        with bz2.open(output_path, 'wb', compresslevel=9) as f:
            while written_decomp < total_decompressed:
                if self._stop_flag.is_set():
                    break
                to_write = min(CHUNK_SIZE, total_decompressed - written_decomp)
                f.write(chunk[:to_write])
                written_decomp += to_write

                now = time.monotonic()
                if now - last_update >= PROGRESS_INTERVAL:
                    # 主压缩阶段封顶 90%
                    pct = min(int(written_decomp * 100 / total_decompressed), 90)
                    elapsed = now - start_time
                    speed_mb = (written_decomp / 1024 / 1024) / max(elapsed, 0.001)
                    self.progress.emit(pct, f"{speed_mb:.1f} MB/s", "")
                    last_update = now

        actual_compressed = os.path.getsize(output_path)
        if actual_compressed < target_compressed:
            deficit = target_compressed - actual_compressed
            self.log.emit(
                f"压缩后 {actual_compressed/1024/1024:.1f}MB < 目标 "
                f"{target_compressed/1024/1024:.1f}MB，追加 bzip2 流..."
            )
            # bzip2 支持多流拼接，写入额外的 bzip2 压缩流以增大体积
            pad_last_update = time.monotonic()
            # padding 速度单独计时：不含主压缩阶段的耗时，避免速度值被稀释
            pad_start = pad_last_update
            with open(output_path, 'ab') as f:
                remaining = deficit
                while remaining > 0:
                    if self._stop_flag.is_set():
                        break
                    to_write = min(CHUNK_SIZE, remaining)
                    # 写入一个独立的 bzip2 流（随机数据压缩后≈原大小）
                    member = bz2.compress(os.urandom(to_write), compresslevel=1)
                    f.write(member)
                    # 如果压缩后比原数据大（极少情况），直接置零退出
                    if len(member) > to_write:
                        remaining = 0
                    else:
                        remaining -= len(member)

                    now = time.monotonic()
                    if now - pad_last_update >= PROGRESS_INTERVAL:
                        # padding 阶段：90 -> 99 按比例推进
                        done = deficit - remaining
                        pct = 90 + int(done * 9 / deficit)
                        elapsed = now - pad_start
                        speed_mb = (done / 1024 / 1024) / max(elapsed, 0.001)
                        self.progress.emit(min(pct, 99), f"{speed_mb:.1f} MB/s", "")
                        pad_last_update = now

        return output_path

    # ======================== 7Z 炸弹 ========================

    def _create_7z_bomb(self, output_path, total_decompressed, target_compressed):
        """创建 7Z 压缩炸弹：全零数据 LZMA2 压缩 + COPY 模式 padding 补体积

        使用 ZeroStream 动态生成零数据，避免写临时文件耗尽磁盘空间。
        返回 output_path；失败时抛 ImportError 让调用方统一处理。
        """
        self.log.emit("正在生成 7Z 压缩炸弹...")
        try:
            import py7zr
        except ImportError:
            raise ImportError(
                "7Z 格式需要 py7zr 库，请执行 pip install py7zr") from None

        start_time = time.monotonic()
        last_update = start_time

        self.progress.emit(10, "压缩中...", "")
        with py7zr.SevenZipFile(output_path, 'w') as archive:
            self.log.emit("写入 bomb.dat (LZMA2)...")
            # 用 ZeroStream 动态生成零数据，无需临时文件
            stream = _ZeroStream(total_decompressed)
            archive.writef(stream, "bomb.dat")

        if self._stop_flag.is_set():
            return output_path

        actual_compressed = os.path.getsize(output_path)
        if actual_compressed < target_compressed:
            deficit = target_compressed - actual_compressed
            self.log.emit(
                f"压缩后 {actual_compressed/1024/1024:.1f}MB < 目标 "
                f"{target_compressed/1024/1024:.1f}MB，重建归档追加 padding..."
            )
            self._rebuild_7z_with_padding(
                output_path, deficit, total_decompressed, start_time, last_update
            )

        return output_path

    def _rebuild_7z_with_padding(self, path_7z, deficit_bytes, total_decompressed,
                                  start_time, last_update):
        """重建 7z 归档：bomb.dat(全零, ZeroStream) + padding(随机, BytesIO)

        使用 ZeroStream 动态生成零数据，避免临时文件耗尽磁盘。
        """
        try:
            import py7zr
        except ImportError:
            return

        tmp_path = path_7z + ".tmp"
        remaining = deficit_bytes
        pad_idx = 0
        # 节流基准重置：传入的 last_update 是主压缩阶段的旧时刻，
        # 不重置会导致首次比较必然通过、每块都发信号（无节流）
        last_update = time.monotonic()
        try:
            with py7zr.SevenZipFile(tmp_path, 'w') as archive:
                # bomb.dat：用 ZeroStream 动态生成全零数据
                stream = _ZeroStream(total_decompressed)
                archive.writef(stream, "bomb.dat")

                # padding 文件：随机数据（压缩后≈原大小）
                pad_total = (deficit_bytes + CHUNK_SIZE - 1) // CHUNK_SIZE
                while remaining > 0:
                    if self._stop_flag.is_set():
                        break
                    to_write = min(CHUNK_SIZE, remaining)
                    pad_bio = io.BytesIO(os.urandom(to_write))
                    archive.writef(pad_bio, f"padding_{pad_idx}.bin")
                    remaining -= to_write
                    pad_idx += 1

                    now = time.monotonic()
                    if now - last_update >= PROGRESS_INTERVAL:
                        # 与 ZIP/bzip2 一致：padding 阶段 90→99 渐进推进
                        pct = min(90 + int(pad_idx * 9 / max(pad_total, 1)), 99)
                        self.progress.emit(pct, f"padding {pad_idx}", "")
                        last_update = now

            os.replace(tmp_path, path_7z)
        except Exception:
            # 异常时清理临时文件，防止磁盘泄漏
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception:
                pass
            raise

    @staticmethod
    def _format_eta(seconds):
        """格式化预估时间"""
        seconds = int(seconds)
        if seconds <= 0:
            return "即将完成"
        if seconds < 60:
            return f"约 {seconds} 秒"
        m, s = divmod(seconds, 60)
        if m < 60:
            return f"约 {m} 分 {s} 秒"
        h, m = divmod(m, 60)
        return f"约 {h} 时 {m} 分"

    @staticmethod
    def get_default_pc_dir() -> str:
        return str(Path.home() / "超级ADB" / "内存写入")

    # ======================== 清理 ========================

    def clean_device(self, device, partition: str):
        """清理设备端写入的 memfill 目录
        device: 设备序列号（None=默认设备）
        partition: 目标分区路径（如 /data, /sdcard）
        """
        if self.is_running():
            self.failed.emit("已有任务正在执行，请等待完成或停止后再清理")
            return
        if not partition:
            self.failed.emit("请指定要清理的分区")
            return
        # 校验分区白名单（"全部分区"哨兵放行，枚举候选分区逐个清理）
        if partition == ALL_PARTITIONS_OPTION:
            self._start_thread(self._clean_device_all_worker, "DeviceCleanAll",
                               device)
            return
        if partition not in ALLOWED_PARTITIONS:
            self.failed.emit(f"不允许的分区路径: {partition}")
            return
        # 仅允许 memfill 子目录，防止误删分区其他数据
        self._start_thread(self._clean_device_worker, "DeviceClean",
                           device, partition)

    def _rm_dir_with_root_fallback(self, device, q_target_dir, label):
        """rm -rf 目录；Permission denied 时 adb root 提权重试
        （写入提权后 memfill 目录可能属 root，shell 用户删不掉）。"""
        r = self._run(
            f"adb shell rm -rf {q_target_dir}", device=device, timeout=HEAVY_SHELL_TIMEOUT
        )
        if r.returncode == 0:
            return True, None
        err = r.stderr or r.stdout or f"返回码 {r.returncode}"
        if "Permission denied" not in err:
            return False, err
        if self._stop_flag.is_set():
            return False, "已取消"
        # 每个 worker 周期最多提权一次（防反复重启 adbd）
        with self._root_lock:
            if not self._root_requested:
                if not self._ensure_root(device):
                    return False, err
                self._root_requested = True
                self.log.emit(f"[{label}] shell 权限不足，已 adb root 提权重试")
        r = self._run(
            f"adb shell rm -rf {q_target_dir}", device=device, timeout=HEAVY_SHELL_TIMEOUT
        )
        if r.returncode == 0:
            return True, None
        return False, r.stderr or r.stdout or f"返回码 {r.returncode}"

    def _clean_device_all_worker(self, device):
        """"全部分区"清理后台线程：逐个删除候选分区的 memfill 目录"""
        try:
            err = self._adb.ensure_ready(device)
            if err:
                self._finish_task(err, True)
                return
            cleaned, missing = [], []
            for part in ALL_FILL_PARTITIONS:
                target_dir = f"{part}/memfill"
                q_target_dir = _shell_quote(target_dir)
                r = self._run(
                    f"adb shell ls -d {q_target_dir}",
                    device=device, timeout=QUICK_SHELL_TIMEOUT
                )
                if r.returncode != 0:
                    if (r.stderr or "").strip():
                        # 非存在性错误（如权限）不中断其余分区
                        self.log.emit(f"[{part}] 检查失败: {r.stderr.strip()}")
                    else:
                        missing.append(part)
                    continue
                ok, err = self._rm_dir_with_root_fallback(device, q_target_dir, part)
                if not ok:
                    self.log.emit(f"[{part}] 清理失败: {err}")
                else:
                    cleaned.append(part)
                    self.log.emit(f"已删除: {target_dir}")
            msg_parts = []
            if cleaned:
                msg_parts.append(f"已清理: {', '.join(cleaned)}")
            if missing:
                msg_parts.append(f"无残留: {', '.join(missing)}")
            if not msg_parts:
                msg_parts.append("无分区被清理")
            self.progress.emit(100, "", "")
            self._finish_task("全部分区清理完成（" + "；".join(msg_parts) + "）")
        except Exception as e:
            self._finish_task(f"全部分区清理异常: {e}", True, exc=e)

    def _clean_device_worker(self, device, partition):
        """设备端清理后台线程"""
        try:
            err = self._adb.ensure_ready(device)
            if err:
                self._finish_task(err, True)
                return
            target_dir = f"{partition}/memfill"
            q_target_dir = _shell_quote(target_dir)
            self.log.emit(f"清理设备端写入目录: {target_dir}")

            # 先查目录是否存在，不存在直接成功
            r = self._run(
                f"adb shell ls -d {q_target_dir}",
                device=device, timeout=QUICK_SHELL_TIMEOUT
            )
            if r.returncode != 0:
                # stderr 非空说明是真实错误（如 adb 不可达/权限拒绝），
                # 与"目录不存在"区分，报失败而非误报已清理
                err = (r.stderr or "").strip()
                if err:
                    self._finish_task(f"检查目录失败: {err}", True)
                    return
                self._finish_task(f"目录不存在或已被清理: {target_dir}")
                return

            # 删除 memfill 目录（root 写入的目录 shell 可能删不掉，自动提权）
            ok, err = self._rm_dir_with_root_fallback(device, q_target_dir, partition)
            if not ok:
                self._finish_task(f"清理失败: {err}", True)
                return

            self.log.emit(f"已删除: {target_dir}")
            self.progress.emit(100, "", "")
            self._finish_task(f"设备端清理完成: {target_dir}")
        except Exception as e:
            self._finish_task(f"设备端清理异常: {e}", True, exc=e)

    def clean_pc(self, target_dir: str):
        """清理 PC 端写入的 memfill 文件
        target_dir: 写入目录（删除其中的 memfill_*.dat 文件）
        """
        if self.is_running():
            self.failed.emit("已有任务正在执行，请等待完成或停止后再清理")
            return
        if not target_dir:
            self.failed.emit("请指定要清理的目录")
            return
        self._start_thread(self._clean_pc_worker, "PCClean", target_dir)

    def _clean_pc_worker(self, target_dir):
        """PC 端清理后台线程"""
        try:
            import glob
            target = Path(target_dir)
            if not target.exists():
                self._finish_task(f"目录不存在: {target_dir}")
                return

            self.log.emit(f"清理 PC 端写入文件: {target_dir}")
            # 仅删除 memfill_*.dat 文件，不删目录内其他文件
            pattern = str(target / "memfill_*.dat")
            files = glob.glob(pattern)
            if not files:
                self._finish_task(f"未找到 memfill 文件: {target_dir}")
                return

            deleted = 0
            total = len(files)
            for i, f in enumerate(files):
                if self._stop_flag.is_set():
                    break
                try:
                    os.remove(f)
                    deleted += 1
                except Exception as e:
                    self.log.emit(f"删除失败: {f} ({e})")
                pct = int((i + 1) * 100 / total)
                self.progress.emit(pct, "", "")

            if self._stop_flag.is_set():
                self._finish_task(f"已取消，删除了 {deleted}/{total} 个文件")
            else:
                self.log.emit(f"已删除 {deleted}/{total} 个文件")
                self.progress.emit(100, "", "")
                self._finish_task(f"PC 端清理完成: 删除 {deleted} 个文件")
        except Exception as e:
            self._finish_task(f"PC 端清理异常: {e}", True, exc=e)
