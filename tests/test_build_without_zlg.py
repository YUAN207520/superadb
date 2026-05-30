"""「无周立功构建」开关的测试

隔离边界：对外发布的分发包不带 ZLG 驱动（版权归周立功，仓库无再分发
授权）。构建开关 SUPERADB_WITHOUT_ZLG=1 必须同时满足两点，否则会出现
「UI 里能选 ZLG，选了却报导入失败」的落差：
  1. 打包层面：不收集 library/、不打包 zlgcan/can、写入运行期标记
  2. 运行层面：标记存在时不注册 ZLG 厂商，下拉里看不到

build_common 是普通模块（可直接 import）；工厂的标记检测用临时目录 +
monkeypatch sys.frozen/sys._MEIPASS 模拟打包环境。
"""

import importlib
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMON = ROOT / "build_common.py"


def _reload_common(monkeypatch, without_zlg: bool):
    """在指定环境变量下重新导入 build_common（模块级快照会随导入生效）"""
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    monkeypatch.delitem(sys.modules, "build_common", raising=False)
    if without_zlg:
        monkeypatch.setenv("SUPERADB_WITHOUT_ZLG", "1")
    else:
        monkeypatch.delenv("SUPERADB_WITHOUT_ZLG", raising=False)
    return importlib.import_module("build_common")


class TestBuildSwitch:
    def test_default_keeps_zlg(self, monkeypatch):
        """默认构建（含 ZLG）：hiddenimports 有 zlgcan，excludes 不排除它"""
        BC = _reload_common(monkeypatch, without_zlg=False)
        assert "zlgcan" in BC.HIDDEN_IMPORTS
        assert "zlgcan_driver" in BC.HIDDEN_IMPORTS
        assert "can" in BC.HIDDEN_IMPORTS
        assert "zlgcan" not in BC.EXCLUDES
        assert BC.without_zlg() is False

    def test_without_zlg_drops_hiddenimports(self, monkeypatch):
        """无周立功构建：三个 ZLG 依赖从 hiddenimports 移除"""
        BC = _reload_common(monkeypatch, without_zlg=True)
        for mod in ("zlgcan", "zlgcan_driver", "can"):
            assert mod not in BC.HIDDEN_IMPORTS, \
                f"{mod} 不应出现在无周立功构建的 hiddenimports 中"

    def test_without_zlg_adds_excludes(self, monkeypatch):
        """无周立功构建：显式 excludes，防止 PyInstaller 静态分析把它收进来"""
        BC = _reload_common(monkeypatch, without_zlg=True)
        for mod in ("zlgcan", "zlgcan_driver", "can"):
            assert mod in BC.EXCLUDES, \
                f"{mod} 必须加入 excludes，否则构建机会把它打进产物"

    def test_without_zlg_skips_library_datas(self, monkeypatch, tmp_path):
        """无周立功构建：即使项目根存在 library/ 也不收集"""
        BC = _reload_common(monkeypatch, without_zlg=True)
        lib = tmp_path / "library" / "windows" / "x86_64"
        lib.mkdir(parents=True)
        (lib / "zlgcan.dll").write_bytes(b"x")
        monkeypatch.setattr(BC, "PROJ", str(tmp_path))
        dests = " ".join(d for _s, d in BC.all_datas())
        assert "library" not in dests, "无周立功构建不得打包 library/"

    def test_without_zlg_emits_marker(self, monkeypatch, tmp_path):
        """无周立功构建：datas 里必须带 _no_zlg 标记，且源文件被真实创建"""
        BC = _reload_common(monkeypatch, without_zlg=True)
        monkeypatch.setattr(BC, "PROJ", str(tmp_path))
        BC.all_datas()  # 触发标记生成
        marker_src = tmp_path / "build" / BC.NO_ZLG_MARKER
        assert marker_src.is_file(), "构建前必须生成标记文件源"
        dests = [d for _s, d in BC.all_datas()]
        assert "." in dests, "标记文件应打包到产物根目录"

    def test_default_has_no_marker(self, monkeypatch, tmp_path):
        """默认构建不应带 _no_zlg，否则会误隐藏 ZLG 选项"""
        BC = _reload_common(monkeypatch, without_zlg=False)
        monkeypatch.setattr(BC, "PROJ", str(tmp_path))
        names = [os.path.basename(s) for s, _d in BC.base_datas()]
        assert BC.NO_ZLG_MARKER not in names


class TestRuntimeVendorFiltering:
    """运行期：标记文件存在时工厂不注册 ZLG"""

    def _fresh_factory(self, monkeypatch):
        from app.core.services import can_service_factory as factory
        monkeypatch.setattr(factory, "_VENDORS", {})
        return factory

    def test_marker_hides_zlg(self, monkeypatch, tmp_path):
        factory = self._fresh_factory(monkeypatch)
        (tmp_path / "_no_zlg").write_bytes(b"")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
        assert factory._is_zlg_bundled_out() is True
        assert "zlg" not in factory.available_vendors()
        assert factory.available_vendors() == ["tosun"]

    def test_no_marker_keeps_zlg(self, monkeypatch, tmp_path):
        factory = self._fresh_factory(monkeypatch)
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
        assert factory._is_zlg_bundled_out() is False
        assert "zlg" in factory.available_vendors()

    def test_unknown_vendor_still_falls_back(self, monkeypatch, tmp_path):
        """无周立功包里旧配置写了 zlg：必须回落 tosun 而非崩溃"""
        factory = self._fresh_factory(monkeypatch)
        (tmp_path / "_no_zlg").write_bytes(b"")
        monkeypatch.setattr(sys, "frozen", True, raising=False)
        monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
        assert factory.normalize_vendor("zlg") == "tosun"
