"""
内置标准 UDS 诊断用例库（对标 CANoe Diagnostic 的 Diagnostic Description 树）

分组结构参考 CANoe 默认 UDS 诊断描述：
    Sessions / Ecu Reset / Security Access / Communication Control /
    ECU Identification / Routine Control / Tester Present / Fault Memory /
    Raw Telegrams

约定：
- request/expect 均为应用层 HEX（不含 ISO-TP 头，SI 与 PCI 由传输层处理）
- expect 用正响应前缀（如 "50 03"），匹配逻辑见 uds_matcher.match_response
- 含 XX 占位符的用例需用户编辑后执行（引擎会直接判 FAIL 并提示）
- 分组名与 CANoe 保持一致，便于用户对照 CANoe 操作

这些用例只读展示，用户导入到自己的用例表后可自由增删改。
"""


from .diag_case import MODE_PERIODIC, DiagCase

# 分组名常量（与 CANoe 诊断树一致）
GROUP_SESSIONS = "Sessions"
GROUP_ECU_RESET = "Ecu Reset"
GROUP_SECURITY = "Security Access"
GROUP_COMM = "Communication Control"
GROUP_ECU_ID = "ECU Identification"
GROUP_ROUTINE = "Routine Control"
GROUP_TESTER = "Tester Present"
GROUP_DTC = "Fault Memory"
GROUP_RAW = "Raw Telegrams"


def _c(group: str, name: str, request: str, expect: str,
       note: str = "", **kw) -> DiagCase:
    return DiagCase(group=group, name=name, request=request,
                    expect=expect, note=note, **kw)


