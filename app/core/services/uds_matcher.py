"""UDS 响应匹配器

支持四类期望：
- 普通正响应前缀：expect="50 03"      → 消息以 50 03 开头即通过
- 含占位符：expect="62 XX 01"         → XX 位置任意字节（长度必须对齐）
- 多选期望：expect="50 03 | 6F 01"    → 任一分支匹配即通过
- 尾部通配：expect="62 F1 90 *"       → * 之后任意内容（含长度不限）
- 负响应自动识别：0x7F SID NRC        → 与 expect 不符时单独标记，便于报告区分
"""

import re

NEGATIVE_SID = 0x7F

# NRC 0x78 responsePending：ECU 已收到请求、正在处理，稍后才给最终响应。
# ISO 14229 要求测试端收到它后延长等待、不得判失败。
NRC_RESPONSE_PENDING = 0x78

# 多选期望的分隔符。注意不能用逗号：逗号在历史数据里等同空白
# （"50 03,6F 01" 是一个 4 字节期望），改了会破坏既有语义。
_EXPECT_SEP_RE = re.compile(r"\s*(?:\||｜|\bor\b|或)\s*")
# 尾部通配符 token
_TAIL_WILD = "*"


def parse_expect_tokens(expect: str) -> list[int | None] | None:
    """把期望字符串解析成 token 列表；None 表示该位置是通配符

    返回 None 表示整条期望不可解析（调用方应视为无条件通过）。
    占位符支持 XX / YY / ?? / -- 等任意非十六进制 token。
    尾部 ``*`` 表示「其后任意字节」，解析发生在 parse_expect_branches
    （需要额外返回 tail_wild 标记），此函数遇到 * 时直接返回 None
    以免把 * 当成普通占位符而错误要求长度对齐。
    """
    tokens = expect.replace(",", " ").split()
    if not tokens:
        return None
    if _TAIL_WILD in tokens:
        return None
    out: list[int | None] = []
    for t in tokens:
        if t[:2] in ("0x", "0X"):
            t = t[2:]
        if not t:
            return None
        if len(t) % 2 != 0:
            return None
        # 含非十六进制字符 → 整个 token 视为通配（1 字节）
        if not all(c in "0123456789abcdefABCDEF" for c in t):
            if len(t) == 2:
                out.append(None)       # "XX" 单字节通配
                continue
            # 多字符占位（如 "XXXX"）展开成多个通配字节
            if len(t) % 2 == 0:
                out.extend([None] * (len(t) // 2))
                continue
            return None
        for i in range(0, len(t), 2):
            out.append(int(t[i:i + 2], 16))
    return out


def parse_expect_branches(expect: str) -> list[tuple[list[int | None], bool]] | None:
    """解析（可能多选的）期望 → [(token 模式, 是否尾部通配), ...]

    返回 None 表示整条期望为空或完全不可解析（调用方视为无条件通过）。
    单个分支不可解析时忽略该分支；所有分支都不可解析仍返回 None。

    支持写法：
        "50 03"               单分支、长度严格
        "50 03 | 6F 01"       两分支任一匹配
        "62 XX 01"            占位符
        "62 F1 90 *"          尾部通配（其后任意长度/内容）
    """
    if not expect or not expect.strip():
        return None
    raw_parts = _EXPECT_SEP_RE.split(expect.strip())
    out: list[tuple[list[int | None], bool]] = []
    for part in raw_parts:
        part = part.strip()
        if not part:
            continue
        tokens = part.replace(",", " ").split()
        tail = bool(tokens) and tokens[-1] == _TAIL_WILD
        if tail:
            tokens = tokens[:-1]
        if not tokens:
            # 单独一个 "*"：等价于空期望（只发不判）
            if tail:
                out.append(([], True))
            continue
        pattern = parse_expect_tokens(" ".join(tokens))
        if pattern is None:
            continue
        out.append((pattern, tail))
    return out or None


def match_response(msg: bytes, expect: str) -> tuple[bool, str]:
    """判断收到的一条完整消息是否匹配期望

    返回 (是否匹配, 说明)。说明用于区分「正响应」「负响应」「不匹配」。
    多选期望任一分支命中即通过；全部不中时返回 mismatch。
    负响应判定优先于分支匹配，便于报告区分「被 ECU 拒绝」。

    便利封装：内部调用 match_response_parsed。热路径（同一条用例可能
    收到十几条消息）请先 parse_expect_branches 一次再调后者，避免每帧
    重新做正则切分与字符串解析。
    """
    return match_response_parsed(msg, parse_expect_branches(expect))


def match_response_parsed(
        msg: bytes,
        branches: list[tuple[list[int | None], bool]] | None
) -> tuple[bool, str]:
    """同 match_response，但接收已解析的期望分支

    branches 为 None/空表示「期望为空或不可解析」→ 收到数据即通过。
    """
    if not branches:
        # 期望为空或不可解析：只要收到数据就算通过（与原有行为一致）
        return True, "accept"

    # 负响应优先判定：ECU 回 7F SID NRC 说明请求被拒绝。
    # 期望本身以 7F 开头时说明用户就是要判负响应，交给正常比对。
    if is_negative_response(msg) and not any(
            pattern and pattern[0] == NEGATIVE_SID for pattern, _ in branches):
        return False, "negative"

    for pattern, tail_wild in branches:
        if prefix_match(msg, pattern, tail_wild):
            return True, "ok"
    # 任一分支「长度不够」且其它分支都不匹配时，报 short 更有指导性
    if all(len(msg) < len(p) for p, _ in branches):
        return False, "short"
    return False, "mismatch"


def prefix_match(msg: bytes, pattern: list[int | None], tail_wild: bool) -> bool:
    """单分支比对：pattern 逐字节比对，None 为通配。

    两种模式的**共同点**：msg 长度不得小于 pattern（否则报 short）。
    区别仅在语义表达上，实际都按前缀匹配：
      tail_wild=False  "50 03" 匹配 "50 03"、"50 03 00 32"、"50 03 01 F4"
      tail_wild=True   "62 F1 90 *" 显式声明其后任意内容

    为什么 false 也允许超长：UDS 正响应普遍在 SID+DID 之后携带数据字节
    （如 50 03 后的 session 参数长度/会话参数），用例里只写响应头前缀
    是最自然的写法。若这里改成长度严格相等，"50 03" 将无法匹配
    实际响应 "50 03 00 32"，所有这类用例都会误报 mismatch。
    （测试 test_match_positive / test_positive_not_flagged_negative 覆盖此语义）
    """
    if len(msg) < len(pattern):
        return False
    for got, want in zip(msg, pattern):
        if want is not None and got != want:
            return False
    return True


def is_negative_response(msg: bytes) -> bool:
    """是否 UDS 负响应（0x7F SID NRC，共 3 字节）"""
    return len(msg) >= 3 and msg[0] == NEGATIVE_SID


def is_response_pending(msg: bytes) -> bool:
    """是否为 0x7F SID 0x78（responsePending）

    这类负响应是「还没算完，再等等」，不是真正的拒绝。
    """
    return (is_negative_response(msg)
            and msg[2] == NRC_RESPONSE_PENDING)


# 「收到就必须立刻停手」的 NRC：继续重试会造成真实损害，不能等超时。
# 0x36 exceedNumberOfAttempts   —— 安全访问次数已超限，ECU 已锁定；
#                                  继续送 key 会不断重置/延长锁定窗口
# 0x37 requiredTimeDelayNotExpired —— 延时未到，重试同样是在延长惩罚
# 0x33 securityAccessDenied     —— 未做安全访问，重试不会成功
_ABORT_NRCS = {
    0x33: "安全访问被拒绝（需先执行 0x27 解锁）",
    0x36: "安全访问尝试次数超限，ECU 已锁定（请等待解锁，勿重试）",
    0x37: "安全访问延时未到，请等待后再试（勿重试）",
}


def abort_reason(msg: bytes) -> str | None:
    """若该负响应要求立即中止重试，返回原因；否则 None

    这几种 NRC 的共同点：ECU 已明确进入不允许继续的状态，重试只会
    让情况更糟（尤其是 0x36/0x37，重试会让锁定时间滚雪球）。
    """
    if not is_negative_response(msg):
        return None
    return _ABORT_NRCS.get(msg[2])


def describe_negative(msg: bytes) -> str:
    """负响应的人类可读说明（报告/控制台用）"""
    if not is_negative_response(msg):
        return ""
    sid, nrc = msg[1], msg[2]
    names = {
        0x10: "generalReject",
        0x11: "serviceNotSupported",
        0x12: "subFunctionNotSupported",
        0x13: "incorrectMessageLength",
        0x22: "conditionsNotCorrect",
        0x24: "requestSequenceError",
        0x31: "requestOutOfRange",
        0x33: "securityAccessDenied",
        0x35: "invalidKey",
        0x36: "exceedNumberOfAttempts",
        0x37: "requiredTimeDelayNotExpired",
        0x78: "responsePending",
    }
    return f"负响应 SID=0x{sid:02X} NRC=0x{nrc:02X}({names.get(nrc, '未知')})"
