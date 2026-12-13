"""`diag` 子命令：无人值守执行 UDS/诊断用例并落盘结果。

数据流：
    Excel（PTS 模板） → diag_importer 解析 → DiagTestService.run()
    → case_finished 信号逐条回调 → CLI 侧收集 → CSV 落盘

为什么在 CLI 侧收集结果而不是复用 diag_panel 的导出：
    diag_panel._on_export() 是 View 方法，依赖 QTreeWidget 的当前状态
    （哪些用例可见、哪个被选中）。CLI 没有控件，也不该导入 View。
    这里是按 service 信号重新拼一份结果表，逻辑简单且与 GUI 解耦。

退出码：0 全部通过；1 有失败用例或执行中断；2 参数/连接错误。
"""
from __future__ import annotations

import csv
import sys
import time
from pathlib import Path

from app.cli import runtime


def register(sub) -> None:
    p = sub.add_parser("diag", help="UDS/诊断用例执行（串口链路）")
    p.set_defaults(handler=_handle, needs_qt=True)
    sp = p.add_subparsers(dest="diag_command", metavar="<操作>")

    run = sp.add_parser("run", help="导入 Excel 用例并执行，结果写 CSV")
    run.add_argument("--cases", "-c", required=True,
                     help="PTS 模板 Excel 路径")
    run.add_argument("--port", required=True,
                     help="串口，例如 COM3")
    run.add_argument("--baudrate", type=int, default=115200,
                     help="波特率（默认 115200）")
    run.add_argument("--out", "-o", default=None,
                     help="结果 CSV 路径（默认自动生成）")
    run.add_argument("--protocol", choices=("uds", "mcu"), default="uds",
                     help="应用层协议（默认 uds）")
    run.add_argument("--group", default=None,
                     help="只执行该分组（默认全部）")
    run.add_argument("--limit", type=int, default=0,
                     help="最多执行多少条用例（0 表示不限，调试用）")
    run.add_argument("--dry-run", action="store_true",
                     help="只解析用例并打印，不连接串口")
    run.set_defaults(diag_op="run")

    lst = sp.add_parser("list", help="只解析 Excel 用例并列出")
    lst.add_argument("--cases", "-c", required=True, help="PTS 模板 Excel 路径")
    lst.add_argument("--group", default=None, help="只列出该分组")
    lst.set_defaults(diag_op="list")


def _handle(args) -> int:
    op = getattr(args, "diag_op", None)
    if op is None:
        print("错误：请指定 diag 操作（run / list）", file=sys.stderr)
        return 2
    if op == "list":
        return _list(args)
    if op == "run":
        return _run(args)
    print(f"错误：未知操作 {op}", file=sys.stderr)
    return 2


def _load_cases(path: str):
    from app.core.services.diag_importer import import_pts_excel_detailed
    if not Path(path).is_file():
        print(f"错误：用例文件不存在: {path}", file=sys.stderr)
        runtime.print_and_exit(2)
    result = import_pts_excel_detailed(path)
    if result.skipped:
        print(f"提示：跳过 {result.skipped_count} 行"
              f"（{result.reason_summary()}）", file=sys.stderr)
    return result.cases


def _filter(cases, group: str | None, limit: int):
    if group:
        cases = [c for c in cases if c.group == group
                 or c.group.startswith(group)]
    if limit and limit > 0:
        cases = cases[:limit]
    return cases


def _list(args) -> int:
    cases = _filter(_load_cases(args.cases), args.group, 0)
    if not cases:
        print("没有匹配的用例", file=sys.stderr)
        return 1
    print(f"{'分组':<24} {'用例名':<44} {'请求':<24} 期望")
    print("-" * 120)
    for c in cases:
        print(f"{c.group:<24} {c.name:<44} {c.request:<24} {c.expect}")
    print(f"\n共 {len(cases)} 条")
    return 0


