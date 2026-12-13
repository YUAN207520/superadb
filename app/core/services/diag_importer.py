"""
PTS 诊断用例 Excel 导入器
按表头字段名识别列（兼容不同项目表格式微差），不硬编码列号。
识别的表头关键词：
  分组   —— 执行项（合并单元格向下填充）
  工序   —— 执行工序
  请求   —— 诊断指令应用层（发送 HEX）
  响应   —— 肯定响应应用层（取前 3 字节作期望前缀）
  发送   —— 发送要求（1次/间隔N/周期）
  备注   —— 备注
  项目   —— 各项目执行列（可选）
"""

import logging
import re
import unicodedata
from dataclasses import dataclass, field

from openpyxl import load_workbook

from ..models.diag_case import (
    MODE_INTERVAL,
    MODE_ONCE,
    MODE_PERIODIC,
    DiagCase,
)

logger = logging.getLogger("超级ADB.DiagImporter")

# 常见 UDS 服务 ID：用于从混杂文本里甄别真正的诊断指令。
# 含 0x10~0x3E 标准服务与 0x83~0x87 部分厂商扩展（车机产线常用 FF xx 私有协议，
# 由 0x40..0x7F 的响应区间与下方白名单共同覆盖）。
UDS_SERVICE_IDS = frozenset({
    0x10, 0x11, 0x14, 0x19, 0x22, 0x23, 0x24, 0x27, 0x28, 0x29,
    0x2A, 0x2C, 0x2E, 0x2F, 0x31, 0x34, 0x35, 0x36, 0x37, 0x38,
    0x3D, 0x3E, 0x83, 0x84, 0x85, 0x86, 0x87,
    # 车机产线私有协议常用 0xFF 作首字节（实测 T1N/GAC 模板）
    0xFF, 0xB2,
})

# 表头关键词 → 字段（按关键词匹配表头单元格文本）。
# 每个字段给出多组同义写法，兼容不同项目的表格模板：
#   PTS 模板：执行项 / 执行工序 / 诊断指令应用层 / 肯定响应应用层
#   产线模板：模块   / 执行内容描述 / 发送指令       / 产品表现
HEADER_MAP = {
    "group": ("执行项", "执行分组", "分组", "模块", "工位", "测试项", "group"),
    "name": ("执行工序", "工序", "执行内容描述", "执行内容", "测试内容",
             "用例名称", "测试用例", "用例", "名称", "测试项", "步骤",
             "描述", "name", "case"),
    "request": ("诊断指令应用层", "诊断指令", "诊断请求", "请求数据",
                "应用层请求", "发送指令", "发送帧", "请求指令", "请求报文",
                "请求", "指令", "报文", "发送", "tx", "request"),
    "response": ("肯定响应应用层", "肯定响应", "正响应", "产品表现",
                 "期望响应", "预期响应", "应答", "响应", "rx", "expect",
                 "response"),
    "send_req": ("发送要求", "发送方式", "发送时序", "send"),
    "note": ("备注", "说明", "注释", "note", "remark"),
    "project": ("各项目执行", "项目执行", "项目", "project"),
    "result": ("DEQ验证结果", "验证结果", "测试结果", "结果", "result"),
}

# 归一化：全角转半角、去空白、转小写，便于「发 送 指 令」「ＴＸ」这类
# 排版噪声与大小写差异都能命中
_WS_RE = re.compile(r"\s+")


def _norm_header(text: str) -> str:
    """表头/文本归一化：NFKC（全角→半角）、去所有空白、小写"""
    if not text:
        return ""
    return _WS_RE.sub("", unicodedata.normalize("NFKC", text)).lower()


def _cell_text(v) -> str:
    if v is None:
        return ""
    return str(v).strip()


# 预归一化关键词表：避免每行每列重复做 NFKC/去空白/小写
_HEADER_MAP_NORM = tuple(
    (fname, tuple(_norm_header(k) for k in keys))
    for fname, keys in HEADER_MAP.items()
)


