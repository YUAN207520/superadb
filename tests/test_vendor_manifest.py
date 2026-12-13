"""二进制供应商清单（vendor-manifest.json）一致性测试。

清单作用：车机 Android 版本升级后，对照它判断哪个随程序分发的第三方
二进制可能过期（adb 协议漂移是最典型的坑）。这里做两件事：

1. 清单自身完整性：JSON 可解析、必填字段齐全、sha256 格式合法、
   path 不重复、schema_version 已知。
2. 与磁盘实际文件的一致性：required=true 的条目必须存在且哈希匹配；
   可选条目（如 _mpvdev/libmpv-2.dll 本机可能没有）缺失时只跳过。

之所以把哈希也纳入测试：这些二进制都不是 pip 安装的，一旦被悄悄
替换（供应链风险 / 误覆盖），runtime 只会在很晚才报错。放在测试里
等于每次跑门禁都校验一次。
"""
import hashlib
import json
from pathlib import Path

import pytest

PROJ = Path(__file__).resolve().parent.parent
MANIFEST = PROJ / "vendor-manifest.json"

REQUIRED_FIELDS = {
    "path", "role", "version", "version_source",
    "source", "obtained_at", "size", "sha256", "required",
}


def _load():
    if not MANIFEST.is_file():
        pytest.fail(f"供应商清单缺失: {MANIFEST}")
    with MANIFEST.open(encoding="utf-8") as f:
        return json.load(f)


def test_manifest_parses_and_schema():
    data = _load()
    assert data.get("schema_version") == 1, "未知的 schema_version"
    bins = data.get("binaries")
    assert isinstance(bins, list) and bins, "binaries 必须是非空列表"
    for entry in bins:
        missing = REQUIRED_FIELDS - entry.keys()
        assert not missing, f"{entry.get('path', '?')} 缺字段: {missing}"
        assert isinstance(entry["required"], bool)


def test_manifest_paths_unique():
    bins = _load()["binaries"]
    paths = [b["path"] for b in bins]
    dup = {p for p in paths if paths.count(p) > 1}
    assert not dup, f"清单中路径重复: {dup}"


def test_manifest_sha256_format():
    for entry in _load()["binaries"]:
        h = entry["sha256"]
        if h == "":
            # 空串表示「本机缺失该可选文件」，只允许出现在可选条目上
            assert not entry["required"], \
                f"{entry['path']} 是必需项却允许空哈希"
            continue
        assert isinstance(h, str) and len(h) == 64, \
            f"{entry['path']} 的 sha256 长度不是 64: {h!r}"
        assert all(c in "0123456789abcdef" for c in h), \
            f"{entry['path']} 的 sha256 含非十六进制字符: {h!r}"


def test_required_binaries_present_with_matching_hash():
    """必需二进制：必须存在且哈希匹配。这是清单的核心价值。"""
    problems = []
    for entry in _load()["binaries"]:
        if not entry["required"]:
            continue
        p = PROJ / entry["path"]
        if not p.is_file():
            problems.append(f"缺失: {entry['path']}")
            continue
        actual_size = p.stat().st_size
        if entry["size"] and actual_size != entry["size"]:
            problems.append(
                f"大小不符: {entry['path']} 期望 {entry['size']} 实际 {actual_size}")
        actual = hashlib.sha256(p.read_bytes()).hexdigest()
        if actual != entry["sha256"]:
            problems.append(
                f"哈希不符: {entry['path']}\n  清单 {entry['sha256']}\n"
                f"  实际 {actual}")
    assert not problems, "二进制清单校验失败:\n" + "\n".join(problems)


def test_jar_hashes_match_runtime_constants():
    """vendor jar 的清单哈希必须与 scrcpy_service.JAR_SHA256 一致。

    运行时校验用的是代码常量，清单是另一份独立记录；两处不一致说明
    有人改了 jar 却漏改其中一边——直接不启动比带着错误基准运行更安全。
    """
    from app.core.services.scrcpy_service import JAR_SHA256

    manifest = {
        b["version"]: b["sha256"]
        for b in _load()["binaries"]
        if b["path"].startswith("vendor/scrcpy-server-")
    }
    assert manifest, "清单中没有 scrcpy-server 条目"
    for version, expected in JAR_SHA256.items():
        assert version in manifest, f"清单缺 scrcpy-server v{version} 条目"
        assert manifest[version] == expected, (
            f"scrcpy-server v{version} 哈希不一致:\n"
            f"  清单     {manifest[version]}\n"
            f"  运行时   {expected}")


def test_optional_binaries_if_present_match_hash():
    """可选二进制（zlgcan / libmpv）：存在就必须与清单一致，缺失则跳过。"""
    problems = []
    checked = 0
    for entry in _load()["binaries"]:
        if entry["required"]:
            continue
        p = PROJ / entry["path"]
        if not p.is_file() or entry["sha256"] == "":
            continue
        checked += 1
        actual = hashlib.sha256(p.read_bytes()).hexdigest()
        if actual != entry["sha256"]:
            problems.append(
                f"可选文件哈希不符: {entry['path']}"
                f"（若是有意升级请更新清单）")
    if checked == 0:
        pytest.skip("本机未放置任何可选二进制，跳过一致性校验")
    assert not problems, "\n".join(problems)
