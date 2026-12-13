"""数据目录解析（便携优先）

超级ADB 以「免安装、拷走即用」为分发方式：整个程序目录复制到另一台
电脑后应连同配置、用例库、快捷指令一起可用。因此数据目录按以下优先级
解析，第一个可写者胜出：

1. ``SUPERADB_DATA`` 环境变量指定的目录
   —— 供产线统一把数据指向共享盘或固定盘符，也是排障时强制隔离的开关
2. ``<程序目录>/data``
   —— 便携模式。程序目录可写即用，拷走整个文件夹数据一起走
3. ``%APPDATA%\\超级ADB``（非 Windows 为 ``~/.config/超级ADB``）
   —— 程序放在只读位置（Program Files、只读共享盘、光盘）时的兜底

日志与数据库都放在同一个数据根下，避免用户排查时找不到其中一份。

为什么默认选程序目录而不是 %APPDATA%：绿色版的典型使用场景是拷在
U 盘或产线共享盘上运行，用户对「数据跟着程序走」有明确预期；写进
%APPDATA% 会让换机后配置、用例库全部消失，与免安装承诺矛盾。
"""

import logging
import os
import sys

logger = logging.getLogger("超级ADB")

# 便携模式下数据目录名（位于程序目录内）
DATA_DIR_NAME = "data"

# 程序只读时的兜底目录名（位于 %APPDATA%）
_FALLBACK_DIR_NAME = "超级ADB"

_resolved_data_dir: str | None = None
_resolved_source: str = ""


def program_dir() -> str:
    """程序所在目录（打包态为 exe 目录，源码态为仓库根）"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    # 源码态：本文件位于 <root>/app/core/paths.py
    return os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))


def _fallback_data_dir() -> str:
    """程序目录不可写时的用户级数据目录"""
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or os.path.expanduser("~")
    else:
        base = os.path.expanduser("~/.config")
    return os.path.join(base, _FALLBACK_DIR_NAME)


def _try_make_writable(path: str) -> bool:
    """创建目录并验证真正可写（存在≠可写：只读盘/权限不足/沙箱）

    只检查 os.access 不够：Windows 上受 UAC 虚拟化与网络盘影响，
    access 通过但实际写入才失败。这里实写一个探针文件确认。
    """
    try:
        os.makedirs(path, exist_ok=True)
    except OSError:
        return False
    probe = os.path.join(path, ".write_probe")
    try:
        with open(probe, "w", encoding="utf-8") as f:
            f.write("ok")
        os.remove(probe)
        return True
    except OSError:
        return False


def data_dir() -> str:
    """解析并创建数据根目录（进程内只解析一次，结果缓存）

    缓存是必要的：多处调用若在同一进程内得到不同结果（例如 U 盘中途
    拔出导致可写性翻转），配置与日志会分裂到两个目录，用户看到的是
    「设置丢了」。首解析后固定，本次运行不再改变。
    """
    global _resolved_data_dir, _resolved_source
    if _resolved_data_dir is not None:
        return _resolved_data_dir

    # 1. 环境变量显式指定：优先且不被可写性静默降级——用户既然指定了，
    #    失败就该明确报错，而不是悄悄换到别处
    env_dir = os.environ.get("SUPERADB_DATA")
    if env_dir:
        env_dir = os.path.abspath(os.path.expanduser(env_dir))
        if _try_make_writable(env_dir):
            _resolved_data_dir = env_dir
            _resolved_source = "SUPERADB_DATA 环境变量"
        else:
            logger.error("SUPERADB_DATA 指定的目录不可写: %s，回退默认位置",
                         env_dir)

    # 2. 便携模式：程序目录下 data\
    if _resolved_data_dir is None:
        portable = os.path.join(program_dir(), DATA_DIR_NAME)
        if _try_make_writable(portable):
            _resolved_data_dir = portable
            _resolved_source = "程序目录（便携模式）"

    # 3. 兜底：用户级目录
    if _resolved_data_dir is None:
        fallback = _fallback_data_dir()
        if _try_make_writable(fallback):
            _resolved_data_dir = fallback
            _resolved_source = "用户应用数据目录（程序目录不可写）"
        else:
            # 三个位置全不可写：程序无法持久化，但不能因此不启动。
            # 退到临时目录并明确告警——诊断包/日志能看出这条。
            import tempfile
            tmp = os.path.join(tempfile.gettempdir(), "SuperADB")
            os.makedirs(tmp, exist_ok=True)
            _resolved_data_dir = tmp
            _resolved_source = "系统临时目录（无任何可写持久位置）"
            logger.error("无法创建任何持久数据目录，配置将在退出后丢失: %s", tmp)

    logger.info("数据目录: %s（%s）", _resolved_data_dir, _resolved_source)
    return _resolved_data_dir


def data_source() -> str:
    """数据目录来源的人类可读说明（供设置页/诊断包展示）"""
    data_dir()  # 确保已完成解析
    return _resolved_source


def db_path() -> str:
    """配置文件（SQLite）路径"""
    return os.path.join(data_dir(), "super_adb.db")


def log_path() -> str:
    """应用日志路径"""
    return os.path.join(data_dir(), "_app.log")


def is_portable() -> bool:
    """当前是否运行在便携模式（数据在程序目录内）"""
    data_dir()
    return _resolved_source.startswith("程序目录")


def has_legacy_user_data() -> str | None:
    """检测用户级目录下是否存在历史数据（便携化迁移提示用）

    返回历史数据库路径；不存在返回 None。只在**便携模式生效**且
    当前数据目录里还没有数据库时才有意义——此时用户此前用的是
    写到 %APPDATA% 的旧版本，需要提示迁移。
    """
    if not is_portable():
        return None
    legacy_db = os.path.join(_fallback_data_dir(), "super_adb.db")
    if os.path.isfile(legacy_db) and not os.path.isfile(db_path()):
        return legacy_db
    return None


def migrate_legacy_data(legacy_db: str) -> bool:
    """把用户级目录的历史数据迁移到当前数据目录

    只迁移数据库及其 WAL/SHM 伴生文件——业务数据（截图/录屏/monkey
    报告）存的是用户指定目录的路径，不跟随迁移。迁移用复制而非移动，
    旧数据保留：用户可能同时装着旧版本，误删会破坏它。
    """
    import shutil
    try:
        dest = db_path()
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.copy2(legacy_db, dest)
        for suffix in ("-wal", "-shm"):
            side = legacy_db + suffix
            if os.path.exists(side):
                shutil.copy2(side, dest + suffix)
        logger.info("已从旧数据目录迁移配置: %s -> %s", legacy_db, dest)
        return True
    except OSError as e:
        logger.error("迁移旧配置失败: %s", e)
        return False
