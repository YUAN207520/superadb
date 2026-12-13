"""MCU 串口私有诊断协议测试

协议依据实测：MCU 诊断口对 05 FF 02 FF FF F8（登陆工程模式）
回应 06 FF 02 FF FF 00 FB，格式为 [LEN][DATA][XOR]。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.services.mcu_serial_protocol import (
    MAX_DATA_LEN,
    MAX_PLAUSIBLE_FRAME,
    McuFrameAssembler,
    build_frame,
    looks_like_text_log,
    verify_frame,
    xor_checksum,
)


class TestChecksum:
    def test_xor_of_real_login_frame(self):
        """实测帧：05 FF 02 FF FF F8"""
        assert xor_checksum(bytes.fromhex("05FF02FFFF")) == 0xF8

    def test_xor_of_real_response(self):
        """实测响应：06 FF 02 FF FF 00 FB"""
        assert xor_checksum(bytes.fromhex("06FF02FFFF00")) == 0xFB

    def test_empty_xor_is_zero(self):
        assert xor_checksum(b"") == 0


class TestBuildFrame:
    def test_build_login_frame_matches_known_bytes(self):
        """构造结果必须与 UartAssist 配置里的既有指令逐字节一致"""
        assert build_frame(bytes.fromhex("FF02FFFF")) == bytes.fromhex(
            "05FF02FFFFF8")

    def test_build_auth_flag_write(self):
        assert build_frame(bytes.fromhex("FFFA01FF01")) == bytes.fromhex(
            "06FFFA01FF01FC")

    def test_build_short_command(self):
        assert build_frame(bytes.fromhex("FF31FFFF")) == bytes.fromhex(
            "05FF31FFFFCB")

    def test_empty_data_rejected(self):
        try:
            build_frame(b"")
        except ValueError:
            return
        raise AssertionError("空数据应抛 ValueError")

    def test_oversized_data_rejected(self):
        try:
            build_frame(b"\xFF" * (MAX_DATA_LEN + 1))
        except ValueError:
            return
        raise AssertionError("超长数据应抛 ValueError")

    def test_max_length_accepted(self):
        # 载荷必须以 0xFF 开头（协议不变式），否则 verify_frame 会拒
        frame = build_frame(b"\xFF" + b"\xAA" * (MAX_DATA_LEN - 1))
        assert verify_frame(frame)


class TestVerifyFrame:
    def test_real_response_verifies(self):
        assert verify_frame(bytes.fromhex("06FF02FFFF00FB"))

    def test_real_request_verifies(self):
        assert verify_frame(bytes.fromhex("05FF02FFFFF8"))

    def test_bad_checksum_rejected(self):
        assert not verify_frame(bytes.fromhex("05FF02FFFF00"))

    def test_length_mismatch_rejected(self):
        # LEN=05 但实际只有 4 个后续字节
        assert not verify_frame(bytes.fromhex("05FF02FF"))

    def test_too_short_rejected(self):
        assert not verify_frame(b"\x05")


class TestLooksLikeTextLog:
    """looks_like_text_log 只保留为展示/诊断辅助，解析器不再据此切行"""

    def test_bracket_log(self):
        assert looks_like_text_log(b"[24-01-01 02:27:32]->[DtcFault]")

    def test_crlf_counted_as_text_prefix(self):
        """CR/LF 与合法 LEN 重叠——此函数只做「像不像日志」的宽松判断"""
        assert looks_like_text_log(b"\r\n")
        assert looks_like_text_log(b"\t[SYSTEM]")

    def test_binary_frame_is_not_text(self):
        assert not looks_like_text_log(bytes.fromhex("06FF02FFFF00FB"))

    def test_empty_is_not_text(self):
        assert not looks_like_text_log(b"")


class TestAssembler:
    def _asm(self):
        return McuFrameAssembler()

    def test_parses_single_frame(self):
        asm = self._asm()
        frames = asm.feed(bytes.fromhex("06FF02FFFF00FB"))
        assert frames == [bytes.fromhex("FF02FFFF00")]

    def test_parses_multiple_frames_in_one_chunk(self):
        asm = self._asm()
        data = bytes.fromhex("06FF02FFFF00FB") + bytes.fromhex("05FF31FFFFCB")
        frames = asm.feed(data)
        assert frames == [bytes.fromhex("FF02FFFF00"),
                         bytes.fromhex("FF31FFFF")]

    def test_frame_split_across_chunks(self):
        asm = self._asm()
        raw = bytes.fromhex("06FF02FFFF00FB")
        assert asm.feed(raw[:3]) == []
        assert asm.feed(raw[3:]) == [bytes.fromhex("FF02FFFF00")]

    def test_skips_leading_text_log(self):
        """真实场景：响应前面会混着 MCU 状态日志"""
        asm = self._asm()
        chunk = (b"[24-01-01 02:29:31]->[DtcFault]:1=[0,0,0,0]\r\n"
                 + bytes.fromhex("06FF02FFFF00FB"))
        assert asm.feed(chunk) == [bytes.fromhex("FF02FFFF00")]

    def test_skips_text_log_between_frames(self):
        asm = self._asm()
        chunk = (bytes.fromhex("06FF02FFFF00FB")
                 + b"[24-01-01 02:29:31]->SYSTEM:[acc:1]\r\n"
                 + bytes.fromhex("05FF31FFFFCB"))
        assert asm.feed(chunk) == [bytes.fromhex("FF02FFFF00"),
                                    bytes.fromhex("FF31FFFF")]

    def test_incomplete_frame_holds(self):
        asm = self._asm()
        assert asm.feed(bytes.fromhex("06FF02")) == []
        assert asm.feed(bytes.fromhex("FFFF00FB")) == [
            bytes.fromhex("FF02FFFF00")]

    def test_bad_checksum_resyncs(self):
        """校验失败后应丢字节重新同步，不能永久卡死"""
        asm = self._asm()
        # 先喂一个校验错误的帧，再喂正确帧
        bad = bytes.fromhex("06FF02FFFF0000")
        good = bytes.fromhex("05FF31FFFFCB")
        frames = asm.feed(bad + good)
        # 坏帧被跳过，好帧必须解析出来
        assert bytes.fromhex("FF31FFFF") in frames

    def test_garbage_does_not_block(self):
        asm = self._asm()
        frames = asm.feed(b"\x00\x00\x00\x00" + bytes.fromhex("05FF31FFFFCB"))
        assert bytes.fromhex("FF31FFFF") in frames

    def test_reset_clears_buffer(self):
        asm = self._asm()
        asm.feed(bytes.fromhex("06FF02"))
        asm.reset()
        assert asm.feed(bytes.fromhex("05FF31FFFFCB")) == [
            bytes.fromhex("FF31FFFF")]

    def test_text_log_without_newline_holds_then_parses(self):
        """日志行未收全时不该丢弃后面的合法帧"""
        asm = self._asm()
        assert asm.feed(b"[24-01-01 02:29") == []
        frames = asm.feed(b":31]->ok\r\n" + bytes.fromhex("05FF31FFFFCB"))
        assert frames == [bytes.fromhex("FF31FFFF")]

    # ---- 回归：LEN 字节与文本前缀重叠（实机 bug） ----

    def test_len_0a_parse(self):
        """LEN=0x0A 的帧不能被当成换行日志丢弃

        实机「读取生产日期」响应原始字节：0A FF 40 FF FF 00 20 26 06 24 91
        首字节 0x0A == '\\n'，旧实现把它整行当日志丢掉，
        表现为该用例永远「超时无响应」。
        """
        asm = self._asm()
        raw = bytes.fromhex("0AFF40FFFF00202606249" + "1")
        frames = asm.feed(raw)
        assert frames == [bytes.fromhex("FF40FFFF0020260624")]

    def test_len_0d_parse(self):
        """LEN=0x0D(CR) 同样不能被当日志行丢弃"""
        asm = self._asm()
        payload = bytes.fromhex("FF40FFFF0020260624000000")   # 12 字节
        frame = build_frame(payload)
        assert frame[0] == 0x0D, f"LEN 应为 0x0D，实际 0x{frame[0]:02X}"
        frames = asm.feed(frame)
        assert frames == [payload]

    def test_len_09_parse(self):
        """LEN=0x09(Tab) 同理"""
        asm = self._asm()
        payload = bytes.fromhex("FF80FFFF01020304")   # 8 字节
        frame = build_frame(payload)
        assert frame[0] == 0x09, f"LEN 应为 0x09，实际 0x{frame[0]:02X}"
        frames = asm.feed(frame)
        assert frames == [payload]

    def test_long_frame_47_parsed(self):
        """LEN=0x47(71) 的长帧（读 MAC 地址）不能被长度守卫误丢

        旧实现用 length > 16 直接丢弃，导致读 MAC/12NC 等长响应全部丢失。
        """
        asm = self._asm()
        payload = bytes.fromhex("FF40FFFF5F") + bytes(range(0x30, 0x30 + 40))
        frame = build_frame(payload)
        assert frame[0] == len(payload) + 1
        frames = asm.feed(frame)
        assert frames == [payload]

    def test_long_frame_split_across_feeds(self):
        """长帧分批到达：首块只是帧的一部分，不能误判为垃圾"""
        asm = self._asm()
        payload = bytes.fromhex("FF40FFFF5F") + bytes(range(0x30, 0x30 + 40))
        frame = build_frame(payload)
        assert asm.feed(frame[:10]) == []
        assert asm.feed(frame[10:30]) == []
        assert asm.feed(frame[30:]) == [payload]

    def test_accessory_len_0x47_yields_ascii_version(self):
        """实机 MAC 响应里含 ASCII 版本串，不能被行切分撕碎"""
        asm = self._asm()
        payload = bytes.fromhex("FF40FFFF5F") + b"41.8281_261126_R\x00" * 2
        frame = build_frame(payload)
        frames = asm.feed(frame)
        assert frames == [payload]
        assert b"41.8281" in frames[0]

    # ---- 回归：软文本整行删除导致的丢帧（审查实测出的真实缺陷） ----

    def test_len09_frame_after_crlf_log_is_not_lost(self):
        """LEN=0x09(Tab) 的帧紧跟在一行 CRLF 结尾的日志后

        旧实现按首字节判文本：「\\tLOG\\r\\n」找到 \\n 后整行删除，
        把紧随其后的帧首字节一起吃掉——那条响应永久丢失。
        """
        asm = self._asm()
        payload = bytes.fromhex("FF43444546474849")   # 8 字节 -> LEN=0x09
        frame = build_frame(payload)
        assert frame[0] == 0x09
        frames = asm.feed(b"\tLOG_ENTRY_\r\n" + frame)
        assert frames == [payload], f"实际: {[f.hex(' ') for f in frames]}"

    def test_len0a_frame_split_never_lost(self):
        """LEN=0x0A 帧分批到达：帧首字节就是 LF，不能被当换行删除"""
        asm = self._asm()
        payload = bytes.fromhex("FF40FFFF0020260624")   # 9 字节 -> LEN=0x0A
        frame = build_frame(payload)
        assert frame[0] == 0x0A
        assert asm.feed(frame[:4]) == []
        assert asm.feed(frame[4:]) == [payload]

    def test_len0d_frame_split_never_lost(self):
        """LEN=0x0D 帧分批到达：帧首字节就是 CR"""
        asm = self._asm()
        payload = bytes.fromhex("FF40FFFF0020260624000000")  # 12 -> LEN=0x0D
        frame = build_frame(payload)
        assert frame[0] == 0x0D
        assert asm.feed(frame[:7]) == []
        assert asm.feed(frame[7:]) == [payload]

    # ---- 回归：假 LEN 堵塞真实帧（审查实测出的真实缺陷） ----

    def test_garbage_fake_len_does_not_block(self):
        """垃圾字节构成的假 LEN 不能把紧随的真实帧堵住

        'G'=0x47 是个看似合理的 LEN(71)，旧实现会一直等 72 字节，
        真实响应永远出不来。
        """
        for junk in (b"GARBAGE!", b"\tLOG\r\n", b"xx", b"[SYSTEM]---"):
            asm = self._asm()
            good = build_frame(bytes.fromhex("FF31FFFF"))
            frames = asm.feed(junk + good)
            assert frames == [bytes.fromhex("FF31FFFF")], (
                f"junk={junk!r} 堵住了真实帧，实际 {len(frames)} 帧")

    def test_fake_ff_pair_does_not_block(self):
        """假 LEN 后紧跟 0xFF（帧内填充常见）也不能永久堵塞"""
        asm = self._asm()
        good = build_frame(bytes.fromhex("FF02FFFF"))
        frames = asm.feed(b"\xff\xff" + b"x" * 20 + good)
        assert frames == [bytes.fromhex("FF02FFFF")]

    def test_real_long_frame_len_0x5b_parsed(self):
        """LEN=0x5B(91) 的真实格式长帧必须能解析

        旧实现把 '[' (=0x5B) 当硬文本前缀整行丢弃，任何 LEN=0x5B 的
        响应都会永久丢失。
        """
        asm = self._asm()
        payload = bytes.fromhex("FF40FFFF") + bytes(range(0x30, 0x30 + 86))
        frame = build_frame(payload)
        assert frame[0] == 0x5B
        assert asm.feed(frame) == [payload]

    def test_max_data_len_consistent_with_parser(self):
        """build_frame 允许的最长数据必须能被解析器收下

        两者不一致会出现「发送成功但永远无响应」——请求发得出去，
        响应回来却因超限被丢弃。
        """
        asm = self._asm()
        payload = bytes.fromhex("FF40FFFF") + b"A" * (MAX_DATA_LEN - 4)
        frame = build_frame(payload)
        assert asm.feed(frame) == [payload]

    # ---- 回归：伪候选 [LEN, 0xFF] 堵塞真实帧（审查实测出的真实缺陷）----

    def test_pending_candidate_does_not_swallow_following_frame(self):
        """数据不够的伪候选不能就地停下等它凑满

        旧实现遇到「LEN 合理 + 第 2 字节 0xFF」但数据不够时直接 break
        等待。0xFF 是 MCU 协议的填充字节，二进制残渣里高频出现，于是
        排在后面的完整真帧被永久堵住——链路静默时就是彻底丢帧。
        实测 b"\\x7f\\xff" + 完整真帧 → 真帧再也出不来。
        """
        good = bytes.fromhex("FF02FFFF00")
        wire = build_frame(good)
        for lead in (b"\x7f\xff", b"\x40\xff", b"\x20\xff", b"\x0a\xff",
                     b"...no fault\r\n" + b"\x7f\xff"):
            asm = self._asm()
            frames = asm.feed(lead + wire)
            assert good in frames, (
                f"lead={lead!r} 堵住了真帧，实际 {[f.hex(' ') for f in frames]}")

    def test_pending_candidate_waits_when_it_is_a_real_long_frame(self):
        """反过来：真的长帧分批到达时，伪候选机制不能丢帧

        判据是「数据不够 + 第 2 字节 0xFF」→ 记候选等待。真实长帧
        （读 MAC，LEN=0x49）前几批就必须靠这个机制留住。
        """
        payload = bytes.fromhex("FF40FFFF5F") + bytes(range(0x30, 0x30 + 66))
        frame = build_frame(payload)
        assert frame[0] == len(payload) + 1 == 0x48
        for step in (1, 2, 3, 7, 20):
            asm = self._asm()
            got = []
            for i in range(0, len(frame), step):
                got += asm.feed(frame[i:i + step])
            assert payload in got, f"step={step} 长帧丢失"

    def test_pending_candidate_does_not_grow_buffer(self):
        """反复喂伪候选不能让缓冲无限增长

        候选只在「扫描推进到候选+129 必然进入数据充足分支」这一范围内
        待定，超出后自然被淘汰。
        """
        asm = self._asm()
        peak = 0
        for _ in range(300):
            asm.feed(b"\x7f\xff")
            peak = max(peak, len(asm._buf))
        assert peak <= MAX_PLAUSIBLE_FRAME + 2, f"缓冲峰值 {peak}B"
        assert len(asm._buf) <= MAX_PLAUSIBLE_FRAME + 2

    # ---- 回归：XOR 8 位碰撞会产生假帧（审查实测出的真实缺陷）----

    def test_text_log_produces_no_frames(self):
        """纯文本日志不能解析出任何「帧」

        XOR 只有 8 位，碰撞空间 256。不加「载荷首字节必须是 0xFF」的
        约束时，39 字节日志行重复 10 次就能凑出 5 个校验通过的假帧，
        上层会拿到非预期的二进制数据。日志第 2 字节是可打印 ASCII，
        不可能是 0xFF，所以这条约束能把假帧压到 0。
        """
        asm = self._asm()
        log = b"[24-01-01 02:27:32]->[DtcFault] no fault\r\n"
        frames = asm.feed(log * 100)
        assert frames == [], f"日志产出了 {len(frames)} 个假帧"

    def test_random_binary_residue_produces_no_frames(self):
        """随机二进制残渣同样不能凑出帧

        实测 3000 组随机垃圾 + 真帧：加约束前有 9 组真帧被假帧吃掉，
        加约束后归零。
        """
        import random
        rng = random.Random(42)
        asm = self._asm()
        for _ in range(200):
            junk = bytes(rng.randrange(256) for _ in range(rng.randrange(1, 40)))
            assert asm.feed(junk) == [], f"junk={junk.hex(' ')} 产出了假帧"

    def test_payload_not_starting_with_service_byte_is_rejected(self):
        """载荷首字节不是 0xFF 的一律不当帧

        这是协议不变式（实测全部 16 条指令/响应都以 FF 开头），
        也是压掉 XOR 假帧的关键判据。
        """
        asm = self._asm()
        payload = bytes.fromhex("4142434445464748")   # "ABCDEFGH"，非 FF 开头
        frame = build_frame(payload)
        assert frame[1] != 0xFF
        assert asm.feed(frame) == []

    def test_dropped_bytes_do_not_eat_following_real_frame(self):
        """被拒的字节不能吞掉紧随的真帧

        旧行为：假帧"成功"解析后会把真帧的前几个字节当作自身帧尾删掉。
        """
        asm = self._asm()
        good = bytes.fromhex("FF02FFFF00")
        wire = build_frame(good)
        junk_frame = build_frame(bytes.fromhex("0001020304"))   # 合法封装但载荷非 FF
        frames = asm.feed(junk_frame + wire)
        assert frames == [good], f"实际 {[f.hex(' ') for f in frames]}"
