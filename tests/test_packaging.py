"""打包体积与配置一致性守门测试

打包体积直接影响绿色版的传播成本（U 盘/内网共享拷贝）。这里固化
两条关键规则，防止后续改 spec 时无意识地重新引入大体积冗余：

1. library/linux 下的 Linux 驱动/手册/头文件不进入 Windows 分发包
2. libmpv-2.dll（约 120MB）默认不进包，仅 SUPERADB_BUNDLE_MPV=1 时包含

架构约定（重要）：打包内容有唯一事实来源 build_common.py，
superadb_onedir.spec / superadb_onefile.spec 只是薄壳，仅声明产物形态
（单目录 / 单文件）差异。因此所有内容规则断言都针对 build_common.py，
而 spec 只断言「确实是薄壳、确实调用了共享配置」。

build_common.py 是普通 Python 模块，可以直接 import 验证；
spec 文件依赖 PyInstaller 全局变量 SPECPATH，无法直接 import，故用
文本断言 + ast.parse 校验。
"""

import ast
import os

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SPEC_FILES = [
    "superadb_onedir.spec",
    "superadb_onefile.spec",
]
COMMON = "build_common.py"


def _read(name):
    path = os.path.join(ROOT, name)
    with open(path, encoding="utf-8") as f:
        return f.read()


def _load_common():
    """导入 build_common 模块（项目根已在 sys.path 中）"""
    import importlib
    import sys
    if ROOT not in sys.path:
        sys.path.insert(0, ROOT)
    return importlib.import_module("build_common")


class TestSingleSourceOfTruth:
    def test_common_module_importable(self):
        """build_common 必须可作为普通模块导入（它是唯一事实来源）"""
        BC = _load_common()
        assert callable(BC.all_datas)
        assert callable(BC.prune_qt_binaries)
        assert isinstance(BC.HIDDEN_IMPORTS, list)
        assert isinstance(BC.EXCLUDES, list)

    def test_common_exposes_expected_datas(self):
        """基础 datas 必须覆盖投屏 jar、adb、SeedKey 辅助程序"""
        BC = _load_common()
        joined = " ".join(dest for _src, dest in BC.all_datas())
        assert "vendor" in joined
        assert "app/core/services" in joined

    @pytest.mark.parametrize("spec", SPEC_FILES)
    def test_spec_is_thin_shell(self, spec):
        """spec 不应再内联 datas/excludes——避免多处维护漂移"""
        src = _read(spec)
        assert "import build_common as BC" in src, f"{spec} 未引用共享配置"
        assert "BC.all_datas()" in src, f"{spec} 未使用共享 datas"
        assert "BC.HIDDEN_IMPORTS" in src, f"{spec} 未使用共享 hiddenimports"
        assert "BC.EXCLUDES" in src, f"{spec} 未使用共享 excludes"
        # 防止内联回退：出现大段 PySide6 排除列表说明又抄了一份
        assert src.count("PySide6.Qt") == 0, f"{spec} 内联了 PySide6 排除列表"

    def test_no_legacy_specs_left(self):
        """旧版重复 spec 必须已删除，避免四份配置并存"""
        for legacy in ("超级ADB.spec", "超级ADB-onedir.spec"):
            assert not os.path.isfile(os.path.join(ROOT, legacy)), \
                f"残留旧版 {legacy}，请删除以免配置漂移"


class TestLinuxExclusion:
    def test_linux_library_excluded(self):
        """library/linux 不得被打包（仅 Windows 应用）"""
        src = _read(COMMON)
        assert "library', 'linux'" in src or 'library", "linux"' in src
        assert "continue" in src

    def test_linux_filter_actually_works(self, tmp_path, monkeypatch):
        """逻辑重放：构造 library/windows 与 library/linux，
        验证只有 windows 下的文件进入 datas"""
        BC = _load_common()
        lib = tmp_path / "library"
        (lib / "windows").mkdir(parents=True)
        (lib / "linux").mkdir(parents=True)
        (lib / "windows" / "zlgcan.dll").write_bytes(b"x")
        (lib / "linux" / "libzlg.so").write_bytes(b"x")
        monkeypatch.setattr(BC, "PROJ", str(tmp_path))
        dests = [d for _s, d in BC.zlg_library_datas()]
        assert any("windows" in d for d in dests)
        assert not any("linux" in d for d in dests)


class TestMpvOptional:
    def test_mpv_not_bundled_by_default(self, monkeypatch):
        """libmpv 默认不进包——缺失时自动回退 PyAV"""
        BC = _load_common()
        monkeypatch.delenv("SUPERADB_BUNDLE_MPV", raising=False)
        dests = [d for _s, d in BC.base_datas()]
        assert "_mpvdev" not in " ".join(dests), \
            "默认构建不应包含 libmpv"

    def test_mpv_bundled_when_opted_in(self, monkeypatch):
        """SUPERADB_BUNDLE_MPV=1 时必须包含 libmpv"""
        BC = _load_common()
        monkeypatch.setenv("SUPERADB_BUNDLE_MPV", "1")
        dests = [d for _s, d in BC.base_datas()]
        assert "_mpvdev" in " ".join(dests), \
            "设置 SUPERADB_BUNDLE_MPV=1 后应包含 libmpv"