# 弱别名：这些词在正文里太常见（"这是说明"、"测试结果如下"），
# 只允许整格精确命中，不能按包含匹配，否则说明页会被误判成表头。
# 注意：加别名时若该词也常出现在正文句子中，必须同步加进这个集合。
WEAK_HEADER_KEYS = frozenset({"用例", "case", "步骤", "名称", "描述",
                              "结果", "result", "报文", "请求", "响应",
                              "发送", "指令", "分组", "说明", "注释",
                              "name", "note", "expect", "send", "project",
                              "group", "request", "response", "remark",
                              "tx", "rx",
                              # 「测试结果如下」「验证结果正常」是正文句式，
                              # 同样只认整格
                              "测试结果", "验证结果"})
_WEAK_KEYS_NORM = frozenset(_norm_header(k) for k in WEAK_HEADER_KEYS)


def _match_header(text: str) -> str:
    """表头文本 → 字段名；不匹配返回空串。

    传输层列（…传输层）单独归类，防止其关键词（诊断指令/肯定响应的
    前缀相同）抢占应用层列——应用层才是真正要发送的帧。

    同义关键词存在包含关系（如「发送指令」含「发送」、「各项目执行」含
    「项目」），因此取**最长命中**而非首个命中，否则分组列会被项目列
    抢走、发送要求会把发送指令抢走。

    匹配前统一归一化（NFKC 全角转半角、去空白、小写），因此
    「发 送 指 令」「ＴＸ」「Send Request」等排版变体都能识别。
    """
    ntext = _norm_header(text)
    if not ntext:
        return ""
    if "传输层" in ntext:
        # 响应传输层对解析无用（流控从请求传输层提取），统一归 transport
        return "request_transport" if "响应" not in ntext else ""
    best_field = ""
    best_len = 0
    for fname, keys in _HEADER_MAP_NORM:
        for k in keys:
            if not k:
                continue
            if k in _WEAK_KEYS_NORM:
                # 弱别名只认整格精确命中：「不是用例」不该算作 name 列
                if ntext != k:
                    continue
            elif k not in ntext:
                continue
            if len(k) > best_len:
                best_field = fname
                best_len = len(k)
    return best_field


def _parse_send_mode(req_text: str) -> tuple:
    """发送要求文本 → (send_mode, send_interval/periodic_period)。
    "周期"判 PERIODIC，"3G"/"3E" 亦视为周期（不同项目对 3E 80 保活的
    写法不一）；"间隔N"的 N 支持 ms/s 单位，默认秒"""
    t = req_text or ""
    # "非周期"是显式的单次/非重复语义，须先排除再判 PERIODIC
    if "非周期" in t or "不周期" in t:
        return MODE_ONCE, 0.0
    if "周期" in t or "3G" in t.upper() or "3E" in t.upper():
        return MODE_PERIODIC, 2.0
    m = re.search(r"间隔\s*(\d+(?:\.\d+)?)\s*(ms|MS|毫秒|s|秒)?", t)
    if m:
        val = float(m.group(1))
        unit = (m.group(2) or "").lower()
        if unit in ("ms", "毫秒"):
            val = val / 1000.0
        return MODE_INTERVAL, max(val, 0.05)
    return MODE_ONCE, 0.0


def _extract_flow_control(note: str, request_transport: str = "") -> str:
    """从备注/请求传输层提取流控帧（30 00 32 等 flow control）。
    传输层形如 "03 22 04 06 30 00 32"——末尾的 30 xx xx 即流控"""
    for text in (note, request_transport):
        m = re.search(r"(30\s+[0-9A-Fa-f]{2}\s+[0-9A-Fa-f]{2})", text)
        if m:
            return m.group(1).upper()
    return ""


