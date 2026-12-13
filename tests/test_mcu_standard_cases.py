"""内置 MCU 私有协议用例库测试

重点验证：request 是应用层（不含 LEN/XOR 封装）、都是只读指令
（绝不内置写入）、expect 是可命中的服务+子命令前缀。
"""

import sys

from app.core.models.diag_case import hex_to_bytes
from app.core.models.mcu_standard_cases import (
    GROUP_MCU_BASIC,
    GROUP_MCU_CONTROL,
    GROUP_MCU_READ,
    GROUP_MCU_TEST,
    GROUP_ORDER,
    mcu_standard_cases,
)
from app.core.services.mcu_serial_protocol import (
    build_frame,
    verify_frame,
)


class TestMcuStandardCases:
    def test_returns_fresh_objects(self):
        """每次调用产生新对象，用户编辑不会污染库"""
        a = mcu_standard_cases()
        b = mcu_standard_cases()
        assert a and b
        assert a[0] is not b[0]

    def test_all_requests_are_valid_hex(self):
        for c in mcu_standard_cases():
            raw = hex_to_bytes(c.request)
            assert raw is not None, f"{c.name} 的 request 非法: {c.request!r}"
            assert raw, f"{c.name} 的 request 为空"

    def test_all_requests_buildable(self):
        """每条指令都能封装成合法 MCU 帧并通过自校验"""
        for c in mcu_standard_cases():
            raw = hex_to_bytes(c.request)
            frame = build_frame(raw)
            assert verify_frame(frame), f"{c.name} 封装后的帧自校验失败"

    def test_requests_are_application_layer(self):
        """request 必须是应用层，不含 LEN/XOR 封装

        常见误写：把 cfg 里的完整帧（05 FF 02 FF FF F8）当 request 填进来，
        引擎会再封装一次，变成双层帧，MCU 不认。
        """
        for c in mcu_standard_cases():
            raw = hex_to_bytes(c.request)
            assert raw[0] == 0xFF, (
                f"{c.name} 看起来是完整帧而非应用层: {c.request!r}"
                f"（应用层应以 FF 开头）")

    def test_all_requests_start_with_ff(self):
        for c in mcu_standard_cases():
            assert c.request.strip().upper().startswith("FF"), c.name

    def test_expect_matches_request_prefix(self):
        """expect 必须与 request 前两字节一致，否则永远匹配不上"""
        for c in mcu_standard_cases():
            req = hex_to_bytes(c.request)
            exp = hex_to_bytes(c.expect)
            assert exp is not None, f"{c.name} expect 非法: {c.expect!r}"
            assert req[:len(exp)] == exp, (
                f"{c.name}: expect={c.expect!r} 不是 request 的前缀")

    def test_no_write_commands(self):
        """内置库绝不能含写入指令（FF 41 = 写零件号/序列号，误执行改车机数据）"""
        for c in mcu_standard_cases():
            raw = hex_to_bytes(c.request)
            assert raw[:2] != bytes.fromhex("FF41"), (
                f"{c.name} 是写入指令，不应内置")
        # 明确断言几条易误加的写指令不在库里
        reqs = {c.request.strip().upper() for c in mcu_standard_cases()}
        assert not any(r.startswith("FF 41") for r in reqs)

    def test_no_dangerous_commands(self):
        """危险指令一律不内置：改设备配置 / 让设备不可用

        这些指令在 cfg 里存在，但误执行后果不可逆或需人工断电恢复。
        """
        forbidden = {
            "FF CF 0A": "写 WiFi SSID+密码",
            "FF CF 0D": "写 WIFI OTP 码",
            "FF CF 0F": "写 Zigbee OTP 码",
            "FF FA 01": "写串口鉴权标志位",
            "FF FB 01": "写 jtag key",
            "FF CE 00": "快速休眠（车机立刻休眠，串口断连）",
            "FF FD 01": "切换 OEM / IN_FIELE 模式（不可逆）",
            "FF 41": "写入类（改零件号/序列号/MAC 等）",
        }
        reqs = [c.request.strip().upper() for c in mcu_standard_cases()]
        for prefix, why in forbidden.items():
            hit = [r for r in reqs if r.startswith(prefix)]
            assert not hit, f"内置了危险指令 {prefix}（{why}）: {hit}"

    def test_no_unresponsive_commands(self):
        """本车型实测完全无应答的**只读**指令不内置

        内置会让整批执行出现固定 FAIL，用户难以分辨是设备故障还是
        指令本就不支持。

        两个例外，均保留内置：
        - FF 32 外设版本：正常回结果码 A2（明确说不支持）
        - FF 80 19 mute/unmute：属控制类，用户勾选控制类时点名需要；
          note 里已注明本车型可能无应答
        """
        no_response = {
            "FF 34": "NAVI OS 版本",
            "FF 3D": "DSP 版本",
            "FF A8 01": "USB 连接状态",
            "FF A8 11": "USB2 连接状态",
        }
        reqs = [c.request.strip().upper() for c in mcu_standard_cases()]
        for prefix, why in no_response.items():
            hit = [r for r in reqs if r.startswith(prefix)]
            assert not hit, f"内置了无应答指令 {prefix}（{why}）: {hit}"

    def test_groups_are_declared(self):
        allowed = {GROUP_MCU_BASIC, GROUP_MCU_READ,
                   GROUP_MCU_TEST, GROUP_MCU_CONTROL}
        for c in mcu_standard_cases():
            assert c.group in allowed, f"{c.name} 分组非法: {c.group!r}"

    def test_group_order_covers_all_groups(self):
        """GROUP_ORDER 必须覆盖库里用到的全部分组，否则 UI 会漏展示"""
        used = {c.group for c in mcu_standard_cases()}
        assert used == set(GROUP_ORDER), (
            f"库里分组 {used} 与 GROUP_ORDER {set(GROUP_ORDER)} 不一致")

    def test_case_count_reasonable(self):
        """用例数应覆盖常用指令，但不应把整个 cfg 都塞进来"""
        cases = mcu_standard_cases()
        assert len(cases) >= 40, f"用例只有 {len(cases)} 条，覆盖不足"
        assert len(cases) <= 60, f"用例 {len(cases)} 条过多，需精简"

    def test_login_case_first(self):
        """登陆工程模式必须在最前：它是其余指令的前置条件"""
        cases = mcu_standard_cases()
        assert cases[0].request.strip().upper() == "FF 02 FF FF"
        assert cases[0].expect.strip().upper() == "FF 02"

    def test_unique_names_within_group(self):
        seen = set()
        for c in mcu_standard_cases():
            key = (c.group, c.name)
            assert key not in seen, f"重复用例: {key}"
            seen.add(key)

    def test_unique_ids(self):
        ids = {c.id for c in mcu_standard_cases()}
        assert len(ids) == len(mcu_standard_cases())

    def test_login_frame_matches_measured(self):
        """登陆指令封装后必须等于实机抓包帧 05 FF 02 FF FF F8"""
        cases = mcu_standard_cases()
        login = next(c for c in cases if "登陆" in c.name)
        frame = build_frame(hex_to_bytes(login.request))
        assert frame.hex().upper() == "05FF02FFFFF8"


if __name__ == "__main__":
    sys.exit(__import__("pytest").main([__file__, "-q"]))
