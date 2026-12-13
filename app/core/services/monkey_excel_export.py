"""Monkey 崩溃汇总表导出（Excel / CSV）。

从 MonkeyService 中抽出的纯无状态导出逻辑：
- 输入只有行数据与目标路径，不依赖服务运行状态
- 失败只记日志并返回 False，由调用方决定回退 CSV
- 公式注入防护与列宽/冻结窗格的 XML 注入都在这里统一维护

为什么单独成文件：原实现混在 2900+ 行的 MonkeyService 里，
与进程管理、日志抓取、UI 信号混杂，改动导出格式时要在大文件里翻找。
"""
from __future__ import annotations

import logging
import re
import zipfile
from pathlib import Path

logger = logging.getLogger("超级ADB.ExcelExporter")

HEADERS = ["序号", "包名", "时间", "PID", "类型", "摘要", "完整堆栈"]

# 崩溃汇总表的列宽（字节单位近似 Excel 字符宽度）
DEFAULT_COLUMN_WIDTHS: dict[int, float] = {
    1: 6,    # 序号
    2: 30,   # 包名
    3: 22,   # 时间
    4: 10,   # PID
    5: 14,   # 类型
    6: 60,   # 摘要
    7: 100,  # 完整堆栈
}

# Excel 单元格字符上限（OXML 规范）
MAX_CELL_CHARS = 32767

# 会被 Excel 当作公式起始的字符
_FORMULA_PREFIXES = ("=", "+", "-", "@")


def sanitize_cell(cell) -> str:
    """清理单元格内容：去控制字符、截断超长、防公式注入。

    openpyxl 不接受 U+0000~U+001F（除 \\t\\n\\r），且单元格上限 32767 字符。
    以 = + - @ 开头的内容会被 Excel 当公式执行，前置单引号转义。
    """
    s = str(cell) if cell is not None else ""
    s = "".join(ch if ch >= " " or ch in "\t\n\r" else " " for ch in s)
    if len(s) > MAX_CELL_CHARS:
        s = s[:MAX_CELL_CHARS]
    if s.lstrip().startswith(_FORMULA_PREFIXES):
        s = "'" + s
    return s


def col_letter(n: int) -> str:
    """1→A, 27→AA（openpyxl column_dimensions 需要字母）"""
    s = ""
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def apply_xlsx_layout(path: Path, widths: dict[int, float],
                      freeze_row: int = 1) -> bool:
    """向 write_only 生成的 xlsx 注入列宽与冻结窗格（就地替换 zip 内 sheet XML）

    openpyxl 的 write_only 模式只在 save 时按行流式输出 sheetData，
    create_sheet 后的 column_dimensions / freeze_panes 赋值不会被序列化
    （实测回读为默认宽 13.0、freeze=None）。这里在 save 之后直接改写
    xl/worksheets/sheetN.xml，补上 <cols> 与 <pane>。
    任何异常都不影响已生成的报告，仅记日志后返回 False。
    """
    import os

    sheet_re = re.compile(r"^xl/worksheets/sheet\d+\.xml$")
    try:
        with zipfile.ZipFile(path, "r") as zf:
            target = next((n for n in zf.namelist() if sheet_re.match(n)), None)
            if target is None:
                return False
            xml = zf.read(target).decode("utf-8")

        # 1) 冻结首行：<pane> 必须位于 sheetView 内、selection 之前
        m = re.search(r"<sheetView\b[^>]*?(/?)>", xml)
        if m:
            pane = (f'<pane ySplit="{freeze_row}" '
                    f'topLeftCell="A{freeze_row + 1}" '
                    'activePane="bottomLeft" state="frozen"/>')
            if m.group(1) == "/":  # 自闭合 <sheetView/>
                new_tag = m.group(0)[:-2] + ">" + pane + "</sheetView>"
                xml = xml[:m.start()] + new_tag + xml[m.end():]
            else:
                xml = xml[:m.end()] + pane + xml[m.end():]
            # selection 需指向 bottomLeft，否则 Excel 打开光标落在冻结区内
            xml = re.sub(
                r'<selection activeCell="A1" sqref="A1"/>',
                f'<selection pane="bottomLeft" activeCell="A{freeze_row + 1}" '
                f'sqref="A{freeze_row + 1}"/>', xml, count=1)

        # 2) 列宽：<cols> 必须在 sheetData 之前、sheetFormatPr 之后
        cols = "<cols>" + "".join(
            f'<col min="{i}" max="{i}" width="{w}" customWidth="1"/>'
            for i, w in sorted(widths.items())) + "</cols>"
        if "<cols>" in xml:
            xml = re.sub(r"<cols>.*?</cols>", cols, xml, count=1, flags=re.S)
        else:
            anchor = re.search(r"<sheetFormatPr\b[^>]*/>", xml)
            if anchor:
                xml = xml[:anchor.end()] + cols + xml[anchor.end():]
            elif "<sheetData" in xml:
                xml = xml.replace("<sheetData", cols + "<sheetData", 1)
            else:
                return False

        tmp = path.with_suffix(path.suffix + ".tmp")
        try:
            with zipfile.ZipFile(path, "r") as src, \
                    zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED) as dst:
                for item in src.infolist():
                    data = xml.encode("utf-8") if item.filename == target \
                        else src.read(item.filename)
                    dst.writestr(item, data)
            os.replace(str(tmp), str(path))
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except Exception:
                pass
            raise
        return True
    except Exception as e:
        logger.debug(f"列宽/冻结窗格注入失败，报告本体保留: {e}")
        return False


