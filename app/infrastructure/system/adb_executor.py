"""
ADB 子进程执行器
PATH 解析、超时控制、输出捕获
"""

import contextlib
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass

logger = logging.getLogger("超级ADB.Executor")

# cmd.exe 会在双引号**之外**解析的命令分隔/重定向字符。list2cmdline
# 只在参数含空格/制表符时才加引号，所以 `["echo","a&b"]` 会被拼成
# `echo a&b`，cmd 执行两条命令——实测可写入任意文件。EDR 降级路径
# 必须把这些字符按 cmd 规则转义（前置 ^）。
_CMD_META = "&|<>()^%"


def build_cmd_fallback_text(args: list[str]) -> str:
    """把参数列表拼成可安全交给 cmd /s /c 的命令行

    两步处理：
    1. list2cmdline 负责 Windows 参数引号规则（命令行程序按此还原 argv）
    2. 逐字符用 ^ 转义 cmd 元字符——让 cmd 原样透传，不受引号状态影响。
       实测：`echo A&echo X` 在 list2cmdline 后仍是 `echo A&echo X`（无空格
       不加引号），cmd 会当两条命令执行；转义后为 `echo A^&echo X`，输出
       字面量 "A&echo X"。

    为什么 % 用 ^% 而不是 %%（曾用后者）：在 `cmd /c` 直接命令中 %% 不会
    折叠回 %，反而原样保留，导致路径里的 % 被输出成两个；而 %VAR% 仍会
    被展开。实测 `echo ^%PATH^%` 输出字面量 `%PATH%`，是正确做法。
    """
    text = subprocess.list2cmdline(args)
    out = []
    for ch in text:
        if ch in _CMD_META:
            out.append("^" + ch)
        else:
            out.append(ch)
    return "".join(out)


@dataclass
class CompletedResult:
    """命令执行结果"""
    returncode: int
    stdout: str
    stderr: str


@dataclass
class RawResult:
    """命令执行结果（未解码）。

    与 subprocess.CompletedProcess 的 out/err 字段同名同类型（bytes），
    供需要自行控制解码方式的调用方（如 scrcpy 的 SDK 查询、push 错误
    详情提取）使用，同时仍可享受 EDR 拦截时的 cmd.exe 降级。
    """
    returncode: int
    stdout: bytes
    stderr: bytes


