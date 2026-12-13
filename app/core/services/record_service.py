"""
录屏服务
启动/停止/拉取
默认存到 D:/超级ADB/录屏/，文件名自动带时间戳
文件夹不存在则创建，已存在则不重建
路径可在设置中修改
录屏流程：
  1. adb shell screenrecord --time-limit N /sdcard/super_adb_record.mp4（Popen 异步）
  2. 停止时 terminate 进程，adb pull 到本地
"""

import logging
import os
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from .adb_service import AdbService
from .config_service import ConfigService

logger = logging.getLogger("超级ADB.RecordService")


class RecordService(QObject):
    """录屏服务"""

    started = Signal()
    stopped = Signal()
    saved = Signal(str)      # 保存成功，传出本地文件路径
    failed = Signal(str)     # 失败信息
    tick = Signal(int)       # 已录秒数
    # 定时器启停代理：QTimer 只能在所属线程（主线程）启停，后台 start
    # worker 经此信号（queued connection 自动跨线程）回主线程操作定时器
    _timer_start_requested = Signal()
    _timer_stop_requested = Signal()

    SUBDIR = "录屏"
    DEFAULT_TIME_LIMIT = 180  # 设备端最长 180s，到时自动停止
    REMOTE_PATH = "/sdcard/super_adb_record.mp4"

    def __init__(self, adb_service: AdbService, config_service: ConfigService, parent=None):
        super().__init__(parent)
        self._adb = adb_service
        self._config = config_service
        self._process: subprocess.Popen | None = None
        self._starting = False  # start worker 进行中标志（防并发 start）
        self._start_cancel = False  # worker 启动期间用户点了 stop：置位后 worker 放弃启动
        self._device: str | None = None
        self._start_time = 0.0
        self._pull_thread: threading.Thread | None = None
        self._remote_path: str = ""  # 本次会话的唯一远端文件路径
        self._remote_pid: str = ""   # 设备端 screenrecord 进程 PID（定向 SIGINT 用）
        self._stop_lock = threading.Lock()  # 防止 _on_tick 和用户点击同时触发 stop
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self._on_tick)
        self._timer_start_requested.connect(self._start_timer_in_owner_thread)
        self._timer_stop_requested.connect(self._timer.stop)

    def _default_dir(self) -> Path:
        """默认目录：用户主目录下/超级ADB/录屏/（跨平台兼容）"""
        return Path.home() / "超级ADB" / self.SUBDIR

    def get_target_dir(self) -> Path:
        """
        获取录屏保存目录
        配置中有则用配置，否则用默认 D:/超级ADB/录屏/
        不存在则创建，已存在则不重建

        创建失败不抛异常：本方法被 UI 槽直接调用（刷新"保存到"标签、
        打开文件夹），异常冒泡进 Qt 槽会中断槽执行。失败回退默认目录。
        """
        configured = self._config.get_record_dir()
        if configured:
            target = Path(configured)
        else:
            target = self._default_dir()

        try:
            target.mkdir(parents=True, exist_ok=True)
            return target
        except OSError as e:
            logger.warning(f"创建录屏目录失败（{target}）: {e}，回退默认目录")
        fallback = self._default_dir()
        try:
            fallback.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning(f"创建默认录屏目录也失败（{fallback}）: {e}")
        return fallback

    def _start_timer_in_owner_thread(self):
        """在 QTimer 所属线程启动定时器（经 _timer_start_requested 信号调度）。
        启动前复查会话仍活跃：信号排队期间用户可能已 stop"""
        if self._process is not None:
            self._timer.start()

    def start(self, device: str | None = None, time_limit: int = None) -> None:
        """
        开始录屏（异步）：adb shell screenrecord --time-limit N <remote>
        UI 卡顿防护：is_available/get_devices/Popen 均为同步 adb 子进程
        （最长阻塞数十秒），全部移入后台线程；结果经 started/failed
        信号通知 UI（返回值不再有含义，恒 None）。
        """
        # 快速本地检查（不涉及 adb 子进程）
        if self._process is not None:
            self.failed.emit("录屏已在进行中")
            return

        limit = time_limit or self.DEFAULT_TIME_LIMIT
        # screenrecord --time-limit 要求正整数，负数或零会导致设备端立即报错
        if not isinstance(limit, int) or limit <= 0:
            limit = self.DEFAULT_TIME_LIMIT
        # Android screenrecord 单次录制上限 180s（设备端硬限制），超值会被拒绝
        limit = min(limit, self.DEFAULT_TIME_LIMIT)
        # 启动中标志：防双击 start 期间并发起两个 worker
        # （_process 要等 Popen 完成才赋值，锁检查有窗口）
        if self._starting:
            return
        self._starting = True
        self._start_cancel = False

        def _start_worker():
            try:
                err = self._adb.ensure_ready()
                if err:
                    self.failed.emit(err)
                    return
                uid = uuid.uuid4().hex[:8]
                remote_path = f"/sdcard/super_adb_record_{uid}.mp4"
                try:
                    # 走 run_command_popen（内部 build_command → shlex 拆分）：
                    # limit 已强制为正整数，remote_path 由 uuid 生成不含空格，
                    # 拆分后参数个数与顺序确定。若将来改为用户可控路径，
                    # 须换用 run_command_args 传列表避免被 shlex 拆错
                    proc = self._adb.run_command_popen(
                        f"adb shell screenrecord --time-limit {limit} {remote_path}",
                        device=device)
                except Exception as e:
                    msg = f"启动录屏失败: {e}"
                    logger.exception(msg)
                    self.failed.emit(msg)
                    return
                with self._stop_lock:
                    # 用户在 worker 做 adb 检查期间点了 stop：放弃启动，
                    # 防止"停止意图丢失"后录屏照常启动
                    if self._start_cancel:
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        return
                    if self._process is not None:
                        # 并发双 start：杀掉本次多余进程，保留先启动的会话
                        # 先向该会话的设备端 screenrecord 发 SIGINT（kill 本地 adb
                        # 不会终止设备端进程，否则它将成为孤儿继续录制）
                        self._send_sigint_to_remote(remote_pid="",
                                                    remote_path=remote_path,
                                                    device=device)
                        try:
                            proc.kill()
                        except Exception:
                            pass
                        self.failed.emit("录屏已在进行中")
                        return
                    self._process = proc
                    self._device = device
                    # 唯一远端路径：并发录屏/上一会话残留文件互不干扰
                    self._remote_path = remote_path
                    self._remote_pid = ""
                    # _start_time/timer/started 纳入锁内：与 stop() 互斥，
                    # 防止 stop 清理会话后 worker 补发 started 造成 UI 状态错乱
                    self._start_time = time.monotonic()
                # 预解析设备端 PID（锁外，含 adb 调用）：stop 时可走
                # kill -INT <PID> 定向快路径，免去 pgrep 探测的 ~8s 延迟
                pid = self._resolve_remote_pid(remote_path, device)
                if pid:
                    with self._stop_lock:
                        # 会话仍属本次（stop 后不回写，防污染下一会话）
                        if self._remote_path == remote_path:
                            self._remote_pid = pid
                # QTimer 跨线程启停是未定义行为：经信号回主线程启动
                self._timer_start_requested.emit()
                self.started.emit()
                logger.info("录屏已启动")
            finally:
                self._starting = False

        t = threading.Thread(target=_start_worker, daemon=True, name="RecordStart")
        t.start()

    def _send_sigint_to_remote(self, remote_pid: str = "",
                               remote_path: str = "",
                               device: str | None = None):
        """定向向设备端本次 screenrecord 发 SIGINT。
        优先 kill -INT <PID>（不影响该设备上其他 screenrecord 进程）；
        PID 未知时回退 pkill -INT screenrecord（原行为）。
        参数为空时回退到实例当前值（向后兼容旧调用方式）。"""
        remote_pid = remote_pid or self._remote_pid
        remote_path = remote_path or self._remote_path
        device = self._device if device is None else device
        if not remote_pid:
            remote_pid = self._resolve_remote_pid(remote_path, device)
        if remote_pid:
            cmd = ["shell", "kill", "-INT", remote_pid]
        elif remote_path:
            # 按本次输出文件定向匹配，避免误杀设备上其他 screenrecord
            cmd = ["shell", "pkill", "-INT", "-f",
                   f"screenrecord.*{remote_path}"]
        else:
            cmd = ["shell", "pkill", "-INT", "screenrecord"]
        try:
            self._adb.run_command_args(cmd, device=device, timeout=10)
        except Exception:
            pass

    def _resolve_remote_pid(self, remote_path: str = "",
                            device: str | None = None) -> str:
        """查设备端 screenrecord 进程 PID（pgrep 精确匹配本次输出文件）。
        失败返回空串，调用方回退到 pkill -INT screenrecord。"""
        remote_path = remote_path or self._remote_path
        device = self._device if device is None else device
        if not remote_path:
            return ""
        try:
            r = self._adb.run_command_args(
                ["shell", "pgrep", "-f", f"screenrecord.*{remote_path}"],
                device=device, timeout=8)
            if r.returncode == 0 and r.stdout.strip():
                # pgrep -f 多行输出取第一个
                pid = r.stdout.strip().splitlines()[0].strip()
                if pid.isdigit():
                    return pid
        except Exception:
            pass
        return ""

    def stop(self) -> None:
        """
        停止录屏：向设备端 screenrecord 进程发送 SIGINT 使其正常关闭文件，
        然后 adb pull 到本地，清理远端临时文件。
        结果经 saved/failed 信号通知（返回值恒 None，本地路径仅经 saved 传递）。
        """
        # 加锁防止 _on_tick 自动检测退出和用户手动点击同时进入
        # 同时快照本次会话参数（remote_path/device）：stop 后立即 start 会
        # 覆盖 self._remote_path，pull 线程必须用快照值，否则拉错新会话文件
        with self._stop_lock:
            if self._process is None:
                # worker 启动中（adb 检查/Popen 未完成，_process 尚 None）：
                # 置取消标志让 worker 放弃启动，否则"停止"意图会丢失
                if self._starting:
                    self._start_cancel = True
                return

            # QTimer 跨线程启停是未定义行为：stop() 可能在后台清理线程
            # 被调用（main.py 退出路径），经信号回主线程停止定时器。
            # 不等待生效：_process 已置 None，_on_tick 见空即跳过，
            # 状态一致性不依赖定时器立即停
            self._timer_stop_requested.emit()
            proc = self._process
            self._process = None
            remote_path = self._remote_path
            device = self._device
            self._remote_path = ""  # 会话结束，防 _cleanup_remote 误删新会话文件
            self._remote_pid = ""
            # 状态即 stopped：后续 _on_tick 见 _process=None 直接跳过，
            # stop() 立即返回不阻塞 UI
            self._start_time = 0.0

        # SIGINT 发送（pgrep+kill 最长 ~18s）与管道关闭移入后台线程执行，
        # stop() 在 UI 线程调用时不再阻塞；_wait_and_pull 由该线程衔接
        def _stop_worker():
            # 不能 terminate 本地 adb 进程，否则设备端 screenrecord 被异常
            # 中断，视频文件损坏。正确做法：向设备端 screenrecord 进程发
            # SIGINT 让它正常关闭 mp4。优先定向 kill -INT <PID>（pgrep 匹配
            # 本次输出文件），失败回退按本次文件 pkill -f，再兜底全量 pkill
            self._send_sigint_to_remote(remote_pid="", remote_path=remote_path,
                                        device=device)
            # 关闭管道，释放子进程资源
            for attr in ("stdout", "stderr", "stdin"):
                pipe = getattr(proc, attr, None)
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            # 从执行器进程注册表移除，防长期累积泄漏
            try:
                self._adb.unregister_process(proc)
            except Exception:
                pass
            # 等待设备端写入完成 + pull（proc.wait 最长 8s）
            self._wait_and_pull(proc, remote_path, device)

        self.stopped.emit()
        t = threading.Thread(target=_stop_worker, daemon=True, name="RecordStop")
        self._pull_thread = t
        t.start()

    def _wait_and_pull(self, proc: subprocess.Popen,
                       remote_path: str, device: str | None):
        """等待本地 adb 进程退出（设备端 screenrecord 已收 SIGINT）后拉取文件。
        使用快照的 remote_path/device（stop 时会话可能已被新 start 覆盖）"""
        # 等待本地 adb shell 进程自然结束（设备端 screenrecord 退出后 adb 也会退出）
        # 给足 8 秒等待 mp4 moov atom 写入完成，防止视频文件损坏
        try:
            proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            # 仅超时才需要强杀；其他异常（进程已消失等）不该走到 kill 分支
            try:
                proc.kill()
                proc.wait(timeout=2)
            except (subprocess.TimeoutExpired, OSError):
                pass
        self._pull_and_save(remote_path, device)

    def wait_pull(self, timeout: float = 30.0):
        """等待录屏 pull 线程完成（退出场景调用，防 daemon 被杀导致视频丢失）"""
        t = self._pull_thread
        if t is not None and t.is_alive():
            t.join(timeout=timeout)
        # 仅在线程已结束时置 None，避免线程仍在运行时丢失引用
        if t is not None and not t.is_alive():
            self._pull_thread = None

    def _pull_and_save(self, remote_path: str = "",
                       device: str | None = None) -> str | None:
        """adb pull 远端文件到本地并清理。
        remote_path/device 为空时回退到实例当前值（向后兼容旧调用方式）"""
        remote_path = remote_path or self._remote_path
        device = self._device if device is None else device
        if not remote_path:
            return None
        # 等待设备端 screenrecord 收到 SIGINT 后正常关闭并写入 mp4 文件
        # 2 秒等待 mp4 moov atom 充分写入（screenrecord 需要时间封装文件头）；
        # 时间过短会导致拉取到的 mp4 缺 moov 无法播放，不可随意缩短
        time.sleep(2.0)

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        unique_suffix = uuid.uuid4().hex[:8]
        target_dir = self.get_target_dir()
        filename = f"record_{timestamp}_{unique_suffix}.mp4"
        local_path = target_dir / filename
        # adb 在 Windows 下会把反斜杠当转义符，需用正斜杠
        local_str = str(local_path).replace("\\", "/")

        # adb pull <remote> <local>
        # run_command_args 用 Popen(shell=False) 列表参数直接传递，无 shell 转义问题
        result = self._adb.run_command_args(
            ["pull", remote_path, local_str],
            device=device,
            timeout=60,
        )
        if result.returncode != 0:
            # run_command_args 返回 str；防御性处理 bytes（类型变化时兜底）
            err = result.stderr
            if isinstance(err, bytes):
                err = err.decode("utf-8", "replace")
            msg = err or "拉取录屏文件失败"
            logger.warning(msg)
            self.failed.emit(msg)
            # 清理本地垃圾文件（adb pull 失败时可能已创建空/错误文件）
            self._cleanup_local(local_str)
            self._cleanup_remote(remote_path, device)
            return None

        # 检查文件大小：过小说明录屏未成功（adb pull 拉了错误响应当文件）
        try:
            size = os.path.getsize(local_str)
        except OSError as e:
            # 文件不存在/不可读却继续报"已保存"会误导用户去空目录找文件
            msg = f"录屏文件校验失败: {e}"
            logger.warning(msg)
            self.failed.emit(msg)
            self._cleanup_local(local_str)
            self._cleanup_remote(remote_path, device)
            return None
        if size < 100:
            self.failed.emit("录屏文件过小，可能录制未成功")
            self._cleanup_local(local_str)
            self._cleanup_remote(remote_path, device)
            return None

        logger.info(f"录屏已保存: {local_path}")
        self.saved.emit(local_str)

        # 清理设备端临时文件
        self._cleanup_remote(remote_path, device)
        return local_str

    def _cleanup_remote(self, remote_path: str = "",
                        device: str | None = None):
        """删除设备端本次会话的临时文件（唯一路径，不影响并发会话）"""
        remote_path = remote_path or self._remote_path
        if not remote_path:
            return
        try:
            self._adb.run_command_args(
                ["shell", "rm", "-f", remote_path],
                device=self._device if device is None else device,
                timeout=10)
        except Exception:
            pass

    @staticmethod
    def _cleanup_local(path: str):
        """删除本地垃圾文件（adb pull 失败时可能已创建空/错误文件）"""
        try:
            if os.path.exists(path):
                os.remove(path)
        except Exception:
            pass

    def _on_tick(self):
        """每秒更新已录时长，并检测录屏进程是否已自行退出（到达时间限制等）"""
        # 快照到局部变量：两次读 self._process 之间可能被 stop() 置 None，
        # 直接链式访问会 AttributeError
        proc = self._process
        # 录屏进程已结束（到达 time-limit 自动停止，或异常退出）→ 自动收尾
        # 注意：_process 在 stop() 中被置为 None，此处先检查防重复调用
        if proc is not None and proc.poll() is not None:
            self.stop()
            return
        if proc is None:
            return  # 已被 stop() 处理
        elapsed = int(time.monotonic() - self._start_time)
        self.tick.emit(elapsed)

    def is_recording(self) -> bool:
        """是否正在录屏"""
        return self._process is not None

    def elapsed_seconds(self) -> int:
        """已录秒数"""
        if self._start_time == 0:
            return 0
        return int(time.monotonic() - self._start_time)
