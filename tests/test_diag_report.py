"""diag_report 纯逻辑测试：CSV 公式注入防护、报告落盘、跳过明细格式化"""
import csv
from pathlib import Path

from app.core.models.diag_case import DiagCase
from app.presentation.views import diag_report

MODE_ONCE = "once"
MODE_INTERVAL = "interval"
MODE_PERIODIC = "periodic"
ABORT_PREFIX = "[ABORT]"


def _write(tmp_path: Path, cases, results, **kw) -> Path:
    out = tmp_path / "report.csv"
    diag_report.write_report_csv(
        out, cases, results, abort_prefix=ABORT_PREFIX,
        mode_interval=MODE_INTERVAL, mode_periodic=MODE_PERIODIC,
        mode_labels={MODE_ONCE: "单次", MODE_INTERVAL: "间隔",
                     MODE_PERIODIC: "周期"}, **kw)
    return out


def test_csv_safe_prefixes():
    for s in ("=1+1", "+A1", "-cmd", "@SUM(A1)", "\tfoo", "\rfoo"):
        assert diag_report.csv_safe(s).startswith("'")
    assert diag_report.csv_safe("正常文本") == "正常文本"
    assert diag_report.csv_safe(None) == ""


def test_write_report_csv_headers_and_result_states(tmp_path):
    cases = [
        DiagCase(id="a", group="组", name="未测", request="10 01"),
        DiagCase(id="b", group="组", name="通过", request="10 02"),
        DiagCase(id="c", group="组", name="失败", request="10 03"),
        DiagCase(id="d", group="组", name="中止", request="10 04"),
    ]
    results = {
        "b": (True, "50 02"),
        "c": (False, "7F 10 22"),
        "d": (False, f"{ABORT_PREFIX} 用户停止"),
    }
    out = _write(tmp_path, cases, results)
    rows = list(csv.reader(out.open(encoding="utf-8-sig")))
    assert rows[0] == diag_report.CSV_HEADERS
    assert [r[7] for r in rows[1:]] == ["未测", "OK", "FAIL", "ABORT"]
    assert rows[2][8] == "50 02"


def test_write_report_csv_escapes_dangerous_cells(tmp_path):
    case = DiagCase(id="x", group="=cmd|' /C calc'!A0", name="正常",
                    request="10 01", note="@evil")
    out = _write(tmp_path, [case], {})
    rows = list(csv.reader(out.open(encoding="utf-8-sig")))
    assert rows[1][0].startswith("'=")
    assert rows[1][9].startswith("'@")


def test_write_report_csv_mode_text(tmp_path):
    cases = [
        DiagCase(id="a", group="g", name="n1", request="10 01",
                 send_mode=MODE_INTERVAL, send_interval=0.5),
        DiagCase(id="b", group="g", name="n2", request="10 02",
                 send_mode=MODE_PERIODIC, periodic_period=2),
        DiagCase(id="c", group="g", name="n3", request="10 03",
                 send_mode=MODE_ONCE),
    ]
    out = _write(tmp_path, cases, {})
    rows = list(csv.reader(out.open(encoding="utf-8-sig")))
    assert [r[4] for r in rows[1:]] == ["间隔 0.5s", "周期 2s", "单次"]


def test_write_report_csv_leaves_no_tmp(tmp_path):
    out = _write(tmp_path, [DiagCase(id="a", group="g", name="n",
                                     request="10 01")], {})
    assert out.exists()
    assert not (tmp_path / "report.csv.tmp").exists()


def test_write_report_csv_failure_removes_tmp(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")

    monkeypatch.setattr(diag_report.os, "replace", boom)
    try:
        _write(tmp_path, [DiagCase(id="a", group="g", name="n",
                                   request="10 01")], {})
    except OSError:
        pass
    assert not (tmp_path / "report.csv.tmp").exists()


def test_format_skip_details_aggregates_and_truncates():
    skipped = [("Sheet1", i, "请求为空") for i in range(1, 11)]
    skipped += [("Sheet2", 3, "协议无法识别")]
    text = diag_report.format_skip_details(skipped)
    assert text.startswith("请求为空 10 行；协议无法识别 1 行")
    assert "Sheet1 第 1 行：请求为空" in text
    assert "其余 3 行略" in text


def test_format_skip_details_empty():
    assert diag_report.format_skip_details([]) == ""