class AdbExecutor:
    """ADB 子进程执行器"""

    def __init__(self):
        self._which_cache: str | None = None
        # find_adb 串行化锁 + 结果缓存：防止多线程并发调用时
        # 重复触发多次子进程试跑（_adb_runs 试跑有 8s 超时开销）
        self._find_lock = threading.Lock()
        # 搜索失败负缓存（TTL）：找不到 adb 的机器上每次全量搜索+试跑
        # 最坏数十秒且持 _find_lock 串行阻塞其他调用方，短 TTL 内直接返回 None
        self._find_fail_until = 0.0
        # 跟踪本执行器启动的所有子进程，退出时统一终止
        self._procs: list[subprocess.Popen] = []
        self._procs_lock = threading.Lock()
        # 进程归属标签：proc 对象 → 所属服务名（如 "execution"），
        # 支持 terminate_tag 只终止特定来源的命令而不误杀其他服务（monkey/录屏）的进程
        self._proc_tags: dict = {}

    def _register(self, proc: subprocess.Popen, tag: str | None = None) -> subprocess.Popen:
        """注册子进程，便于退出时统一清理。tag 标记进程归属，供 terminate_tag 定向终止"""
        with self._procs_lock:
            self._procs.append(proc)
            if tag:
                self._proc_tags[proc] = tag
        return proc

    def _unregister(self, proc: subprocess.Popen):
        """移除已结束的子进程记录"""
        with self._procs_lock:
            try:
                self._procs.remove(proc)
            except ValueError:
                pass
            self._proc_tags.pop(proc, None)

    def register(self, proc: subprocess.Popen, tag: str | None = None) -> subprocess.Popen:
        """公开注册接口：注册子进程，便于退出时统一清理。tag 标记进程归属，供 terminate_tag 定向终止"""
        return self._register(proc, tag)

    def unregister(self, proc: subprocess.Popen):
        """公开注销接口：从进程注册表移除已结束的子进程（供服务层调用）"""
        self._unregister(proc)

    def terminate_tag(self, tag: str, timeout: float = 1.0):
        """终止所有属于指定 tag 的仍在运行的子进程（不动其他服务的进程）
        典型场景：快捷键执行的某条 adb 命令阻塞在 communicate 中，用户点停止需立即中断"""
        with self._procs_lock:
            procs = [p for p in self._procs if self._proc_tags.get(p) == tag]
            for p in procs:
                try:
                    self._procs.remove(p)
                except ValueError:
                    pass
                self._proc_tags.pop(p, None)

        for proc in procs:
            poll = proc.poll()
            if poll is not None:
                continue  # 已结束
            try:
                if sys.platform == 'win32' and getattr(proc, 'pid', None) is not None:
                    tk = subprocess.Popen(
                        ['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    try:
                        tk.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        try:
                            tk.kill()
                            # kill 后必须再 wait 回收：否则僵尸句柄残留
                            tk.wait(timeout=1)
                        except Exception:
                            pass
                else:
                    proc.terminate()
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass

        for proc in procs:
            poll = proc.poll()
            if poll is not None:
                continue
            try:
                proc.wait(timeout=timeout)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=timeout)
                except Exception:
                    # 杀失败：进程仍在运行，若已从注册表移除则脱离
                    # terminate_all 兜底成孤儿——放回 _procs（持锁，与
                    # _unregister 的锁写法一致），退出时统一清理
                    if proc.poll() is None:
                        with self._procs_lock:
                            self._procs.append(proc)
                            if tag:
                                self._proc_tags[proc] = tag

    def terminate_all(self, timeout: float = 1.0):
        """
        终止所有由本执行器启动、仍在运行的子进程。
        用于应用退出时清理 adb 子进程，防止残留。
        Windows 下使用 taskkill /T 递归终止进程树，防止 adb 子进程残留。
        """
        with self._procs_lock:
            procs = list(self._procs)
            self._procs.clear()
            self._proc_tags.clear()  # 同步清空归属标签，防止残留引用泄漏

        for proc in procs:
            poll = proc.poll()
            if poll is not None:
                continue  # 已结束
            try:
                if sys.platform == 'win32' and getattr(proc, 'pid', None) is not None:
                    # Windows 下 adb.exe 会派生子进程，需用 taskkill /T 递归终止
                    tk = subprocess.Popen(
                        ['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                    try:
                        tk.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        try:
                            tk.kill()
                            # kill 后必须再 wait 回收：否则僵尸句柄残留
                            tk.wait(timeout=1)
                        except Exception:
                            pass
                else:
                    proc.terminate()
            except Exception:
                # taskkill 失败时回退到 terminate
                try:
                    proc.terminate()
                except Exception:
                    pass

        for proc in procs:
            poll = proc.poll()
            if poll is not None:
                continue
            try:
                proc.wait(timeout=timeout)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=timeout)
                except Exception:
                    pass  # 进程拒绝退出，最终由 OS 回收

    def find_adb(self, custom_path: str | None = None) -> str | None:
        """
        解析 adb 可执行文件路径
        优先：自定义路径
        其次：系统 PATH 中的 adb（跳过应用执行别名，需通过试跑验证）
        最后：随包分发的内置 adb
              打包态：安装到固定目录（exe 同目录 / LOCALAPPDATA / APPDATA），
                      全部失败才回退 _MEIPASS 原地执行
              开发态：项目根目录的 adb.exe
        找不到返回 None
        """
        # 串行化：防止并发调用同时触发多次子进程试跑（_adb_runs 最坏 8s x2）
        with self._find_lock:
            # 负缓存：TTL 内上次搜索失败的结果直接复用，避免每次全量
            # 搜索+试跑数十秒并串行阻塞后续调用。
            # 传自定义路径时不走负缓存——其校验是纯文件检查，无开销，
            # 且用户刚配置好路径应立即可用
            if not custom_path and self._find_fail_until > time.monotonic():
                return None
            self._find_fail_until = 0.0
            result = self._find_adb_locked(custom_path)
            if result is None:
                # 搜索失败：30s 负缓存（TTL 后允许用户配置好路径后重试）
                self._find_fail_until = time.monotonic() + 30.0
            return result

    def _find_adb_locked(self, custom_path: str | None) -> str | None:
        """find_adb 实际实现（调用方已持有 _find_lock）"""
        # 自定义路径优先
        if custom_path:
            validated = self._validate_custom_path(custom_path)
            if validated:
                return validated
            logger.warning(f"自定义 adb 路径无效: {custom_path}")
            # 自定义路径无效时清除缓存，强制重新查找 PATH
            # （防止环境变量已变更但缓存仍返回旧结果）
            self._which_cache = None

        # 缓存快速路径：已解析路径仍存在时直接返回，避免每次调用重新试跑
        if self._which_cache is not None:
            try:
                if os.path.isfile(self._which_cache):
                    return self._which_cache
            except OSError:
                pass
            # 缓存路径已消失（如临时目录被清理），作废缓存重新搜索
            self._which_cache = None

        # 查找系统 PATH。不用 shutil.which，两个原因：
        # 1) which 只返回第一个匹配——onefile bootloader 把 _MEIPASS 插到
        #    PATH 最前，which 必然先命中解压目录内置 adb，PATH 里排在
        #    后面的真实 adb（如 platform-tools）被忽略，误入 staging
        # 2) which 在 Windows 即使传 path= 参数也隐式搜 cwd 并返回相对
        #    路径（.\adb.EXE），无法控制搜索范围
        # 手动逐 PATH 目录拼接 adb + PATHEXT 检查，跳过 _MEIPASS 条目
        meipass = getattr(sys, "_MEIPASS", None)
        try:
            meipass_abs = os.path.abspath(meipass) + os.sep if meipass else None
        except Exception:
            meipass_abs = None

        def _search_path_dirs():
            """逐 PATH 目录查找 adb 可执行（不搜 cwd），跳过 _MEIPASS 条目"""
            exts = ("",) + tuple(
                e.lower() for e in os.environ.get(
                    "PATHEXT", ".COM;.EXE;.BAT;.CMD").split(os.path.pathsep))
            for search_dir in os.environ.get("PATH", "").split(os.path.pathsep):
                search_dir = search_dir.strip().strip('"')
                if not search_dir:
                    continue
                try:
                    if meipass_abs and os.path.abspath(search_dir).startswith(meipass_abs):
                        continue  # 跳过 onefile 解压目录（EDR 常拦，走 staging）
                except Exception:
                    continue
                for ext in exts:
                    cand = os.path.join(search_dir, "adb" + ext)
                    try:
                        if os.path.isfile(cand) and os.path.getsize(cand) > 0:
                            return os.path.abspath(cand)
                    except OSError:
                        continue
            return None

        found = _search_path_dirs()
        if found:
            if self._is_windowsapps_alias(found):
                # 应用执行别名是 0 字节 reparse point，执行必然
                # WinError 5（拒绝访问），直接跳过，不浪费一次试跑
                logger.warning(f"跳过 WindowsApps 应用执行别名: {found}")
            elif self._adb_runs(found):
                self._which_cache = found
                return found
            else:
                # PATH 里有 adb 但无法运行（版本异常/被杀软拦截/损坏）：
                # 视为无效，落到内置 adb，避免"ADB 环境异常"的机器上不可用
                logger.warning(f"PATH 中的 adb 无法运行: {found}，改用内置 adb")

        # PyInstaller 打包兜底：_MEIPASS 下随包分发的 adb.exe
        # 逐个候选位置安装并试跑，第一个真正能跑的胜出：
        #   1. exe 所在目录（用户自行放置，如 D:\tools\，通常不受拦截）
        #   2. 数据目录/adb（便携模式下即程序目录\data\adb，跟着程序走）
        if meipass:
            exe_dir = os.path.dirname(os.path.abspath(sys.executable))
            candidates = [exe_dir]
            try:
                from ...core import paths as app_paths
                candidates.append(os.path.join(app_paths.data_dir(), "adb"))
            except Exception:
                logger.debug("数据目录解析失败，跳过 adb 暂存候选", exc_info=True)
            for dst_dir in candidates:
                staged = self._stage_bundled_adb(meipass, dst_dir)
                if staged and self._adb_runs_with_retry(staged):
                    self._which_cache = staged
                    return staged
            # 所有固定位置都失败——最后才退回 _MEIPASS 原地执行
            # （无 EDR 的普通电脑上 Temp 可执行，这条路能通）
            bundled = os.path.join(meipass, "adb.exe")
            if os.path.isfile(bundled) and self._adb_runs_with_retry(bundled):
                self._which_cache = bundled
                return bundled

        # 开发态兜底：项目根目录随仓库分发的 adb.exe。
        # 打包态由上面的 _MEIPASS 分支覆盖；开发态没有 _MEIPASS，若不补
        # 这一条，未安装 platform-tools 的机器上直接跑源码将完全不可用。
        bundled_dev = self._dev_bundled_adb()
        if bundled_dev and self._adb_runs_with_retry(bundled_dev):
            self._which_cache = bundled_dev
            return bundled_dev

        return None

    @staticmethod
    def _dev_bundled_adb() -> str | None:
        """开发态内置 adb 路径（项目根/adb.exe）。

        返回前只做存在性检查，是否可运行由调用方试跑验证。
        打包态返回 None——那时应走 _MEIPASS 分支。
        """
        if getattr(sys, "frozen", False):
            return None
        # __file__ = <root>/app/infrastructure/system/adb_executor.py
        root = os.path.dirname(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))))
        cand = os.path.join(root, "adb.exe")
        return cand if os.path.isfile(cand) else None

    @staticmethod
    def _is_windowsapps_alias(path: str) -> bool:
        """识别 Windows 应用执行别名（0 字节 reparse point）。

        %LOCALAPPDATA%\\Microsoft\\WindowsApps\\ 下的同名 exe 是商店应用的
        占位别名，不是真实文件——执行必然 WinError 5。shutil.which 会
        找到它，必须提前识别跳过。
        """
        try:
            if "windowsapps" in path.lower():
                return os.path.getsize(path) == 0
        except OSError:
            pass
        return False

    @staticmethod
    def _adb_runs_with_retry(adb_path: str, attempts: int = 3, delay: float = 0.8) -> bool:
        """带重试的 adb 可执行验证。

        杀毒软件实时扫描会在 exe 刚落盘/首次执行时短暂锁定文件（扫描
        期间执行报 WinError 5 拒绝访问），扫描完成后即可正常运行——
        这类"偶发拒绝访问"重试即可通过。固定间隔重试，全部失败才判死。
        """
        for i in range(attempts):
            if AdbExecutor._adb_runs(adb_path):
                return True
            if i < attempts - 1:
                time.sleep(delay)
        return False

    @staticmethod
    def _adb_runs(adb_path: str) -> bool:
        """验证 adb 可执行（PATH 找到的环境可能损坏/被拦截）。
        除 version 外还验证 devices：旧版 adb 可能 version 能跑但与
        5037 daemon 版本冲突（报 daemon startup failed），那种也要跳过。

        version/devices 均为无害命令，仅过滤"完全跑不动"的 adb
        （别名/损坏/被杀软整体拉黑）。"""
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0
        try:
            r = subprocess.run([adb_path, "version"],
                               capture_output=True, timeout=8, creationflags=flags)
            if r.returncode != 0:
                return False
            r2 = subprocess.run([adb_path, "devices"],
                                capture_output=True, timeout=8, creationflags=flags)
            return r2.returncode == 0
        except Exception:
            return False

    @staticmethod
    def _stage_bundled_adb(meipass: str, dst_dir: str) -> str | None:
        """把内置 adb.exe + 依赖 DLL 安装到指定目录并返回 adb.exe 路径。

        目标目录已存在且文件一致时直接复用（幂等）。任一步失败返回 None
        （不抛异常——find_adb 只是兜底路径）。调用方负责试跑验证。
        """
        files = ("adb.exe", "AdbWinApi.dll", "AdbWinUsbApi.dll")
        try:
            os.makedirs(dst_dir, exist_ok=True)
            for f in files:
                src = os.path.join(meipass, f)
                dst = os.path.join(dst_dir, f)
                if not os.path.isfile(src):
                    continue
                # 文件缺失、大小或修改时间不一致时重新安装（覆盖更新）。
                # 仅比大小会漏掉"同大小不同版本"的更新，加 mtime 兜底
                try:
                    same = (os.path.getsize(src) == os.path.getsize(dst)
                            and os.path.getmtime(src) == os.path.getmtime(dst))
                except OSError:
                    same = False
                if not os.path.isfile(dst) or not same:
                    shutil.copy2(src, dst)
            staged = os.path.join(dst_dir, "adb.exe")
            if os.path.isfile(staged):
                return staged
        except Exception as e:
            logger.warning(f"内置 adb 安装到 {dst_dir} 失败: {e}")
        return None

    def _validate_custom_path(self, path: str) -> str | None:
        """校验自定义路径"""
        if not path or not path.strip():
            return None
        path = path.strip()
        # Windows 下自动补 .exe
        if sys.platform == 'win32' and not path.lower().endswith('.exe'):
            # 如果是目录，补 adb.exe
            if os.path.isdir(path):
                candidate = os.path.join(path, "adb.exe")
            else:
                candidate = path + ".exe"
        else:
            candidate = path

        if os.path.isfile(candidate) and os.access(candidate, os.X_OK if sys.platform != 'win32' else os.F_OK):
            # 与 which 分支一致：相对路径依赖 cwd，统一转绝对
            return os.path.abspath(candidate)
        return None

    def validate_path(self, path: str) -> bool:
        """校验路径是否可用"""
        return self._validate_custom_path(path) is not None

    def _spawn(self, args: list[str]) -> tuple[subprocess.Popen | None, str, str]:
        """启动 adb 子进程，返回 (proc, 错误类别, 错误详情)。

        错误类别："" 成功 / "notfound" 可执行文件缺失 / "perm" 被安全软件拦截 /
        "fail" 其他启动失败。run() 与 run_raw() 共用本方法，只在把错误
        映射成各自结果类型时区分（str 可读文案 vs 原始 bytes）。

        EDR 父进程信誉策略会拦截未签名父进程直接拉起 adb（WinError 5）。
        经高信誉的 cmd.exe 中转通常放行，与 scrcpy 拉起 server 进程的降级
        策略保持一致——否则会出现「投屏可用、截图/查询失败」这类按调用
        路径分裂的怪异现象。
        """
        popen_kwargs = dict(
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == 'win32' else 0,
        )
        try:
            return subprocess.Popen(args, **popen_kwargs), "", ""
        except FileNotFoundError:
            return None, "notfound", ""
        except PermissionError as e:
            logger.warning(f"直接执行 adb 被拒({e})，尝试 cmd.exe 中转")
            try:
                # 元字符转义交给 build_cmd_fallback_text，规则见其 docstring
                cmd_text = build_cmd_fallback_text(args)
                return subprocess.Popen(["cmd", "/s", "/c", cmd_text], **popen_kwargs), "", ""
            except Exception as e2:
                return None, "perm", str(e2)
        except Exception as e:
            return None, "fail", str(e)

    def run(self, args: list[str], timeout: int | None = 30, tag: str | None = None) -> CompletedResult:
        """
        同步执行命令
        timeout=None 表示不超时
        tag 标记进程归属（供 terminate_tag 定向中断）
        """
        proc, err_kind, err_detail = self._spawn(args)
        if proc is None:
            if err_kind == "notfound":
                return CompletedResult(returncode=-2, stdout="",
                                       stderr="ADB 可执行文件未找到，请在设置中配置 adb 路径")
            if err_kind == "perm":
                return CompletedResult(
                    returncode=-3, stdout="",
                    stderr=f"无法执行 adb({err_detail})；若为安全软件拦截，"
                           f"请将 adb 与 超级ADB.exe 加入白名单")
            return CompletedResult(returncode=-3, stdout="", stderr=err_detail)

        self._register(proc, tag)
        try:
            stdout_b, stderr_b = proc.communicate(timeout=timeout)
            # 限制输出长度防止超大输出（如 dumpsys package）阻塞 UI 信号传递。
            # 先按 bytes 截断再 decode：避免"原始 bytes + 完整 str"双份驻留，
            # 也避免 decode 中文字符时进一步膨胀。
            MAX_OUTPUT = 500000  # 500KB
            stdout_b = self._truncate_utf8_safe(stdout_b or b"", MAX_OUTPUT)
            stderr_b = self._truncate_utf8_safe(stderr_b or b"", MAX_OUTPUT)
            # 先严格 UTF-8，失败回退 GBK（车机日志存在 GBK 输出场景，
            # 与串口侧 decode_bytes 策略对齐），仍失败按 replace 兜底
            stdout_str = self._decode_output(stdout_b)
            stderr_str = self._decode_output(stderr_b)
            # decode 出的字符数 <= bytes 数，此处恒不触发，仅防 errors='replace'
            # 语义变化时的兜底；截断标记按字符数上限
            if len(stdout_str) > MAX_OUTPUT:
                stdout_str = stdout_str[:MAX_OUTPUT] + "\n... (输出已截断)"
            if len(stderr_str) > MAX_OUTPUT:
                stderr_str = stderr_str[:MAX_OUTPUT] + "\n... (输出已截断)"
            return CompletedResult(
                returncode=proc.returncode if proc.returncode is not None else -1,
                stdout=stdout_str,
                stderr=stderr_str,
            )
        except subprocess.TimeoutExpired as e:
            self._safe_kill(proc)
            # 读取残留管道数据释放 FD，避免高频超时时 FD 泄漏；
            # 保留已接收的部分输出（TimeoutExpired.stdout）供诊断
            partial = e.stdout
            try:
                proc.communicate(timeout=2)
            except Exception as e2:
                logger.debug(f"超时后清理进程 {proc.pid} 管道失败: {e2}")
            partial_str = ""
            if partial:
                if isinstance(partial, bytes):
                    partial_str = self._decode_output(partial[:500000])
                else:
                    partial_str = str(partial)[:500000]
            return CompletedResult(returncode=-1, stdout=partial_str, stderr="命令执行超时")
        except Exception as e:
            self._safe_kill(proc)
            try:
                proc.communicate(timeout=2)
            except Exception:
                pass
            return CompletedResult(returncode=-3, stdout="", stderr=str(e))
        finally:
            self._unregister(proc)

    def run_raw(self, args: list[str], timeout: int | None = 30) -> RawResult:
        """同步执行命令，返回未解码的原始输出。

        与 run() 共用 _spawn 的启动逻辑（含 EDR 拦截时 cmd.exe 中转降级），
        区别仅在于不解码、不截断——供需要自行选择解码策略的调用方使用。
        """
        proc, err_kind, err_detail = self._spawn(args)
        if proc is None:
            if err_kind == "notfound":
                return RawResult(returncode=-2, stdout=b"", stderr=b"ADB executable not found")
            if err_kind == "perm":
                return RawResult(
                    returncode=-3, stdout=b"",
                    stderr=f"无法执行 adb({err_detail})".encode("utf-8", "replace"))
            return RawResult(returncode=-3, stdout=b"",
                             stderr=err_detail.encode("utf-8", "replace"))

        self._register(proc)
        try:
            stdout_b, stderr_b = proc.communicate(timeout=timeout)
            return RawResult(
                returncode=proc.returncode if proc.returncode is not None else -1,
                stdout=stdout_b or b"",
                stderr=stderr_b or b"",
            )
        except subprocess.TimeoutExpired:
            self._safe_kill(proc)
            with contextlib.suppress(Exception):
                proc.communicate(timeout=2)
            return RawResult(returncode=-1, stdout=b"", stderr="命令执行超时".encode())
        except Exception as e:
            self._safe_kill(proc)
            with contextlib.suppress(Exception):
                proc.communicate(timeout=2)
            return RawResult(returncode=-3, stdout=b"",
                             stderr=str(e).encode("utf-8", "replace"))
        finally:
            self._unregister(proc)

    @staticmethod
    def _truncate_utf8_safe(data: bytes, limit: int) -> bytes:
        """按字节上限截断，并回退到 UTF-8 字符边界。

        直接 b[:limit] 会把末尾的多字节序列切成两半：随后 strict-utf8
        解码失败 → 落到 GBK 回退 → 整段中文被解成乱码（实测 500KB
        中文输出首字符即错）。这里最多回退 3 字节寻找合法边界。
        """
        if len(data) <= limit:
            return data
        cut = data[:limit]
        for back in range(0, 4):
            try:
                cut[:len(cut) - back].decode("utf-8")
                return cut[:len(cut) - back]
            except UnicodeDecodeError:
                continue
        return cut

    @staticmethod
    def _decode_output(data: bytes) -> str:
        """解码命令输出：按行分段选择 UTF-8 / GBK

        不能用「整段先试 UTF-8，失败再整体 GBK」：adb 输出常是混排——
        设备侧 shell 的英文/ASCII 行、应用 print 的 UTF-8 中文行、
        老车机的 GBK 中文行可能同时出现在一次输出里。整段二选一的结果
        是「只要有一个字节非法，整段 1000 行全部按 GBK 解」，其中的
        UTF-8 中文就变成乱码（反之亦然）。

        按行切分后逐行判定：每行独立尝试 UTF-8，失败再试 GBK。行是最小
        语义单元，编码不会跨行（换行符 0x0A 在多字节序列里不会出现，
        UTF-8 与 GBK 均是如此），因此逐行判定远比整段可靠。

        单行也可能混排（同一行里既有 UTF-8 又有 GBK 字节），此时退回
        errors="replace"，保证不抛异常且尽量可读。
        """
        if not data:
            return ""
        # 先用换行切分并保留行尾，保证还原后字节完全一致
        parts = data.splitlines(keepends=True)
        out: list[str] = []
        for raw in parts:
            if not raw:
                continue
            try:
                out.append(raw.decode("utf-8"))
                continue
            except UnicodeDecodeError:
                pass
            try:
                out.append(raw.decode("gbk"))
            except UnicodeDecodeError:
                # 行内混排：逐字节尽力解码（不抛异常）
                out.append(raw.decode("utf-8", errors="replace"))
        return "".join(out)

    def popen(self, args: list[str], drain: bool = True) -> subprocess.Popen | None:
        """
        异步执行命令（用于长任务如录屏、bugreport）
        调用方负责终止和读取输出
        drain=True 时启动守护线程排空 stdout/stderr 管道，防止子进程因管道写满而阻塞
        drain=False 时调用方自行读取 stdout，但仍排空 stderr 防止管道满死锁
        启动失败返回 None（调用方须判空）

        启动（含 EDR 拦截时 cmd.exe 中转降级）共用 _spawn：否则会出现
        「截图/查询可用、录屏与 bugreport 全部静默失败」的按调用路径分裂行为。
        """
        proc, err_kind, err_detail = self._spawn(args)
        if proc is None:
            if err_kind != "perm":      # perm 已在 _spawn 内记过 warning
                logger.warning(f"Popen 启动失败({args[:2]}): {err_detail or err_kind}")
            return None
        self._register(proc)
        if drain:
            # 启动守护线程读取管道输出，防止子进程因管道缓冲区满而永久阻塞
            threading.Thread(target=self._drain_output, args=(proc,), daemon=True,
                             name="PipeDrain").start()
        else:
            # drain=False 时调用方自行读取 stdout，但 stderr 仍需排空
            # 否则 stderr 管道满后子进程永久阻塞（如 monkey 测试）
            if proc.stderr:
                threading.Thread(
                    target=self._drain_pipe, args=(proc.stderr, "stderr"),
                    daemon=True, name="PipeDrain-err",
                ).start()
        return proc

    @staticmethod
    def _drain_pipe(pipe, name: str = ""):
        """持续读取单个管道直到 EOF，防止管道写满导致子进程阻塞"""
        try:
            while True:
                chunk = pipe.read(4096)
                if not chunk:
                    break
        except (OSError, ValueError):
            pass  # 管道已关闭，正常退出
        except Exception as e:
            # 非预期异常（如管道 EIO）：排空线程退出后子进程可能在写满管道时永久阻塞，
            # 至少 warn 级留痕，便于排查"adb 卡死"类问题
            logger.warning(f"drain {name} 线程异常退出（子进程可能因管道满而阻塞）: {e}")

    def _drain_output(self, proc: subprocess.Popen):
        """持续读取子进程 stdout/stderr，防止管道写满导致子进程阻塞
        并发读取两个管道，避免串行读取时一个管道满另一个无人读导致死锁
        两管道均 EOF（即子进程已退出）后自动注销进程记录，防止 _procs 无限累积"""
        threads = []
        if proc.stdout:
            t1 = threading.Thread(target=self._drain_pipe, args=(proc.stdout, "stdout"),
                                  daemon=True, name="PipeDrain-out")
            t1.start()
            threads.append(t1)
        if proc.stderr:
            t2 = threading.Thread(target=self._drain_pipe, args=(proc.stderr, "stderr"),
                                  daemon=True, name="PipeDrain-err")
            t2.start()
            threads.append(t2)
        # 两管道均 EOF 才能确认子进程已退出。加超时：万一管道句柄异常
        # 导致 read() 永不返回（设备/驱动异常），本守护线程不能永久挂住，
        # 否则 _unregister 永不执行、进程记录无限累积。
        # 超时则保留注册记录，交给 terminate_all / _safe_kill 兜底。
        deadline = 30.0
        for t in threads:
            t.join(timeout=deadline)
        if any(t.is_alive() for t in threads):
            # 超时后不能无条件保留注册记录：若子进程其实已经退出、
            # 只是管道句柄异常导致 read() 不返回，则 _unregister 永不执行，
            # _procs 会随时间无限累积。此处先确认进程是否还活着
            exited = False
            try:
                exited = proc.poll() is not None
            except Exception:
                pass
            if not exited:
                logger.warning(
                    f"管道排空线程超时未结束(pid={getattr(proc, 'pid', '?')})，"
                    f"进程仍在运行，保留记录交由退出清理")
                return
            # 进程已退出但管道未 EOF（驱动/句柄异常）：强制关闭管道让
            # 排空线程的 read() 抛错退出，并注销记录
            for pipe in (proc.stdout, proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except Exception:
                        pass
            logger.warning(
                f"子进程已退出但管道未 EOF(pid={getattr(proc, 'pid', '?')})，"
                f"已强制注销进程记录")
            self._unregister(proc)
            return
        # 本方法由 popen(drain=True) 启动的守护线程调用，线程对象归属该 proc：
        # 两管道均读到 EOF 说明子进程已退出，可安全注销（_unregister 内部有锁）
        self._unregister(proc)

    def _safe_kill(self, proc: subprocess.Popen):
        """安全终止子进程，确保不残留僵尸。
        Windows 下优先 taskkill /T 递归终止进程树（对照 terminate_all）：
        terminate/kill 只杀 adb.exe 本身，adb 派生的孙进程会残留。"""
        if sys.platform == 'win32' and getattr(proc, 'pid', None) is not None:
            try:
                tk = subprocess.Popen(
                    ['taskkill', '/PID', str(proc.pid), '/T', '/F'],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.CREATE_NO_WINDOW,
                )
                try:
                    tk.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        tk.kill()
                    except Exception:
                        pass
            except Exception:
                pass  # taskkill 不可用时落到下方通用路径
        try:
            proc.terminate()
            proc.wait(timeout=2)
        except Exception:
            if proc.poll() is None:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass  # 进程拒绝退出，最终由 OS 回收或 terminate_all 兜底
