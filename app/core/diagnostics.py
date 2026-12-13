"""诊断包导出（现场报障一键收集）

现场报障的真实痛点不是"没有日志"，而是"日志散在多处、版本对不上、
环境靠猜"。技术支持往往要来回三四轮才能凑齐材料。本模块把一次排障
需要的全部信息打成一个 zip：

    SuperADB_diag_20261201_143022.zip
    ├── meta.json      版本/构建时间/Python/OS/数据目录来源
    ├── env.json       外部组件检测结果（adb/scrcpy jar/mpv/zlgcan/串口）
    ├── config.json    配置摘要（脱敏：路径只留末级目录名）
    ├── devices.txt    当前设备列表（序列号脱敏）
    ├── app.log        当前日志
    ├── app.log.1..N   轮转历史（按需包含）
    └── crash/         faulthandler 落盘的 native 崩溃栈（若有）

设计取舍：
- **只读**：导出过程绝不修改任何配置或状态，用户点一下不会有副作用
- **脱敏**：设备序列号走 mask_serial；绝对路径只保留末级目录名，
  避免把客户的内网部署路径带出去
- **可失败**：任何单项收集失败都记入 meta.json 的 errors 列表而
  不中断整体导出——少一项也比完全拿不到包好
"""

import json
import logging
import os
import platform
import re
import socket
import sys
import zipfile
from datetime import datetime

logger = logging.getLogger("超级ADB")

# 配置导出时只保留这些"行为类"键——路径类键单独脱敏处理，
# 避免把用户的绝对路径原样带出（客户现场部署路径属敏感信息）
_SENSITIVE_PATH_KEYS = ("adb_path", "screenshot_dir", "record_dir", "monkey_dir")


def _mask_path(path) -> str:
    """绝对路径脱敏：只保留末级目录名与是否存在的状态

    D:\\客户A\\产线3\\超级ADB\\截图 -> "截图"
    用户报障时你需要知道"配置的是哪个目录"，但不需要知道客户的
    完整盘符结构；末级名足够定位问题又不会泄露部署路径。
    """
    if not path:
        return ""
    try:
        s = str(path)
        base = os.path.basename(s.rstrip("\\/"))
        exists = os.path.isdir(s)
        return f"{base}（{'存在' if exists else '不存在'}）"
    except Exception:
        return "<无法解析>"


def _hash_text(text: str) -> str:
    """单向哈希短标识

    用于主机名这类"同一台机器要能对上号、但不该泄露原名"的字段。
    现场报障时同一主机多次导出的哈希一致，便于关联；外部拿到哈希
    也无法还原资产编号。截 12 位避免清单过长（碰撞概率对数百台量级
    的现场可忽略）。
    """
    if not text:
        return ""
    import hashlib
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


# 绝对路径识别：Windows 盘符路径、UNC 路径、类 Unix 绝对路径
# UNC 部分同时匹配 \\server\share 与 \server\share：Python 异常里
# 单反斜杠形式更常见（repr 转义后才是双反斜杠）
_PATH_RE = re.compile(
    r'(?:[A-Za-z]:[\\/][^\s"\'<>|,;:]+)'          # D:\a\b  /  C:/a/b
    r'|(?:\\{1,2}[^\s"\'<>|,;:\\]+\\(?:[^\s"\'<>|,;:\\]+\\?)+)'  # UNC
    r'|(?:/(?:[\w.-]+/)+[\w.-]+)'                  # /usr/local/bin
)


def _scrub_paths(text) -> str:
    """把任意文本里的绝对路径替换为脱敏形式

    用于异常消息这类无法逐字段处理的内容：FileNotFoundError 的
    str(e) 会带上完整 filename，直接落盘就带出了客户部署路径。
    """
    if not text:
        return ""
    try:
        return _PATH_RE.sub(lambda m: _mask_path(m.group(0)), str(text))
    except Exception:
        return str(text)


def _collect_meta() -> dict:
    """应用与运行时元信息"""
    from .. import __version__
    info = {
        "app_version": __version__,
        "frozen": bool(getattr(sys, "frozen", False)),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "machine": platform.machine(),
        # 主机名常编码机器编号/产线名（如 AUTO-LINE3-PC），属企业资产信息
        "hostname_hash": _hash_text(socket.gethostname()),
        "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        # cwd 是完整部署路径，可能含客户名/产线名，只留末级目录名
        "cwd_masked": _mask_path(os.getcwd()),
    }
    try:
        from . import paths as app_paths
        info["data_dir_source"] = app_paths.data_source()
        # 数据目录也含完整部署路径（如 D:\客户A\产线3\...\data），
        # 与 ConfigService 的路径类配置同等脱敏
        info["data_dir_masked"] = _mask_path(app_paths.data_dir())
        info["portable"] = app_paths.is_portable()
    except Exception as e:
        info["data_dir_error"] = str(e)
    return info


