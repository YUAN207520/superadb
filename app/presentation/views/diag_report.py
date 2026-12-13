"""诊断报告的纯逻辑：CSV 安全转义、CSV 报告写出、导入跳过明细格式化。

从 2000 行级的 DiagPanel 中摘出的无状态部分，便于独立测试。
报告写出接收原始数据（用例列表 + 结果字典），不碰 Qt。

为什么单独成文件：CSV 列序与公式注入防护属于容易被误改的契约，
混在视图类里改动时很难验证；独立后可以纯数据驱动测试。
"""
from __future__ import annotations

import csv
import datetime
import os
from pathlib import Path

# Excel/WPS 把 = + - @ \t \r 开头的单元格当公式执行（CSV 公式注入，
# 典型 payload: =cmd|' /C calc' !'A1'）。报告里的用例名/备注/响应文本
# 都可能含任意内容，导出前统一加 ' 前缀强制按文本处理
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

CSV_HEADERS = ["分组", "工序", "请求", "期望", "发送模式",
               "流控帧", "项目", "结果", "响应", "备注", "导出时间"]


def csv_safe(value) -> str:
    """公式注入防护：危险前缀统一加单引号强制文本"""
    s = "" if value is None else str(value)
    if s[:1] in CSV_FORMULA_PREFIXES:
        return "'" + s
    return s


def _result_text(state, abort_prefix: str) -> str:
    """结果列：未测 / ABORT / OK / FAIL"""
    if not state:
        return "未测"
    ok, rx = state
    if rx.startswith(abort_prefix):
        return "ABORT"
    return "OK" if ok else "FAIL"


def _mode_text(case, mode_interval, mode_periodic, mode_labels: dict) -> str:
    """发送模式列：单次 / 间隔 Ns / 周期 Ns"""
    if case.send_mode == mode_interval:
        return f"间隔 {case.send_interval:g}s"
    if case.send_mode == mode_periodic:
        return f"周期 {case.periodic_period:g}s"
    return mode_labels.get(case.send_mode, case.send_mode)


def write_report_csv(path: str | Path, cases: list, results: dict, *,
                     abort_prefix: str, mode_interval, mode_periodic,
                     mode_labels: dict) -> None:
    """写诊断报告 CSV（原子替换：先写 .tmp 再 os.replace）。

    调用方负责弹窗与错误提示；本函数失败时抛异常并保证不留半个文件。
    """
    path = str(path)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(CSV_HEADERS)
            export_ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for c in cases:
                st = results.get(c.id)
                rx = st[1] if st else ""
                w.writerow([
                    csv_safe(c.group), csv_safe(c.name),
                    csv_safe(c.request), csv_safe(c.expect),
                    csv_safe(_mode_text(c, mode_interval, mode_periodic,
                                        mode_labels)),
                    csv_safe(c.flow_control),
                    csv_safe(c.project),
                    _result_text(st, abort_prefix),
                    csv_safe(rx),
                    csv_safe(c.note), export_ts,
                ])
        os.replace(tmp, path)
    finally:
        # 失败路径清掉残留临时文件（成功时 tmp 已被 replace 移走）
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


def format_skip_details(skipped: list) -> str:
    """跳过明细 → 可读文本：按原因聚合 + 前若干行逐条列出。

    只报「跳过 N 行」用户无从下手；给出 sheet/行号/原因才能改模板。
    skipped 元素为 (sheet, row, reason)。
    """
    if not skipped:
        return ""
    agg: dict = {}
    for _, _, reason in skipped:
        agg[reason] = agg.get(reason, 0) + 1
    head = "；".join(f"{r} {n} 行"
                    for r, n in sorted(agg.items(), key=lambda kv: -kv[1]))
    lines = [f"{sheet} 第 {row} 行：{reason}"
             for sheet, row, reason in skipped[:8]]
    if len(skipped) > 8:
        lines.append(f"…… 其余 {len(skipped) - 8} 行略")
    return head + "\n" + "\n".join(lines)
