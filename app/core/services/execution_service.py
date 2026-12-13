"""
指令序列执行引擎
工作线程执行、间隔等待、固定次数循环、停止信号
循环作用于单个快捷键内的多条指令（非分组级）
"""

import logging
import threading
import time

from PySide6.QtCore import QObject, Signal

from ..models.shortcut import Shortcut
from .adb_service import AdbService

logger = logging.getLogger("超级ADB.ExecutionService")

# 单条命令输出上限（字符）。dumpsys/logcat 类命令可吐数 MB，全量经信号
# 投递到 UI 会把主线程事件队列打爆（卡顿甚至 MemoryError），超出截断。
MAX_OUTPUT_CHARS = 8 * 1024

# 截断时保留比例：留开头（看命令是否正常启动）与结尾（看最终结果/错误）
_TRUNC_HEAD = 3 * 1024


class ExecutionService(QObject):
    """指令序列执行引擎"""

    # 单条指令开始：(当前序号, 本轮序号, 本轮总数, 循环轮次, 总轮次)
    command_started = Signal(int, int, int, int, int)
    command_output = Signal(str)              # 单条指令输出文本
    command_finished = Signal(int, int)       # (returncode, 本轮序号)
    finished = Signal()                       # 全部完成
    stopped = Signal()                        # 手动停止
    error = Signal(str)                       # 错误

    def __init__(self, adb_service: AdbService, parent=None):
        super().__init__(parent)
        self._adb = adb_service
        self._running = False
        self._stop_flag = threading.Event()
        self._thread: threading.Thread | None = None
        # 会话代数：旧一轮刚结束、新一轮刚启动时，迟到的 stop 快照到
        # running=True 会误置新会话的 stop_flag/terminate_tag 误杀新命令
        self._generation = 0
        # 当前执行的快捷键（供 UI 判断哪个按钮在运行）
        self._current_shortcut_id: str | None = None
        # 保护 _running / _current_shortcut_id / _thread 的并发访问
        self._state_lock = threading.Lock()

    def execute_shortcut(self, shortcut: Shortcut, device: str | None = None):
        """
        在工作线程执行快捷键的全部指令序列
        按 loop_count 重复整个序列；每次序列内按 interval 秒间隔执行下一条
        """
        # 先在锁内完成校验与状态收集，出锁后再 emit：
        # 持锁 emit 时若直连槽回调 is_running() 会重入非重入锁自死锁
        with self._state_lock:
            err = None
            if self._running:
                err = "已有快捷键正在执行，请等待完成或停止"
            elif not shortcut.commands:
                err = "快捷键没有可执行的指令"
            else:
                # 过滤空白命令，防止执行无意义指令
                commands = [c for c in shortcut.commands if c and c.strip()]
                if not commands:
                    err = "快捷键没有可执行的指令"
        if err is not None:
            self.error.emit(err)
            return

        with self._state_lock:
            self._running = True
            self._stop_flag.clear()
            self._current_shortcut_id = shortcut.id
            self._generation += 1

            self._thread = threading.Thread(
                target=self._run_loop,
                args=(shortcut, device),
                daemon=True,
                name="ExecutionWorker",
            )
            self._thread.start()

    def _run_loop(self, shortcut: Shortcut, device: str | None):
        """工作线程主循环"""
        try:
            commands = [c for c in shortcut.commands if c and c.strip()]
            loop_count = max(1, shortcut.loop_count)
            interval = max(0.0, shortcut.interval)
            seq_len = len(commands)
            global_index = 0

            for lap in range(1, loop_count + 1):
                for i, cmd_text in enumerate(commands):
                    if self._stop_flag.is_set():
                        self.stopped.emit()
                        return

                    # 间隔等待（非首条且 interval>0）
                    if i > 0 and interval > 0:
                        self._interruptible_sleep(interval)
                        if self._stop_flag.is_set():
                            self.stopped.emit()
                            return

                    # 双重检查：sleep 期间若 stop() 已把 terminate_tag 作用过的
                    # 旧命令清掉，新启动的命令不在 terminate_tag 快照内——
                    # 此处再查一次标志位，确保 stop 后不再启动新命令
                    if self._stop_flag.is_set():
                        self.stopped.emit()
                        return

                    self.command_started.emit(global_index, i, seq_len, lap, loop_count)

                    # tag="execution" 标记进程归属：stop 时可定向终止阻塞中的 adb 命令。
                    # timeout 不传：由 AdbService 取设置页的「ADB 命令超时」
                    result = self._adb.run_command(cmd_text, device=device, tag="execution")

                    # 输出（stdout + stderr）
                    output_parts = []
                    if result.stdout:
                        output_parts.append(result.stdout.rstrip())
                    if result.stderr:
                        output_parts.append(f"[stderr] {result.stderr.rstrip()}")
                    output_text = "\n".join(output_parts) if output_parts else "(无输出)"
                    # 超长输出截断：保留开头与结尾，中间标注省略量。
                    # 不截断会把数 MB 文本塞进 UI 事件队列，主线程卡顿甚至 OOM
                    total_len = len(output_text)
                    if total_len > MAX_OUTPUT_CHARS:
                        tail_len = MAX_OUTPUT_CHARS - _TRUNC_HEAD
                        omitted = total_len - MAX_OUTPUT_CHARS
                        output_text = (
                            output_text[:_TRUNC_HEAD]
                            + f"\n... [已省略 {omitted} 字符] ...\n"
                            + output_text[-tail_len:])
                    self.command_output.emit(f"$ {cmd_text}\n{output_text}")

                    self.command_finished.emit(result.returncode, i)

                    if result.returncode != 0:
                        # 非零退出码不中断序列（adb 命令常"失败无害"），
                        # 但在输出中显著标注，避免用户误以为全部成功
                        self.command_output.emit(
                            f"[警告] 第 {i+1} 条指令退出码 {result.returncode}（继续执行后续指令）")

                    global_index += 1

            self.finished.emit()
        except Exception as e:
            logger.exception("执行引擎异常")
            self.error.emit(str(e))
        finally:
            # 注意：先置 _running=False 再清 _thread，之间有微小窗口——
            # is_running() 已返回 False 而 _thread 尚未置 None。现有调用方
            # （stop 的 join 分支）对 thread=None 已容错，且窗口内 join 旧
            # 线程对象仍有效，无实际危害，保持现状
            with self._state_lock:
                self._running = False
                self._current_shortcut_id = None
                self._thread = None

    def _interruptible_sleep(self, seconds: float):
        """可被 stop_flag 中断的 sleep"""
        if seconds <= 0:
            return
        # 以 0.1s 粒度轮询，避免长时间阻塞停止响应
        end = time.monotonic() + seconds
        while True:
            if self._stop_flag.is_set():
                return
            remaining = end - time.monotonic()
            if remaining <= 0:
                return
            time.sleep(min(0.1, remaining))

    def stop(self, wait: bool = False, timeout: float = 5.0):
        """
        中断当前执行
        wait: True 时阻塞等待工作线程结束（用于退出清理），最多等 timeout 秒
        """
        with self._state_lock:
            running = self._running
            thread = self._thread
            gen = self._generation
            # 置位必须与"读 running"同临界区：execute_shortcut 在锁内
            # clear() 并 _generation+=1。set() 若在锁外，迟到的 stop 可能
            # 夹在"看到 running=True"与 set() 之间，被新一轮的执行状态
            # 重置覆盖后仍置位，把刚开始的新会话误停
            if running:
                self._stop_flag.set()
        if running:
            # 立即终止正在阻塞执行的 adb 命令（tag 定向，不影响 monkey/录屏等服务的进程）。
            # 否则 communicate 要等到 60s 超时才返回，UI"停止"响应最坏延迟 60s
            try:
                self._adb.terminate_tag("execution")
            except Exception:
                logger.exception("终止执行中的 adb 命令失败")
            if wait and thread is not None:
                thread.join(timeout=timeout)
                # join 后代数已变说明期间新一轮已启动：新一轮的
                # stop_flag 是 clear 过的、terminate 也只作用到旧命令，
                # 无需再干预（不加此检查的话上面的 set/terminate 可能
                # 恰好落在旧→新的切换窗口误伤新会话，靠 double-check 缓解）
                with self._state_lock:
                    if self._generation != gen and self._running:
                        logger.info("stop 等待期间新一轮执行已启动，不再干预")

    def is_running(self) -> bool:
        """是否正在执行"""
        with self._state_lock:
            return self._running

    def current_shortcut_id(self) -> str | None:
        """当前执行中的快捷键 id"""
        with self._state_lock:
            return self._current_shortcut_id
