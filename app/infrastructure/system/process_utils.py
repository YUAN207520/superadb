"""子进程终止工具

多处需要「先礼貌后强制」地结束子进程，此前各服务各写一遍 try/except 嵌套，
超时与兜底策略不一致。集中在这里保证语义统一：

1. terminate() 并等待 —— 给进程一次正常退出的机会
2. 超时或异常则 kill() 再等待 —— 防止 terminate 被忽略
3. 仍失败仅记录，交由 OS 回收 —— 绝不让清理路径抛异常打断上层流程

Windows 下强制终止走 taskkill /T：adb.exe 会派生子进程（如 push 时的
传输进程），proc.kill() 只结束 adb.exe 本身，子进程会变成孤儿继续占用
设备端口；/T 递归终止整棵树。这与 adb_executor 的 terminate_all 语义
保持一致（那里早已使用 /T）。
"""
import logging
import subprocess
import sys

logger = logging.getLogger("超级ADB.ProcessUtils")

DEFAULT_TERMINATE_TIMEOUT = 2.0
DEFAULT_KILL_TIMEOUT = 2.0


def _kill_tree(proc: subprocess.Popen) -> None:
    """强制终止进程及其子进程

    Windows 用 taskkill /T /F；其他平台退回 kill()。
    taskkill 失败（进程已退出/无权限）不抛异常。
    """
    if sys.platform == "win32" and getattr(proc, "pid", None) is not None:
        try:
            tk = subprocess.Popen(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            try:
                tk.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tk.kill()
            if tk.returncode == 0:
                return
        except Exception:
            pass  # 回退到 kill()
    proc.kill()


def terminate_and_wait(
    proc: subprocess.Popen | None,
    timeout: float = DEFAULT_TERMINATE_TIMEOUT,
    kill_timeout: float = DEFAULT_KILL_TIMEOUT,
) -> bool:
    """终止子进程并回收，返回进程是否确认退出

    proc 为 None 或已退出时直接返回 True。失败路径不抛异常：
    清理流程不应因进程拒绝退出而中断调用方的资源释放。
    """
    if proc is None:
        return True
    if proc.poll() is not None:
        return True
    try:
        proc.terminate()
        proc.wait(timeout=timeout)
        return True
    except Exception:
        pass
    try:
        _kill_tree(proc)
        proc.wait(timeout=kill_timeout)
        return True
    except Exception:
        logger.warning(
            f"子进程拒绝退出(pid={getattr(proc, 'pid', '?')})，交由 OS 回收")
        return False
