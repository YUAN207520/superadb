"""验证 _write_xlsx 的列宽 / 冻结首行注入真正生效（回归 write_only 不落盘缺陷）"""
import zipfile

from openpyxl import load_workbook

from app.core.services.monkey_service import MonkeyService

ROW = ["com.example.app", "08-19 10:00:00.123", "1234", "Java",
       "NullPointerException", "at a.b.C.d(C.java:42)\n\tat e.F.g(F.java:7)"]


def _write(tmp_path, n=3):
    path = tmp_path / "report.xlsx"
    rows = [ROW] * n
    assert MonkeyService._write_xlsx(path, rows) is True
    return path


def test_column_widths_actually_persist(tmp_path):
    """列宽必须真正写进文件（write_only 直接赋值不生效，需注入 XML）"""
    path = _write(tmp_path)
    wb = load_workbook(str(path))
    try:
        ws = wb.active
        widths = {c: ws.column_dimensions[MonkeyService._col_letter(i)].width
                  for i, c in enumerate("ABCDEFG", 1)}
        print(f"\n[widths] {widths}")
        assert widths["A"] == 6, f"A 列宽应为 6，实际 {widths['A']}"
        assert widths["B"] == 30, f"B 列宽应为 30，实际 {widths['B']}"
        assert widths["F"] == 60, f"F 列宽应为 60，实际 {widths['F']}"
        assert widths["G"] == 100, f"G 列宽应为 100，实际 {widths['G']}"
    finally:
        wb.close()


def test_freeze_panes_actually_persist(tmp_path):
    """冻结首行必须真正生效"""
    path = _write(tmp_path)
    wb = load_workbook(str(path))
    try:
        ws = wb.active
        print(f"\n[freeze] {ws.freeze_panes}")
        assert ws.freeze_panes == "A2", f"冻结首行应为 A2，实际 {ws.freeze_panes}"
    finally:
        wb.close()


def test_data_and_headers_intact(tmp_path):
    """注入不得破坏数据/表头/行数"""
    path = _write(tmp_path, n=5)
    wb = load_workbook(str(path))
    try:
        ws = wb.active
        assert ws.max_row == 6, f"1 表头 + 5 数据 = 6 行，实际 {ws.max_row}"
        assert [c.value for c in ws[1]] == [
            "序号", "包名", "时间", "PID", "类型", "摘要", "完整堆栈"]
        first = [c.value for c in ws[2]]
        assert first[0] == 1 and first[1] == "com.example.app"
        assert first[4] == "Java"
        assert "at a.b.C.d" in first[6], "多行堆栈不得被截断"
    finally:
        wb.close()


def test_zip_integrity_after_inject(tmp_path):
    """注入后 zip 必须完整可读（不能出现半截损坏的报告）"""
    path = _write(tmp_path)
    with zipfile.ZipFile(path) as zf:
        assert zf.testzip() is None, "zip 条目损坏"
        names = zf.namelist()
        assert any(n.startswith("xl/worksheets/sheet") for n in names)
        sheet = zf.read([n for n in names
                         if n.startswith("xl/worksheets/sheet")][0]).decode()
        assert "<cols>" in sheet, "缺少 cols 区块"
        assert 'state="frozen"' in sheet, "缺少 pane 冻结标记"
        assert sheet.count("<cols>") == 1, "cols 区块重复注入"


def test_formula_injection_still_guarded(tmp_path):
    """注入路径不得绕过原有公式注入防护"""
    path = tmp_path / "inject.xlsx"
    assert MonkeyService._write_xlsx(path, [["=cmd|'/c calc'!A0", "x", "y", "1", "t", "s", "stack"]])
    wb = load_workbook(str(path))
    try:
        val = wb.active.cell(row=2, column=2).value
        print(f"\n[formula guard] {val!r}")
        assert val.startswith("'="), f"公式注入未防护: {val!r}"
    finally:
        wb.close()


def test_inject_failure_keeps_report_usable(tmp_path, monkeypatch):
    """注入内部异常时报告本体必须仍可打开（注入是外观增强，非必需）"""
    path = tmp_path / "keep.xlsx"

    def boom(*a, **kw):
        raise RuntimeError("模拟注入失败")

    monkeypatch.setattr(MonkeyService, "_apply_xlsx_layout", staticmethod(boom))
    ok = MonkeyService._write_xlsx(path, [ROW])
    print(f"\n[inject fail] ok={ok} exists={path.exists()}")
    assert ok is True, "注入失败不应让整个 Excel 导出判定为失败"
    wb = load_workbook(str(path))
    try:
        assert wb.active.max_row == 2, "注入失败后数据本体必须完好"
        assert wb.active.cell(row=2, column=2).value == "com.example.app"
    finally:
        wb.close()


def test_layout_survives_incident_rewrite(tmp_path):
    """现场信息补写（load_workbook 常规重存）后列宽/冻结必须仍在

    真实导出链路是 _write_xlsx -> _rewrite_excel_with_incidents，
    重写走 openpyxl 常规模式，若注入结果不能存活则修复等于白做。
    """
    path = tmp_path / "rw.xlsx"
    rows = [ROW, [*ROW[:1], "08-19 10:01:00.456", *ROW[2:]]]
    assert MonkeyService._write_xlsx(path, rows) is True

    class _Svc:
        _col_letter = staticmethod(MonkeyService._col_letter)

        def _incident_by_index(self, idx):
            return {"ops": [
                {"local_time": 1.0, "kind": "tap", "action": "click", "detail": "a"},
                {"local_time": 2.5, "kind": "swipe", "action": "swipe", "detail": "b"},
            ]}

    atts = [
        {"index": 0, "ts": "08-19 10:00:00.123", "type": "Java",
         "dir": "inc0", "repro_cmd": "adb shell am start", "files": []},
        {"index": 1, "ts": "08-19 10:01:00.456", "type": "Native",
         "dir": "inc1", "repro_cmd": "adb shell am start", "files": []},
    ]
    MonkeyService._rewrite_excel_with_incidents(_Svc(), path, rows, atts)

    wb = load_workbook(str(path))
    try:
        ws = wb.active
        print(f"\n[after rewrite] A={ws.column_dimensions['A'].width} "
              f"G={ws.column_dimensions['G'].width} freeze={ws.freeze_panes} "
              f"sheets={wb.sheetnames}")
        assert ws.column_dimensions["A"].width == 6, "重写后 A 列宽丢失"
        assert ws.column_dimensions["G"].width == 100, "重写后 G 列宽丢失"
        assert ws.freeze_panes == "A2", "重写后冻结首行丢失"
        assert "操作序列" in wb.sheetnames, "操作序列 sheet 缺失"
        assert ws.cell(row=2, column=8).value == "08-19 10:00:00.123"
        assert ws.cell(row=2, column=10).value == "adb shell am start"
    finally:
        wb.close()