def write_xlsx(path: Path, rows: list[list[str]], *, layout=None) -> bool:
    """写 Excel，成功返回 True；openpyxl 不可用返回 False

    layout: 列宽/冻结窗格注入函数，默认 apply_xlsx_layout。调用方（如
        MonkeyService）可透传自己的钩子，便于测试替换注入行为。
    """
    try:
        from openpyxl import Workbook
    except Exception:
        return False

    # write_only 模式流式写盘：行数据不驻留内存。
    # 代价：不支持逐单元格样式（表头高亮舍弃）。
    # 注意 write_only 下 ws.column_dimensions / ws.freeze_panes 赋值
    # 不会写进文件（openpyxl 只序列化已落盘的行与 cols/pane 区块），
    # 因此列宽与冻结首行改为 wb.save 之后注入 sheet XML 实现。
    wb = Workbook(write_only=True)
    try:
        ws = wb.create_sheet(title="Monkey 测试 BUG 报告")
        ws.append(HEADERS)
        for idx, row in enumerate(rows, 1):
            ws.append([idx] + [sanitize_cell(c) for c in row])

        # 列宽与冻结首行：write_only 下属性不落盘，保存后注入 XML。
        # 注入属外观增强，失败绝不能影响已生成的数据本体
        wb.save(str(path))
        try:
            (layout or apply_xlsx_layout)(
                path, DEFAULT_COLUMN_WIDTHS, freeze_row=1)
        except Exception as e:
            logger.debug(f"列宽/冻结窗格注入失败，报告本体保留: {e}")
        return True
    except Exception as e:
        logger.error(f"保存 Excel 失败: {e}")
        return False
    finally:
        # write_only 模式下 close 释放临时文件资源；用 hasattr 防旧版本
        if hasattr(wb, "close"):
            try:
                wb.close()
            except Exception:
                pass


def write_csv(path: Path, rows: list[list[str]]) -> None:
    """回退 CSV 导出（公式注入防护与 Excel 导出一致）"""
    import csv
    try:
        with open(str(path), "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(HEADERS)
            for idx, row in enumerate(rows, 1):
                w.writerow([idx] + [sanitize_cell(c) for c in row])
    except Exception as e:
        logger.error(f"保存 CSV 失败: {e}")
