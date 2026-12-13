"""集成验证（标准 pytest 函数）：模块可导入、服务可实例化、接口/信号完整。
不触碰真实用户配置——ConfigService 用 tmp_config fixture 的临时 db。"""
import inspect

from app.core.services.adb_service import AdbService
from app.core.services.scrcpy_service import ScrcpyService

# 对外接口完整
_REQUIRED_ATTRS = (
    "start", "stop", "is_running", "send_tap", "send_swipe",
    "notify_frame_consumed", "frame_ready", "fps_changed", "started",
    "stopped", "error", "resolution_detected",
)

# start 签名兼容（panel 调用 device/display_id/target_fps/use_raw 关键字）
_START_KEYWORDS = ("device", "display_id", "target_fps", "use_raw")


def _make_services(tmp_config):
    cfg = tmp_config  # ConfigService() 单例即 tmp_config 重建的临时实例
    adb = AdbService(cfg)
    ss = ScrcpyService(adb)
    return cfg, adb, ss


def test_scrcpy_service_interface_complete(tmp_config, qt_app):
    """ScrcpyService 必须具备面板依赖的全部对外接口/信号"""
    _, _, ss = _make_services(tmp_config)
    for name in _REQUIRED_ATTRS:
        assert hasattr(ss, name), f"ScrcpyService 缺少 {name}"


def test_start_signature_compatible(tmp_config, qt_app):
    """start() 签名兼容 panel 的关键字调用（device/display_id/target_fps/use_raw）"""
    _, _, ss = _make_services(tmp_config)
    sig = inspect.signature(ss.start)
    for kw in _START_KEYWORDS:
        assert kw in sig.parameters, f"start() 缺少参数 {kw}"


def test_services_instantiate_with_tmp_config(tmp_config, qt_app):
    """AdbService/ScrcpyService 能以临时 ConfigService 实例化（不抛异常）"""
    cfg, adb, ss = _make_services(tmp_config)
    assert cfg is tmp_config
    assert adb is not None and ss is not None
    assert ss.is_running() is False
