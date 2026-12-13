"""版本号与变更日志一致性检查

版本号在两处声明（app/__init__.py 与 pyproject.toml），手工同步极易漂移：
打包出的 wheel 版本与「关于」页显示的版本不一致，用户报障时无法定位。
本测试把这种漂移变成红灯。
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _app_version() -> str:
    src = (ROOT / "app" / "__init__.py").read_text(encoding="utf-8")
    m = re.search(r'^__version__\s*=\s*"([^"]+)"', src, re.MULTILINE)
    assert m, "app/__init__.py 中找不到 __version__"
    return m.group(1)


def _pyproject_version() -> str:
    src = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    # 只取 [project] 表里的 version，避免匹配到 [tool.*] 下的其他 version 键
    project = src.split("[project]", 1)[1]
    m = re.search(r'^version\s*=\s*"([^"]+)"', project, re.MULTILINE)
    assert m, "pyproject.toml [project] 中找不到 version"
    return m.group(1)


def test_versions_match():
    """两处版本号必须完全一致"""
    app_v = _app_version()
    proj_v = _pyproject_version()
    assert app_v == proj_v, (
        f"版本号不一致：app/__init__.py={app_v}，"
        f"pyproject.toml={proj_v}。请同步修改后再提交。")


def test_version_is_semver():
    """版本号必须是 X.Y.Z 形式（打包工具与「关于」页都依赖此格式）"""
    v = _app_version()
    assert re.fullmatch(r"\d+\.\d+\.\d+", v), f"版本号 {v!r} 不是 X.Y.Z 形式"


def test_changelog_mentions_current_version():
    """CHANGELOG.md 必须记录当前版本，否则发版时容易漏写变更说明"""
    changelog = ROOT / "CHANGELOG.md"
    assert changelog.exists(), "缺少 CHANGELOG.md"
    text = changelog.read_text(encoding="utf-8")
    v = _app_version()
    assert v in text, f"CHANGELOG.md 中未记录当前版本 {v}"
