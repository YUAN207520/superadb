"""
诊断测试用例数据模型
PTS 产线诊断（UDS over 串口）用例：请求/期望响应/发送模式/流控帧
"""

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

# 发送模式
MODE_ONCE = "once"            # 发送 1 次
MODE_INTERVAL = "interval"    # 1 次，帧间隔 N（秒）
MODE_PERIODIC = "periodic"    # 周期发送（如 3E 80 会话保持，后台线程）


@dataclass
class DiagCase:
    """单个诊断用例"""
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    group: str = ""            # 执行项（流程准备 / Desay SN / 长安零件号…）
    name: str = ""             # 执行工序（写入 / 读取 / 安全访问请求…）
    request: str = ""          # 发送帧 HEX（应用层，如 "10 03"，可含 XX/YY 占位）
    expect: str = ""           # 期望正响应前缀 HEX（如 "50 03"）；空 = 不判只发
    send_mode: str = MODE_ONCE
    send_interval: float = 0.0    # MODE_INTERVAL 的帧间隔秒
    periodic_period: float = 2.0  # MODE_PERIODIC 的周期秒
    flow_control: str = ""      # 附加流控帧 HEX（如 "30 00 32"），收到首帧后发送
    note: str = ""
    project: str = ""           # 项目标记（C281 / 国内 / 7900060-M），过滤用
    timeout: float = 2.0        # 响应等待超时秒

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "group": self.group,
            "name": self.name,
            "request": self.request,
            "expect": self.expect,
            "send_mode": self.send_mode,
            "send_interval": self.send_interval,
            "periodic_period": self.periodic_period,
            "flow_control": self.flow_control,
            "note": self.note,
            "project": self.project,
            "timeout": self.timeout,
        }

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "DiagCase":
        def _s(key: str, default: str = "") -> str:
            v = d.get(key)
            return str(v) if v is not None else default

        def _f(key: str, default: float, lo: float, hi: float) -> float:
            try:
                return min(hi, max(lo, float(d.get(key) or default)))
            except (ValueError, TypeError):
                return default

        mode = _s("send_mode", MODE_ONCE)
        if mode not in (MODE_ONCE, MODE_INTERVAL, MODE_PERIODIC):
            # 静默降级会让用户以为间隔/周期发送生效了，实际只发一次
            logging.getLogger("超级ADB.DiagCase").warning(
                f"非法 send_mode={mode!r}，已降级为单次发送")
            mode = MODE_ONCE
        timeout = _f("timeout", 2.0, 0.1, 60.0)
        send_interval = _f("send_interval", 0.0, 0.0, 60.0)
        periodic_period = _f("periodic_period", 2.0, 0.1, 3600.0)
        cid = _s("id")
        return DiagCase(
            id=cid or uuid.uuid4().hex[:8],
            group=_s("group"),
            name=_s("name", "未命名用例"),
            request=_s("request"),
            expect=_s("expect"),
            send_mode=mode,
            send_interval=send_interval,
            periodic_period=periodic_period,
            flow_control=_s("flow_control"),
            note=_s("note"),
            project=_s("project"),
            timeout=timeout,
        )


def cases_to_dicts(cases: list[DiagCase]) -> list[dict[str, Any]]:
    return [c.to_dict() for c in cases]


def cases_from_dicts(data: Any) -> list[DiagCase]:
    """从 config 读取的任意数据还原用例列表（损坏数据跳过而非崩溃）

    同时保证 id 唯一：UI 用 id 作为 _results / _item_by_id 的键，
    重复 id 会让两条用例的结果互相覆盖（后跑的覆盖先跑的），
    表现为图表里某条用例状态莫名其妙不对。发现重复时重新分配。
    """
    if not isinstance(data, list):
        return []
    out: list[DiagCase] = []
    seen: set = set()
    for item in data:
        if isinstance(item, dict):
            try:
                case = DiagCase.from_dict(item)
            except Exception as e:
                # 跳过的损坏条目留痕，否则不可追溯
                logging.getLogger("超级ADB.DiagCase").warning(
                    f"还原诊断用例失败（跳过）: {item!r:.200} → {e}")
                continue
            if not case.id or case.id in seen:
                case.id = uuid.uuid4().hex[:8]
            seen.add(case.id)
            out.append(case)
    return out


def normalize_hex(text: str) -> str:
    """HEX 文本规整：去多余空白/逗号/0x 前缀 → 'AA BB 0C' 形式。
    非法字符返回原样由调用方校验；此处只做格式规整"""
    tokens = [t for t in text.replace(",", " ").split()]
    clean = []
    for t in tokens:
        if t[:2] in ("0x", "0X"):
            t = t[2:]
        # 奇数长 token 保留原样（导入数据可能含占位符 XX/YY）
        clean.append(t.upper() if all(c in "0123456789ABCDEFabcdef" for c in t) else t)
    return " ".join(clean)


def hex_to_bytes(text: str) -> bytes | None:
    """HEX 文本转 bytes；含占位符（非十六进制 token）或格式非法返回 None"""
    tokens = text.replace(",", " ").split()
    if not tokens:
        return None
    out = bytearray()
    for t in tokens:
        if t[:2] in ("0x", "0X"):
            t = t[2:]
        if len(t) == 0 or len(t) % 2 != 0 or not all(
                c in "0123456789abcdefABCDEF" for c in t):
            return None
        out += bytes.fromhex(t)
    return bytes(out)


def is_placeholder_hex(text: str) -> bool:
    """是否含占位符 token（XX / YY 等），需要运行时替换才能发送"""
    for t in text.replace(",", " ").split():
        # 0x/0X 前缀两种大小写都要剥，否则 "0XFF" 被误判占位符拒发
        if t[:2] in ("0x", "0X"):
            t = t[2:]
        if t and not all(c in "0123456789abcdefABCDEF" for c in t):
            return True
    return False
