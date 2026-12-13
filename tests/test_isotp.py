"""ISO-TP 解帧器与 UDS 匹配器单元测试"""


from app.core.services.isotp import IsoTpAssembler
from app.core.services.uds_matcher import (
    describe_negative,
    is_negative_response,
    match_response,
    parse_expect_branches,
    parse_expect_tokens,
)

# ---------------------------------------------------------------- 单帧

def test_single_frame_basic():
    asm = IsoTpAssembler()
    # 04 50 03 00 32 → 单帧，4 字节有效数据
    out = asm.feed(bytes.fromhex("0450030032"))
    assert out == [bytes.fromhex("50030032")]
    assert asm.mode == "isotp"


def test_single_frame_split_across_reads():
    """半包：PCI 与数据分两次到达"""
    asm = IsoTpAssembler()
    assert asm.feed(bytes.fromhex("0450")) == []
    out = asm.feed(bytes.fromhex("030032"))
    assert out == [bytes.fromhex("50030032")]


def test_multiple_single_frames_back_to_back():
    """粘包：两条单帧连在一起"""
    asm = IsoTpAssembler()
    out = asm.feed(bytes.fromhex("025001" "025002"))
    assert out == [bytes.fromhex("5001"), bytes.fromhex("5002")]


# ---------------------------------------------------------------- 多帧

def test_multi_frame_first_and_continuation():
    """首帧(10 0A) + 连续帧(21 ...)，总长 10 字节"""
    asm = IsoTpAssembler()
    payload = bytes.fromhex("6201020304050607" "0809")
    ff = bytes([0x10, len(payload)]) + payload[:6]
    cf = bytes([0x21]) + payload[6:]
    out = asm.feed(ff + cf)
    assert out == [payload]


def test_multi_frame_split_across_reads():
    asm = IsoTpAssembler()
    payload = bytes.fromhex("6201020304050607" "0809")
    ff = bytes([0x10, len(payload)]) + payload[:6]
    cf = bytes([0x21]) + payload[6:]
    assert asm.feed(ff[:4]) == []
    assert asm.feed(ff[4:] + cf[:2]) == []
    assert asm.feed(cf[2:]) == [payload]


def test_multi_frame_two_continuations():
    """总长 20：首帧 6 + 连续帧 7 + 连续帧 7"""
    asm = IsoTpAssembler()
    payload = bytes(range(20))
    ff = bytes([0x10, 20]) + payload[:6]
    cf1 = bytes([0x21]) + payload[6:13]
    cf2 = bytes([0x22]) + payload[13:20]
    out = asm.feed(ff + cf1)
    assert out == []
    out = asm.feed(cf2)
    assert out == [payload]


def test_multi_frame_strict_sn_detects_gap():
    asm = IsoTpAssembler(strict_sn=True)
    payload = bytes(range(20))
    ff = bytes([0x10, 20]) + payload[:6]
    cf_bad = bytes([0x25]) + payload[6:13]      # 序号应 1，实际 5
    asm.feed(ff)
    assert asm.feed(cf_bad) == []


# ---------------------------------------------------------------- 裸 hex 透传

def test_raw_passthrough_when_not_isotp():
    """0x50 开头：PCI 高 4 位 0x5 非法 → 裸 hex"""
    asm = IsoTpAssembler()
    out = asm.feed(bytes.fromhex("50030032"))
    assert out == [bytes.fromhex("50030032")]
    assert asm.mode == "raw"


def test_raw_mode_returns_growing_snapshot():
    """裸 hex 模式下每次 feed 返回累积快照，支持前缀匹配"""
    asm = IsoTpAssembler()
    asm.reset()
    assert asm.feed(bytes.fromhex("5003")) == [bytes.fromhex("5003")]
    assert asm.feed(bytes.fromhex("0032")) == [bytes.fromhex("50030032")]


