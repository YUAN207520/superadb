"""SeedKeyProvider 测试：映射表 + 32 位 DLL 降级路径"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.services.seedkey_provider import SeedKeyProvider


class TestTableProvider:
    def test_load_and_compute(self, tmp_path):
        f = tmp_path / "keys.txt"
        f.write_text(
            "# SA L1\n"
            "A1B2C3D4:1A2B3C4D\n"
            "00112233 = 99887766\n"
            "\n"
            "; 注释行\n",
            encoding="utf-8")
        p = SeedKeyProvider()
        assert p.load(str(f))
        assert p.kind() == "table"
        assert p.compute(bytes.fromhex("A1B2C3D4"), 1) == \
            bytes.fromhex("1A2B3C4D")
        assert p.compute(bytes.fromhex("00112233"), 1) == \
            bytes.fromhex("99887766")

    def test_miss_returns_none(self, tmp_path):
        f = tmp_path / "keys.txt"
        f.write_text("A1B2C3D4:1A2B3C4D\n", encoding="utf-8")
        p = SeedKeyProvider()
        assert p.load(str(f))
        assert p.compute(bytes.fromhex("FFFFFFFF"), 1) is None
        assert "未找到" in p.error

    def test_empty_file_fails(self, tmp_path):
        f = tmp_path / "empty.txt"
        f.write_text("# 只有注释\n", encoding="utf-8")
        p = SeedKeyProvider()
        assert not p.load(str(f))
        assert "未解析到" in p.error

    def test_missing_file_fails(self, tmp_path):
        p = SeedKeyProvider()
        assert not p.load(str(tmp_path / "nope.txt"))
        assert "不存在" in p.error

    def test_compute_without_load(self):
        p = SeedKeyProvider()
        assert p.compute(b"\x01\x02", 1) is None
        assert "未加载" in p.error

    def test_empty_seed(self, tmp_path):
        f = tmp_path / "k.txt"
        f.write_text("AA:BB\n", encoding="utf-8")
        p = SeedKeyProvider()
        assert p.load(str(f))
        assert p.compute(b"", 1) is None
        assert "seed 为空" in p.error


class TestBitnessFallback:
    """64 位主进程加载 32 位 DLL 时应降级到 32 位子进程"""

    @staticmethod
    def _make_fake_32bit_dll(path: Path):
        """构造一个最低限度的 PE 头，machine=0x14C(32bit) 但无有效导出

        用来验证「识别到 WinError 193」这条分支，不必真的能算 key。
        """
        data = bytearray(1024)
        data[0:2] = b"MZ"
        # e_lfanew = 0x80
        data[0x3C:0x40] = (0x80).to_bytes(4, "little")
        data[0x80:0x84] = b"PE\0\0"
        # COFF header: Machine = 0x014C (i386)
        data[0x84:0x86] = (0x014C).to_bytes(2, "little")
        path.write_bytes(bytes(data))
        return path

    def test_winerror193_triggers_helper_path(self, tmp_path, monkeypatch):
        """位数不匹配 → 走 helper 路径而不是直接报错"""
        dll = self._make_fake_32bit_dll(tmp_path / "fake32.dll")
        p = SeedKeyProvider()
        # 模拟「只找到 32 位解释器，没有打包好的 exe」
        monkeypatch.setattr(SeedKeyProvider, "_resolve_helper_cmd",
                            lambda self: ["C:/fake/python.exe"])
        ok = p.load(str(dll))
        assert ok, f"应降级成功，实际 error={p.error}"
        assert p._entry_kind == "helper"

    def test_prefers_packaged_exe_over_python(self, tmp_path, monkeypatch):
        """有 seedkey_helper32.exe 时优先用它（目标机无需装 Python）"""
        dll = self._make_fake_32bit_dll(tmp_path / "fake32.dll")
        p = SeedKeyProvider()
        monkeypatch.setattr(SeedKeyProvider, "_resolve_helper_cmd",
                            lambda self: [r"C:\app\seedkey_helper32.exe"])
        assert p.load(str(dll))
        assert p._helper_cmd == [r"C:\app\seedkey_helper32.exe"]

    def test_no_helper_gives_actionable_error(self, tmp_path, monkeypatch):
        """既没 exe 也没 helper.py → 报错信息必须说明原因和解决办法"""
        dll = self._make_fake_32bit_dll(tmp_path / "fake32.dll")
        p = SeedKeyProvider()
        monkeypatch.setattr(SeedKeyProvider, "_resolve_helper_cmd",
                            lambda self: [])
        assert not p.load(str(dll))
        assert "seedkey_helper32.exe" in p.error
        assert "映射表" in p.error

    def test_resolve_prefers_exe_in_search_dirs(self, tmp_path, monkeypatch):
        """_resolve_helper_cmd 应优先返回 exe，其次才是 python+py"""
        exe = tmp_path / "seedkey_helper32.exe"
        exe.write_bytes(b"dummy")
        monkeypatch.setattr(SeedKeyProvider, "_search_dirs",
                            staticmethod(lambda: [str(tmp_path)]))
        p = SeedKeyProvider()
        assert p._resolve_helper_cmd() == [str(exe)]

    def test_resolve_falls_back_to_py_script(self, tmp_path, monkeypatch):
        """无 exe 但有 seedkey_helper.py 时用当前解释器执行它"""
        py = tmp_path / "seedkey_helper.py"
        py.write_text("# fake", encoding="utf-8")
        monkeypatch.setattr(SeedKeyProvider, "_search_dirs",
                            staticmethod(lambda: [str(tmp_path)]))
        p = SeedKeyProvider()
        assert p._resolve_helper_cmd() == [sys.executable, str(py)]

    def test_resolve_empty_when_nothing_found(self, tmp_path, monkeypatch):
        monkeypatch.setattr(SeedKeyProvider, "_search_dirs",
                            staticmethod(lambda: [str(tmp_path)]))
        assert SeedKeyProvider()._resolve_helper_cmd() == []