def _run(args) -> int:
    cases = _filter(_load_cases(args.cases), args.group, args.limit)
    if not cases:
        print("错误：没有匹配的用例", file=sys.stderr)
        return 2

    if args.dry_run:
        print(f"将执行 {len(cases)} 条用例（dry-run，未连接串口）")
        for c in cases:
            print(f"  [{c.group}] {c.name}  请求={c.request}")
        return 0

    from app.core.services.serial_service import SerialConfig, SerialService

    serial = SerialService()
    if not serial.open(SerialConfig(port=args.port, baudrate=args.baudrate)):
        print(f"错误：无法打开串口 {args.port}"
              f"（被占用或不存在）", file=sys.stderr)
        return 2

    try:
        return _run_with_serial(serial, svc_args=args, cases=cases)
    finally:
        # 必须无条件关闭：上面任何一步抛异常（信号槽、CSV 写入、Ctrl+C）
        # 都不会走到正常关闭路径，串口句柄会泄漏到进程退出前
        try:
            serial.close()
        except Exception:
            pass


def _run_with_serial(serial, svc_args, cases) -> int:
    args = svc_args
    from app.core.services.diag_test_service import DiagTestService
    svc = DiagTestService(serial)
    svc.set_protocol(args.protocol)

    # 收集结果：case_finished(id, ok, rx_text)
    records: list[dict] = []
    order = {c.id: i for i, c in enumerate(cases)}
    by_id = {c.id: c for c in cases}
    errors: list[str] = []

    def on_case(case_id: str, ok: bool, rx_text: str):
        case = by_id.get(case_id)
        records.append({
            "序号": order.get(case_id, 0) + 1,
            "分组": case.group if case else "",
            "用例名": case.name if case else case_id,
            "请求": case.request if case else "",
            "期望": case.expect if case else "",
            "结果": "通过" if ok else "失败",
            "响应": (rx_text or "").replace("\n", " "),
        })
        mark = "OK  " if ok else "FAIL"
        print(f"[{len(records):>3}/{len(cases)}] {mark} {case_id}",
              file=sys.stderr)

    svc.case_finished.connect(on_case)

    print(f"串口 {args.port} @ {args.baudrate}，协议 {args.protocol}，"
          f"共 {len(cases)} 条用例", file=sys.stderr)

    # 每条用例 timeout 默认 2s，留 3 倍余量 + 30s 固定开销
    per_case = max((c.timeout for c in cases), default=2.0)
    deadline = per_case * len(cases) * 3 + 30

    # 在 run() 之前挂好接收器：与 monkey 同理，服务可能在工作线程里
    # 快速 emit error/stopped，晚于 connect 会永久丢失（实测）。
    buf = runtime.SignalBuffer()
    buf.collect(svc.error, svc.finished, svc.stopped)

    svc.run(cases)
    result = buf.wait(timeout=deadline)
    buf.release()

    if result.timed_out:
        print("错误：执行超时，主动停止", file=sys.stderr)
        svc.stop()
        return 1
    if result.payload is not None and isinstance(result.payload, str):
        # error 信号的 payload 是消息文本（finished/stopped 无参数 → True）
        errors.append(result.payload)
    if errors:
        print(f"错误：{errors[0]}", file=sys.stderr)
        if not records:
            return 1

    out_path = Path(args.out) if args.out else _default_out(args.cases)
    _write_csv(out_path, records)

    passed = sum(1 for r in records if r["结果"] == "通过")
    failed = len(records) - passed
    print(f"完成：{len(records)} 条，通过 {passed}，失败 {failed}")
    print(f"结果已写入: {out_path}")
    return 0 if failed == 0 and len(records) == len(cases) else 1


def _default_out(cases_path: str) -> Path:
    src = Path(cases_path)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    return src.with_name(f"{src.stem}_result_{stamp}.csv")


def _write_csv(path: Path, records: list[dict]) -> None:
    """写 CSV，带 UTF-8 BOM 使 Excel 直接打开不乱码。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = ["序号", "分组", "用例名", "请求", "期望", "结果", "响应"]
    # newline="" 是 csv 模块在 Windows 下的必需写法，否则每行多一个空行
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows(records)


__all__ = ["register"]
