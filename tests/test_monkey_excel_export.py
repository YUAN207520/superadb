"""monkey_excel_export 单元测试：单元格清洗、列字母、Excel/CSV 落盘。

覆盖从 MonkeyService 拆出的纯逻辑模块，避免仅靠服务层间接覆盖
（间接覆盖在委托链变化时会静默失效）。
"""
import csv

import pytest

from app.core.services import monkey_excel_export as mx

ROW = ["com.example.app", "08-19 10:00:00.000", "123", "FATAL", "摘要", "stack"]


class TestSanitizeCell:
    def test_removes_control_chars_but_keeps_tab_newline_cr(self):
        assert mx.sanitize_cell("a\x00b\x1fc") == "a b c"
        assert mx.sanitize_cell("a\tb\nc\rd") == "a\tb\nc\rd"

    def test_truncates_to_excel_limit(self):
        assert len(mx.sanitize_cell("x" * 40000)) == mx.MAX_CELL_CHARS

    @pytest.mark.parametrize("danger", ["=1+1", "+A1", "-cmd", "@SUM(A1)"])
    def test_escapes_formula_prefixes(self, danger):
        assert mx.sanitize_cell(danger) == "'" + danger

    def test_leading_space_still_escaped(self):
        # 前导空白后的公式前缀同样会被 Excel 执行
        assert mx.sanitize_cell("  =1+1").startswith("'")

    def test_none_becomes_empty(self):
        assert mx.sanitize_cell(None) == ""

    def test_plain_text_untouched(self):
        assert mx.sanitize_cell("正常中文 abc") == "正常中文 abc"


class TestColLetter:
    @pytest.mark.parametrize("n,expect", [
        (1, "A"), (8, "H"), (26, "Z"), (27, "AA"), (29, "AC"), (52, "AZ"),
        (53, "BA"), (702, "ZZ"), (703, "AAA"),
    ])
    def test_conversion(self, n, expect):
        assert mx.col_letter(n) == expect


class TestWriteXlsx:
    def test_headers_data_and_layout(self, tmp_path):
        openpyxl = pytest.importorskip("openpyxl")
        p = tmp_path / "r.xlsx"
        assert mx.write_xlsx(p, [ROW]) is True
        wb = openpyxl.load_workbook(str(p))
        try:
            ws = wb.active
            assert [c.value for c in ws[1]] == mx.HEADERS
            assert ws.max_row == 2
            assert ws.cell(row=2, column=2).value == "com.example.app"
            # 列宽与冻结首行由 XML 注入实现，必须真正落盘
            assert ws.freeze_panes == "A2"
            assert ws.column_dimensions["A"].width == 6.0
            assert ws.column_dimensions["G"].width == 100.0
        finally:
            wb.close()

    def test_formula_injection_prevented(self, tmp_path):
        openpyxl = pytest.importorskip("openpyxl")
        p = tmp_path / "f.xlsx"
        rows = [["=cmd|'/c calc'!A0"] + ROW[1:]]
        assert mx.write_xlsx(p, rows) is True
        wb = openpyxl.load_workbook(str(p))
        try:
            assert wb.active.cell(row=2, column=2).value.startswith("'=")
        finally:
            wb.close()

    def test_layout_hook_injection_is_used(self, tmp_path):
        """layout 参数必须被真正调用（服务层 patch 链依赖此行为）"""
        pytest.importorskip("openpyxl")
        calls = []

        def fake_layout(path, widths, freeze_row=1):
            calls.append(freeze_row)
            return True

        p = tmp_path / "h.xlsx"
        assert mx.write_xlsx(p, [ROW], layout=fake_layout) is True
        assert calls == [1]

    def test_layout_failure_keeps_report(self, tmp_path):
        """注入失败属外观增强，不得让导出判定失败"""
        openpyxl = pytest.importorskip("openpyxl")

        def boom(*a, **k):
            raise RuntimeError("注入失败")

        p = tmp_path / "b.xlsx"
        assert mx.write_xlsx(p, [ROW], layout=boom) is True
        wb = openpyxl.load_workbook(str(p))
        try:
            assert wb.active.max_row == 2
        finally:
            wb.close()


class TestApplyXlsxLayout:
    def test_missing_file_returns_false(self, tmp_path):
        assert mx.apply_xlsx_layout(tmp_path / "nope.xlsx", {1: 10}) is False

    def test_replaces_existing_cols(self, tmp_path):
        openpyxl = pytest.importorskip("openpyxl")
        p = tmp_path / "c.xlsx"
        assert mx.write_xlsx(p, [ROW]) is True
        # 二次注入：已有 <cols> 时应替换而非追加
        assert mx.apply_xlsx_layout(p, {1: 42.0}, freeze_row=1) is True
        wb = openpyxl.load_workbook(str(p))
        try:
            assert wb.active.column_dimensions["A"].width == 42.0
        finally:
            wb.close()


class TestWriteCsv:
    def test_headers_and_formula_escape(self, tmp_path):
        p = tmp_path / "r.csv"
        mx.write_csv(p, [ROW, ["=cmd"] + ROW[1:]])
        with p.open(encoding="utf-8-sig", newline="") as f:
            rows = list(csv.reader(f))
        assert rows[0] == mx.HEADERS
        assert rows[1][1] == "com.example.app"
        assert rows[2][1].startswith("'=")

    def test_missing_dir_does_not_raise(self, tmp_path):
        # 写失败只记日志（由调用方决定回退策略），不得抛出
        mx.write_csv(tmp_path / "no" / "such" / "r.csv", [ROW])
