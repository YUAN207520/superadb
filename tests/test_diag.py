"""诊断测试模块单元测试：模型规整/HEX转换/导入器解析"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.models.diag_case import (
    MODE_INTERVAL,
    MODE_ONCE,
    MODE_PERIODIC,
    DiagCase,
    cases_from_dicts,
    cases_to_dicts,
    hex_to_bytes,
    is_placeholder_hex,
    normalize_hex,
)
from app.core.services.diag_importer import (
    SKIP_BAD_HEX,
    SKIP_NO_COMMAND,
    _expect_prefix,
    _extract_command_from_desc,
    _extract_flow_control,
    _is_hex_like,
    _match_header,
    _parse_send_mode,
    _split_hex,
    hex_byte_tokens,
    import_pts_excel,
    import_pts_excel_detailed,
)


class TestHexUtils:
    def test_hex_to_bytes_ok(self):
        assert hex_to_bytes("10 03") == b"\x10\x03"
        assert hex_to_bytes("0x10,0x03") == b"\x10\x03"
        assert hex_to_bytes("") is None

    def test_hex_to_bytes_placeholder(self):
        assert hex_to_bytes("27 02 YY YY") is None

    def test_is_placeholder(self):
        assert is_placeholder_hex("27 02 YY YY")
        assert not is_placeholder_hex("10 03")

    def test_normalize(self):
        assert normalize_hex("10,03") == "10 03"
        assert normalize_hex("0x10 03") == "10 03"
        assert normalize_hex("27 02 yy yy") == "27 02 yy yy"  # 占位符保留


class TestDiagCase:
    def test_roundtrip(self):
        c = DiagCase(group="流程准备", name="切换扩展会话", request="10 03",
                     expect="50 03", send_mode=MODE_INTERVAL, send_interval=5.0)
        d = cases_from_dicts(cases_to_dicts([c]))
        assert len(d) == 1
        assert d[0].request == "10 03" and d[0].expect == "50 03"
        assert d[0].send_mode == MODE_INTERVAL and d[0].send_interval == 5.0

    def test_bad_data(self):
        assert cases_from_dicts(None) == []
        assert cases_from_dicts(["not a dict"]) == []
        c = DiagCase.from_dict({"timeout": "abc", "send_mode": "bogus"})
        assert c.timeout == 2.0 and c.send_mode == MODE_ONCE


class TestImporterHelpers:
    def test_parse_send_mode(self):
        assert _parse_send_mode("1次")[0] == MODE_ONCE
        m, v = _parse_send_mode("1次每帧间隔5")
        assert m == MODE_INTERVAL and v == 5.0
        assert _parse_send_mode("3G周期发送")[0] == MODE_PERIODIC

    def test_expect_prefix(self):
        # 期望前缀一律是**应用层**（PCI 长度头已剥离）：
        # 串口侧 IsoTpAssembler 剥掉 SF/FF 头，CAN 侧服务也剥掉，
        # 因此带长度头的整帧必须先剥再取前 3 字节，否则恒不匹配。
        assert _expect_prefix("06 50 03 00 32 01 F4") == "50 03 00"
        assert _expect_prefix("50 03") == "50 03"
        assert _expect_prefix("62 04 06 …SN") == "62 04 06"
        assert _expect_prefix("") == ""
        # 产线模板：产品表现列贴带长度头的完整帧
        assert _expect_prefix("06 FF 41 FF FF 00 B8") == "FF 41 FF"
        assert _expect_prefix("0A FF 40 FF FF 00 C3 40 03 00 35") == "FF 40 FF"
        # 首字节 0x0N 但长度不自洽 -> 不剥（避免误伤以 03/05 开头的裸 SID）
        assert _expect_prefix("03 50 03") == "03 50 03"
        # 首帧 0x1N（多帧响应）不剥
        assert _expect_prefix("14 FF 40 FF FF 00 30") == "14 FF 40"

    def test_flow_control(self):
        assert _extract_flow_control("需发送30 00 32才可收到扩展帧") == "30 00 32"
        assert _extract_flow_control("无") == ""
        # 传输层提取
        assert _extract_flow_control("", "03 22 04 06 30 00 32") == "30 00 32"

    def test_expect_prefix_multi_branch(self):
        # 多选期望：逐分支取前缀，用 " | " 拼回
        assert _expect_prefix("50 03 | 6F 01") == "50 03 | 6F 01"
        assert _expect_prefix("50 03｜6F 01") == "50 03 | 6F 01"
        assert _expect_prefix("50 03 或 6F 01") == "50 03 | 6F 01"
        # 某分支不可解析时忽略该分支
        assert _expect_prefix("50 03 | ") == "50 03"

    def test_expect_prefix_multi_with_length_header(self):
        # 多选 + 带长度头：每分支各自剥头
        assert _expect_prefix("06 50 03 00 32 01 F4 | 02 6F 01") == "50 03 00 | 6F 01"

    def test_expect_prefix_tail_wildcard(self):
        assert _expect_prefix("62 F1 90 *") == "62 F1 90 *"
        assert _expect_prefix("62 F1 90 * // 读VIN") == "62 F1 90 *"

    def test_expect_prefix_multi_and_wildcard(self):
        assert _expect_prefix("50 03 | 62 XX 01 *") == "50 03 | 62 XX 01 *"

    def test_header_match_transport(self):
        # 传输层列不被误认成请求/响应（"诊断指令传输层"含"诊断指令"子串）
        assert _match_header("诊断指令传输层") == "request_transport"
        assert _match_header("诊断指令应用层") == "request"
        assert _match_header("肯定响应传输层") == ""
        assert _match_header("肯定响应应用层") == "response"
        assert _match_header("执行工序") == "name"
        assert _match_header("发送要求") == "send_req"
        # 产线模板表头（含「模块」与「序号」，后者不应命中任何字段）
        assert _match_header("模块") == "group"
        assert _match_header("执行内容描述") == "name"
        assert _match_header("发送指令") == "request"
        assert _match_header("产品表现") == "response"
        assert _match_header("序号") == ""


class TestHeaderVariants:
    """表头写法变体：归一化（全角/空白/大小写）+ 扩展别名"""

    def test_whitespace_and_fullwidth(self):
        # 全角字母/空格：Excel 里常见的中文输入法残留
        assert _match_header("ＴＸ") == "request"
        assert _match_header("ＲＸ") == "response"
        assert _match_header("发 送 指 令") == "request"

    def test_case_insensitive_english(self):
        assert _match_header("TX") == "request"
        assert _match_header("tx") == "request"
        assert _match_header("Request") == "request"
        assert _match_header("EXPECT") == "response"
        assert _match_header("Group") == "group"

    def test_more_aliases(self):
        assert _match_header("诊断请求") == "request"
        assert _match_header("请求数据") == "request"
        assert _match_header("发送帧") == "request"
        assert _match_header("应用层请求") == "request"
        assert _match_header("期望响应") == "response"
        assert _match_header("肯定响应") == "response"
        assert _match_header("应答") == "response"
        assert _match_header("用例名称") == "name"
        assert _match_header("测试项") in ("name", "group")
        assert _match_header("步骤") == "name"
        assert _match_header("工位") == "group"
        assert _match_header("分组") == "group"

    def test_longest_match_still_wins(self):
        # 「发送要求」不能被「发送」抢走成 request
        assert _match_header("发送要求") == "send_req"
        # 「各项目执行」不能被「项目」以外的更短词抢走
        assert _match_header("各项目执行") == "project"
        # 「肯定响应应用层」优先整体归 response
        assert _match_header("肯定响应应用层") == "response"

    def test_weak_aliases_exact_only(self):
        """弱别名（用例/说明/结果等）只认整格精确命中。

        这些词在正文里太常见：说明页的「这是说明」「不是用例」
        「测试结果如下」若按包含匹配会被误判成表头，进而把说明页
        当成用例页解析。
        """
        # 整格命中成立
        for text, want in (("用例", "name"), ("步骤", "name"),
                           ("分组", "group"), ("响应", "response"),
                           ("请求", "request"), ("结果", "result"),
                           ("描述", "name")):
            assert _match_header(text) == want, text
        # 正文句式不得命中
        for text in ("不是用例", "这是说明", "执行步骤说明", "请求失败",
                     "响应正常", "分组说明", "测试结果如下"):
            assert _match_header(text) == "", text


class TestHexNormalization:
    """HEX 写法变体：0x 前缀 / \\x 转义 / 连写 / 注释 / 全角空格"""

    def test_tokens_0x_prefix(self):
        assert hex_byte_tokens("0x22 0xF1 0x90") == ["22", "F1", "90"]

    def test_tokens_backslash_x(self):
        assert hex_byte_tokens("\\x22\\xF1\\x90") == ["22", "F1", "90"]

    def test_tokens_trailing_comment(self):
        assert hex_byte_tokens("22 F1 90 // 读VIN") == ["22", "F1", "90"]
        assert hex_byte_tokens("10 03 # 默认会话") == ["10", "03"]

    def test_tokens_fullwidth_space(self):
        assert hex_byte_tokens("22\u3000F1\u300090") == ["22", "F1", "90"]

    def test_split_hex_variants(self):
        assert _split_hex("0x22 0xF1 0x90") == "22 F1 90"
        assert _split_hex("\\x22\\xF1\\x90") == "22 F1 90"
        assert _split_hex("22 F1 90 // 读VIN") == "22 F1 90"
        assert _split_hex("22F190") == "22 F1 90"

    def test_placeholders_preserved(self):
        assert _split_hex("27 02 YY YY YY YY") == "27 02 YY YY YY YY"
        assert _is_hex_like("27 02 YY YY")

    def test_is_hex_like_variants(self):
        assert _is_hex_like("0x22 0xF1")
        assert _is_hex_like("22F190")
        assert not _is_hex_like("读VIN")
        assert not _is_hex_like("")


class TestExtractCommandFromDesc:
    """没有独立「发送指令」列的模板（GAC 产线表），指令写在描述里"""

    def test_bracket_command(self):
        assert (_extract_command_from_desc("工程诊断【FF B2 FF FF 0B 01 】")
                == "FF B2 FF FF 0B 01")
        # 括号内带引号
        assert (_extract_command_from_desc('读取密钥状态【"FF 40 FF FF 5E"】')
                == "FF 40 FF FF 5E")

    def test_no_space_long_hex(self):
        # 无空格长串按 2 位切分
        assert (_extract_command_from_desc('退出工程模式【"FFB2FFFF0B00"】')
                == "FF B2 FF FF 0B 00")
        assert (_extract_command_from_desc('关闭音效【"FF8600FF"】')
                == "FF 86 00 FF")

    def test_prefix_text_then_command(self):
        # 描述在前、指令在后（产线用对齐空格）
        assert (_extract_command_from_desc("切曲01     07 FF A8 08 FF 02 01")
                == "FF A8 08 FF 02 01")

    def test_can_id_raw_frames_rejected(self):
        # 带 CAN ID 的原始报文不是 UDS 请求（首 token 3 位 = CAN ID）
        assert _extract_command_from_desc(
            "网络唤醒：循环发CANFD【54F 4F 40 00 01 00 00 00 00】，周期2") == ""
        assert _extract_command_from_desc(
            "CAN FD发送：仪表工程模式2【773 27 55 B6 54 A2 48 D5 E5】") == ""

    def test_non_uds_text_rejected(self):
        # ping 命令、纯文字说明不应被收成用例
        assert _extract_command_from_desc(
            'CMD指令【"172.16.0.4" ping "172.16.0.43"】') == ""
        assert _extract_command_from_desc("普通静态电流") == ""
        assert _extract_command_from_desc("上电") == ""
        assert _extract_command_from_desc("") == ""

    def test_0x_prefixed_command(self):
        assert _extract_command_from_desc("发送 0x22 0xF1 0x90") == "22 F1 90"
        assert _extract_command_from_desc("读VIN【0x22 0xF1 0x90】") == "22 F1 90"

    def test_parenthesis_bracket(self):
        assert _extract_command_from_desc("读VIN (22 F1 90)") == "22 F1 90"
        assert _extract_command_from_desc("读VIN（22 F1 90）") == "22 F1 90"

    def test_trailing_comment(self):
        assert _extract_command_from_desc(
            "发送指令：10 03  // 切默认会话") == "10 03"

    def test_backslash_escaped_command(self):
        assert _extract_command_from_desc("发送\\x22\\xF1\\x90") == "22 F1 90"

    def test_bracket_without_command_falls_back(self):
        # 括号里没有指令时仍要看整段文本
        assert _extract_command_from_desc("(说明文字) 22 F1 90") == "22 F1 90"


class TestSkipReasons:
    """导入跳过的行必须给出 sheet / 行号 / 原因，便于用户改模板"""

    def test_skipped_details_recorded(self, tmp_path):
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "诊断"
        ws.append(["模块", "执行内容描述", "发送指令"])
        ws.append(["上电", "上电", "FF 02 FF FF"])      # 第 2 行：正常
        ws.append(["", "等待15秒", ""])                  # 第 3 行：无指令
        ws.append(["", "静态电流", "读VIN"])             # 第 4 行：非法 HEX
        p = tmp_path / "skip.xlsx"
        wb.save(p)

        res = import_pts_excel_detailed(str(p))
        assert len(res.cases) == 1
        assert res.skipped_count == 2
        rows = {row for _, row, _ in res.skipped}
        assert rows == {3, 4}
        reasons = dict((row, r) for _, row, r in res.skipped)
        assert reasons[3] == SKIP_NO_COMMAND
        assert reasons[4] == SKIP_BAD_HEX
        # sheet 名带上，便于多 sheet 文件定位
        assert all(sheet == "诊断" for sheet, _, _ in res.skipped)
        # 摘要与明细文本可读
        summary = res.reason_summary()
        assert SKIP_NO_COMMAND in summary and SKIP_BAD_HEX in summary
        assert "诊断 第 3 行" in res.details_text()

    def test_legacy_api_unchanged(self, tmp_path):
        """import_pts_excel 仍返回 (cases, int)，保持向后兼容"""
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(["执行工序", "诊断指令应用层", "肯定响应应用层"])
        ws.append(["切换扩展", "10 03", "50 03"])
        ws.append(["等待", "", ""])
        p = tmp_path / "legacy.xlsx"
        wb.save(p)
        cases, skipped = import_pts_excel(str(p))
        assert len(cases) == 1
        assert skipped == 1 and isinstance(skipped, int)

    def test_empty_request_column_falls_back_to_desc(self, tmp_path):
        """「发送指令」列存在但整列为空时，必须回退到描述内抽取。

        实测多份产线表都是这个形态：表头有「发送指令」，数据行全空，
        真正的指令写在「执行内容描述」里（【FF B2 FF FF 0B 01】）。
        只看表头存在与否会把整表判成无指令而丢弃。
        """
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(["模块", "执行内容描述", "发送指令"])
        ws.append(["上电", "工程诊断【FF B2 FF FF 0B 01】", ""])
        ws.append(["", "会话保持", "3E 80"])
        p = tmp_path / "emptycol.xlsx"
        wb.save(p)

        cases, skipped = import_pts_excel(str(p))
        reqs = [c.request for c in cases]
        assert reqs == ["FF B2 FF FF 0B 01", "3E 80"]
        assert skipped == 0

    def test_repeated_header_remaps_all_columns(self, tmp_path):
        """重复表头时必须整段替换列映射，不能只更新 group。

        同一文件不同工位段落可能调整列顺序（实测 GAC 表两段「备注」
        位置不同）。只更新 group 会让 name/request 继续指向旧列，
        后续数据整体错位。
        """
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(["模块", "执行内容描述", "发送指令", "备注"])
        ws.append(["上电", "握手", "FF 02", "n1"])
        # 第二段：列顺序打乱（备注移到第 2 列）
        ws.append(["备注", "模块", "执行内容描述", "发送指令"])
        ws.append(["n2", "分组2", "读VIN", "22 F1 90"])
        p = tmp_path / "remap.xlsx"
        wb.save(p)

        cases, _ = import_pts_excel(str(p))
        assert len(cases) == 2
        assert cases[0].request == "FF 02" and cases[0].note == "n1"
        assert cases[1].group == "分组2"
        assert cases[1].request == "22 F1 90"
        assert cases[1].note == "n2"

    def test_no_header_sheet_logged(self, tmp_path, caplog):
        """无表头的 sheet 必须留日志，否则用户无从得知哪一页被跳过"""
        import logging

        from openpyxl import Workbook
        wb = Workbook()
        wb.active.title = "说明页"
        wb.active.append(["这是说明", "不是用例"])
        ws2 = wb.create_sheet("正常页")
        ws2.append(["执行工序", "诊断指令应用层"])
        ws2.append(["切换扩展", "10 03"])
        p = tmp_path / "mixed.xlsx"
        wb.save(p)

        with caplog.at_level(logging.INFO, logger="超级ADB.DiagImporter"):
            cases, _ = import_pts_excel(str(p))
        assert len(cases) == 1
        msgs = [r.getMessage() for r in caplog.records
                if r.name == "超级ADB.DiagImporter"]
        assert any("说明页" in m for m in msgs), msgs


class TestImportExcel:
    def test_import_synthetic_pts(self, tmp_path):
        """构造一个 PTS 风格表并解析"""
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "诊断用例"
        ws.append(["执行项", "执行工序", "诊断指令应用层", "肯定响应应用层",
                   "发送要求", "备注", "各项目执行"])
        ws.append(["流程准备", "会话保持", "3E 80", "7E 80", "3G周期发送", "", "C281"])
        ws.append(["", "切换扩展模式", "10 03", "50 03", "1次", "", "C281"])
        ws.append(["Desay SN", "写入", "2E 04 06 00 01 02",
                   "6E 04 06", "1次每帧间隔5", "", ""])
        ws.append(["", "读取", "22 04 06", "62 04 06 …SN",
                   "1次", "需发送30 00 32才可收到扩展帧", ""])
        ws.append(["安全", "安全访问登录", "27 02 YY YY YY YY",
                   "67 02", "1次", "YY为Key", ""])
        p = tmp_path / "pts.xlsx"
        wb.save(p)

        cases, skipped = import_pts_excel(str(p))
        assert len(cases) == 5
        # 合并单元格组名向下填充
        assert cases[0].group == "流程准备"
        assert cases[1].group == "流程准备"
        assert cases[2].group == "Desay SN"
        # 周期模式识别
        assert cases[0].send_mode == MODE_PERIODIC
        # 间隔模式
        assert cases[2].send_mode == MODE_INTERVAL and cases[2].send_interval == 5.0
        # 流控帧提取
        assert cases[3].flow_control == "30 00 32"
        # 期望前缀（表内填 "50 03"，不足 3 字节全取）
        assert cases[1].expect == "50 03"
        assert cases[3].expect == "62 04 06"
        # 占位符保留
        assert cases[4].request == "27 02 YY YY YY YY"
        # 项目列
        assert cases[0].project == "C281"

    def test_import_merged_name_cell_keeps_all_rows(self, tmp_path):
        """合并的「执行工序」列不得静默丢行

        read_only 模式下合并单元格只有左上角有值，其余为 None。产线模板
        常用合并工序列表示一组步骤——按空值跳过会整组丢失且 skipped 为空，
        用户只见总数偏少却无从察觉。
        """
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "Diag"
        ws.append(["执行工序", "发送指令", "响应", "备注"])
        ws["A2"] = "上电检查"
        ws.merge_cells("A2:A4")
        ws["B2"], ws["C2"] = "10 03", "50 03"
        ws["B3"], ws["C3"] = "22 F1 90", "62 F1 90"
        ws["B4"], ws["C4"] = "3E 00", "7E 00"
        p = tmp_path / "merged.xlsx"
        wb.save(p)

        cases, skipped = import_pts_excel(str(p))
        assert len(cases) == 3, f"合并工序列丢了用例: {len(cases)}"
        assert not skipped
        # 后续行继承合并单元格的工序名
        assert [c.name for c in cases] == ["上电检查"] * 3
        assert [c.request for c in cases] == ["10 03", "22 F1 90", "3E 00"]

    def test_import_blank_row_does_not_inherit_name(self, tmp_path):
        """空白行不得靠 name 继承凭空生成用例"""
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.append(["执行工序", "发送指令", "响应", "备注"])
        ws.append(["步骤一", "10 03", "50 03", ""])
        ws.append([None, None, None, None])       # 整行空白
        p = tmp_path / "blank.xlsx"
        wb.save(p)
        cases, _ = import_pts_excel(str(p))
        assert len(cases) == 1

    def test_import_no_valid_sheet(self, tmp_path):
        from openpyxl import Workbook
        wb = Workbook()
        wb.active.append(["不相关", "表头"])
        p = tmp_path / "empty.xlsx"
        wb.save(p)
        cases, skipped = import_pts_excel(str(p))
        assert cases == []

    def test_import_multi_sheet_and_formats(self, tmp_path):
        """多 sheet 解析 + 无空格 HEX + 传输层列不误识别 + 组名带 sheet 前缀"""
        from openpyxl import Workbook
        wb = Workbook()
        # sheet1：传输层列在应用层之前（顺序陷阱），无空格 HEX
        ws1 = wb.active
        ws1.title = "产线_EOL流程"
        ws1.append(["诊断指令传输层", "诊断指令应用层", "执行工序", "肯定响应应用层",
                    "发送要求", "备注"])
        ws1.append(["02 10 03", "10 03", "切换扩展会话", "50 03", "1次", ""])
        ws1.append(["", "2EFD80 0001 02", "写入配置", "6E FD 80", "1次", ""])
        # sheet2：另一个流程，同名"流程准备"组
        ws2 = wb.create_sheet("产线_硬件检测")
        ws2.append(["执行工序", "诊断指令应用层", "肯定响应应用层", "发送要求"])
        ws2.append(["会话保持", "3E 80", "7E 80", "3G周期发送"])
        p = tmp_path / "multi.xlsx"
        wb.save(p)

        cases, skipped = import_pts_excel(str(p))
        assert skipped == 0
        assert len(cases) == 3
        # 两个 sheet 均无"执行项"列 → 组名直接用 sheet 名区分来源
        assert cases[0].group == "产线_EOL流程"
        assert cases[2].group == "产线_硬件检测"
        # 传输层在应用层之前时请求仍取应用层
        assert cases[0].request == "10 03"
        # 无空格 HEX 按 2 位拆分
        assert cases[1].request == "2E FD 80 00 01 02"
        # 周期模式跨 sheet 正常
        assert cases[2].send_mode == MODE_PERIODIC

    def test_import_production_line_format(self, tmp_path):
        """产线生产诊断表：模块/执行内容描述/发送指令/产品表现。

        这份模板的响应列贴的是**带 ISO-TP 长度头的完整帧**
        （"06 FF 41 FF FF 00 B8"），前缀必须剥头成 "FF 41 FF"，
        否则 CAN/串口两侧拿到的应用层都追不上，整表恒判失败。
        """
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "产线工位诊断"
        ws.append(["生产诊断测试验证"])
        ws.append([])
        ws.append(["模块", "执行内容描述", "发送指令", "", "产品表现",
                   "DEQ验证结果", "备注"])
        ws.append(["ATE1工位", "外置都接好", "", "", "", "\\"])
        ws.append(["上电", "MCU与诊断握手", "FF 02 FF FF", "", "诊断握手", "Pass"])
        ws.append(["信息校验与写入", "写入网络配置字",
                   "FF 41 FF FF 49 C3 40 03 00", "",
                   "06 FF 41 FF FF 00 B8", "Pass"])
        ws.append(["", "读取网络配置字", "FF 40 FF FF 49", "",
                   "0A FF 40 FF FF 00 C3 40 03 00 35", "Pass"])
        ws.append(["电压点测试", "3V3_SW_DEVICE", "FF C6 F0 FF 02", "",
                   "07 FF C6 F0 FF 00 01 30", "Pass", "状态返回01"])
        p = tmp_path / "production.xlsx"
        wb.save(p)

        cases, skipped = import_pts_excel(str(p))
        assert len(cases) == 4
        # 模块列向下填充（合并单元格语义）
        assert cases[0].group == "上电"
        assert cases[1].group == "信息校验与写入"
        assert cases[2].group == "信息校验与写入"
        assert cases[3].group == "电压点测试"
        # 请求取发送指令列
        assert cases[1].request == "FF 41 FF FF 49 C3 40 03 00"
        # 响应剥掉 ISO-TP 长度头再取前缀
        assert cases[1].expect == "FF 41 FF"
        assert cases[2].expect == "FF 40 FF"
        assert cases[3].expect == "FF C6 F0"
        # 无响应的行前缀为空（只发不判）
        assert cases[0].expect == ""

    def test_import_broken_dimension(self, tmp_path):
        """<dimension> 被写坏成 A1 的 xlsx 仍要读全表。

        read_only 模式按该元数据决定读取范围，仅读 1 行会让整表静默
        解析为 0；解析器对每个 sheet 调 reset_dimensions() 规避。
        """
        import zipfile

        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.append(["执行工序", "诊断指令应用层", "肯定响应应用层"])
        ws.append(["切换扩展", "10 03", "50 03"])
        good = tmp_path / "good.xlsx"
        wb.save(good)

        # 篡改 xml 里的 <dimension ref="A1:C3"/> -> ref="A1"
        bad = tmp_path / "bad.xlsx"
        with zipfile.ZipFile(good) as zin, \
                zipfile.ZipFile(bad, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "xl/worksheets/sheet1.xml":
                    import re
                    data = re.sub(rb'<dimension ref="[^"]*"',
                                  b'<dimension ref="A1"', data)
                zout.writestr(item, data)
        assert bad.stat().st_size > 0

        cases, _ = import_pts_excel(str(bad))
        assert len(cases) == 1, "维度元数据损坏时仍应读到全部数据行"
        assert cases[0].request == "10 03"
        assert cases[0].expect == "50 03"

    def test_import_desc_embedded_sheet(self, tmp_path):
        """GAC 产线表：无独立指令列，指令嵌在描述里；且有两个表头段落"""
        from openpyxl import Workbook
        wb = Workbook()
        ws = wb.active
        ws.title = "GAC产线"
        ws.append(["MCU版本：", "A09_xxx"])
        ws.append([])
        ws.append(["模块", "执行内容描述", "SW确认", "DEQ验证结果",
                   "验证产品状态响应结果", "TE验证结果", "备注"])
        ws.append(["上电握手", "FF 02 FF FF", "", "OK", ""])
        ws.append(["", "等待15秒", "OK", "OK", ""])
        ws.append(["信息校验与写入", '写入生产日期【"FF 41 FF FF 02"】',
                   "", "OK", ""])
        ws.append(["", '退出工程模式【"FFB2FFFF0B00"】', "", "OK", ""])
        ws.append(["", "网络唤醒：循环发CANFD【54F 4F 40 00 01 00】", "",
                   "OK", ""])
        ws.append([])
        # 第二个表头段落：第 0 列变成「序号」，不应产生 1/2/3 伪分组
        ws.append(["序号", "执行内容描述", "SW确认", "DEQ验证结果",
                   "验证产品状态响应结果", "TE验证结果", "备注"])
        ws.append([1, "上电", "", "OK", ""])
        ws.append([2, '读取密钥状态【"FF 40 FF FF 5E"】', "", "OK", ""])
        p = tmp_path / "gac.xlsx"
        wb.save(p)

        cases, skipped = import_pts_excel(str(p))
        reqs = [c.request for c in cases]
        # 纯 hex 描述与【】内嵌指令都能收到
        assert "FF 02 FF FF" in reqs
        assert "FF 41 FF FF 02" in reqs
        assert "FF B2 FF FF 0B 00" in reqs
        assert "FF 40 FF FF 5E" in reqs
        # CAN ID 报文被排除
        assert not any("4F 40" in r for r in reqs)
        # 「等待15秒」「上电」等无指令行被跳过
        assert not any(r.startswith("15") for r in reqs)
        # 无伪数字分组
        assert not any(c.group.isdigit() for c in cases if c.group)


class TestDiagTestServiceStop:
    """stop() 必须在 _state_lock 内检查并置位停止标志。

    若 set() 在锁外，stop 夹在"读到 _running=True"与"set()"之间时，
    新一轮 run() 已清标志并启动，迟到的 set() 会把新会话误停。
    """

    def _svc(self):
        from app.core.services.diag_test_service import DiagTestService

        class _FakeSerial:
            def is_open(self):
                return False

            def raw_received(self):
                pass

        return DiagTestService(_FakeSerial())

    def test_stop_sets_flag_inside_lock(self):
        svc = self._svc()
        svc._running = True
        svc._stop_flag.clear()

        # 锁被外部持有时 stop() 必须阻塞在 set() 之前
        acquired = svc._state_lock.acquire(timeout=0)
        assert acquired, "锁应可获取"
        try:
            import threading as _th
            t = _th.Thread(target=svc.stop, daemon=True)
            t.start()
            t.join(timeout=0.3)
            assert t.is_alive(), "stop() 应在锁外阻塞（说明 set 在锁内）"
            assert not svc._stop_flag.is_set(), "锁未释放前不应置位"
            svc._state_lock.release()
            acquired = False
            t.join(timeout=2.0)
            assert svc._stop_flag.is_set(), "释放锁后应完成置位"
        finally:
            if acquired:
                svc._state_lock.release()

    def test_stop_noop_when_not_running(self):
        svc = self._svc()
        svc._running = False
        svc._stop_flag.clear()
        svc.stop()
        assert not svc._stop_flag.is_set(), "未运行时 stop 不应置位（防误停下一轮）"


class TestSendFailureFallback:
    """发送失败必须立即 FAIL 并给出准确原因，不能空等超时后误报「无响应」"""

    @staticmethod
    def _svc(send_ok=False):
        from app.core.services.diag_test_service import DiagTestService

        class _FakeSerial:
            def __init__(self):
                self.sent = []

            def is_open(self):
                return True

            def send(self, text, hex_mode=False, append_newline=True):
                self.sent.append(text)
                return send_ok

            def request_raw_bytes(self):
                pass

            def release_raw_bytes(self):
                pass

        fake = _FakeSerial()
        return DiagTestService(fake), fake

    def test_send_failure_fails_fast(self):
        from app.core.models.diag_case import DiagCase
        svc, fake = self._svc(send_ok=False)
        case = DiagCase(id="c1", name="t", request="10 03", expect="50 03",
                        timeout=5.0)
        import time as _t
        t0 = _t.monotonic()
        ok, msg = svc._execute_case(case)
        elapsed = _t.monotonic() - t0
        assert ok is False
        assert "发送失败" in msg
        # 关键：不能等满 5s timeout
        assert elapsed < 1.0, f"发送失败应快速返回，实际耗时 {elapsed:.2f}s"

    def test_send_success_still_waits(self):
        from app.core.models.diag_case import DiagCase
        svc, _ = self._svc(send_ok=True)
        case = DiagCase(id="c2", name="t", request="10 03", expect="50 03",
                        timeout=0.3)
        ok, msg = svc._execute_case(case)
        assert ok is False
        assert "超时无响应" in msg

    def test_invalid_flow_control_reported(self):
        """填了流控帧但 HEX 非法：必须报错，不能静默当作未填"""
        from app.core.models.diag_case import DiagCase
        svc, fake = self._svc(send_ok=True)
        case = DiagCase(id="c3", name="t", request="22 F1 90", expect="62 F1 90",
                        flow_control="30 0G 00", timeout=3.0)
        ok, msg = svc._execute_case(case)
        assert ok is False
        assert "流控帧" in msg and "非法" in msg
        # 不应发出任何帧（预校验先于发送）
        assert fake.sent == []

    def test_invalid_flow_control_reported_before_send(self):
        svc, fake = self._svc(send_ok=True)
        from app.core.models.diag_case import DiagCase
        case = DiagCase(id="c4", name="t", request="22 F1 90", expect="62",
                        flow_control="30 0G 00", timeout=3.0)
        svc._execute_case(case)
        assert fake.sent == []


class TestMcuProtocol:
    """MCU 私有串口协议 [LEN][DATA][XOR]：发送封装 / 接收解帧 / 结果码判定

    该口实测不认 UDS（裸 HEX 只被原样回显），这几条覆盖引擎的协议分支，
    避免回归成"发出去但永远等不到响应"。
    """

    @staticmethod
    def _svc(send_ok=True):
        from app.core.services.diag_test_service import DiagTestService

        class _FakeSerial:
            def __init__(self):
                self.sent = []

            def is_open(self):
                return True

            def send(self, text, hex_mode=False, append_newline=True):
                self.sent.append(text)
                return send_ok

            def request_raw_bytes(self):
                pass

            def release_raw_bytes(self):
                pass

        fake = _FakeSerial()
        return DiagTestService(fake), fake

    def test_protocol_default_uds(self):
        from app.core.services.diag_test_service import PROTO_UDS
        svc, _ = self._svc()
        assert svc.protocol() == PROTO_UDS

    def test_set_protocol_rejects_unknown(self):
        svc, _ = self._svc()
        import pytest
        with pytest.raises(ValueError):
            svc.set_protocol("canopen")

    def test_mcu_send_wraps_frame(self):
        """MCU 模式必须补 LEN/XOR 封装，而不是发裸应用层 HEX"""
        from app.core.models.diag_case import DiagCase
        from app.core.services.diag_test_service import PROTO_MCU
        svc, fake = self._svc(send_ok=True)
        svc.set_protocol(PROTO_MCU)
        case = DiagCase(id="m1", name="t", request="FF 02 FF FF",
                        expect="FF 02", timeout=0.3)
        svc._execute_case(case)
        assert fake.sent, "应该有发送"
        # 05 FF 02 FF FF F8 —— LEN=5, XOR=05^FF^02^FF^FF=F8
        assert fake.sent[0].upper() == "05 FF 02 FF FF F8"

    def test_mcu_send_invalid_hex_fails(self):
        from app.core.models.diag_case import DiagCase
        from app.core.services.diag_test_service import PROTO_MCU
        svc, fake = self._svc(send_ok=True)
        svc.set_protocol(PROTO_MCU)
        case = DiagCase(id="m2", name="t", request="ZZ", expect="",
                        timeout=0.2)
        ok, msg = svc._execute_case(case)
        assert ok is False
        assert "占位符" in msg or "非法" in msg
        assert fake.sent == []

    def test_match_mcu_success_code(self):
        """结果码在偏移 4，0x00 = 成功"""
        from app.core.services.diag_test_service import DiagTestService
        branches = [([0xFF, 0x02], False)]
        ok, why = DiagTestService._match_mcu(
            bytes.fromhex("FF02FFFF00"), branches)
        assert ok is True and why == "ok"

    def test_match_mcu_success_with_ascii_payload(self):
        """带数据的响应（读 MCU 版本）末字节是 ASCII，不能按末字节判失败

        实测: FF 31 FF FF 00 54 31 4E 5F 49 43 ...  末字节 'R' = 0x52
        """
        from app.core.services.diag_test_service import DiagTestService
        branches = [([0xFF, 0x31], False)]
        msg = bytes.fromhex("FF31FFFF00") + b"T1N_IC02676_01_41.8281"
        ok, why = DiagTestService._match_mcu(msg, branches)
        assert ok is True and why == "ok"
        assert msg[-1] != 0x00, "该响应的末字节确实不是结果码"

    def test_match_mcu_error_code(self):
        """偏移 4 非 0 = 失败，报 mcu_error"""
        from app.core.services.diag_test_service import DiagTestService
        branches = [([0xFF, 0x02], False)]
        ok, why = DiagTestService._match_mcu(
            bytes.fromhex("FF02FFFF01"), branches)
        assert ok is False and why == "mcu_error"

    def test_match_mcu_no_result_code(self):
        """响应不足以容纳结果码（如外设版本 FF 32 FF FF A2 只有 5 字节）"""
        from app.core.services.diag_test_service import DiagTestService
        branches = [([0xFF, 0x32], False)]
        ok, why = DiagTestService._match_mcu(
            bytes.fromhex("FF32FFFFA2"), branches)
        assert ok is False and why == "mcu_error", (
            "第 5 字节 A2 就是结果码位置（len=5 时 index 4 存在）")

    def test_match_mcu_short_response_accepts(self):
        """短于结果码位置的响应：无结果码可判，按通过"""
        from app.core.services.diag_test_service import DiagTestService
        branches = [([0xFF, 0x02], False)]
        ok, why = DiagTestService._match_mcu(bytes.fromhex("FF02FF"), branches)
        assert ok is True and why == "ok"

    def test_match_mcu_prefix_mismatch(self):
        from app.core.services.diag_test_service import DiagTestService
        branches = [([0xFF, 0x03], False)]
        ok, why = DiagTestService._match_mcu(
            bytes.fromhex("FF02FFFF00"), branches)
        assert ok is False and why in ("mismatch", "short")

    def test_match_mcu_empty_expect_accepts(self):
        from app.core.services.diag_test_service import DiagTestService
        ok, why = DiagTestService._match_mcu(b"\x01\x02", None)
        assert ok is True and why == "accept"

    def test_mcu_receive_skips_text_log(self):
        """接收侧必须能从 MCU 状态日志洪水里筛出二进制帧"""
        from app.core.services.diag_test_service import PROTO_MCU
        svc, _ = self._svc(send_ok=True)
        svc.set_protocol(PROTO_MCU)
        asm = svc._mcu_assembler
        log = b"[DtcFault] no fault\r\n[SYSTEM] running\r\n"
        frames = asm.feed(log + bytes.fromhex("06FF02FFFF00FB"))
        assert frames == [bytes.fromhex("FF02FFFF00")]

    def test_flow_control_ignored_in_mcu_mode(self):
        """MCU 协议无流控概念：填了流控帧也不能当非法配置报错"""
        from app.core.models.diag_case import DiagCase
        from app.core.services.diag_test_service import PROTO_MCU
        svc, fake = self._svc(send_ok=True)
        svc.set_protocol(PROTO_MCU)
        case = DiagCase(id="m3", name="t", request="FF 02 FF FF",
                        expect="",
                        flow_control="30 0G 00",   # 非法 HEX，UDS 模式会报错
                        timeout=0.2)
        ok, msg = svc._execute_case(case)
        assert ok is True, f"MCU 模式应忽略流控帧，实际: {msg}"
        assert len(fake.sent) == 1


class TestLinkName:
    """错误文案必须跟实际传输链路一致，CAN 模式不能报「串口」"""

    def test_serial_link_name(self):
        from app.core.services.diag_test_service import DiagTestService

        class _Serial:
            def is_open(self):
                return True

        assert DiagTestService(_Serial())._link_name() == "串口 "

    def test_can_link_name(self):
        from app.core.services.diag_test_service import DiagTestService

        class _Can:
            def is_open(self):
                return True

            def description(self):
                return "TOSUN CAN1 @500kbps"

        assert DiagTestService(_Can())._link_name() == "CAN "


class TestKeepaliveFailure:
    """保活连续发送失败应停止循环并报错，不能静默空转"""

    def test_keepalive_stops_after_three_failures(self):
        from app.core.models.diag_case import MODE_PERIODIC, DiagCase
        from app.core.services.diag_test_service import DiagTestService

        class _Fake:
            def is_open(self):
                return True

            def send(self, *a, **kw):
                return False

            def request_raw_bytes(self):
                pass

            def release_raw_bytes(self):
                pass

        svc = DiagTestService(_Fake())
        errors = []
        # 跨线程 emit 默认排队，测试里没有事件循环 → 用 DirectConnection
        # 让槽在 keepalive 线程内同步执行，断言才看得到
        from PySide6.QtCore import Qt as _Qt
        svc.error.connect(errors.append, _Qt.DirectConnection)
        case = DiagCase(id="k", name="keepalive", request="3E 80",
                        send_mode=MODE_PERIODIC, periodic_period=0.1)
        svc._start_keepalive(case)
        svc._keepalive_thread.join(timeout=3.0)
        assert not svc._keepalive_thread.is_alive()
        assert errors and "会话保持" in errors[0]


class TestKeepaliveMcuProtocol:
    """MCU 模式下保活必须补帧封装

    回归缺陷：_start_keepalive 原先直接 self._svc.send(case.request)，
    MCU 模式下发的是裸应用层 HEX，MCU 当垃圾丢弃 → 保活形同虚设，
    会话到期后整批用例开始误报超时。
    """

    @staticmethod
    def _svc(protocol):
        from app.core.services.diag_test_service import DiagTestService

        class _Fake:
            def __init__(self):
                self.sent = []

            def is_open(self):
                return True

            def send(self, text, hex_mode=False, append_newline=True):
                self.sent.append(text)
                return True

            def request_raw_bytes(self):
                pass

            def release_raw_bytes(self):
                pass

        fake = _Fake()
        svc = DiagTestService(fake)
        svc.set_protocol(protocol)
        return svc, fake

    def test_keepalive_wraps_frame_in_mcu_mode(self):
        from app.core.models.diag_case import MODE_PERIODIC, DiagCase
        from app.core.services.diag_test_service import PROTO_MCU
        svc, fake = self._svc(PROTO_MCU)
        case = DiagCase(id="k", name="keepalive", request="FF 02 FF FF",
                        send_mode=MODE_PERIODIC, periodic_period=0.05)
        svc._start_keepalive(case)
        svc._stop_flag.set()
        svc._keepalive_thread.join(timeout=3.0)
        assert fake.sent, "保活应至少发送一次"
        # 05 FF 02 FF FF F8 = build_frame("FF02FFFF")
        assert fake.sent[0].upper() == "05 FF 02 FF FF F8", (
            f"MCU 模式必须补封装，实际发出 {fake.sent[0]!r}")

    def test_keepalive_raw_in_uds_mode(self):
        """UDS 模式保持原有行为：直接发裸应用层 HEX"""
        from app.core.models.diag_case import MODE_PERIODIC, DiagCase
        from app.core.services.diag_test_service import PROTO_UDS
        svc, fake = self._svc(PROTO_UDS)
        case = DiagCase(id="k", name="keepalive", request="3E 80",
                        send_mode=MODE_PERIODIC, periodic_period=0.05)
        svc._start_keepalive(case)
        svc._stop_flag.set()
        svc._keepalive_thread.join(timeout=3.0)
        assert fake.sent and fake.sent[0].upper() == "3E 80"


class TestSecurityAccessNotUsedInMcu:
    """MCU 私有协议没有 UDS 0x27 安全访问，相关逻辑必须跳过"""

    @staticmethod
    def _svc():
        from app.core.services.diag_test_service import DiagTestService

        class _Fake:
            def __init__(self):
                self.sent = []

            def is_open(self):
                return True

            def send(self, text, hex_mode=False, append_newline=True):
                self.sent.append(text)
                return True

            def request_raw_bytes(self):
                pass

            def release_raw_bytes(self):
                pass

        fake = _Fake()
        return DiagTestService(fake), fake

    def test_auto_key_send_skipped_in_mcu_mode(self):
        """MCU 模式下不能自动补发 27 0(N+1)"""
        from app.core.models.diag_case import DiagCase
        from app.core.services.diag_test_service import PROTO_MCU
        svc, fake = self._svc()
        svc.set_protocol(PROTO_MCU)

        class _Provider:
            def is_loaded(self):
                return True

            def compute(self, seed, level):
                return b"\xDE\xAD"

        svc.set_security_provider(_Provider(), auto=True)
        svc._last_seed = b"\x11\x22"
        svc._last_seed_level = 1
        case = DiagCase(id="s", name="key", request="27 02 XX XX",
                        expect="67 02", timeout=0.2)
        ok, msg = svc._execute_case(case)
        # 走的是占位符失败路径，绝不发任何帧
        assert ok is False
        assert fake.sent == [], f"MCU 模式不应发送，实际 {fake.sent}"
        assert "占位符" in msg

    def test_returns_fresh_objects(self):
        from app.core.models.uds_standard_cases import standard_cases
        a, b = standard_cases(), standard_cases()
        assert len(a) == len(b) > 0
        a[0].name = "被改了"
        assert b[0].name != "被改了", "每次调用必须返回新对象"

    def test_groups_follow_canoe_order(self):
        from app.core.models.uds_standard_cases import GROUP_ORDER, standard_cases
        cases = standard_cases()
        seen = []
        for c in cases:
            if not seen or seen[-1] != c.group:
                seen.append(c.group)
        assert seen == GROUP_ORDER, f"分组顺序应为 {GROUP_ORDER}，实际 {seen}"

    def test_all_cases_have_request(self):
        from app.core.models.uds_standard_cases import standard_cases
        for c in standard_cases():
            assert c.request, f"{c.name} 缺少请求"
            assert c.group, f"{c.name} 缺少分组"

    def test_security_access_pairs(self):
        """27 01/02、27 05/06 必须成对出现"""
        from app.core.models.uds_standard_cases import GROUP_SECURITY, standard_cases
        sec = [c for c in standard_cases() if c.group == GROUP_SECURITY]
        reqs = {c.request.split()[1] if len(c.request.split()) > 1 else ""
                for c in sec}
        assert {"01", "02", "05", "06"} <= reqs

    def test_key_send_has_placeholder(self):
        """送 key 用例必须含占位符（否则会被当成固定报文发出去）"""
        from app.core.models.uds_standard_cases import standard_cases
        for c in standard_cases():
            parts = c.request.split()
            if len(parts) >= 2 and parts[0] == "27" and int(parts[1], 16) % 2 == 0:
                assert is_placeholder_hex(c.request), \
                    f"{c.name} 送 key 用例应含 XX 占位符"


class TestSecurityChain:
    """0x27 链式安全访问识别与 seed 捕获"""

    def _svc(self):
        from app.core.services.diag_test_service import DiagTestService

        class _Fake:
            def is_open(self): return True
            def send(self, *a, **kw): pass
            def request_raw_bytes(self): pass
            def release_raw_bytes(self): pass

        return DiagTestService(_Fake())

    def test_pair_parsing(self):
        s = self._svc()
        assert s._security_pair("27 01") == 1
        assert s._security_pair("27 02 XX XX") == 2
        assert s._security_pair("27 05") == 5
        assert s._security_pair("10 03") is None
        assert s._security_pair("27") is None
        assert s._security_pair("22 F1 90") is None
        assert s._security_pair("0x27 0x01") == 1

    def test_capture_seed(self):
        s = self._svc()
        s._capture_seed(bytes([0x67, 0x01, 0xA1, 0xB2, 0xC3, 0xD4]), 1)
        assert s._last_seed == bytes([0xA1, 0xB2, 0xC3, 0xD4])
        assert s._last_seed_level == 1

    def test_capture_seed_ignores_zero_seed(self):
        """seed 全 0 = 已解锁，不应记录"""
        s = self._svc()
        s._capture_seed(bytes([0x67, 0x01, 0, 0, 0, 0]), 1)
        assert s._last_seed is None

    def test_capture_seed_ignores_wrong_sub(self):
        s = self._svc()
        s._capture_seed(bytes([0x67, 0x05, 1, 2, 3, 4]), 1)
        assert s._last_seed is None, "子功能不匹配不应记录"

    def test_auto_key_not_available_without_provider(self):
        s = self._svc()
        c = DiagCase(group="Security Access", name="27 02",
                     request="27 02 XX XX", expect="67 02")
        assert s._try_auto_key_send(c) is None


class TestRunAllRobustness:
    """「全部执行」的健壮性：单条异常不得截断整批

    回归一个真实缺陷：_execute_case 无 try/except 包裹时，一个用例的
    意外异常会上报到 _run_worker 最外层，导致该用例收不到 case_finished、
    剩余用例全部不执行，而 finished 照常发出——界面看似"正常结束"，
    报告却被静默截断。
    """

    @staticmethod
    def _svc():
        from PySide6.QtCore import QObject, Signal

        from app.core.services.diag_test_service import DiagTestService

        class _FakeSerial(QObject):
            rx_bytes = Signal(bytes)

            def is_open(self):
                return True

            def send(self, text, hex_mode=False, append_newline=True):
                return True

            def request_raw_bytes(self):
                pass

            def release_raw_bytes(self):
                pass

        return DiagTestService(_FakeSerial())

    def _run(self, svc, cases):
        """跑一轮并收集信号（同步等待 worker 结束）"""
        events = []
        svc.case_started.connect(lambda cid: events.append(("started", cid)))
        svc.case_finished.connect(
            lambda cid, ok, rx: events.append(("finished", cid, ok, rx)))
        svc.error.connect(lambda m: events.append(("error", m)))
        svc.finished.connect(lambda: events.append(("done",)))
        svc.run(cases)
        if svc._thread:
            svc._thread.join(timeout=20)
        # 工作线程的信号是跨线程排队投递，需要事件循环才会执行槽。
        # 等到 done/error 出现即返回，固定 3s 只作安全网（原固定等待
        # 使本用例恒耗 3s）。
        import time as _t

        from PySide6.QtWidgets import QApplication
        deadline = _t.monotonic() + 3.0
        while _t.monotonic() < deadline:
            QApplication.processEvents()
            if any(e[0] in ("done", "error") for e in events):
                break
            _t.sleep(0.01)
        QApplication.processEvents()
        return events

    def test_single_case_exception_does_not_abort_batch(self, qt_app):
        """第 2 条抛异常：第 1、2、3 条都必须有结果，第 3 条必须被执行"""
        from app.core.models.diag_case import DiagCase
        svc = self._svc()

        def patched(case):
            if case.id == "c2":
                raise RuntimeError("模拟用例内部崩溃")
            return False, "(模拟无响应)"

        svc._execute_case = patched
        cases = [DiagCase(id=f"c{i}", name=f"用例{i}", request="22 F1 90",
                          expect="62 F1 90", timeout=0.2) for i in (1, 2, 3)]
        events = self._run(svc, cases)

        started = [e[1] for e in events if e[0] == "started"]
        finished = {e[1]: e for e in events if e[0] == "finished"}

        assert started == ["c1", "c2", "c3"], f"剩余用例被跳过: {started}"
        assert set(finished) == {"c1", "c2", "c3"}, "有用例没拿到结果"
        # 异常用例必须被记为 FAIL 且原因对用户可见
        assert finished["c2"][2] is False
        assert "用例执行异常" in finished["c2"][3]
        assert any(e[0] == "done" for e in events)

    def test_exception_reason_is_reported(self, qt_app):
        """异常文案要能看出是哪类问题，而不是只吞掉"""
        from app.core.models.diag_case import DiagCase
        svc = self._svc()

        def patched(case):
            raise ValueError("字段解析失败")

        svc._execute_case = patched
        case = DiagCase(id="x", name="坏用例", request="22 F1 90",
                        expect="62", timeout=0.2)
        events = self._run(svc, [case])
        fin = [e for e in events if e[0] == "finished"]
        assert len(fin) == 1
        assert fin[0][2] is False
        assert "字段解析失败" in fin[0][3]

    def test_link_drop_aborts_batch(self, qt_app):
        """链路中途断开：必须中止整批并明确告知，不能逐条空等超时"""
        from PySide6.QtCore import QObject, Signal

        from app.core.models.diag_case import DiagCase
        from app.core.services.diag_test_service import DiagTestService

        class _DropSerial(QObject):
            """第 2 次发送后断开，模拟拔线"""
            rx_bytes = Signal(bytes)

            def __init__(self):
                super().__init__()
                self.open = True
                self.sends = 0

            def is_open(self):
                return self.open

            def send(self, text, hex_mode=False, append_newline=True):
                self.sends += 1
                if self.sends >= 2:
                    self.open = False
                return True

            def request_raw_bytes(self):
                pass

            def release_raw_bytes(self):
                pass

        fake = _DropSerial()
        svc = DiagTestService(fake)
        events = []
        svc.case_finished.connect(
            lambda cid, ok, rx: events.append(("finished", cid, ok, rx)))
        svc.error.connect(lambda m: events.append(("error", m)))
        svc.stopped.connect(lambda: events.append(("stopped",)))
        svc.finished.connect(lambda: events.append(("done",)))

        # 8 条用例，每条 5s 超时：若不断批，耗时会接近 40s
        cases = [DiagCase(id=f"d{i}", name=f"断开{i}", request="22 F1 90",
                          expect="62 F1 90", timeout=5.0) for i in range(8)]
        import time as _t
        t0 = _t.monotonic()
        svc.run(cases)
        if svc._thread:
            svc._thread.join(timeout=30)
        elapsed = _t.monotonic() - t0
        # 派发跨线程排队信号：done 出现即返回，固定 3s 仅作安全网
        from PySide6.QtWidgets import QApplication
        _dl = _t.monotonic() + 3.0
        while _t.monotonic() < _dl:
            QApplication.processEvents()
            if any(e[0] == "done" for e in events):
                break
            _t.sleep(0.01)
        QApplication.processEvents()

        finished = [e for e in events if e[0] == "finished"]
        assert len(finished) < 8, "断开后不应把剩余用例全部跑完"
        assert any(e[0] == "error" and "已断开" in e[1] for e in events), \
            "必须明确告知链路已断开"
        assert any(e[0] == "done" for e in events), "必须正常收尾"
        assert elapsed < 20, f"断开后应立即收尾，实际耗时 {elapsed:.1f}s"

    def test_auto_key_without_seed_returns_none(self):
        """"有 provider 但没先取 seed → 应回落到占位符失败路径"""
        from app.core.services.seedkey_provider import SeedKeyProvider
        s = self._svc()
        p = SeedKeyProvider()
        p._kind = "table"
        p._table = {}
        s.set_security_provider(p, auto=True)
        # is_loaded 需要真实表，这里用空表模拟「已加载但未命中」
        p.is_loaded = lambda: True
        c = DiagCase(group="Security Access", name="27 02",
                     request="27 02 XX XX", expect="67 02")
        assert s._try_auto_key_send(c) is None, "无 seed 时不能自动送 key"

    def test_auto_key_computes_and_patches_request(self):
        """有 seed + provider 命中 → 应替换占位符并发送"""
        s = self._svc()
        computed = {}

        class _Prov:
            def is_loaded(self): return True
            def compute(self, seed, level):
                computed["seed"] = seed
                computed["level"] = level
                return bytes([0xDE, 0xAD, 0xBE, 0xEF])

        s.set_security_provider(_Prov(), auto=True)
        s._last_seed = bytes([0xA1, 0xB2, 0xC3, 0xD4])
        s._last_seed_level = 1

        sent = []

        def _fake_exec(case):
            sent.append(case.request)
            return True, "67 02"

        s._execute_case = _fake_exec
        c = DiagCase(group="Security Access", name="27 02",
                     request="27 02 XX XX", expect="67 02")
        ok, rx = s._try_auto_key_send(c)
        assert ok and "自动 key" in rx
        assert computed["level"] == 1
        assert sent == ["27 02 DE AD BE EF"], f"实际发送: {sent}"

    def test_auto_key_level_mismatch_returns_none(self):
        """seed 来自 level 1，但送的是 level 5 的 key → 不能自动"""
        s = self._svc()

        class _Prov:
            def is_loaded(self): return True
            def compute(self, seed, level): return b"\x01\x02"

        s.set_security_provider(_Prov(), auto=True)
        s._last_seed = b"\xA1\xB2"
        s._last_seed_level = 1
        c = DiagCase(group="Security Access", name="27 06",
                     request="27 06 XX XX", expect="67 06")
        assert s._try_auto_key_send(c) is None