def _expect_prefix(response_text: str) -> str:
    """肯定响应 → 期望前缀（每分支前 3 字节，SID + DID 前 2 字节）

    部分项目模板（产线生产诊断表）的响应列贴的是**带 ISO-TP 单帧
    长度头的完整帧**，如「06 FF 41 FF FF 00 B8」：首字节 06 表示
    其后 6 字节。CAN 模式收到的应用层已剥掉该头，若前缀仍带 06
    会恒不匹配（实测整表全部无响应），因此这里先剥长度头再取前缀。

    多选期望（"50 03 | 6F 01"）逐分支处理，用同一个分隔符拼回，
    交给 uds_matcher.parse_expect_branches 在运行时判任一命中。
    """
    text = _prep_hex(response_text or "")
    if not text.strip():
        return ""
    # 多选：按 | ｜ or 或 拆分，逐段取前缀后原样拼回
    parts = re.split(r"\s*(?:\||｜|\bor\b|或)\s*", text.strip())
    if len(parts) > 1:
        out = [_expect_prefix_one(p) for p in parts]
        kept = [p for p in out if p]
        return " | ".join(kept)
    return _expect_prefix_one(text)


def _expect_prefix_one(response_text: str) -> str:
    """单分支响应 → 期望前缀（前 3 字节，剥 ISO-TP 长度头）"""
    tokens = [t for t in re.split(r"[\s,]+", response_text) if t]
    hex_tokens = []
    for t in tokens:
        t = t.upper()
        if t[:2] == "0X":
            t = t[2:]
        if len(t) == 2 and re.fullmatch(r"[0-9A-F]{2}", t):
            hex_tokens.append(t)
        elif t == "*":
            # 尾部通配：保留在末尾，让运行时按「其后任意」匹配
            hex_tokens.append("*")
            break
        elif len(t) == 2 and _PLACEHOLDER_RE.fullmatch(t):
            # 2 字符占位符（XX / YY / ?? / ZZ）：保留，交给匹配器当通配。
            # 必须与 uds_matcher 的占位符语义一致，否则导入侧把它截断，
            # 「62 XX 01」会退化成只比 62，与模板作者的意图不符。
            # 白名单限定在常见占位符字符：不能写成「任意两个非 hex 字符」，
            # 否则「50 03 之后」的中文双字会被当成通配收进期望。
            hex_tokens.append(t)
        else:
            break   # 遇到非单字节 token 停止（描述文字等）
    if not hex_tokens:
        return ""
    tail = hex_tokens and hex_tokens[-1] == "*"
    if tail:
        hex_tokens.pop()
    # 剥 ISO-TP 单帧头：首字节（低 4 位）== 后续字节数。
    # 只认 0x0N 形式（N>=1）：首帧 0x1N 的多帧响应在 Excel 里通常只写
    # 前几字节，长度对不上会误判，交给运行时按前缀匹配即可。
    if len(hex_tokens) >= 2:
        try:
            first = int(hex_tokens[0], 16)
        except ValueError:
            first = -1          # 占位符（XX 等）不可能是长度头
        if 0x01 <= first <= 0x0F and first == len(hex_tokens) - 1:
            hex_tokens.pop(0)
    out = hex_tokens[:3]
    if tail and out:
        out = out + ["*"]
    return " ".join(out)


_TOKEN_SPLIT_RE = re.compile(r"[\s,;；]+")
# 行尾注释：Excel 里常写 "22 F1 90   // 读VIN" 这类说明。
# 不含 ; / ；——它们更像列表分隔符，当注释会静默吞掉多选期望的分支。
_HEX_COMMENT_RE = re.compile(r"(?://|#|--).*$")
# \x10\x03 形式的转义前缀
_BACKSLASH_X_RE = re.compile(r"\\x")
# 期望里的 2 字符占位符白名单：只认这些明确表示「任意字节」的写法，
# 不能用「任意两个非 hex 字符」——中文双字（如「之后」）会被误收
_PLACEHOLDER_RE = re.compile(r"(?:XX|YY|ZZ|xx|yy|zz|\?\?|--|\[\])")


def _prep_hex(text: str) -> str:
    """HEX 文本预处理：全角→半角、去 \\x 转义、截掉行尾注释。
    只在「这段文本一定当 HEX 看」的路径上使用，不会破坏说明文字。"""
    t = unicodedata.normalize("NFKC", text or "")
    t = _HEX_COMMENT_RE.sub("", t)
    t = _BACKSLASH_X_RE.sub(" ", t)
    return t


