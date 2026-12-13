"""
内置 MCU 私有协议诊断用例库（中控 MCU 串口诊断口）

与 uds_standard_cases 的区别：
- request/expect 是**应用层**指令（如 "FF 02 FF FF"），不是完整帧。
  引擎在 mcu 协议模式下自动补 [LEN][DATA][XOR] 封装。
- expect 只写服务前缀（如 "FF 31" / "FF 40"），结果码由引擎在固定偏移 4
  判定（0x00 = 成功），不写进 expect。
  为什么不用「服务+子命令」做更精确的前缀：实测响应里参数/子命令回显
  并不总在原位——读零件号 FF 40 FF FF 20 的应答是 FF 40 FF FF 00 20
  <数据>，偏移 4 是结果码、偏移 5 才是参数。expect 写成 "FF 40 FF FF 20"
  会永远匹配不上。串行执行 + 每条用例前重置解帧器已足够隔离。

指令来源（全部经 UartAssist 工程 cfg 核对，GBK 编码）::

    <工程诊断>/UA/MS11.cfg      主表 63 条
    <工程诊断>/UA/BT_wifi.cfg   BT/WiFi 16 条
    <工程诊断>/UA/uart_auth.cfg 串口鉴权 8 条
    <工程诊断>/UA/uart_infiele.cfg 模式切换 7 条

分组语义（按副作用递增排列，便于用户只挑安全的跑）：
    MCU 基础  设备身份与版本，纯读
    MCU 读取  各类只读查询，可反复执行
    MCU 测试  测试启动/结束对，会让设备进入测试态
    MCU 控制  会改变设备表现（音量/静音/风扇/输出通道）

**不内置的指令**（分三类，均来自 cfg 但故意排除）::

  1. 写入类 —— 会改写设备唯一数据或配置，误执行不可逆
       FF 41 FF FF xx ...     写零件号/序列号/生产日期/硬件版本/MAC/
                             客户定制品/煲机标志/产品颜色/配置(31)
       FF CF 0D / 0F FF ...   写 WIFI / Zigbee OTP 码
       FF CF 0A FF ...        写 WiFi SSID+密码
       FF FA 01 FF 01         写串口鉴权标志位
       FF FB 01 FF ...        写 jtag key
       AA BB A1/A2 ...        串口鉴权请求与签名（非 FF 帧格式，
                              首字节不是 FF，本解析器不适用）

  2. 会让设备进入不可用状态 —— 需要人工断电恢复
       FF CE 00 FF            快速休眠：车机会立刻休眠，串口断连
       FF FD 01 FF 01/02      切换 OEM / IN_FIELE 模式

  3. 本车型实测完全无应答 —— 内置会让整批执行出现固定 FAIL
       FF 34 FF FF            NAVI OS 版本
       FF 3D FF FF            DSP 版本
       FF A8 01 / 11 FF       USB / USB2 连接状态
       FF 80 19 FF 00/01      mute/unmute（本车型无应答）

  另有需要现场参数、无法内置固定值的：
       FF AB 13 FF xx <MAC>   连接 BT1/BT2（必须填目标设备 MAC）
需要时按上述 cfg 手工新增用例。

注意 FF 32（外设版本）虽在本车型返回结果码 A2（不支持），但响应本身
正常返回，保留内置并在 note 里说明——这样用户能看到「MCU 明确回复不支持」
与「完全无应答」的区别。
"""

from .diag_case import DiagCase

# 分组名（按副作用递增排列）
GROUP_MCU_BASIC = "MCU 基础"
GROUP_MCU_READ = "MCU 读取"
GROUP_MCU_TEST = "MCU 测试"
GROUP_MCU_CONTROL = "MCU 控制"

# 分组顺序：UI 里加载后按此顺序展示，无副作用的排前面
GROUP_ORDER = [GROUP_MCU_BASIC, GROUP_MCU_READ,
               GROUP_MCU_TEST, GROUP_MCU_CONTROL]


def _c(group: str, name: str, request: str, expect: str,
       note: str = "", **kw) -> DiagCase:
    return DiagCase(group=group, name=name, request=request,
                    expect=expect, note=note, **kw)


