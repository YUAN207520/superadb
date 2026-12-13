"""`monkey` 子命令：无人值守执行 Monkey 稳定性测试。

与 GUI 的差别只有一个：GUI 在 finished 后自己去看导出的报告，
CLI 需要等 exported 信号拿到报告路径再退出。

时序要点（实测确认）：
    MonkeyService._finish() 先同步 emit finished，把真正的收尾（kill 进程、
    抓崩溃日志、导出报告）丢给后台线程 MonkeyFinish，完成后再 emit
    exported。所以 CLI 必须等 exported 而不是 finished——等 finished 会在
    报告还没写出来时就退出。

退出码：0 正常完成；1 执行失败或超时；2 参数/前置检查错误。
"""
from __future__ import annotations

import sys

from app.cli import runtime


def register(sub) -> None:
    p = sub.add_parser("monkey", help="Monkey 稳定性测试（无人值守）")
    p.set_defaults(handler=_handle, needs_qt=True)
    sp = p.add_subparsers(dest="monkey_command", metavar="<操作>")

    lst = sp.add_parser("packages", help="列出设备上可进行 Monkey 的应用")
    lst.add_argument("--device", "-s", default=None, help="目标设备序列号")
    lst.set_defaults(monkey_op="packages")

    run = sp.add_parser("run", help="执行 Monkey 测试并自动导出报告")
    run.add_argument("--packages", "-p", required=True,
                     help="应用包名，逗号分隔（可用 all 表示全部第三方应用）")
    run.add_argument("--events", "-e", type=int, default=None,
                     help="每个包的事件数（默认取配置项）")
    run.add_argument("--duration", "-d", type=int, default=None,
                     help="总时长（分钟，默认取配置项）")
    run.add_argument("--throttle", type=int, default=None,
                     help="事件间隔毫秒（默认取配置项）")
    run.add_argument("--seed", type=int, default=None,
                     help="随机种子（默认取配置项）")
    run.add_argument("--output", "-o", default=None,
                     help="报告导出目录（默认取配置项）")
    run.add_argument("--device", "-s", default=None, help="目标设备序列号")
    run.add_argument("--timeout", type=int, default=0,
                     help="额外的总超时秒数，0 表示按时长自动计算（推荐 0）")
    run.set_defaults(monkey_op="run")


def _handle(args) -> int:
    op = getattr(args, "monkey_op", None)
    if op is None:
        print("错误：请指定 monkey 操作（packages / run）", file=sys.stderr)
        return 2
    if op == "packages":
        return _packages(args)
    if op == "run":
        return _run(args)
    print(f"错误：未知操作 {op}", file=sys.stderr)
    return 2


def _packages(args) -> int:
    config, adb = runtime.make_services()
    from app.core.services.monkey_service import MonkeyService

    svc = MonkeyService(adb, config)
    # fetch_packages() 不接受 device 参数：它走 ensure_ready() 的默认设备。
    # 因此这里先校验设备，多设备时必须由用户用 -s 指定，避免打错机器。
    runtime.resolve_device(adb, args.device)
    pkgs = svc.fetch_packages()
    if not pkgs:
        print("未获取到任何应用（设备未连接或 pm 输出为空）", file=sys.stderr)
        return 1
    for pkg, kind in pkgs:
        print(f"{pkg}\t{kind}")
    return 0


def _run(args) -> int:
    config, adb = runtime.make_services()
    from app.core.services.monkey_service import MonkeyService

    svc = MonkeyService(adb, config)
    device = runtime.resolve_device(adb, args.device)

    packages = _resolve_packages(svc, args.packages)
    if not packages:
        print("错误：没有可测试的应用", file=sys.stderr)
        return 2

    event_count = args.events if args.events is not None \
        else config.get_monkey_events()
    duration = args.duration if args.duration is not None \
        else config.get_monkey_duration()
    export_dir = args.output or svc.get_default_export_dir()

    print(f"目标设备 : {device}", file=sys.stderr)
    print(f"应用数量 : {len(packages)}（{', '.join(packages[:5])}"
          f"{' ...' if len(packages) > 5 else ''}）", file=sys.stderr)
    print(f"事件数   : {event_count} / 包", file=sys.stderr)
    print(f"总时长   : {duration} 分钟", file=sys.stderr)
    print(f"报告目录 : {export_dir}", file=sys.stderr)
    print("开始执行...", file=sys.stderr)

    # 必须在 start() 之前挂接收器：start() 会立刻拉起后台线程做校验，
    # 设备离线时该线程可能几毫秒内就 emit failed，晚于 connect 会导致
    # 信号永久丢失（Qt 排队信号按 emit 时刻的接收者集合投递，实测确认），
    # CLI 就会空等满超时并丢掉真实错误信息。
    # 等 exported 而非 finished：finished 先于报告写完发出。
    buf = runtime.SignalBuffer()
    buf.collect(svc.failed, svc.exported)

    started = svc.start(
        packages,
        event_count=event_count,
        duration_minutes=duration,
        export_dir=export_dir,
        device=device,
    )
    if not started:
        msg = buf.first() or "启动失败"
        buf.release()
        print(f"错误：{msg}", file=sys.stderr)
        return 2

    # 超时：默认给「时长 + 20 分钟」余量（收尾要抓 tombstone/bugreport）
    timeout = args.timeout if args.timeout > 0 else duration * 60 + 1200
    result = buf.wait(timeout=timeout)
    buf.release()

    if result.timed_out:
        print(f"错误：等待超时（{timeout}s），主动停止", file=sys.stderr)
        svc.stop()
        return 1
    # 失败信号的内容即错误信息（exported 的 payload 是路径）
    if not result.completed or result.payload is None:
        print("错误：等待结束但未收到结果", file=sys.stderr)
        return 1

    path = result.payload
    if path:
        print(f"报告已导出: {path}")
        return 0
    # payload 为空：failed 已给出消息，或导出流程失败
    msg = buf.first()
    if msg:
        print(f"错误：{msg}", file=sys.stderr)
        return 1
    print("测试完成，但报告导出失败（未返回任何文件路径）",
          file=sys.stderr)
    return 1


def _resolve_packages(svc, spec: str) -> list[str]:
    """解析 --packages：all 表示全部第三方应用，否则是逗号分隔的包名。"""
    if spec.strip().lower() != "all":
        return [p.strip() for p in spec.split(",") if p.strip()]

    pkgs = svc.fetch_packages()
    if not pkgs:
        return []
    # 只选第三方应用，避免 monkey 打进系统应用导致设备异常
    third_party = [p for p, kind in pkgs if kind != "system"]
    return third_party or [p for p, _ in pkgs]


__all__ = ["register"]