def standard_cases() -> list[DiagCase]:
    """返回内置标准 UDS 用例列表（每次调用产生新对象，可安全编辑）"""
    cases: list[DiagCase] = []

    # ---- Sessions ----
    cases += [
        _c(GROUP_SESSIONS, "10 01 - Default Session Start", "10 01", "50 01",
           "进入默认会话，ECU 恢复最基础的诊断能力"),
        _c(GROUP_SESSIONS, "10 03 - Extended Diagnostic Session Start",
           "10 03", "50 03", "进入扩展会话，解锁大部分诊断服务"),
        _c(GROUP_SESSIONS, "10 02 - Programming Session Start", "10 02", "50 02",
           "进入编程会话（刷写用，谨慎使用）"),
    ]

    # ---- Ecu Reset ----
    cases += [
        _c(GROUP_ECU_RESET, "11 03 - SoftReset Reset", "11 03", "51 03",
           "软复位：重新初始化但不掉电，保留非易失存储"),
        _c(GROUP_ECU_RESET, "11 01 - Hard Reset Reset", "11 01", "51 01",
           "硬复位：等价于重新上电，诊断链路会中断"),
    ]

    # ---- Security Access ----
    # 27 01/02 (level 1)、27 05/06 (level 5) 成对出现
    # 链式执行：发 27 0N 取 seed → SeedKeyProvider.compute → 发 27 0N+1 key
    cases += [
        _c(GROUP_SECURITY, "27 01 - requestSeed_1 Request", "27 01", "67 01",
           "请求 Level 1 种子（正响应 67 01 <seed...>）"),
        _c(GROUP_SECURITY, "27 02 - requestSeed_1 Key Send", "27 02 XX XX",
           "67 02",
           "发送 Level 1 密钥：需先加载密钥文件并由 27 01 得到 seed 后计算"),
        _c(GROUP_SECURITY, "27 05 - requestSeed_5 Request", "27 05", "67 05",
           "请求 Level 5 种子（正响应 67 05 <seed...>）"),
        _c(GROUP_SECURITY, "27 06 - requestSeed_5 Key Send", "27 06 XX XX",
           "67 06",
           "发送 Level 5 密钥：需先加载密钥文件并由 27 05 得到 seed 后计算"),
    ]

    # ---- Communication Control ----
    cases += [
        _c(GROUP_COMM, "28 00 - EnableRxAndEnableTx Control", "28 00 01",
           "68 00", "恢复收/发（communicationType=1 普通应用报文）"),
        _c(GROUP_COMM, "28 01 - EnableRxAndDisableTx Control", "28 01 01",
           "68 01", "保持接收、关闭发送，常用于刷写前静默总线"),
        _c(GROUP_COMM, "28 03 - DisableRxAndDisableTx Control", "28 03 01",
           "68 03", "全静默：收/发均关闭，链路恢复需复位"),
    ]

    # ---- ECU Identification ----
    cases += [
        _c(GROUP_ECU_ID, "22 F1 86 - ActiveDiagnosticSessionDataIdentifier",
           "22 F1 86", "62 F1 86", "读当前激活诊断会话数据"),
        _c(GROUP_ECU_ID, "22 F1 87 - VehicleManufacturerSparePartNumber",
           "22 F1 87", "62 F1 87", "读整车厂零件号（多帧响应）"),
        _c(GROUP_ECU_ID, "22 F1 88 - VehicleManufacturerECUSoftwareNumber",
           "22 F1 88", "62 F1 88", "读 ECU 软件号"),
        _c(GROUP_ECU_ID, "22 F1 89 - VehicleManufacturerECUSoftwareVersionNumber",
           "22 F1 89", "62 F1 89", "读 ECU 软件版本号"),
        _c(GROUP_ECU_ID, "22 F1 8A - SystemSupplierIdentifier", "22 F1 8A",
           "62 F1 8A", "读系统供应商标识"),
        _c(GROUP_ECU_ID, "22 F1 90 - VIN", "22 F1 90", "62 F1 90",
           "读 VIN（17 字节，多帧响应）"),
        _c(GROUP_ECU_ID, "22 F1 91 - VehicleManufacturerECUHardwareNumber",
           "22 F1 91", "62 F1 91", "读 ECU 硬件号"),
        _c(GROUP_ECU_ID, "22 F1 95 - SystemSupplierECUHardwareNumber",
           "22 F1 95", "62 F1 95", "读系统供应商硬件号"),
        _c(GROUP_ECU_ID, "22 F1 97 - SystemSupplierECUSoftwareNumber",
           "22 F1 97", "62 F1 97", "读系统供应商软件号"),
        _c(GROUP_ECU_ID, "22 F1 9E - ODXFileIdentifier", "22 F1 9E",
           "62 F1 9E", "读 ODX 文件标识"),
        _c(GROUP_ECU_ID, "22 F1 A2 - VehicleManufacturerKitAssemblyPartNumber",
           "22 F1 A2", "62 F1 A2", "读套安装配零件号"),
    ]

    # ---- Routine Control ----
    cases += [
        _c(GROUP_ROUTINE, "31 01 FF 00 - StartRoutine EraseMemory",
           "31 01 FF 00", "71 01 FF 00",
           "示例例程：启动（routineIdentifier=FF00，示例值需按 ECU 改）"),
        _c(GROUP_ROUTINE, "31 02 FF 00 - StopRoutine EraseMemory",
           "31 02 FF 00", "71 02 FF 00", "示例例程：停止"),
        _c(GROUP_ROUTINE, "31 03 FF 00 - RequestRoutineResults",
           "31 03 FF 00", "71 03 FF 00", "示例例程：查询结果"),
    ]

    # ---- Tester Present ----
    cases += [
        _c(GROUP_TESTER, "3E 00 - TesterPresent Send",
           "3E 00", "7E 00", "单次会话保持（需要正响应）"),
        _c(GROUP_TESTER, "3E 80 - TesterPresent Suppress Response",
           "3E 80", "", "抑制正响应，执行时作为后台保活周期发送",
           send_mode=MODE_PERIODIC, periodic_period=2.0),
    ]

    # ---- Fault Memory ----
    cases += [
        _c(GROUP_DTC, "19 01 - ReadDTCInformation reportNumberOfDTCByStatusMask",
           "19 01 FF", "59 01", "读取 DTC 数量（statusMask=FF 全部状态）"),
        _c(GROUP_DTC, "19 02 - ReportDTCByStatusMask", "19 02 FF", "59 02",
           "按状态掩码读取 DTC 列表"),
        _c(GROUP_DTC, "14 FF FF FF - ClearDiagnosticInformation",
           "14 FF FF FF", "54", "清除全部 DTC（groupOfDTC=FFFFFF 全部）"),
    ]

    # ---- Raw Telegrams ----
    cases += [
        _c(GROUP_RAW, "Raw - TesterPresent", "3E 00", "",
           "裸报文示例：仅发送不判响应，可自行修改为任意 HEX"),
    ]

    return cases


# 分组显示顺序（保证树中分组按 CANoe 顺序排列）
GROUP_ORDER = [
    GROUP_SESSIONS,
    GROUP_ECU_RESET,
    GROUP_SECURITY,
    GROUP_COMM,
    GROUP_ECU_ID,
    GROUP_ROUTINE,
    GROUP_TESTER,
    GROUP_DTC,
    GROUP_RAW,
]
