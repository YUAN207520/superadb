"""Monkey BUG 报告（Markdown）生成。

从 MonkeyService 抽出的纯文本组装逻辑：只依赖传入的行数据、附件记录与环境
采集结果，不持有服务状态、不碰进程与线程。复现命令由调用方以回调注入
（服务侧持有 seed / throttle / 事件数）。

为什么单独成文件：报告各段落原先与服务状态机混在 2800+ 行的类里，
调整报告版式时需要在进程管理代码之间来回跳。
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

logger = logging.getLogger("超级ADB.BugReport")

# 崩溃行的字段顺序（list 形态与 dict 键一一对应）
_ROW_KEYS = ("pkg", "ts", "pid", "type", "msg", "stack")


def row_field(row, idx: int) -> str:
    """崩溃行既可能是 list（Excel 导出用）也可能是 dict"""
    if isinstance(row, dict):
        return str(row.get(_ROW_KEYS[idx], "") or "")
    try:
        return str(row[idx] or "")
    except Exception:
        return ""


def section_conclusion(L: list[str], rows: list,
                       crash_kinds: list[str], has_crash: bool) -> None:
    """「结论」段：崩溃计数按类型汇总"""
    L.append("## 结论")
    L.append("")
    if has_crash:
        L.append(f"本次压测共捕获 **{len(rows)}** 处崩溃/异常，"
                 f"按类型统计：")
        L.append("")
        for kind in crash_kinds or ["未知"]:
            n = sum(1 for r in rows
                    if (row_field(r, 3) or "未知") == kind)
            L.append(f"- **{kind}**：{n} 次")
        L.append("")
        L.append("> 请确认是否属于问题；如确认，本压缩包可作为附件"
                 "直接提交缺陷单。")
    else:
        L.append("本次测试未检测到崩溃或 ANR，日志与运行记录一并附带，"
                 "供稳定性基线归档。")
    L.append("")


def section_environment(L: list[str], device_info: dict,
                        dev: dict, display: dict,
                        battery: dict, apps: list) -> None:
    """「环境信息」段：设备/系统/分辨率/电量温度 + 被测应用版本表"""
    L.append("## 环境信息")
    L.append("")
    L.append("| 项目 | 值 |")
    L.append("| --- | --- |")
    for label, val in (
        ("设备型号", dev.get("model")),
        ("厂商", dev.get("manufacturer")),
        ("Android 版本", dev.get("android_version")),
        ("SDK", dev.get("sdk")),
        ("Build ID", dev.get("build_id")),
        ("构建类型", dev.get("build_type")),
        ("硬件平台", dev.get("hardware")),
        ("ABI", dev.get("abi")),
        ("分辨率", display.get("size")),
        ("内存", f"{device_info.get('memory_total_mb')} MB"
         if device_info.get("memory_total_mb") else None),
        ("电量", f"{battery.get('level')}%"
         if battery.get("level") is not None else None),
        ("温度", f"{battery.get('temperature_c')} ℃"
         if battery.get("temperature_c") is not None else None),
    ):
        if val:
            L.append(f"| {label} | {val} |")
    L.append("")

    if apps:
        L.append("### 被测应用版本")
        L.append("")
        L.append("| 包名 | versionName | versionCode | 最后更新 |")
        L.append("| --- | --- | --- | --- |")
        for a in apps:
            L.append(f"| {a.get('package', '')} | "
                     f"{a.get('version_name', '')} | "
                     f"{a.get('version_code', '')} | "
                     f"{a.get('last_update', '')} |")
        L.append("")


def section_steps(L: list[str], cfg: dict, apps: list, pkg_text: str,
                  build_repro_cmd) -> None:
    """「复现步骤」段：设备 + 应用版本 + 可直接复制的 monkey 命令

    build_repro_cmd(pkg) -> str 由调用方注入（服务侧持有 seed/throttle）。
    """
    L.append("## 复现步骤")
    L.append("")
    L.append("1. 连接设备，确认 `adb devices` 可识别；")
    L.append(f"2. 安装上表中的被测应用版本（包名：{pkg_text}）；")
    L.append(f"3. 执行压测命令（参数：事件数 {cfg.get('event_count')}，"
             f"throttle {cfg.get('throttle_ms')} ms，"
             f"seed {cfg.get('seed')}）：")
    L.append("")
    L.append("```bash")
    for a in (apps or [{"package": "<包名>"}]):
        L.append(build_repro_cmd(a.get("package", "<包名>")))
    L.append("```")
    L.append("")
    L.append(f"单包超时 {cfg.get('per_pkg_timeout_sec')} s，"
             f"崩溃日志窗口前后各 {cfg.get('capture_window_sec')} s。")
    L.append("")


def section_actual(L: list[str], rows: list,
                   attachments: list[dict], has_crash: bool) -> None:
    """「实际结果」+「预期结果」段：逐个崩溃现场明细"""
    L.append("## 实际结果")
    L.append("")
    if has_crash:
        L.append(f"压测过程中出现 {len(rows)} 次异常，明细如下"
                 f"（完整现场见附件）。")
        L.append("")
        for i, att in enumerate(attachments, 1):
            L.append(f"### {i}. {att.get('type', '异常')} @ "
                     f"{att.get('ts', '?')}")
            L.append("")
            L.append(f"- 现场目录：`{att.get('dir', '')}`")
            if att.get("pkg"):
                L.append(f"- 应用包名：`{att['pkg']}`")
            if att.get("pid"):
                L.append(f"- 进程 PID：{att['pid']}")
            if att.get("repro_cmd"):
                L.append(f"- 复现命令：`{att['repro_cmd']}`")
            files = att.get("files") or []
            if files:
                L.append(f"- 现场文件：{', '.join(f'`{f}`' for f in files)}")
            msg = (att.get("msg") or "").strip()
            if msg:
                L.append("")
                L.append("```")
                L.append(msg)
                L.append("```")
            L.append("")
    else:
        L.append("压测期间未捕获到 FATAL EXCEPTION / ANR / Native Crash。")
        L.append("")
    L.append("## 预期结果")
    L.append("")
    L.append("应用在 monkey 随机事件流下应保持存活，不出现崩溃、"
             "ANR 或 Uncaught Exception。")
    L.append("")


def section_attachments(L: list[str], target_dir: Path,
                        base: str, has_crash: bool,
                        device_info: dict) -> None:
    """「附件清单」段：按实际落盘内容列出，避免声称带了却没带"""
    present = set()
    try:
        present = {p.name for p in target_dir.iterdir() if p.is_file()}
    except Exception as e:
        logger.debug(f"枚举导出目录失败: {e}")

    L.append("## 附件清单")
    L.append("")
    L.append(f"- `{base}.xlsx`：崩溃汇总表（含操作序列 sheet）")
    L.append(f"- `{base}_full_log.txt`：完整原始 logcat")
    L.append(f"- `{base}_run_log.txt`：monkey 运行日志")
    if has_crash:
        L.append(f"- `{base}_incidents/`：每个崩溃的现场（截图、"
                 f"前后 N 秒日志、前序操作序列、ANR traces、dropbox）")
    if f"{base}_bugreport.txt" in present:
        L.append(f"- `{base}_bugreport.txt`：系统完整状态快照"
                 f"（进程/内存/binder/dumpsys）")
    if device_info:
        L.append(f"- `{base}_device_info.json`：本次环境采集原始数据")
    extra = sorted(n for n in present
                   if "tombstone" in n or "watchdog" in n)
    if extra:
        L.append(f"- 其他证据：{', '.join(f'`{n}`' for n in extra)}")
    L.append("")


def write_bug_report(target_dir: Path, base: str,
                     rows: list, attachments: list[dict],
                     device_info: dict, build_repro_cmd=None) -> Path | None:
    """生成可直接粘贴到缺陷系统的 Markdown 报告（zip 内人可读入口）。

    目标：用户拿到 zip 后无需再整理，打开 BUG_REPORT.md 就能看到
    标题、环境、复现步骤、实际结果与附件清单——这些正是提交缺陷
    时被要求填写的字段。

    各段落由 section_* 独立构建，本函数只负责组装顺序，
    便于单独调整某一段而不动其余。
    """
    if build_repro_cmd is None:
        def build_repro_cmd(pkg: str) -> str:
            return f"adb shell monkey -p {pkg}"
    try:
        has_crash = bool(rows)
        dev = (device_info or {}).get("device") or {}
        apps = (device_info or {}).get("apps") or []
        cfg = (device_info or {}).get("run_config") or {}
        display = (device_info or {}).get("display") or {}
        battery = (device_info or {}).get("battery") or {}

        pkgs = [a.get("package", "") for a in apps if a.get("package")]
        pkg_text = "、".join(pkgs) if pkgs else "（未记录）"

        # 标题：一眼能看出是什么问题、在哪个应用
        crash_kinds = sorted({row_field(r, 3) for r in rows
                              if row_field(r, 3)})
        if has_crash:
            lead_pkg = next((row_field(r, 0) for r in rows
                             if row_field(r, 0)), pkg_text)
            title = (f"[Monkey] {lead_pkg} 稳定性问题："
                     f"{'/'.join(crash_kinds) or '异常'}（{len(rows)} 次）")
        else:
            title = f"[Monkey] {pkg_text} 稳定性测试未发现崩溃"

        L: list[str] = []
        L.append(f"# {title}")
        L.append("")
        L.append(f"- 测试时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
        L.append(f"- 测试模式：{cfg.get('mode', 'random')}")
        L.append(f"- 被测应用：{pkg_text}")
        L.append("")

        section_conclusion(L, rows, crash_kinds, has_crash)
        section_environment(L, device_info or {}, dev,
                            display, battery, apps)
        section_steps(L, cfg, apps, pkg_text, build_repro_cmd)
        section_actual(L, rows, attachments, has_crash)
        section_attachments(L, target_dir, base,
                            has_crash, device_info)

        path = target_dir / "BUG_REPORT.md"
        path.write_text("\n".join(L), encoding="utf-8")
        logger.info(f"已生成 BUG 报告正文: {path}")
        return path
    except Exception as e:
        logger.warning(f"生成 BUG 报告失败: {e}")
        return None
