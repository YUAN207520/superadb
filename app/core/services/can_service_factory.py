"""CAN 服务工厂：按厂商构造对应的服务实例

为什么需要工厂而不是在 main_controller 里 if/else：
- UI 侧只认识 BaseCanService 的鸭子类型接口，不应知道具体厂商类
- 新增厂商只需在这里注册一行，UI 与装配层零改动
- 厂商名字符串（"tosun"/"zlg"）是配置里持久化的值，必须集中校验，
  避免拼写错误导致「静默回落到默认厂商」

**驱动常驻约定**：工厂始终返回**同一个实例**（按厂商缓存）。切换厂商时
旧的实例不销毁，只 shutdown()（断开硬件 + 释放驱动）。原因见
base_can_service.py 模块 docstring：运行期卸载 TSMaster.dll 会导致
Delphi VCL 残留回调触发 DEP 违规闪退。
"""

import logging

from .base_can_service import BaseCanService

logger = logging.getLogger("超级ADB.CanServiceFactory")

# 厂商注册表：新增厂商在这里加一行即可
_VENDORS: dict[str, type[BaseCanService]] = {}

# 旧配置没有 vendor 字段时的默认厂商（历史版本只有 TOSUN）
DEFAULT_VENDOR = "tosun"

# 厂商显示名（UI 下拉用）
VENDOR_LABELS = {
    "tosun": "同星 TOSUN",
    "zlg": "周立功 ZLG",
}


def _register_defaults():
    """延迟注册：避免模块导入时就加载 ctypes/DLL 相关模块"""
    global _VENDORS
    if _VENDORS:
        return
    from .tosun_can_service import TosunCanService
    from .zlg_can_service import ZlgCanService
    _VENDORS = {"tosun": TosunCanService, "zlg": ZlgCanService}


def available_vendors() -> list[str]:
    """可用厂商列表（顺序稳定，UI 下拉直接用）"""
    _register_defaults()
    return list(_VENDORS)


def normalize_vendor(vendor: str | None) -> str:
    """把配置里的厂商名规整为合法值

    未知值回落到默认厂商而不是报错：旧配置/手改配置写错字时，
    宁可让程序正常启动（TOSUN 是历史默认），也不要卡在启动阶段。
    """
    _register_defaults()
    if not vendor:
        return DEFAULT_VENDOR
    key = str(vendor).strip().lower()
    if key in _VENDORS:
        return key
    logger.warning("未知的 CAN 厂商 %r，回落为 %s", vendor, DEFAULT_VENDOR)
    return DEFAULT_VENDOR


def vendor_label(vendor: str) -> str:
    return VENDOR_LABELS.get(vendor, vendor)


def create(vendor: str | None, parent=None) -> BaseCanService:
    """按厂商构造服务实例（每次新建，仅用于测试或一次性场景）

    生产代码请用 get_shared()：驱动常驻策略要求同厂商实例唯一。
    """
    _register_defaults()
    key = normalize_vendor(vendor)
    cls = _VENDORS[key]
    return cls(parent)


# 按厂商缓存的单例（驱动常驻：见模块 docstring）
_SHARED: dict[str, BaseCanService] = {}


def get_shared(vendor: str | None, parent=None) -> BaseCanService:
    """取得该厂商的共享实例（首次调用时构造）

    parent 只在首次构造时生效——Qt 的父子关系一旦建立不能改，
    后续调用传不同 parent 不会重新挂载。
    """
    key = normalize_vendor(vendor)
    svc = _SHARED.get(key)
    if svc is None:
        svc = create(key, parent)
        _SHARED[key] = svc
        logger.info("已创建 %s CAN 服务实例", key)
    return svc


def shutdown_all():
    """程序退出时调用：断开所有厂商的硬件并释放驱动

    只 shutdown 不删除缓存：如果某处还持有服务引用（信号已连接），
    删除缓存会让它变成悬空对象。进程即将退出，内存回收交给 OS。
    """
    for key, svc in list(_SHARED.items()):
        try:
            svc.shutdown()
        except Exception:
            logger.exception("关闭 %s CAN 服务失败", key)


def reset_for_test():
    """测试专用：清空缓存，让 get_shared 下次重新构造"""
    _SHARED.clear()