def hex_byte_tokens(text: str) -> list[str]:
    """HEX 文本 → 规范化 token 列表（大写、剥 0x 前缀、去注释）。

    支持项目表里的各种写法：
        "22 F1 90"         常规空格分隔
        "0x22 0xF1"        带 0x 前缀
        "\\x22\\xF1"        带 \\x 转义
        "22F190"            无空格连写
        "22 F1 90 // 读VIN" 行尾注释
        "22　F1　90"         全角空格
    不做合法性校验，非法 token 原样返回交给调用方判断。
    """
    out: list[str] = []
    for tok in _TOKEN_SPLIT_RE.split(_prep_hex(text)):
        if not tok:
            continue
        if tok[:2].lower() == "0x":
            tok = tok[2:]
        if tok:
            out.append(tok.upper())
    return out


def _is_hex_like(request: str) -> bool:
    """请求是否像 HEX 帧：token 为十六进制/占位符，长度 2~256（无空格
    长串如 2EFD80…、带空格 "2E FD 80"、含占位 XX/YY、0x 前缀均合法）"""
    tokens = hex_byte_tokens(request)
    if not tokens:
        return False
    for t in tokens:
        if not re.fullmatch(r"[0-9A-FXY]{2,256}", t):
            return False
    return True


def _split_hex(request: str) -> str:
    """规整 HEX 文本：无空格长串按 2 位拆分（2EFD80 → 2E FD 80）"""
    out: list[str] = []
    for t in hex_byte_tokens(request):
        if len(t) > 2 and re.fullmatch(r"[0-9A-FXY]+", t):
            # 无空格长串：按字节拆开（占位符 XX 已是 2 位不受影响）
            out.extend(t[i:i + 2] for i in range(0, len(t), 2))
        else:
            out.append(t)
    return " ".join(out)


# 描述文本里内嵌的诊断指令：优先取【…】/[…]/(…) 里的内容
_BRACKET_RE = re.compile(
    r"[【\[（(][\"'“”]?(.+?)[\"'“”]?[】\]）)]", re.S)
# token 流：连续的空格分隔十六进制样 token（2 位字节，或开头 3 位 CAN ID）。
# 必须允许多个空白：产线表用对齐空格写 "切曲01     07 FF A8 08 FF"。
_TOKEN_STREAM_RE = re.compile(
    r"(?<![0-9A-Za-z])[ \t]*"
    r"([0-9A-Fa-f]{2,3}(?:[ \t]+[0-9A-Fa-f]{2,3})*)"
    r"(?![0-9A-Za-z])")
# 0x 前缀：只在紧跟十六进制数字时剥，避免误伤 "0x" 之外的文字
_0X_PREFIX_RE = re.compile(r"(?<![0-9A-Za-z])0[xX](?=[0-9A-Fa-f])")
# 带 CAN ID 的原始报文首 token 是 3 位十六进制（如 "773"、"54F"），
# 由 _extract_command_from_desc 按 token 长度剥掉，无需单独的正则。