def test_raw_sticky_within_message():
    """一旦判定为裸 hex，本次消息内不再尝试 ISO-TP"""
    asm = IsoTpAssembler()
    out = asm.feed(bytes.fromhex("62F100"))     # 0x62 → PCI 0x6 非法 → raw
    assert out == [bytes.fromhex("62F100")]
    # 后续即使出现像单帧的 0x03 也不再拆
    out = asm.feed(bytes.fromhex("035001"))
    assert out == [bytes.fromhex("62F100" + "035001")]


def test_reset_restores_auto_detect():
    asm = IsoTpAssembler()
    asm.feed(bytes.fromhex("5003"))
    assert asm.mode == "raw"
    asm.reset()
    out = asm.feed(bytes.fromhex("0450030032"))
    assert asm.mode == "isotp"
    assert out == [bytes.fromhex("50030032")]


def test_zero_length_single_frame_treated_as_raw():
    """0x00 开头（长度 0）常见于裸数据 → 判为裸 hex"""
    asm = IsoTpAssembler()
    out = asm.feed(bytes.fromhex("0000"))
    assert out == [bytes.fromhex("0000")]
    assert asm.mode == "raw"


# ---------------------------------------------------------------- 异常与边界

def test_empty_feed_returns_nothing():
    asm = IsoTpAssembler()
    assert asm.feed(b"") == []


def test_buffer_overflow_capped():
    asm = IsoTpAssembler()
    asm.feed(b"\x04\x11" + b"\x00" * 20000)   # 单帧要求 4 字节，多余滞留
    assert len(asm._buf) <= asm.MAX_BUFFER


def test_lone_continuation_frame_in_isotp_mode_dropped():
    """孤立连续帧：先以合法单帧进入 isotp 模式，再喂孤立 CF"""
    asm = IsoTpAssembler()
    assert asm.feed(bytes.fromhex("025001")) == [bytes.fromhex("5001")]
    assert asm.feed(bytes.fromhex("21 02 03".replace(" ", ""))) == []


# ---------------------------------------------------------------- 匹配器

def test_parse_expect_plain():
    assert parse_expect_tokens("50 03") == [0x50, 0x03]
    assert parse_expect_tokens("0x50 0X03") == [0x50, 0x03]


def test_parse_expect_placeholder():
    assert parse_expect_tokens("62 XX 01") == [0x62, None, 0x01]
    assert parse_expect_tokens("62 YY") == [0x62, None]


def test_parse_expect_empty_returns_none():
    assert parse_expect_tokens("") is None
    assert parse_expect_tokens("   ") is None


def test_match_positive():
    ok, why = match_response(bytes.fromhex("50030032"), "50 03")
    assert ok and why == "ok"


def test_match_mismatch():
    ok, why = match_response(bytes.fromhex("50040032"), "50 03")
    assert not ok and why == "mismatch"


def test_match_short_message():
    ok, why = match_response(bytes.fromhex("50"), "50 03")
    assert not ok and why == "short"


def test_match_placeholder():
    ok, _ = match_response(bytes.fromhex("620101"), "62 XX 01")
    assert ok
    ok, _ = match_response(bytes.fromhex("620201"), "62 XX 01")
    assert ok
    ok, _ = match_response(bytes.fromhex("620102"), "62 XX 01")
    assert not ok


def test_match_negative_response_detected():
    # 负响应必须单独标记为 negative，否则报告无法区分"被 ECU 拒绝"和
    # "收到了不相关报文"，用户看到的就是笼统的失败原因
    ok, why = match_response(bytes.fromhex("7F1031"), "50 03")
    assert not ok and why == "negative"


def test_is_negative_response():
    assert is_negative_response(bytes.fromhex("7F1031"))
    assert not is_negative_response(bytes.fromhex("5010"))
    assert not is_negative_response(bytes.fromhex("7F10"))


def test_describe_negative():
    s = describe_negative(bytes.fromhex("7F1031"))
    assert "0x10" in s and "0x31" in s and "requestOutOfRange" in s
    assert describe_negative(bytes.fromhex("5003")) == ""


