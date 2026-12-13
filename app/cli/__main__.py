"""CLI 入口：python -m app.cli <子命令>

设计取舍说明：
- 只有 main() 里才创建 QCoreApplication（不是 QApplication），且只在需要
  事件循环的子命令才创建（adb 是同步调用，不需要事件循环，但创建了也无害）。
- 每个子命令返回 int 退出码，0 成功、非 0 失败，便于串进 CI 或批处理脚本。
- 子命令实现放在 commands/ 下，各自独立，互不依赖。
"""
from __future__ import annotations

import argparse
import sys


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m app.cli",
        description="超级ADB 命令行模式：无人值守执行 ADB 指令、Monkey 测试、UDS 诊断",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例：\n"
            "  python -m app.cli adb devices\n"
            "  python -m app.cli adb shell \"pm list packages\" --device ABC123\n"
            "  python -m app.cli monkey run --packages com.x --duration 480\n"
            "  python -m app.cli diag run --cases cases.xlsx --out result.csv\n"
        ),
    )
    parser.add_argument("--verbose", "-v", action="store_true",
                        help="输出 INFO 级日志到 stderr")
    # dest 不能叫 "command"：adb shell 子命令有个同名位置参数，
    # argparse 会把顶层子命令名覆盖成空列表，导致 handler 判定失效（实测）。
    sub = parser.add_subparsers(dest="command_name", metavar="<子命令>")

    # ---- adb ----
    from app.cli.commands import adb as adb_cmd
    adb_cmd.register(sub)

    # ---- monkey ----
    from app.cli.commands import monkey as monkey_cmd
    monkey_cmd.register(sub)

    # ---- diag ----
    from app.cli.commands import diag as diag_cmd
    diag_cmd.register(sub)

    return parser


def _make_output_encoding_safe() -> None:
    """让 stdout/stderr 遇到无法编码的字符时替换而不是崩溃。

    CLI 会把用户输入原样回显（文件路径、设备序列号、shell 输出），这些
    内容可能含 GBK 无法表示的字符（emoji、日韩文、设备端乱码）。Windows
    控制台默认 cp936，直接 print 会抛 UnicodeEncodeError 并打出 traceback，
    把一条简单的错误提示变成崩溃。errors="replace" 只丢掉那个字符，
    远比整个命令失败可接受。
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(errors="replace")
        except Exception:
            # 流已被替换/重定向为不支持 reconfigure 的对象：忽略即可，
            # 后续输出最多还是原来的行为
            pass


def main(argv: list[str] | None = None) -> int:
    _make_output_encoding_safe()
    parser = build_parser()
    args = parser.parse_args(argv)

    if not getattr(args, "command_name", None):
        parser.print_help()
        return 0

    from app.cli.runtime import QtRuntime, setup_logging

    setup_logging(verbose=args.verbose)

    # 需要事件循环的子系统在这里统一拉起。adb 子命令本身同步执行，
    # 但它可能间接触发需要 Qt 的环境（配置服务），统一创建最省心。
    needs_qt = getattr(args, "needs_qt", False)
    runtime = None
    if needs_qt:
        runtime = QtRuntime()
        runtime.start()

    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 2

    try:
        return int(handler(args) or 0)
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130
    except BrokenPipeError:
        return 0


if __name__ == "__main__":
    sys.exit(main())
