# 超级ADB 应用包


"""超级ADB 应用包"""

# 应用版本：设置页「关于」与日志启动行使用。
# 改动功能集合时同步更新，便于用户报障时确认版本。
__version__ = "1.0.0"


def mask_serial(serial, keep: int = 2) -> str:
    """日志用设备序列号掩码：保留前后 keep 字符，中间以 * 折叠。
    c7796099 → c7*****99；短串（<=2*keep）整串掩码。None/空返回原值。
    用途：日志中设备序列号属可标识信息，落盘统一脱敏。"""
    if not serial:
        return serial or ""
    s = str(serial)
    if len(s) <= keep * 2:
        return "*" * len(s)
    return f"{s[:keep]}{'*' * (len(s) - keep * 2)}{s[-keep:]}"