# ---------------------------------------------- 负响应判定的各种 expect

def test_negative_detected_for_various_expects():
    """负响应必须在多种期望写法下都被识别为 negative（历史缺陷：
    原实现要求 pattern[0] == msg[0]，导致期望为正响应前缀时永不成立）"""
    for expect in ("50 03", "62 F1 90", "67 01", ""):
        ok, why = match_response(bytes.fromhex("7F1031"), expect)
        if expect == "":
            # 空期望 = 只发不判，收到任何数据都算通过
            assert ok
        else:
            assert not ok and why == "negative", f"expect={expect!r} why={why}"


def test_positive_not_flagged_negative():
    ok, why = match_response(bytes.fromhex("5003003201F4"), "50 03")
    assert ok and why == "ok"


def test_negative_when_expect_is_7f():
    """期望本身就是负响应时照常按字节比对"""
    ok, why = match_response(bytes.fromhex("7F1031"), "7F 10")
    assert ok and why == "ok"


# ------------------------------------------------- 多选期望与尾部通配

def test_parse_branches_single():
    br = parse_expect_branches("50 03")
    assert br == [([0x50, 0x03], False)]


def test_parse_branches_multi():
    br = parse_expect_branches("50 03 | 6F 01")
    assert br == [([0x50, 0x03], False), ([0x6F, 0x01], False)]


def test_parse_branches_fullwidth_sep():
    assert parse_expect_branches("50 03｜6F 01") == [
        ([0x50, 0x03], False), ([0x6F, 0x01], False)]
    assert parse_expect_branches("50 03 或 6F 01") == [
        ([0x50, 0x03], False), ([0x6F, 0x01], False)]
    assert parse_expect_branches("50 03 or 6F 01") == [
        ([0x50, 0x03], False), ([0x6F, 0x01], False)]


def test_parse_branches_comma_is_still_whitespace():
    """逗号在历史数据里等同空白，不能当分支分隔符"""
    assert parse_expect_branches("50 03,6F 01") == [
        ([0x50, 0x03, 0x6F, 0x01], False)]


def test_parse_branches_tail_wild():
    br = parse_expect_branches("62 F1 90 *")
    assert br == [([0x62, 0xF1, 0x90], True)]


def test_parse_branches_empty_returns_none():
    assert parse_expect_branches("") is None
    assert parse_expect_branches("   ") is None


def test_match_multi_first_branch():
    ok, why = match_response(bytes.fromhex("50030032"), "50 03 | 6F 01")
    assert ok and why == "ok"


def test_match_multi_second_branch():
    ok, why = match_response(bytes.fromhex("6F010102"), "50 03 | 6F 01")
    assert ok and why == "ok"


def test_match_multi_no_branch():
    ok, why = match_response(bytes.fromhex("50040032"), "50 03 | 6F 01")
    assert not ok and why == "mismatch"


def test_match_tail_wild_any_length():
    ok, why = match_response(bytes.fromhex("62F190"), "62 F1 90 *")
    assert ok and why == "ok"
    ok, why = match_response(bytes.fromhex("62F1900001020304050607"), "62 F1 90 *")
    assert ok and why == "ok"


def test_match_tail_wild_still_checks_prefix():
    ok, why = match_response(bytes.fromhex("62F1910001"), "62 F1 90 *")
    assert not ok and why == "mismatch"
    # 比前缀还短 -> 不匹配（不是 short，因为有通配分支 len(msg)>=len(pattern) 不成立）
    ok, why = match_response(bytes.fromhex("62F1"), "62 F1 90 *")
    assert not ok and why == "short"


def test_match_tail_wild_only():
    """单独的 * 等价于「只发不判」"""
    ok, why = match_response(bytes.fromhex("DEADBEEF"), "*")
    assert ok and why == "ok"


