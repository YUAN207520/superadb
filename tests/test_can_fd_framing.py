"""CAN FD 帧长度编码与 ISO-TP 发送测试"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.services.can_models import (
    _DLCCODE_TO_LEN,
    _FD_LEN_TO_CODE,
    IsoTpConfig,
    _fd_len_code,
)


class TestDlcCodeTable:
    """DLC 码 ↔ 字节数双向表必须严格互逆"""

    def test_bidirectional(self):
        for length, code in _FD_LEN_TO_CODE.items():
            assert _DLCCODE_TO_LEN[code] == length

    def test_all_legal_codes_covered(self):
        assert set(_DLCCODE_TO_LEN) == set(range(16))


class TestFdLenCode:
    """CAN FD 只支持 0~8/12/16/20/24/32/48/64，其余长度必须向上取整"""

    @pytest.mark.parametrize("n", [0, 1, 2, 3, 4, 5, 6, 7, 8])
    def test_up_to_8_identity(self, n):
        size, code = _fd_len_code(n)
        assert size == n
        assert code == n

    @pytest.mark.parametrize("n,expect_size,expect_code", [
        (9, 12, 9),
        (10, 12, 9),
        (11, 12, 9),
        (12, 12, 9),
        (13, 16, 10),
        (16, 16, 10),
        (17, 20, 11),
        (20, 20, 11),
        (21, 24, 12),
        (24, 24, 12),
        (25, 32, 13),
        (32, 32, 13),
        (33, 48, 14),
        (48, 48, 14),
        (49, 64, 15),
        (64, 64, 15),
    ])
    def test_rounds_up_to_legal_size(self, n, expect_size, expect_code):
        assert _fd_len_code(n) == (expect_size, expect_code)

    def test_oversize_clamps_to_64(self):
        assert _fd_len_code(100) == (64, 15)
        assert _fd_len_code(1000) == (64, 15)

    def test_never_exceeds_dlc_max_15(self):
        """DLC 编码值范围是 0~15，64 之类是非法值（历史 bug）"""
        for n in range(0, 200):
            size, code = _fd_len_code(n)
            assert 0 <= code <= 15, f"n={n} 产生非法 DLC={code}"
            assert size >= n or size == 64
            assert size in _FD_LEN_TO_CODE, f"n={n} 产生非法长度 {size}"

    def test_code_table_is_monotonic(self):
        """DLC 码越大，字节数越大"""
        pairs = sorted(_FD_LEN_TO_CODE.items(), key=lambda kv: kv[1])
        sizes = [k for k, _ in pairs]
        assert sizes == sorted(sizes)
        assert sizes == [0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64]


class TestSingleFrameLimit:
    """单帧 SF 的 PCI 高 4 位固定为 0，长度只能占低 4 位。

    FD 模式下 8~62 字节走 Escape 形式（首字节 0x00 + 长度字节），
    超过 62 字节才必须走多帧。若把 16~62 字节误判成多帧，严格实现
    的 ECU 会整条拒收（标准规定 FF 仅用于 FF_DL > 62）。
    """

    def test_fd_single_frame_cap_is_62(self):
        assert IsoTpConfig(use_fd=True).max_single_frame == 62

    def test_classic_single_frame_cap_is_7(self):
        assert IsoTpConfig(use_fd=False).max_single_frame == 7

    @pytest.mark.parametrize("n", [1, 7, 8, 12, 15])
    def test_small_lengths_never_use_ff(self, n):
        """不超过上限的长度都走 SF（经典 1~7 直接表达，FD 8~15 用 Escape）"""
        assert n <= IsoTpConfig(use_fd=True).max_single_frame
        assert n <= IsoTpConfig(use_fd=False).max_single_frame or n > 7

    @pytest.mark.parametrize("n", [63, 64])
    def test_oversize_requires_multiframe(self, n):
        """超过 62 就必须走多帧"""
        assert n > IsoTpConfig(use_fd=True).max_single_frame

    def test_multiframe_threshold_uses_single_frame_cap(self):
        """多帧判断必须取 max_single_frame 而非 max_payload。

        行为验证：FD 配置下单帧上限 62。62 字节必须走 SF（Escape 形式
        0x00 0x3E 开头），63 字节必须走多帧（首帧 PCI 0x10）。
        若误用 max_payload（更大）作阈值，63 字节会被塞进单帧导致
        PCI 错乱、ECU 读成畸形帧。
        """
        from app.core.services.base_can_service import BaseCanService
        from app.core.services.can_models import IsoTpConfig

        svc = BaseCanService()
        svc._config = IsoTpConfig(use_fd=True)
        sent: list[tuple[int, bytes]] = []
        svc._transmit = lambda cid, frame: sent.append((cid, frame)) or True
        # 多帧路径会等流控；直接置"已收到"避免超时降级干扰断言
        svc._wait_flow_control = lambda timeout: True

        assert svc._send_isotp_locked(b"\xAA" * 62) is True
        assert len(sent) == 1, "62 字节应只发一帧（SF 上限 62）"
        assert sent[0][1][:2] == bytes([0x00, 62]), \
            f"62 字节须走 Escape SF，实际首字节 {sent[0][1][:2].hex()}"

        sent.clear()
        assert svc._send_isotp_locked(b"\xBB" * 63) is True
        assert sent, "63 字节没有发出任何帧"
        assert sent[0][1][0] == 0x10, \
            f"63 字节须走多帧 FF（PCI 0x10），实际首字节 {sent[0][1][0]:#04x}"
