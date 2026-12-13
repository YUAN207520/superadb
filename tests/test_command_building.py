"""串口终端与 ADB 命令构建的回归测试（本次代码审查修复项）"""
import pytest

# ---------------------------------------------------------------- 串口终端

@pytest.fixture
def terminal(qt_app):
    from app.presentation.widgets.serial_terminal import SerialTerminal
    t = SerialTerminal()
    t.resize(600, 300)
    return t


def test_trim_keeps_input_position(terminal):
    """裁剪旧行块后，输入区标记不应偏移（曾把 removed 多算 1）"""
    terminal.MAX_BLOCKS = 4
    terminal._set_input("abc")
    assert terminal._input_text() == "abc"
    for i in range(12):
        terminal.append_line("line-%02d" % i)
    # 输入区内容必须原样保留，不能被多余字符挤占
    assert terminal._input_text() == "abc"
    # 提示符位置标记应正好落在当前 PROMPT 上
    doc = terminal.toPlainText()
    assert doc[terminal._prompt_start:
               terminal._prompt_start + len(terminal.PROMPT)] == terminal.PROMPT
    assert terminal.document().blockCount() <= terminal.MAX_BLOCKS


def test_trim_block_cap_enforced(terminal):
    """RX 风暴下 blockCount 不应超过上限"""
    terminal.MAX_BLOCKS = 10
    for i in range(100):
        terminal.append_line("x%d" % i)
    assert terminal.document().blockCount() <= 10


# ---------------------------------------------------------------- adb 命令

@pytest.fixture
def adb_service(tmp_config, monkeypatch):
    from app.core.services.adb_service import AdbService
    svc = AdbService(tmp_config)
    monkeypatch.setattr(AdbService, "resolve_adb_path", lambda self: "adb")
    return svc


@pytest.mark.parametrize("text,device,expected_tail", [
    # 未选设备：用户的 -s 必须保留（曾静默剥离导致操作错误设备）
    ("-s other shell ls", None, ["-s", "other", "shell", "ls"]),
    # 已选设备：命令自带的 -s 被剥离，用配置设备
    ("-s dev1 shell ls", "dev1", ["-s", "dev1", "shell", "ls"]),
    # shell 之后的 -s 属于设备端参数，不得剥离
    ("shell pm list packages -s", "dev1",
     ["-s", "dev1", "shell", "pm", "list", "packages", "-s"]),
    # shell 之后的 -s 且无设备时同样保留
    ("shell am broadcast -a X -s Y", None,
     ["shell", "am", "broadcast", "-a", "X", "-s", "Y"]),
])
def test_build_command_dash_s_semantics(adb_service, text, device, expected_tail):
    args = adb_service.build_command(text, device)
    assert args[0] == "adb"
    assert args[1:] == expected_tail


def test_build_command_rejects_device_override(adb_service):
    with pytest.raises(RuntimeError):
        adb_service.build_command("-s other shell ls", "dev1")