def test_match_branches_with_mixed_wildcards():
    expect = "50 03 | 62 XX 01 *"
    ok, _ = match_response(bytes.fromhex("50030032"), expect)
    assert ok
    ok, _ = match_response(bytes.fromhex("6202019988"), expect)
    assert ok
    ok, _ = match_response(bytes.fromhex("62010201"), expect)
    assert not ok


def test_negative_priority_over_multi_branch():
    """负响应优先于分支匹配：除非某分支显式期望 7F 开头"""
    ok, why = match_response(bytes.fromhex("7F1031"), "50 03 | 6F 01")
    assert not ok and why == "negative"
    # 显式期望负响应时照常匹配
    ok, why = match_response(bytes.fromhex("7F1031"), "7F 10 | 50 03")
    assert ok and why == "ok"


# ---------------------------------------------------------------- 集成

def test_isotp_then_match():
    """解帧后匹配：模拟真实响应流程"""
    asm = IsoTpAssembler()
    asm.reset()
    msgs = []
    for chunk in (bytes.fromhex("0450"), bytes.fromhex("030032")):
        msgs.extend(asm.feed(chunk))
    assert len(msgs) == 1
    ok, _ = match_response(msgs[0], "50 03")
    assert ok


# ------------------------------------------------ 连续帧序号跳变

def test_sn_jump_discards_multiframe():
    """SN 跳变必须丢弃整条多帧，不能拼出错位数据"""
    asm = IsoTpAssembler()
    asm.reset()
    # 首帧声明 20 字节（大于 6+7，需要 2 个连续帧），载荷 6 字节
    out = asm.feed(bytes.fromhex("1014" + "010203040506"))
    assert out == []
    # 期望 SN=1，故意给 SN=2（中间丢了一帧）→ 必须整条丢弃
    out = asm.feed(bytes.fromhex("220708090A0B0C"))
    assert out == []
    # 后续帧不应再拼出任何消息
    out = asm.feed(bytes.fromhex("230D0E0F101112"))
    assert out == []


def test_new_message_boundary_after_aborted_multiframe_kept():
    """多帧被新消息打断时，新消息不能被连带清掉（粘包丢帧回归）

    场景：首帧声明 20 字节（还差 2 个连续帧），只到了 1 个，随后紧接
    一条完整的单帧响应。非连续帧意味着上一串多帧已废，但 buf[0] 恰好
    是新单帧的帧边界——旧实现 _abort_multi() 清空整个缓冲区，这条
    合法响应会永久丢失（表现为偶发「诊断超时」）。
    """
    asm = IsoTpAssembler()
    payload = bytes(range(20))
    ff = bytes([0x10, 20]) + payload[:6]
    cf1 = bytes([0x21]) + payload[6:13]
    # 新的一条单帧响应：7F 10 22
    new_sf = bytes.fromhex("037F1022")
    out = asm.feed(ff + cf1 + new_sf)
    assert out == [bytes.fromhex("7F1022")], \
        f"多帧中断后的新消息被丢弃: {out}"


def test_sn_jump_still_discards_buffer():
    """序号跳变仍必须清空缓冲（与帧类型改变区分对待）

    丢帧后载荷位置不可信，保留残留字节会被后续解析拼成垃圾消息。
    """
    asm = IsoTpAssembler()
    asm.reset()
    out = asm.feed(bytes.fromhex("1014" + "010203040506"))
    assert out == []
    # SN 应为 1，实际给 2（中间丢帧）→ 清空缓冲
    out = asm.feed(bytes.fromhex("220708090A0B0C"))
    assert out == []
    assert not asm._in_multi
    assert len(asm._buf) == 0, "序号跳变后缓冲应清空"


def test_negative_response_flow():
    """设备返回 7F 10 22（conditionsNotCorrect）"""
    asm = IsoTpAssembler()
    asm.reset()
    msgs = asm.feed(bytes.fromhex("037F1022"))
    assert msgs == [bytes.fromhex("7F1022")]
    ok, _ = match_response(msgs[0], "50 03")
    assert not ok
    assert "conditionsNotCorrect" in describe_negative(msgs[0])