def mcu_standard_cases() -> list[DiagCase]:
    """返回内置 MCU 协议用例（只读 + 测试对 + 可控状态，不含任何写入）"""
    return [
        # ---- MCU 基础：设备身份，纯读 ----
        _c(GROUP_MCU_BASIC, "登陆工程模式", "FF 02 FF FF", "FF 02",
           "后续所有工程指令的前置条件；结果码 00 = 成功"),
        _c(GROUP_MCU_BASIC, "MCU 版本", "FF 31 FF FF", "FF 31",
           "应答带 ASCII 版本串，如 T1N_IC02676_01_41.8281_261126_R"),
        _c(GROUP_MCU_BASIC, "MCU 校验码", "FF 30 FF FF", "FF 30",
           "应答 2 字节校验码"),
        _c(GROUP_MCU_BASIC, "外设版本", "FF 32 FF FF", "FF 32",
           "本车型硬件不支持：应答结果码 A2 非 0 属预期，非通信故障"),
        _c(GROUP_MCU_BASIC, "BIOS 版本号", "FF 37 04 FF", "FF 37"),
        _c(GROUP_MCU_BASIC, "BLE 版本号", "FF 37 05 FF", "FF 37"),
        _c(GROUP_MCU_BASIC, "HSE 版本号", "FF FC 01 FF", "FF FC"),

        # ---- MCU 读取：各类只读查询，可反复执行 ----
        _c(GROUP_MCU_READ, "读取零件号", "FF 40 FF FF 20", "FF 40",
           "应答含 ASCII 零件号，如 703006696AA"),
        _c(GROUP_MCU_READ, "读取产品序号", "FF 40 FF FF 00", "FF 40"),
        _c(GROUP_MCU_READ, "读取 12NC 序列号", "FF 40 FF FF 01", "FF 40"),
        _c(GROUP_MCU_READ, "读取生产日期", "FF 40 FF FF 02", "FF 40",
           "应答为 BCD 日期，如 20 26 06 24"),
        _c(GROUP_MCU_READ, "读取硬件版本", "FF 40 FF FF 0D", "FF 40"),
        _c(GROUP_MCU_READ, "读取煲机标志", "FF 40 FF FF 1E", "FF 40"),
        _c(GROUP_MCU_READ, "读取煲机结果", "FF 40 FF FF 10", "FF 40"),
        _c(GROUP_MCU_READ, "读取客户定制供应商码", "FF 40 FF FF 2C", "FF 40"),
        _c(GROUP_MCU_READ, "读取客户定制序列号", "FF 40 FF FF 2D", "FF 40"),
        _c(GROUP_MCU_READ, "读取产品颜色简码", "FF 40 FF FF 61", "FF 40"),
        _c(GROUP_MCU_READ, "读取 MAC 地址信息", "FF 40 FF FF 5F", "FF 40",
           "应答为 71 字节长帧，解析器需支持分批到达"),
        _c(GROUP_MCU_READ, "读取网络配置字", "FF 40 FF FF 49", "FF 40"),
        _c(GROUP_MCU_READ, "读取密钥状态", "FF 40 FF FF 5E", "FF 40"),
        _c(GROUP_MCU_READ, "查看配置字", "FF 40 FF FF 31", "FF 40",
           "对应写配置 FF 41 FF FF 31（本库不内置写入）"),
        _c(GROUP_MCU_READ, "读取 WIFI OTP 码", "FF CF 0E FF", "FF CF"),
        _c(GROUP_MCU_READ, "读取 Zigbee OTP 码", "FF CF 10 FF", "FF CF"),
        _c(GROUP_MCU_READ, "读取串口鉴权标志位", "FF FA 02 FF", "FF FA"),
        _c(GROUP_MCU_READ, "获取风扇当前是否启动", "FF C7 02 FF", "FF C7"),
        _c(GROUP_MCU_READ, "获取风扇转速", "FF C7 05 FF", "FF C7"),
        _c(GROUP_MCU_READ, "获取当前模式", "FF FD 00 FF", "FF FD",
           "OEM / IN_FIELE 模式；切换模式不可逆，本库不内置"),

        # ---- MCU 测试：成对使用，会让设备进入测试态 ----
        _c(GROUP_MCU_TEST, "开始 RTC 测试", "FF B1 00 FF", "FF B1",
           "测试入口，会影响 RTC 走时精度，测完建议执行结束指令"),
        _c(GROUP_MCU_TEST, "结束 RTC 测试", "FF B1 01 FF", "FF B1",
           "与「开始 RTC 测试」配对执行"),
        _c(GROUP_MCU_TEST, "开始风扇测试", "FF C7 03 FF", "FF C7",
           "风扇会开始转动，注意散热与噪音；配「结束风扇测试」"),
        _c(GROUP_MCU_TEST, "结束风扇测试", "FF C7 04 FF", "FF C7"),
        _c(GROUP_MCU_TEST, "开始摄像头测试", "FF A1 12 FF", "FF A1",
           "摄像头进入测试输出；配「结束摄像头测试」"),
        _c(GROUP_MCU_TEST, "结束摄像头测试", "FF A1 14 FF", "FF A1"),

        # ---- MCU 控制：会改变车机实际表现 ----
        _c(GROUP_MCU_CONTROL, "设置音量", "FF 80 10 FF 64", "FF 80",
           "把音量设为 0x64(100)。执行后车机音量会变化，注意场合"),
        _c(GROUP_MCU_CONTROL, "mute 控制", "FF 80 19 FF 01", "FF 80",
           "静音。本车型可能无应答，属已知情况"),
        _c(GROUP_MCU_CONTROL, "unmute 控制", "FF 80 19 FF 00", "FF 80",
           "取消静音。本车型可能无应答，属已知情况"),
        _c(GROUP_MCU_CONTROL, "播放 chime 音", "FF 80 1C FF 01", "FF 80",
           "车机会播放提示音，注意场合"),
        _c(GROUP_MCU_CONTROL, "停止 chime 音", "FF 80 1C FF 00", "FF 80"),
        _c(GROUP_MCU_CONTROL, "开启风扇转动", "FF C7 01 FF", "FF C7",
           "风扇开始转动，注意散热与噪音"),
        _c(GROUP_MCU_CONTROL, "停止风扇转动", "FF C7 00 FF", "FF C7"),
        _c(GROUP_MCU_CONTROL, "设置风扇占空比", "FF C7 06 FF 32", "FF C7",
           "占空比 0x32(50%)。转速过高会明显增加噪音"),
        _c(GROUP_MCU_CONTROL, "DMS 输出", "FF A1 1B FF 00 02", "FF A1",
           "切到驾驶员监控画面输出，会改变当前显示"),
        _c(GROUP_MCU_CONTROL, "AVM 输出 1", "FF A1 1B FF 0C 01", "FF A1",
           "切到全景影像输出通道，会改变当前显示"),
        _c(GROUP_MCU_CONTROL, "DP 投屏输出", "FF A1 1B FF 10 03", "FF A1",
           "切到 DP 投屏通道，会改变当前显示"),
        _c(GROUP_MCU_CONTROL, "MIC 录音 2 开", "FF AD 02 FF 02", "FF AD",
           "打开第二路麦克风录音通道"),
        _c(GROUP_MCU_CONTROL, "开始 BT1 测试", "FF AB 00 FF 00", "FF AB",
           "蓝牙1 进入测试态；配「结束 BT1 测试」"),
        _c(GROUP_MCU_CONTROL, "结束 BT1 测试", "FF AB 05 FF 00", "FF AB"),
        _c(GROUP_MCU_CONTROL, "开始 BT2 测试", "FF AB 00 FF 01", "FF AB",
           "蓝牙2 进入测试态；配「结束 BT2 测试」"),
        _c(GROUP_MCU_CONTROL, "结束 BT2 测试", "FF AB 05 FF 01", "FF AB"),
        _c(GROUP_MCU_CONTROL, "WiFi1 强度", "FF CF 07 FF 00", "FF CF",
           "读 WiFi1 信号强度（只读，归此处因同属无线模块）"),
        _c(GROUP_MCU_CONTROL, "WiFi2 强度", "FF CF 07 FF 01", "FF CF",
           "读 WiFi2 信号强度"),
    ]


def mcu_cases_by_group() -> dict[str, list[DiagCase]]:
    """按分组归类，供 UI 按 GROUP_ORDER 展示"""
    out: dict[str, list[DiagCase]] = {g: [] for g in GROUP_ORDER}
    for c in mcu_standard_cases():
        out.setdefault(c.group, []).append(c)
    return out
