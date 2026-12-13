"""本地质量门禁：一条命令跑完静态检查 + 测试 + 二进制清单校验。

为什么需要它：项目没有 CI remote（纯本地开发），804 项测试和 ruff 全靠
人记得手动跑，回归靠记忆维持。这个脚本把「提交前该跑什么」固化为一条
命令，也让未来接 GitHub Actions 时两边跑的是同一套逻辑。

用法：
    python scripts/ci.py              # 全量：ruff + pytest + 二进制清单
    python scripts/ci.py --fast       # 快速：ruff + 清单（跳过耗时测试）
    python scripts/ci.py --check-binaries   # 只校验二进制清单
    python scripts/ci.py --lint-only   # 只跑 ruff

退出码：0 全绿；1 有失败项。任何步骤失败立即停止（fail-fast），
避免在已经挂掉的状态上浪费几分钟跑剩余步骤。

设计约束：
- 纯标准库，不引入新的开发依赖（不装 tox/nox）。
- 子进程直接用 sys.executable，保证跑的是当前解释器（避免 PATH 里
  另一个 Python 版本导致「我这里能过」）。
- 输出用中文，与项目其余部分一致。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

PROJ = Path(__file__).resolve().parent.parent

# 二进制清单校验：列在清单里 required=true 的条目必须存在且哈希匹配。
# 单独实现而不是只靠 pytest（tests/test_vendor_manifest.py）：
# 清单校验是「替换任何二进制后立刻要跑」的高频操作，单独一条命令比
# 起 pytest 快得多。
MANIFEST = PROJ / "vendor-manifest.json"


class Step:
    def __init__(self, name: str):
        self.name = name

    def __enter__(self):
        self._t0 = time.monotonic()
        print(f"\n=== {self.name} ===", flush=True)
        return self

    def __exit__(self, exc_type, exc, tb):
        dt = time.monotonic() - self._t0
        status = "通过" if exc_type is None else "失败"
        print(f"--- {self.name}: {status} ({dt:.1f}s) ---", flush=True)
        return False  # 不吞异常：失败继续向上传播，run() 里统一处理


def _run(cmd: list[str], *, check: bool = True,
         cwd: Path | None = None) -> subprocess.CompletedProcess:
    """跑子进程并按需断言返回码。

    encoding/errors 显式指定：Windows 控制台默认 GBK，而 pytest/ruff
    输出里可能混有非 GBK 字符（如测试名里的全角符号），用默认编码会
    UnicodeDecodeError 把「测试失败」伪装成「脚本崩溃」。
    """
    return subprocess.run(
        cmd, cwd=str(cwd or PROJ), check=check,
        encoding="utf-8", errors="replace",
    )


def step_lint() -> None:
    with Step("ruff 静态检查"):
        # --no-cache：Windows 上 .ruff_cache 偶发被其他进程占用导致
        # 「Failed to create temporary file」，关掉缓存让门禁稳定可复现
        _run([sys.executable, "-m", "ruff", "check",
              "--no-cache", "app", "tests", "scripts"])


def step_tests(fast: bool) -> None:
    name = "pytest（快速子集）" if fast else "pytest（全量）"
    with Step(name):
        args = [sys.executable, "-m", "pytest", "tests"]
        if fast:
            # 耗时集中在内存写入的压缩包生成与投屏协议的集成路径，
            # 快速模式跳掉它们，保留其余全部
            args += [
                "--deselect",
                "tests/test_memory_write_service.py",
                "--deselect",
                "tests/test_scrcpy_integration.py",
            ]
        else:
            args += ["-q"]
        _run(args)


def step_manifest() -> None:
    with Step("二进制供应商清单"):
        rc = _check_manifest()
        if rc != 0:
            raise SystemExit(rc)


def _check_manifest() -> int:
    """校验 vendor-manifest.json：结构 + 必需项存在性 + 哈希。

    与 tests/test_vendor_manifest.py 思路一致，但这里是独立实现以便
    「只校验清单」时不起 pytest。两边不一致的风险由 pytest 用例里
    test_jar_hashes_match_runtime_constants 兜底（它会比对运行时常量）。
    """
    import hashlib
    import json

    if not MANIFEST.is_file():
        print(f"[X] 清单不存在: {MANIFEST}")
        return 1
    try:
        data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        print(f"[X] 清单不是合法 JSON: {e}")
        return 1

    entries = data.get("binaries") or []
    problems: list[str] = []
    checked = 0
    skipped = 0
    for entry in entries:
        path = entry.get("path", "?")
        required = entry.get("required", False)
        expected = entry.get("sha256", "")
        p = PROJ / path
        if not p.is_file():
            if required:
                problems.append(f"[X] 必需文件缺失: {path}")
            else:
                skipped += 1
                print(f"[-] 跳过可选文件（本机未放置）: {path}")
            continue
        if not expected:
            if required:
                problems.append(f"[X] 必需文件未登记哈希: {path}")
            else:
                skipped += 1
            continue
        actual = hashlib.sha256(p.read_bytes()).hexdigest()
        expected_size = entry.get("size", 0)
        if expected_size and p.stat().st_size != expected_size:
            problems.append(
                f"[X] 大小不符: {path} 期望 {expected_size} 实际 {p.stat().st_size}")
        if actual != expected:
            problems.append(
                f"[X] 哈希不符: {path}\n"
                f"    清单 {expected}\n"
                f"    实际 {actual}")
            continue
        checked += 1
        print(f"[OK] {path}")

    print(f"\n校验 {checked} 项通过，{skipped} 项可选跳过，{len(problems)} 项失败")
    if problems:
        print("\n".join(problems))
        print("\n提示：若是有意升级二进制，请更新 vendor-manifest.json 的 "
              "sha256 / size / version / obtained_at。\n"
              "若替换的是 scrcpy-server jar，还必须同步 "
              "app/core/services/scrcpy_service.py 的 JAR_SHA256。")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="超级ADB 本地质量门禁",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--fast", action="store_true",
                    help="跳过耗时测试文件（内存写入的压缩包生成、投屏集成）")
    ap.add_argument("--lint-only", action="store_true", help="只跑 ruff")
    ap.add_argument("--check-binaries", action="store_true",
                    help="只校验二进制清单")
    args = ap.parse_args(argv)

    # Windows 控制台默认 GBK，本脚本输出含中文。若 stdout 被重定向到
    # 管道且编码不匹配会乱码/抛 UnicodeEncodeError；显式改用 utf-8
    # 并设置 errors=replace，保证「测试失败」不会伪装成「脚本崩溃」。
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass  # 非标准流（如被 pytest 捕获）时忽略

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

    try:
        if args.check_binaries:
            step_manifest()
        elif args.lint_only:
            step_lint()
        else:
            step_lint()
            step_manifest()
            step_tests(args.fast)
    except subprocess.CalledProcessError as e:
        print(f"\n[X] 命令失败（返回码 {e.returncode}）: {' '.join(e.cmd)}")
        return 1
    except SystemExit as e:
        return int(e.code or 1)

    print("\n=== 全部门禁通过 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