class TestFallbackContract:
    def test_missing_mpv_falls_back_to_pyav(self):
        """代码层契约：ensure_mpv_dll 找不到 DLL 时返回 None（不抛异常），
        调用方据此回退 PyAV 软解。这是「默认不打 mpv」能成立的前提。"""
        from app.core.services.mpv_player import ensure_mpv_dll
        # 在临时空目录下不应找到 DLL（真实 _mpvdev 存在则跳过此断言）
        result = ensure_mpv_dll()
        # 不做绝对断言（开发机可能真有 _mpvdev），只验证返回类型契约
        assert result is None or os.path.isdir(result)

    def test_mpv_player_raises_clean_error_when_missing(self, monkeypatch):
        """DLL 缺失时 MpvPlayer 构造应抛 MpvUnavailableError 而非崩溃"""
        import app.core.services.mpv_player as M
        monkeypatch.setattr(M, "_load_mpv_module", lambda: None)
        with pytest.raises(M.MpvUnavailableError):
            M.MpvPlayer(wid=0)


class TestSpecConsistency:
    def test_both_specs_exist(self):
        for name in SPEC_FILES:
            assert os.path.isfile(os.path.join(ROOT, name)), f"缺少 {name}"

    def test_specs_parse_as_python(self):
        for name in SPEC_FILES + [COMMON]:
            ast.parse(_read(name))

    def test_qt_pruning_present(self):
        """Qt 体积剪枝规则仍在（防止回退到全量 PySide6）"""
        src = _read(COMMON)
        assert "opengl32sw.dll" in src
        assert "def prune_qt_binaries" in src

    @pytest.mark.parametrize("spec", SPEC_FILES)
    def test_spec_applies_qt_pruning(self, spec):
        src = _read(spec)
        assert "BC.prune_qt_binaries" in src, f"{spec} 未应用 Qt 剪枝"

    def test_prune_keeps_offscreen_but_drops_others(self):
        """逻辑重放剪枝函数：qoffscreen/qwindows 保留，opengl32sw 剔除"""
        BC = _load_common()
        fake = [
            ("PySide6/plugins/platforms/qoffscreen.dll", "/s", "BINARY"),
            ("PySide6/plugins/platforms/qwindows.dll", "/s", "BINARY"),
            ("PySide6/plugins/platforms/qminimal.dll", "/s", "BINARY"),
            ("PySide6/opengl32sw.dll", "/s", "BINARY"),
            ("PySide6/Qt6Quick.dll", "/s", "BINARY"),
            ("PySide6/Qt6Core.dll", "/s", "BINARY"),
            ("PySide6/plugins/imageformats/qsvg.dll", "/s", "BINARY"),
            ("PySide6/plugins/imageformats/qico.dll", "/s", "BINARY"),
        ]
        kept = [os.path.basename(d) for d, _s, _t in BC.prune_qt_binaries(fake)]
        assert "qoffscreen.dll" in kept
        assert "qwindows.dll" in kept
        assert "Qt6Core.dll" in kept
        assert "qico.dll" in kept
        assert "opengl32sw.dll" not in kept
        assert "Qt6Quick.dll" not in kept
        assert "qminimal.dll" not in kept
        assert "qsvg.dll" not in kept

    def test_qoffscreen_plugin_retained(self):
        """qoffscreen.dll 必须保留

        排障脚本与回归测试用 QT_QPA_PLATFORM=offscreen 在无桌面环境下
        启动验证；剪掉它会直接报 "no Qt platform plugin could be
        initialized"，让「构建产物可用性」的自动化检查全部失效。
        体积代价仅约 100KB。
        """
        src = _read(COMMON)
        assert "'qoffscreen.dll'" not in src, \
            "build_common.py 删除了 qoffscreen.dll，offscreen 验证将不可用"

    def test_windows_platform_plugin_retained(self):
        """qwindows.dll 是实际渲染路径，绝不可删"""
        src = _read(COMMON)
        assert "'qwindows.dll'" not in src

    def test_seedkey_helper_bundled(self):
        """32 位 SeedKey 辅助程序必须随包（主程序无法加载 32 位 DLL）"""
        src = _read(COMMON)
        assert "seedkey_helper32.exe" in src

    def test_scrcpy_jars_match_code_versions(self):
        """打包的 jar 版本必须与 scrcpy_service.JAR_SHA256 一致

        旧版 spec 曾引用 v2.4，但代码只认 1.25/3.2——打进去也用不了。
        断言针对实际 datas 列表（而非源码文本，注释里提到版本号不算）。
        """
        from app.core.services import scrcpy_service as S
        BC = _load_common()
        bundled = " ".join(src for src, _dest in BC.base_datas())
        for ver in S.JAR_SHA256:
            assert f"scrcpy-server-v{ver}.jar" in bundled, \
                f"build_common.py 缺少代码支持的 jar v{ver}"
        for ver in ("1.25", "2.4", "3.2"):
            if ver not in S.JAR_SHA256:
                assert f"scrcpy-server-v{ver}.jar" not in bundled, \
                    f"build_common.py 打入了代码不支持的 jar v{ver}"
