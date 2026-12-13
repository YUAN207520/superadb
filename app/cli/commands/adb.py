"""`adb` 子命令：同步执行 ADB 操作，结果直接输出到 stdout。

为什么用 AdbService 而不是直接 subprocess 调 adb.exe：
- 复用它的 adb 路径解析（便携目录 / PATH / 配置项）、超时配置、
  以及 EDR 拦截时的 cmd.exe 降级逻辑
- 保持失败模式与 GUI 一致，现场排查时看到的行为相同

退出码约定：0 成功；1 ADB 返回非 0；2 前置检查失败（无设备/路径无效）。
"""
from __future__ import annotations

import sys

from app.cli import runtime


def register(sub) -> None:
    p = sub.add_parser("adb", help="执行 ADB 指令（同步，直接输出）")
    p.set_defaults(handler=_handle, needs_qt=False)
    sp = p.add_subparsers(dest="adb_command", metavar="<操作>")

    d = sp.add_parser("devices", help="列出在线设备")
    d.set_defaults(adb_op="devices")

    s = sp.add_parser("shell", help="执行 adb shell 指令",
                      description=("参数按 shell 规则切分；含空格时请整体加引号。"
                                   "--device/--timeout 须写在指令之前，"
                                   "指令中的同名文本会被当作设备端参数。"))
    s.add_argument("--device", "-s", default=None, help="目标设备序列号")
    s.add_argument("--timeout", type=int, default=None,
                   help="超时秒数（默认取配置项）")
    # 用 nargs="*" 而不是 REMAINDER：REMAINDER 会把后面的 --device 也当成
    # 指令的一部分吞掉，导致 CLI 选项失效（实测）。nargs="*" 让 argparse
    # 继续识别已知选项，未识别的文本按位置参数收集。
    s.add_argument("command", nargs="*",
                   help="要执行的指令，例如 \"pm list packages\"")
    s.set_defaults(adb_op="shell")

    pu = sp.add_parser("push", help="推送本地文件到设备")
    pu.add_argument("local", help="本地路径")
    pu.add_argument("remote", help="设备目标路径")
    pu.add_argument("--device", "-s", default=None)
    pu.set_defaults(adb_op="push")

    pl = sp.add_parser("pull", help="从设备拉取文件")
    pl.add_argument("remote", help="设备源路径")
    pl.add_argument("local", help="本地目标路径")
    pl.add_argument("--device", "-s", default=None)
    pl.set_defaults(adb_op="pull")


def _handle(args) -> int:
    op = getattr(args, "adb_op", None)
    if op is None:
        print("错误：请指定 adb 操作（devices / shell / push / pull）",
              file=sys.stderr)
        return 2

    _config, adb = runtime.make_services()

    if op == "devices":
        return _devices(adb)
    if op == "shell":
        return _shell(adb, args)
    if op in ("push", "pull"):
        return _transfer(adb, args, op)
    print(f"错误：未知操作 {op}", file=sys.stderr)
    return 2


def _devices(adb) -> int:
    if not adb.is_available():
        print("错误：未找到可用的 adb 可执行文件（检查设置里的 ADB 路径）",
              file=sys.stderr)
        return 2
    devices = adb.get_devices()
    if not devices:
        print("未检测到在线设备")
        return 0
    print("List of devices attached")
    for d in devices:
        print(d)
    return 0


def _shell(adb, args) -> int:
    raw = args.command
    if isinstance(raw, list):
        command = " ".join(raw).strip()
    else:
        command = (raw or "").strip()
    if not command:
        print("错误：shell 需要一条指令", file=sys.stderr)
        return 2

    device = runtime.resolve_device(adb, args.device)
    # run_command 接收的是完整 adb 指令文本（内部会剥离自带的前缀 adb），
    # 不是仅 shell 后的部分——必须显式带 "shell"。
    result = adb.run_command(f"shell {command}", device=device,
                             timeout=args.timeout)
    _emit(result)
    return 0 if result.returncode == 0 else 1


def _transfer(adb, args, op: str) -> int:
    device = runtime.resolve_device(adb, args.device)
    # 同样传完整 adb 指令：push <local> <remote>
    if op == "push":
        cmd = f"push {_q(args.local)} {_q(args.remote)}"
    else:
        cmd = f"pull {_q(args.remote)} {_q(args.local)}"
    result = adb.run_command(cmd, device=device)
    _emit(result)
    return 0 if result.returncode == 0 else 1


def _emit(result) -> None:
    """stdout 走 stdout，stderr 走 stderr，保持管道语义干净。"""
    if result.stdout:
        sys.stdout.write(result.stdout)
        if not result.stdout.endswith("\n"):
            sys.stdout.write("\n")
    if result.stderr:
        sys.stderr.write(result.stderr)
        if not result.stderr.endswith("\n"):
            sys.stderr.write("\n")


def _q(path: str) -> str:
    """给可能含空格的路径加引号（AdbService 的 parse_command_text 会去引号）。

    含双引号时无条件拒绝：该路径无法在不破坏引号配对的前提下拼进
    command_text，与其拼出一个会被拆错参数的字符串，不如直接报错。
    """
    if '"' in path:
        raise SystemExit(f"错误：路径含双引号，无法作为命令行参数: {path!r}")
    if " " in path or "\t" in path:
        return f'"{path}"'
    return path


__all__ = ["register"]