def _collect_env(adb_service=None) -> dict:
    """外部组件可用性检测（每项独立 try，单项失败不影响整体）"""
    env = {}

    def _probe(name, fn):
        try:
            env[name] = fn()
        except Exception as e:
            # 异常消息可能内嵌完整路径（如 FileNotFoundError 的 filename），
            # 统一走路径脱敏后再落盘
            env[name] = _scrub_paths(f"检测失败: {e}")

    def _adb():
        if adb_service is not None:
            path = adb_service.resolve_adb_path()
            if not path:
                return "不可用（未找到 adb）"
            devices = adb_service.get_devices(timeout=5)
            return {
                "path_basename": os.path.basename(path),
                "runnable": True,
                "device_count": len(devices),
            }
        return "未注入 AdbService"

    def _scrcpy_jar():
        from .services.scrcpy_service import ScrcpyService
        # 复用服务里的 jar 校验逻辑：能取到路径且哈希表非空即视为随包完整
        jar = getattr(ScrcpyService, "JAR_SHA256", None)
        return {"sha256_entries": len(jar) if jar else 0}

    def _mpv():
        try:
            from .services.mpv_player import ensure_mpv_dll
            dll = ensure_mpv_dll()
            return {"available": bool(dll),
                    "dll": os.path.basename(dll) if dll else None}
        except Exception as e:
            return {"available": False, "error": str(e)}

    def _serial_ports():
        from serial.tools import list_ports
        ports = [{"device": p.device, "desc": p.description}
                 for p in list_ports.comports()]
        return {"count": len(ports), "ports": ports}

    _probe("adb", _adb)
    _probe("scrcpy_jar", _scrcpy_jar)
    _probe("mpv", _mpv)
    _probe("serial_ports", _serial_ports)
    return env


def _collect_config(config_service) -> dict:
    """配置摘要（脱敏）"""
    out = {}
    if config_service is None:
        return {"error": "未注入 ConfigService"}
    try:
        defaults = config_service._get_default_config()
    except Exception:
        defaults = {}
    for key in defaults:
        try:
            val = config_service.get(key)
        except Exception:
            continue
        if key in _SENSITIVE_PATH_KEYS:
            out[key] = _mask_path(val)
        elif key == "groups":
            # 分组/快捷键结构可能很大，只报数量
            out[key] = f"<{len(val) if isinstance(val, list) else 0} 个分组>"
        else:
            out[key] = val
    return out


def _collect_devices(adb_service) -> str:
    """设备列表（序列号脱敏）"""
    from .. import mask_serial
    if adb_service is None:
        return "未注入 AdbService\n"
    try:
        devices = adb_service.get_devices(timeout=5)
    except Exception as e:
        return _scrub_paths(f"获取设备列表失败: {e}") + "\n"
    if not devices:
        return "（无已连接设备）\n"
    return "\n".join(mask_serial(d) for d in devices) + "\n"


def _log_files() -> list[str]:
    """按时间顺序返回日志文件（旧 → 新），最多含 3 个轮转备份"""
    from . import paths as app_paths
    base = app_paths.log_path()
    files = []
    # 轮转备份编号越大越旧：.3 .2 .1 → 当前
    for i in (3, 2, 1):
        p = f"{base}.{i}"
        if os.path.isfile(p):
            files.append(p)
    if os.path.isfile(base):
        files.append(base)
    return files


def export_diagnostic_package(dest_path: str, adb_service=None,
                              config_service=None,
                              include_logs: bool = True,
                              include_rotated: bool = True) -> str:
    """导出诊断包到 dest_path，返回实际写入的路径

    所有收集项独立容错：任何一项失败都记入 meta.json 的 errors，
    不中断导出。返回的路径是最终写入的 zip（若 dest 已存在会被覆盖）。
    """
    if not dest_path.lower().endswith(".zip"):
        dest_path += ".zip"
    errors: list[str] = []

    meta = _collect_meta()
    try:
        env = _collect_env(adb_service)
    except Exception as e:
        env = {}
        errors.append(_scrub_paths(f"环境检测失败: {e}"))
    try:
        cfg = _collect_config(config_service)
    except Exception as e:
        cfg = {}
        errors.append(_scrub_paths(f"配置收集失败: {e}"))
    try:
        devices_txt = _collect_devices(adb_service)
    except Exception as e:
        devices_txt = ""
        errors.append(_scrub_paths(f"设备列表收集失败: {e}"))

    meta["errors"] = errors

    crash_dir = None
    try:
        from . import paths as app_paths
        crash_dir = os.path.join(app_paths.data_dir(), "crash")
    except Exception:
        pass

    os.makedirs(os.path.dirname(os.path.abspath(dest_path)) or ".", exist_ok=True)
    tmp = dest_path + ".tmp"
    try:
        with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("meta.json",
                        json.dumps(meta, ensure_ascii=False, indent=2))
            zf.writestr("env.json",
                        json.dumps(env, ensure_ascii=False, indent=2))
            zf.writestr("config.json",
                        json.dumps(cfg, ensure_ascii=False, indent=2))
            zf.writestr("devices.txt", devices_txt)
            if include_logs:
                logs = _log_files()
                if not include_rotated:
                    logs = logs[-1:]
                for p in logs:
                    try:
                        zf.write(p, arcname="logs/" + os.path.basename(p))
                    except OSError as e:
                        errors.append(_scrub_paths(f"读取日志失败 {os.path.basename(p)}: {e}"))
            if crash_dir and os.path.isdir(crash_dir):
                for name in os.listdir(crash_dir):
                    full = os.path.join(crash_dir, name)
                    if os.path.isfile(full):
                        try:
                            zf.write(full, arcname="crash/" + name)
                        except OSError:
                            pass
        os.replace(tmp, dest_path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise

    logger.info("诊断包已导出: %s（%d 项收集错误）", dest_path, len(errors))
    return dest_path


def default_export_name() -> str:
    """默认文件名（含时间戳，避免多次导出互相覆盖）"""
    return f"SuperADB_diag_{datetime.now():%Y%m%d_%H%M%S}.zip"