def _extract_command_from_desc(text: str) -> str:
    """从描述文字里抽取内嵌的 UDS 指令；抽不到返回空串。

    支持的项目模板（如 GAC 产线表）没有独立「发送指令」列，指令写在
    描述里，形如：
        工程诊断【FF B2 FF FF 0B 01 】
        读取密钥状态【"FF 40 FF FF 5E"】
        退出工程模式【"FFB2FFFF0B00"】        （无空格长串）
        切曲01     07 FF A8 08 FF 02 01      （SF 长度头 + 对齐的指令）
        CAN FD发送：仪表工程模式2【773 27 55 B6 54 A2 48 D5 E5】

    排除规则：
    - 带 CAN ID 的 raw 报文（"773 27 55 …"、"54F 4F 40 …"）整条丢弃：
      首 token 是 3 位十六进制即视为 CAN ID 报文，剥掉 ID 后首字节
      也不是合法服务 ID，因此不当作 UDS 请求
    - 首字节为服务 ID 白名单之外的（如 "172.16.0.4" ping 命令）丢弃
    """
    if not text:
        return ""
    candidates = [m.group(1) for m in _BRACKET_RE.finditer(text)]
    # 括号候选优先（模板作者显式圈出来的就是指令）；但若括号里没有
    # 合法指令，仍要回退到整段文本，避免「说明(x) 指令 10 03」被漏掉
    candidates.append(text)
    for cand in candidates:
        # 预处理：全角转半角、\x 转义、剥 0x 前缀、截行尾注释
        cand = _prep_hex(cand)
        bare = cand.strip().strip("\"'“”")
        if _0X_PREFIX_RE.search(bare):
            bare = _0X_PREFIX_RE.sub(" ", bare)
        # 无空格长串（"FFB2FFFF0B00"）：整个候选就是纯 hex，直接按字节切。
        # 含中文/点号等其它字符时 re.fullmatch 失败，不会误收 "172.16.0.4"。
        compact = _WS_RE.sub("", bare)
        if len(compact) >= 4 and len(compact) % 2 == 0 \
                and re.fullmatch(r"[0-9A-Fa-f]+", compact):
            req = _split_hex(compact)
            if _looks_like_uds(req):
                return req

        # 逐偏移扫描：允许指令前有 "切曲01" 之类的前缀文字。
        # 必须扫 bare 而非 cand——cand 里可能还带 0x 前缀，
        # "0x22 0xF1" 的 token 边界会被 "x" 粘住导致整段漏识别
        for m in _TOKEN_STREAM_RE.finditer(bare):
            raw_tokens = m.group(1).split()
            if len(raw_tokens) < 2:
                continue
            # 首 token 3 位 => CAN ID 报文，整条跳过（不是 UDS）
            if len(raw_tokens[0]) == 3:
                continue
            # 依次尝试若干起始偏移：产线表常写成
            # "切曲01     07 FF A8 08 FF 02 01"，真正的指令从 07 开始
            for start in range(len(raw_tokens) - 1):
                sub = raw_tokens[start:]
                req = _split_hex(" ".join(sub))
                toks = req.split()
                # 候选 A：整体就是应用层
                if _looks_like_uds(req):
                    return req
                # 候选 B：剥掉 SF 长度头再看
                if len(toks) >= 2:
                    try:
                        first = int(toks[0], 16)
                    except ValueError:
                        continue
                    if 0x01 <= first <= 0x0F and first == len(toks) - 1:
                        stripped = " ".join(toks[1:])
                        if _looks_like_uds(stripped):
                            return stripped
    return ""


def _looks_like_uds(request: str) -> bool:
    """首字节为常见 UDS 服务 ID 才认作诊断请求。

    产线表里混有 ping 地址、日志文本等，只靠「像 HEX」会把
    "172.16.0.4"、版本号串等误收进来。"""
    tokens = request.split()
    if not tokens:
        return False
    t = tokens[0]
    if not re.fullmatch(r"[0-9A-Fa-f]{2}", t):
        return False
    sid = int(t, 16)
    return sid in UDS_SERVICE_IDS


# 跳过原因（用于导入结果诊断，UI 可展开查看）
SKIP_NO_COMMAND = "未找到诊断指令"
SKIP_BAD_HEX = "指令不是合法 HEX"
SKIP_REASON_TEXT = {
    SKIP_NO_COMMAND: "该行描述里没有可识别的诊断指令（纯文字步骤/说明行）",
    SKIP_BAD_HEX: "指令列内容含非法字符或长度异常",
}


@dataclass
class ImportResult:
    """Excel 导入结果：除用例本体外携带可诊断信息。

    只返回「跳过 N 行」无法定位问题：用户拿不到是哪一行、为什么被跳过，
    模板改了半天也不知道该改哪里。因此按 (sheet, 行号, 原因) 逐条记录。
    """
    cases: list[DiagCase] = field(default_factory=list)
    # 跳过的行明细：[(sheet 名, Excel 行号, 原因)]
    skipped: list[tuple[str, int, str]] = field(default_factory=list)

    @property
    def skipped_count(self) -> int:
        return len(self.skipped)

    def reason_summary(self, limit: int = 3) -> str:
        """按原因聚合的可读摘要，如「未找到诊断指令 12 行；指令非法 HEX 3 行」"""
        agg: dict = {}
        for _, _, reason in self.skipped:
            agg[reason] = agg.get(reason, 0) + 1
        parts = [f"{r} {n} 行" for r, n in
                 sorted(agg.items(), key=lambda kv: -kv[1])[:limit]]
        return "；".join(parts)

    def details_text(self, limit: int = 200) -> str:
        """逐行明细文本（供 UI 展开查看），超出 limit 截断"""
        lines = [f"{sheet} 第 {row} 行：{reason}"
                 for sheet, row, reason in self.skipped[:limit]]
        if len(self.skipped) > limit:
            lines.append(f"…… 其余 {len(self.skipped) - limit} 行略")
        return "\n".join(lines)


def import_pts_excel(path: str) -> tuple[list[DiagCase], int]:
    """解析 PTS Excel → (用例列表, 跳过行数)。
    遍历所有 sheet：含可识别表头（工序+请求应用层列）的 sheet 全部解析，
    sheet 名作为组名前缀（不同流程 sheet 的同名"流程准备"组可区分来源）

    文件大小上限 100MB：openpyxl 解析 XLSX 需把 XML 全量展开，
    压缩包 GB 级会在内存中膨胀到十倍以上，直接拒绝而不是拖垮进程"""
    result = import_pts_excel_detailed(path)
    return result.cases, result.skipped_count


def import_pts_excel_detailed(path: str) -> ImportResult:
    """同 import_pts_excel，但返回带跳过明细的 ImportResult"""
    MAX_XLSX_BYTES = 100 * 1024 * 1024
    try:
        import os
        size = os.path.getsize(path)
    except OSError as e:
        raise ValueError(f"无法读取文件: {e}") from e
    if size > MAX_XLSX_BYTES:
        raise ValueError(
            f"文件过大（{size/1024/1024:.1f}MB，上限 100MB），"
            f"请先拆分 Excel 后再导入")
    wb = load_workbook(path, read_only=True, data_only=True)
    out = ImportResult()
    try:
        # 先解析所有 sheet，再决定是否加 sheet 前缀：
        # 多个有效 sheet 时才加（区分来源），单 sheet 保持原组名简洁
        sheet_results = []
        for ws in wb.worksheets:
            # read_only 模式按 <dimension> 元数据决定读取范围。部分项目
            # 导出的 xlsx 该标签只写了 A1，导致整表只读到 1 行、静默
            # 解析为 0 条用例。reset_dimensions() 让它按实际 XML 逐行读。
            try:
                ws.reset_dimensions()
            except Exception:
                logger.debug("sheet %r 重置维度失败，按原维度读取", ws.title)
            sheet_cases, sheet_skipped = _parse_sheet(ws)
            if sheet_cases:
                sheet_results.append((ws.title, sheet_cases))
            for row_no, reason in sheet_skipped:
                out.skipped.append((ws.title, row_no, reason))
        multi = len(sheet_results) > 1
        for title, sheet_cases in sheet_results:
            for c in sheet_cases:
                if multi:
                    c.group = f"{title}/{c.group}" if c.group else title
                out.cases.append(c)
    finally:
        wb.close()
    return out


def _parse_sheet(ws) -> tuple[list[DiagCase], list[tuple[int, str]]]:
    """解析单个 sheet：逐行扫描直到出现可识别表头，其后按数据行解析

    两种模板都能处理：
    - 标准表：有独立「发送指令」列，直接读该列
    - 描述内嵌表（如 GAC 产线）：没有指令列，从执行内容描述里抽取
      内嵌的【FF B2 FF FF …】，见 _extract_command_from_desc

    一个 sheet 内可能出现**多个表头**（分不同工位/段落重复表头，
    如 GAC 表 r5 与 r67 各有一份）。重复表头之间的第 0 列常是序号
    1/2/3，若继续按分组列向下填充，会冒出「1」「2」这种伪分组，
    因此在识别到重复表头时清空 group_carry。

    返回 (用例列表, [(Excel 行号, 跳过原因)])；
    行号从 1 开始（与 Excel 界面一致），便于用户直接定位
    """
    cases: list[DiagCase] = []
    skipped: list[tuple[int, str]] = []
    header_idx: dict = {}
    group_carry = ""
    name_carry = ""
    for row_no, row in enumerate(ws.iter_rows(values_only=True), start=1):
        # 每行都尝试识别表头：首个表头用于锚定列位置，后续重复表头
        # 只用来重置分组继承（模板里不同工位段落各自要重新起分组）
        row_idx: dict = {}
        for i, cell in enumerate(row):
            fname = _match_header(_cell_text(cell))
            if fname and fname not in row_idx:
                row_idx[fname] = i
        is_header_row = "name" in row_idx
        if is_header_row:
            if "name" not in header_idx:
                header_idx.update(row_idx)
            else:
                # 重复表头：新段落重新开始，丢弃上一段的分组。
                # 整段替换而非只更新 group：同一文件里不同工位段落
                # 完全可能调整列顺序（实测 GAC 表两段的「备注」位置不同），
                # 只更新 group 会让 name/request 继续指向旧列、数据错位。
                # 但识别字段过少（<2）时更像是正文里误匹配的单元格，
                # 此时只重置分组，不推翻已锚定的列映射。
                group_carry = ""
                if len(row_idx) >= 2:
                    header_idx.clear()
                    header_idx.update(row_idx)
            continue
        if "name" not in header_idx:
            continue

        def col(f):
            i = header_idx.get(f)
            return _cell_text(row[i]) if i is not None and i < len(row) else ""

        group_carry = col("group") or group_carry
        # 序号列（第二个表头的「序号」）常位于 group 列位置，读出来是
        # 纯数字 1/2/3。这类值不是分组名，忽略以保持上一段的组名语义。
        if group_carry and re.fullmatch(r"\d+(?:\.0)?", group_carry.strip()):
            group_carry = ""
        name = col("name")
        request = col("request")
        if name:
            name_carry = name
        elif request:
            # 合并单元格：read_only 模式下只有左上角单元格有值，其余为
            # None。产线模板常用合并的「执行工序」列表示一组步骤，直接
            # 按空值跳过会静默丢掉整组用例（实测 3 行只导入 1 行且
            # skipped 为空，用户无从察觉）。
            # 只在**本行自带指令**时才继承上一条的工序名：
            #  - 纯空白填充行不该凭空生成用例
            #  - 描述里的内嵌指令会被 _extract_command_from_desc 重复
            #    抽成同一条请求
            name = name_carry
        if not name:
            continue

        # 请求来源：优先专用指令列；该列**留空**时同样回退到描述里抽取。
        # 不能因「表头存在」就放弃回退：实测多份产线表都有「发送指令」
        # 列但整列为空，真正指令写在执行内容描述里，只信列会整表丢弃。
        if not request:
            request = _extract_command_from_desc(name)
            if not request:
                skipped.append((row_no, SKIP_NO_COMMAND))
                continue
        if not _is_hex_like(request):
            skipped.append((row_no, SKIP_BAD_HEX))
            continue

        mode, val = _parse_send_mode(col("send_req"))
        note = col("note")
        fc = _extract_flow_control(note, col("request_transport"))
        cases.append(DiagCase(
            group=group_carry,
            name=name,
            request=_split_hex(request),
            expect=_expect_prefix(col("response")),
            send_mode=mode,
            send_interval=val if mode == MODE_INTERVAL else 0.0,
            periodic_period=val if mode == MODE_PERIODIC else 2.0,
            flow_control=fc,
            note=note,
            project=col("project"),
        ))
    # 表头都没找到的 sheet（说明页/配置页）返回空。
    # 必须留日志：多 sheet 文件里某个工序页表头写错（如把「执行工序」
    # 写成「操作」）时，该页会静默产出 0 条用例，用户只见总数偏少
    # 却无从定位是哪一页出了问题。
    if "name" not in header_idx:
        logger.info("sheet %r 未识别到用例表头（缺「执行工序/描述」类列），整页跳过",
                    getattr(ws, "title", "?"))
        return [], []
    return cases, skipped
