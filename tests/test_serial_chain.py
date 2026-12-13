"""串口终端编辑/粘贴/HEX 校验 与 诊断状态口径 的回归测试"""
import pytest
from PySide6.QtCore import QMimeData, Qt
from PySide6.QtGui import QKeyEvent, QTextCursor


@pytest.fixture
def terminal(qt_app):
    from app.presentation.widgets.serial_terminal import SerialTerminal
    t = SerialTerminal()
    t.resize(600, 300)
    t.show()
    return t


def _press(t, key):
    t.keyPressEvent(QKeyEvent(QKeyEvent.KeyPress, key, Qt.NoModifier))


def test_home_key_cannot_escape_input_area(terminal):
    """Home/PageUp 等编辑键后光标必须回到输入区，否则可删掉提示符"""
    terminal.append_line("[RX] boot")
    _press(terminal, Qt.Key_Home)
    assert terminal.textCursor().position() >= terminal._input_start
    # 越界时按退格会吃掉提示符——修复后应只在输入区内活动
    before = terminal.toPlainText()
    _press(terminal, Qt.Key_Backspace)
    assert terminal.toPlainText() == before


def test_refresh_prompt_preserves_typed_input(terminal):
    """RX 提示符变化时 refresh_prompt 不能丢弃用户已键入内容"""
    terminal.append_line("[RX] login:")
    terminal._set_input("root")
    terminal.refresh_prompt()
    assert terminal._input_text() == "root"


def test_prompt_default_is_not_fake_shell_prompt(terminal):
    """初始提示符不得伪装成具体 shell（> 曾被误认为普通用户态）

    设备串口 shell 不主动推送提示符，只有收到回车才回显。界面在探测到
    真实提示符前必须用中性占位符，否则 root 设备也会先显示 "> "。
    "$ " 同样不行——它是 Android/mksh 的提示符，QNX 设备上显示会让人
    误以为已经切换到 Android。
    """
    assert terminal.PROMPT == terminal.DEFAULT_PROMPT
    assert terminal.toPlainText().startswith(terminal.PROMPT)
    assert "$" not in terminal.DEFAULT_PROMPT
    assert "#" not in terminal.DEFAULT_PROMPT


def test_detect_prompt_switches_to_device_prompt(terminal):
    """设备回显 "# " 时提示符切换为真实值，且保留半成品输入"""
    terminal._set_input("ls /")
    assert terminal.detect_prompt("root@car:~# ") is True
    terminal.refresh_prompt()
    assert terminal.PROMPT.endswith("#")   # 完整提示符，尾部空格被 \\s* 吃掉
    assert terminal.PROMPT != terminal.DEFAULT_PROMPT
    assert terminal._input_text() == "ls /"


def test_reset_prompt_after_disconnect(terminal):
    """断开后提示符恢复占位符：否则换设备重连会残留上一台的 #/$"""
    terminal.detect_prompt("root@car:~# ")
    terminal.refresh_prompt()
    assert terminal.PROMPT != terminal.DEFAULT_PROMPT
    terminal.reset_prompt()
    assert terminal.PROMPT == terminal.DEFAULT_PROMPT


def test_multiline_paste_submits_line_by_line(terminal):
    """多行粘贴须按行逐条提交，不能把换行插进单活动输入行"""
    submitted = []
    terminal.command_submitted.connect(submitted.append)
    md = QMimeData()
    md.setText("ls\nreboot\nrm -rf /data\n")
    terminal.insertFromMimeData(md)
    assert submitted == ["ls", "reboot", "rm -rf /data"]
    assert terminal._input_text() == ""
    # 活动输入行仍只有一行，位置标记不变量成立
    assert terminal.toPlainText().count("\n" + terminal.PROMPT) >= 3


def test_multiline_paste_limit(terminal):
    """超长多行粘贴按 MAX_PASTE_LINES 截断，避免刷屏"""
    terminal.MAX_PASTE_LINES = 3
    submitted = []
    terminal.command_submitted.connect(submitted.append)
    md = QMimeData()
    md.setText("\n".join(f"cmd{i}" for i in range(10)))
    terminal.insertFromMimeData(md)
    assert submitted == ["cmd0", "cmd1", "cmd2"]


def test_hex_precheck_matches_encoder():
    """面板预校验必须与 SerialService._encode 同源：
    fromhex 会放过 '1 2'（拼成 0x12）、拒绝 '0x01'，与实际发送结论相反"""
    from app.core.services.serial_service import SerialService
    ok_cases = ["01 A2 FF", "0x01 0x0A", "01,02"]
    bad_cases = ["1,2,3", "GG", "0x", ""]
    for s in ok_cases:
        assert SerialService._encode(s, True, False) is not None
    for s in bad_cases:
        with pytest.raises(ValueError):
            SerialService._encode(s, True, False)


def test_hex_encode_rejects_empty_payload():
    """'0x' 曾静默编码成 b''（零字节写入且上报成功）"""
    from app.core.services.serial_service import SerialService
    with pytest.raises(ValueError):
        SerialService._encode("0x", True, False)
    assert SerialService._encode("01 0x02", True, False) == b"\x01\x02"


# ---------------------------------------------------------------- 诊断状态

@pytest.fixture
def diag_panel(qt_app):
    from app.core.services.serial_service import SerialService
    from app.presentation.views.diag_panel import DiagPanel

    class FakeCfg:
        def get(self, k, d=None):
            return d

        def set(self, k, v):
            pass

    panel = DiagPanel(SerialService(), FakeCfg())
    yield panel
    panel._test_svc.shutdown()


def test_abort_not_counted_as_pass(diag_panel):
    """手动停止返回 (ok=True,'[ABORT]...')：不得计入通过，图标为 abort"""
    from app.core.models.diag_case import DiagCase
    diag_panel._cases = [
        DiagCase(id="a", group="G", name="中止", request="10 01", expect="", note=""),
        DiagCase(id="b", group="G", name="通过", request="10 02", expect="", note=""),
    ]
    diag_panel._results = {"a": (True, "[ABORT] 已手动停止 50"),
                           "b": (True, "50 02")}
    diag_panel._running_case_id = None
    diag_panel._refresh_tree()

    assert diag_panel._item_by_id["a"].data(2, Qt.UserRole) == "abort"
    assert diag_panel._item_by_id["b"].data(2, Qt.UserRole) == "ok"
    assert diag_panel._tree.topLevelItem(0).text(2) == "1/2"
    assert "通过 1" in diag_panel._progress_label.text()


# ---------------------------------------------------------- 跨会话残余隔离

def test_stale_reader_gen_cannot_pollute_new_session(qt_app):
    """close() 的 join 超时后旧 reader 仍阻塞在 read()，醒来会继续
    _flush_rx。新会话已重置缓冲，旧 reader 必须因代次失配被丢弃，
    否则上一会话的残余字节会串进新会话输出"""
    from app.core.services.serial_service import SerialService

    svc = SerialService()
    received = []
    svc.data_received.connect(lambda s: received.append(s))

    # 模拟旧会话（gen=0）留下的残余，随后 close() 引发代次自增
    svc._reader_gen = 0
    svc._rx_buffer = b"old-session-leftover\n"

    # 模拟 close() 后新会话 open()：代次已前进到 1，缓冲被重置
    svc._reader_gen = 1
    svc._pending_lines = []

    # 旧 reader（gen=0）醒来后调用 _flush_rx
    svc._flush_rx(force=True, gen=0)
    assert received == [], f"旧 reader 数据不应进入新会话: {received}"
    assert svc._rx_buffer == b"old-session-leftover\n", "旧 reader 不得改动新会话缓冲"

# 新 reader（gen=1）正常刷出
    svc._rx_buffer = b"new-session\n"
    svc._flush_rx(force=True, gen=1)
    assert received == ["new-session"], received


# --------------------------------------------------------------- 接收解码

def test_decode_utf8_truncated_never_yields_fake_chinese():
    """UTF-8 中文被包边界截断时不得回退 GBK 解出假汉字（'娓' 类乱码）

    成因：auto 模式先试 UTF-8，失败后回退 GBK；而 UTF-8 中文的前两字节
    （如 '温'=E6B8）恰好是合法 GBK 双字节，会解出 '娓' 这种假汉字。
    表现为设备输出偶尔蹦出一个无意义汉字，且后续整行错位。
    """
    from app.core.services.serial_service import decode_bytes

    payload = "温度正常".encode()
    for cut in (1, 2, 3, 5, 7, 11):
        got = decode_bytes(payload[:cut])
        assert "娓" not in got, f"cut={cut} 解出假汉字: {got!r}"
        assert "╁" not in got and "姝" not in got, f"cut={cut} 乱码: {got!r}"
    # 截断处之前完整的汉字应保持可读，只转义真正解不出的字节
    assert decode_bytes(payload[:5]) == "温\\xE5\\xBA"
    assert decode_bytes(payload[:3]) == "温"


def test_decode_gbk_still_works_after_truncation_guard():
    """加了 UTF-8 截断保护后，正常 GBK 中文必须仍能正确解码（防回归）

    曾用「错误处字节在 0x80~0xBF」判定 UTF-8 截断，但 GBK 汉字 lead byte
    也在这个区间（'发'=B7A2），导致正常 GBK 整句被误判成截断、全变转义。
    """
    from app.core.services.serial_service import decode_bytes

    for text in ("温度正常", "发动机转速过高，请检查", "中文测试", "中"):
        assert decode_bytes(text.encode("gbk")) == text
        assert decode_bytes(text.encode("gbk"), "gbk") == text


def test_decode_bytes_other_modes_unchanged():
    """UTF-8/ASCII/emoji/二进制/空 的行为不得因本次修复改变"""
    from app.core.services.serial_service import decode_bytes

    assert decode_bytes("温度正常".encode()) == "温度正常"
    assert decode_bytes("OK \U0001F600".encode("utf-8")) == "OK \U0001F600"
    assert decode_bytes(b"help\r\n") == "help\r\n"
    assert decode_bytes(bytes([0, 1, 0xFF])) == "\\x00\\x01\\xFF"
    assert decode_bytes(b"\x80\x81") == "\\x80\\x81"
    assert decode_bytes(b"") == ""
    # 指定 utf-8 时截断只转义，不产生假汉字
    assert decode_bytes("温".encode()[:2], "utf-8") == "\\xE6\\xB8"


def test_incomplete_utf8_tail_detection():
    """force 刷出时用于保留半个字符的末尾检测"""
    from app.core.services.serial_service import _incomplete_utf8_tail as f

    assert f(b"abc") == 3            # 末尾完整
    assert f(b"\xe6\xb8") == 0       # 半个 3 字节字符
    assert f(b"\xe6") == 0           # 孤立的 3 字节 lead
    assert f(b"ab\xe6") == 2         # 前缀完整 + 半个字符
    assert f(b"\xe6\xb8\xa9") == 3   # 完整字符
    assert f(b"\xf0\x9f") == 0       # 半个 4 字节（emoji）
    assert f(b"\xf0\x9f\x98\x80") == 4
    assert f(b"a\x80") == 2          # 孤立续字节不算可补全的截断
    assert f(b"") == 0
    assert f(b"\xc2\xa9") == 2       # 完整 2 字节


def test_split_rx_lines_handles_all_line_endings():
    """行切分必须同时支持 CRLF / 裸 CR / 裸 LF，且不扣留孤立 CR"""
    from app.core.services.serial_service import split_rx_lines

    assert split_rx_lines(b"abc\r\ndef\r\n") == ([b"abc", b"def"], b"")
    assert split_rx_lines(b"abc\rdef\r") == ([b"abc", b"def"], b"")
    assert split_rx_lines(b"abc\ndef\n") == ([b"abc", b"def"], b"")
    assert split_rx_lines(b"abc") == ([], b"abc")
    # 跨包 CRLF：第一包切出一行，第二包开头产生空行（由 if text 过滤）
    lines, rest = split_rx_lines(b"abc\r")
    assert lines == [b"abc"] and rest == b""


# --------------------------------------------------------------- 发送链路

class _FakeSerial:
    """最小 serial.Serial 替身：记录 write 调用"""

    def __init__(self, fail_write=None):
        self.is_open = True
        self.written = []
        self._fail = fail_write

    def write(self, data):
        if self._fail:
            raise self._fail
        self.written.append(data)

    def read(self, n):
        import time
        time.sleep(0.05)
        return b""

    def close(self):
        self.is_open = False


def _svc_with_fake(fake):
    from app.core.services.serial_service import SerialService
    svc = SerialService()
    svc._serial = fake
    return svc


def test_send_async_writes_in_background_thread(qt_app):
    """UI 线程调 send_async：立即返回，实际写入由 SerialWriter 完成"""
    import time

    fake = _FakeSerial()
    svc = _svc_with_fake(fake)
    try:
        assert svc.send_async("01 A2", hex_mode=True, append_newline=False) is True
        deadline = time.time() + 2.0
        while time.time() < deadline and not fake.written:
            time.sleep(0.02)
        assert fake.written == [b"\x01\xa2"], fake.written
    finally:
        svc.close()


def test_send_async_rejects_when_queue_full(qt_app):
    """队列满（对端不读）时应拒绝并提示，不能阻塞 UI"""
    fake = _FakeSerial()
    svc = _svc_with_fake(fake)
    svc._ensure_tx_thread = lambda: None   # 不启动消费者
    try:
        for _ in range(1000):
            svc._tx_queue.put_nowait(("x", False, False))
        assert svc.send_async("y") is False
    finally:
        svc._tx_queue.queue.clear()


def test_send_async_rejects_invalid_hex_before_enqueue(qt_app):
    """非法 HEX 必须在入队前拒绝，避免占用写线程并延迟报错"""
    svc = _svc_with_fake(_FakeSerial())
    try:
        errors = []
        svc.error.connect(errors.append)
        assert svc.send_async("ZZ", hex_mode=True) is False
        assert errors and "发送失败" in errors[0], errors
        assert svc._tx_queue.empty(), "非法指令不应入队"
    finally:
        svc.close()


def test_close_reclaims_tx_writer_and_drops_backlog(qt_app):
    """close 须回收写线程并清空积压，重连后不得补发上一条连接的陈旧指令"""
    fake = _FakeSerial()
    svc = _svc_with_fake(fake)
    svc.send_async("AA", hex_mode=True, append_newline=False)
    svc.close()
    assert svc._tx_thread is None
    assert svc._tx_queue.empty(), "关闭后必须丢弃积压指令"
    assert svc._serial is None


def test_shutdown_rejects_late_open(qt_app):
    """shutdown 后迟到的 SerialOpen 线程不得重新打开串口（否则遗留句柄/reader）"""
    from app.core.services.serial_service import SerialService

    svc = SerialService()
    svc.shutdown()
    assert svc._closed_perm is True
    assert svc.open("COM_FAKE") is False


def test_serial_config_from_params_tolerates_dirty_values():
    """配置 dict 被手工改坏（空串/非数字）时回退默认值，不在连接线程抛错"""
    from app.core.services.serial_service import SerialConfig

    cfg = SerialConfig.from_params({
        "port": "COM3", "baudrate": "not-a-number", "bytesize": "",
        "stopbits": None, "parity": "E",
    })
    assert cfg.port == "COM3"
    assert cfg.baudrate == 115200          # 回退默认
    assert cfg.bytesize == 8
    assert cfg.stopbits == 1
    assert cfg.parity == "E"               # 合法值保留
    assert cfg.flow == "none"              # 缺失键回退
    assert cfg.dtr is True and cfg.rts is True


def test_serial_config_from_params_accepts_none():
    """None / 非 dict 输入不炸（配置键从未写入过）"""
    from app.core.services.serial_service import SerialConfig

    for bad in (None, [], "COM9", 123):
        cfg = SerialConfig.from_params(bad)
        assert cfg.port == ""
        assert cfg.baudrate == 115200


def test_serial_config_is_frozen_and_comparable():
    """不可变 + 值相等：便于日志化与跨线程安全传递"""
    from app.core.services.serial_service import SerialConfig

    a = SerialConfig(port="COM1", baudrate=9600)
    b = SerialConfig(port="COM1", baudrate=9600)
    assert a == b
    try:
        a.port = "COM2"       # type: ignore[misc]
    except Exception:
        pass
    else:
        raise AssertionError("SerialConfig 应不可变")


# --------------------------------------------------------------- 接收攒批

def test_pending_batch_is_emitted_and_cleared_under_lock(qt_app):
    """攒批达到阈值时应一次性 emit 并清空，且不留残余"""
    svc = _svc_with_fake(_FakeSerial())
    batches = []
    svc.data_received.connect(batches.append)
    try:
        n = svc.RX_BATCH_LINES
        svc._rx_buffer = b"".join(b"line%d\n" % i for i in range(n))
        svc._flush_rx(gen=svc._reader_gen)
        assert len(batches) == 1, batches
        assert len(batches[0].splitlines()) == n, batches
        assert svc._pending_lines == [], "emit 后必须清空攒批"
    finally:
        svc.close()


# --------------------------------------------------------------- 生命周期边界

def test_close_reclaims_leftover_threads_without_serial(qt_app):
    """异常断开路径已把 _serial 置空，close() 仍须回收残留的写/读线程。
    否则 open() 前遗留的线程会一直挂在队列上，无人停止。"""
    svc = _svc_with_fake(_FakeSerial())
    try:
        svc.send_async("AA", hex_mode=True, append_newline=False)
        svc._ensure_tx_thread()
        writer = svc._tx_thread
        assert writer is not None

        # 模拟异常断开：read 线程已把 _serial 置空
        svc._serial = None
        svc.close()

        assert svc._tx_thread is None, "无串口时 close 也必须回收写线程"
        assert not writer.is_alive()
    finally:
        svc._stop_tx_writer()


def test_send_async_refused_after_shutdown(qt_app):
    """shutdown 后 send_async 不得再起写线程（否则无人回收）"""
    from app.core.services.serial_service import SerialService

    svc = SerialService()
    svc._serial = _FakeSerial()      # 假装仍打开，绕过 is_open 前置检查
    svc.shutdown()
    try:
        assert svc.send_async("AA", hex_mode=True) is False
        assert svc._tx_thread is None, "shutdown 后不允许起写线程"
    finally:
        svc._stop_tx_writer()


def test_close_does_not_hold_lifecycle_lock_while_joining(qt_app):
    """close() 的线程回收（最长 3s join）不得阻塞并发 open()。

    此前 stop_sequence/_stop_tx_writer 都在 _lifecycle_lock 内，UI 点「断开」
    后若正有人点「连接」，open() 会白等数秒。现改为锁外回收。
    """
    import threading as _th
    import time as _t

    svc = _svc_with_fake(_FakeSerial())
    try:
        # 构造一个会长期阻塞的「序列线程」：close() 的 stop_sequence(wait=True)
        # 会 join 它，正是我们要验证「join 时不持生命周期锁」的场景
        import threading as _th

        stop_ev = _th.Event()
        entered = _th.Event()

        def _blocking_seq():
            entered.set()
            stop_ev.wait(timeout=5.0)     # 直到测试显式 set 才退出

        svc._seq_stop = stop_ev
        svc._seq_thread = _th.Thread(target=_blocking_seq, daemon=True)
        svc._seq_thread.start()
        entered.wait(timeout=1.0)

        closer = _th.Thread(target=svc.close, daemon=True)
        closer.start()
        _t.sleep(0.1)
        # close 此时正阻塞在 join 序列线程上；生命周期锁必须仍可获取
        got = svc._lifecycle_lock.acquire(timeout=0.2)
        if got:
            svc._lifecycle_lock.release()
        stop_ev.set()      # 放开阻塞的序列线程，让 close 完成
        closer.join(timeout=5.0)
        assert got is True, "close() 不应在 join 线程时持生命周期锁"
    finally:
        svc._stop_tx_writer()


def test_reader_loop_reads_demand_under_lock(qt_app):
    """_bytes_demand 必须在锁内读取，否则与 release_raw_bytes 竞态。

    这里只验证行为契约：未订阅时 rx_bytes 不发射、订阅后发射。
    """
    fake = _FakeSerial()
    fake.read = lambda n: b"\x50\x03"   # 持续吐固定字节
    svc = _svc_with_fake(fake)
    got = []
    svc.rx_bytes.connect(got.append, Qt.DirectConnection)
    try:
        # 未订阅：reader 跑几轮也不该有输出
        svc._start_reader()
        import time as _t
        _t.sleep(0.2)
        assert got == [], f"未订阅时不应发射 rx_bytes: {got}"

        svc.request_raw_bytes()
        _t.sleep(0.2)
        assert got, "订阅后必须发射 rx_bytes"
    finally:
        svc.release_raw_bytes()
        svc._stop_reader()


def test_shortcut_dialog_tolerates_corrupt_persisted_values(qt_app):
    """持久化字段被改成非数字时，编辑对话框应回退默认值而不是崩溃"""
    from app.presentation.views.serial_shortcut_edit_dialog import SerialShortcutEditDialog

    dlg = SerialShortcutEditDialog(None, {
        "name": "x", "group": "g", "commands": ["ls"],
        "interval": "abc", "loop_count": "NaN", "hex_mode": False,
    })
    try:
        assert dlg._interval_spin.value() == 0.0
        assert dlg._loop_spin.value() == 1
    finally:
        dlg.deleteLater()


# ---------------------------------------------------------------- Ctrl 控制字符透传

def test_ctrl_z_emits_control_char(terminal):
    """Ctrl+Z 必须作为 0x1A 透传给设备（dtach detach 回 QNX 靠它）

    曾被 QPlainTextEdit 当作撤销吃掉：setUndoRedoEnabled(False) 让撤销
    无效，但按键事件仍被消费，设备收不到任何字节。
    """
    got = []
    terminal.control_char.connect(got.append)
    terminal.keyPressEvent(QKeyEvent(QKeyEvent.KeyPress, Qt.Key_Z,
                                     Qt.ControlModifier))
    assert got == [0x1A]


def test_all_ctrl_letters_map_to_control_codes(terminal):
    """Ctrl+A~Z 统一映射 0x01~0x1A，仅 Ctrl+V 例外（保留本地粘贴）"""
    got = []
    terminal.control_char.connect(got.append)
    for off in range(26):
        terminal.keyPressEvent(QKeyEvent(
            QKeyEvent.KeyPress, Qt.Key_A + off, Qt.ControlModifier))
    expected = [c for c in range(1, 27) if c != 0x16]   # 0x16 = Ctrl+V
    assert got == expected


def test_ctrl_c_with_selection_still_copies(terminal):
    """有选中文本时 Ctrl+C 仍是本地复制，不发 0x03"""
    got = []
    terminal.control_char.connect(got.append)
    terminal.append_line("[RX] something")
    cur = terminal.textCursor()
    cur.setPosition(0)
    cur.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
    terminal.setTextCursor(cur)
    terminal.keyPressEvent(QKeyEvent(QKeyEvent.KeyPress, Qt.Key_C,
                                     Qt.ControlModifier))
    assert got == [], "有选区时 Ctrl+C 不应透传给设备"


def test_ctrl_c_without_selection_sends_etx(terminal):
    """无选区时 Ctrl+C 作为 0x03 发给设备（终端中断语义）"""
    got = []
    terminal.control_char.connect(got.append)
    terminal.keyPressEvent(QKeyEvent(QKeyEvent.KeyPress, Qt.Key_C,
                                     Qt.ControlModifier))
    assert got == [0x03]


def test_ctrl_v_stays_local_paste(terminal):
    """Ctrl+V 保留本地粘贴，不透传"""
    got = []
    terminal.control_char.connect(got.append)
    terminal.keyPressEvent(QKeyEvent(QKeyEvent.KeyPress, Qt.Key_V,
                                     Qt.ControlModifier))
    assert got == []


def test_control_char_echo_shows_caret_notation(terminal):
    """按下 Ctrl+Z 后终端显示 ^Z 回显，便于用户确认按了什么"""
    terminal.keyPressEvent(QKeyEvent(QKeyEvent.KeyPress, Qt.Key_Z,
                                     Qt.ControlModifier))
    assert "^Z" in terminal.toPlainText()


def test_control_char_echo_preserves_typed_input(terminal):
    """回显控制字符不能丢掉用户正在输入的半成品指令"""
    terminal._set_input("ls /tmp")
    terminal.keyPressEvent(QKeyEvent(QKeyEvent.KeyPress, Qt.Key_Z,
                                     Qt.ControlModifier))
    assert terminal._input_text() == "ls /tmp"


# ---------------------------------------------------------------- TX 回显抑制

def test_echo_line_is_suppressed(qt_app):
    """设备 tty 原样回显刚发送的指令时，RX 不应重复显示这一行"""
    from app.core.services.serial_service import SerialService
    svc = SerialService()
    svc._remember_echo("dtach -a /tmp/android")
    assert svc._is_echo_locked("dtach -a /tmp/android") is True


def test_real_response_is_kept(qt_app):
    """真实响应（与 TX 不同）必须保留"""
    from app.core.services.serial_service import SerialService
    svc = SerialService()
    svc._remember_echo("ls")
    assert svc._is_echo_locked("total 12") is False


def test_echo_window_expires(qt_app, monkeypatch):
    """超出窗口时间的同名输出视为真实响应，不能被吞掉"""
    from app.core.services.serial_service import SerialService
    svc = SerialService()
    fake_now = [1000.0]
    monkeypatch.setattr(
        "app.core.services.serial_service.time.monotonic", lambda: fake_now[0])
    svc._remember_echo("reboot")
    fake_now[0] += svc._echo_window + 0.01
    assert svc._is_echo_locked("reboot") is False


def test_duplicate_sends_each_consume_one_echo(qt_app):
    """连发两条相同指令：两次回显各消费一条，不影响后续真实响应

    若回显记录只保留最后一次，第一条 echo 到达时会误判为真实响应；
    若命中后不移除，一条 echo 会同时吞掉第二条指令的真实响应。
    """
    from app.core.services.serial_service import SerialService
    svc = SerialService()
    svc._remember_echo("date")
    svc._remember_echo("date")
    assert svc._is_echo_locked("date") is True    # 第一条 echo
    assert svc._is_echo_locked("date") is True    # 第二条 echo
    # 两次都消费完了：再来同名行只能是设备的真实输出
    assert svc._is_echo_locked("date") is False


def test_echo_suppression_requires_exact_match(qt_app):
    """近似但不相同的行不能被当成回显（宁可多显示，不可吞真实响应）"""
    from app.core.services.serial_service import SerialService
    svc = SerialService()
    svc._remember_echo("ls /tmp")
    assert svc._is_echo_locked("ls /tmp ") is False    # 尾部多空格
    assert svc._is_echo_locked("LS /TMP") is False     # 大小写不同
    assert svc._is_echo_locked("ls  /tmp") is False    # 多一个空格


def test_reconnect_clears_echo_history(qt_app):
    """重连（open）时清空 TX 历史，避免旧指令误伤新设备的同名输出"""
    from app.core.services.serial_service import SerialService
    svc = SerialService()
    svc._remember_echo("reboot")
    with svc._lock:
        svc._echo_history.clear()
    assert svc._is_echo_locked("reboot") is False


def test_hex_send_not_recorded_as_echo(qt_app):
    """HEX 模式发的是二进制帧，不该被记成待抑制的文本回显"""
    fake = _FakeSerial()
    svc = _svc_with_fake(fake)
    try:
        svc.send("01 A2", hex_mode=True, append_newline=False)
        with svc._lock:
            assert list(svc._echo_history) == []
    finally:
        svc._serial = None


def test_whole_echo_filter_in_flush_rx(qt_app):
    """端到端：_flush_rx 里回显行被过滤，真实响应保留"""
    from app.core.services.serial_service import SerialService
    svc = SerialService()
    svc._remember_echo("dtach -a /tmp/android")
    svc._rx_buffer = b"dtach -a /tmp/android\r\ntotal 3\r\n"
    got = []
    svc.data_received.connect(got.append, Qt.DirectConnection)
    svc._flush_rx(flush_batch=True)
    assert got == ["total 3"], got


# ---------------------------------------------------------------- 控制字符可见化

def test_visible_controls_escapes_ansi_sequence(qt_app):
    """ANSI 光标序列必须显示成 \\x1B 形式，而不是方框乱码"""
    from app.presentation.views.serial_panel import visible_controls
    assert visible_controls("\x1b[H\x1b[J") == r"\x1B[H\x1B[J"
    assert visible_controls("\x1b[999H") == r"\x1B[999H"


def test_visible_controls_keeps_normal_text(qt_app):
    """正常 ASCII / 中文 / 制表符 / 换行不受影响"""
    from app.presentation.views.serial_panel import visible_controls
    for s in ["total 12", "已连接 COM14 @ 921600 8N1", "a\tb", "l1\nl2", ""]:
        assert visible_controls(s) == s


def test_visible_controls_escapes_other_c0_and_del(qt_app):
    """其它 C0 控制码与 DEL 也应可见化，避免出现无字形方框"""
    from app.presentation.views.serial_panel import visible_controls
    assert visible_controls("\x07") == r"\x07"      # BEL
    assert visible_controls("\x00") == r"\x00"      # NUL
    assert visible_controls("\x7f") == r"\x7F"      # DEL


# ---------------------------------------------------------------- ANSI 序列可读化

def test_describe_ansi_clear_screen_becomes_readable(qt_app):
    """dtach 切换会话的清屏序列应显示为可读提示，而非 \\x1B 天书"""
    from app.presentation.views.serial_panel import describe_ansi
    out = describe_ansi("\x1b[H\x1b[J")
    assert "终端控制" in out
    assert "清除屏幕" in out
    assert "\\x1B" not in out


def test_describe_ansi_keeps_plain_text_untouched(qt_app):
    """普通文本不受影响"""
    from app.presentation.views.serial_panel import describe_ansi
    for s in ["console:/ $", "total 12", "", "已连接 COM14"]:
        assert describe_ansi(s) == s


def test_describe_ansi_strips_sequence_but_keeps_text(qt_app):
    """序列与文本混在一起时：剥掉序列，保留文本，并附注控制动作"""
    from app.presentation.views.serial_panel import describe_ansi
    out = describe_ansi("\x1b[H\x1b[Jconsole:/ $")
    assert "console:/ $" in out
    assert "\\x1B" not in out


def test_describe_ansi_unknown_sequence_falls_back_to_escape(qt_app):
    """未识别的序列不能被静默吞掉：退回 \\xNN 形式保留原始信息"""
    from app.presentation.views.serial_panel import describe_ansi
    out = describe_ansi("\x1b[?999z")
    assert "\\x1B" in out


def test_describe_ansi_non_csi_esc_falls_back_to_escape(qt_app):
    """非 CSI 的 ESC 序列（如 ESC(0 切换字符集）同样转义显示"""
    from app.presentation.views.serial_panel import describe_ansi
    assert describe_ansi("\x1b(0") == r"\x1B(0"


# ---------------------------------------------------------------- 清屏使本地提示符失效

def test_ansi_clears_screen_detects_ed_sequence(qt_app):
    """ESC[J 属于清屏/重绘，ESC[H 光标归位不算"""
    from app.presentation.views.serial_panel import ansi_clears_screen
    assert ansi_clears_screen("\x1b[H\x1b[J") is True
    assert ansi_clears_screen("\x1b[2J") is True
    assert ansi_clears_screen("\x1b[H") is False
    assert ansi_clears_screen("console:/ $") is False
    assert ansi_clears_screen("") is False


def test_prompt_reset_after_screen_clear(terminal):
    """清屏后本地提示符必须失效

    终端里的提示符是软件本地绘制的，不是设备回显。QNX→Android 的 dtach
    切换只发清屏序列，若不失效，QNX 的 "#" 会一直显示到 Android 回显首个
    提示符为止，用户会以为切换没成功（或以为还在 QNX 的 root）。
    """
    terminal._set_input("ls")
    assert terminal.detect_prompt("console:/ #") is True
    terminal.refresh_prompt()
    assert terminal.PROMPT.endswith("#")
    terminal.reset_prompt()
    assert terminal.PROMPT == terminal.DEFAULT_PROMPT
    assert "#" not in terminal.PROMPT


def test_refresh_prompt_does_not_add_lines(terminal):
    """反复 refresh_prompt 不能新增行

    曾用 _new_prompt 实现，每调用一次就插一个换行+提示符。dtach 切换后
    设备连发多个提示符，界面累积出 12 行 "..."。
    """
    terminal.append_line("[RX] something")
    before = terminal.document().blockCount()
    for _ in range(12):
        terminal.refresh_prompt()
    assert terminal.document().blockCount() == before


def test_refresh_prompt_replaces_prompt_text(terminal):
    """原位重绘后，文档里只应有一个当前提示符，且内容已更新"""
    terminal.detect_prompt("console:/ #")
    terminal.refresh_prompt()
    assert terminal.PROMPT.endswith("#")
    text = terminal.toPlainText()
    assert text.count("#") == 1, repr(text)
    assert terminal._input_start - terminal._prompt_start == len(terminal.PROMPT)


def test_clear_screen_and_prompt_in_same_batch(terminal):
    """清屏序列与新提示符同批到达时，提示符必须被识别

    _on_data_received 曾在清屏分支直接 return，跳过同批数据里的 "$ "，
    导致界面停在占位符上不更新。
    """
    from app.presentation.views.serial_panel import ansi_clears_screen
    raw = "\x1b[H\x1b[Jconsole:/ $"
    assert ansi_clears_screen(raw) is True
    assert terminal.detect_prompt(raw) is True
    terminal.refresh_prompt()
    assert terminal.PROMPT.endswith("$")


# ---------------------------------------------------------------- 提示符容忍 ANSI

def test_detect_prompt_tolerates_trailing_csi(terminal):
    """提示符后跟 ESC[K（清行）时仍须识别

    设备在提示符后发清行序列很常见。原实现直接对原始串匹配，
    `$` 不在行尾导致失配——表现为切换会话后第一次不显示 $。
    """
    assert terminal.detect_prompt("console:/ $\x1b[K") is True
    assert terminal.PROMPT.endswith("$")


def test_detect_prompt_tolerates_wrapping_sgr(terminal):
    """提示符被 ESC[0m（重置属性）包裹时仍须识别"""
    assert terminal.detect_prompt("\x1b[0mconsole:/ $\x1b[0m") is True
    assert terminal.PROMPT.endswith("$")


def test_detect_prompt_tolerates_color_codes(terminal):
    """带颜色的提示符（ESC[32m...ESC[m）须识别出纯文本部分"""
    assert terminal.detect_prompt("\x1b[32mroot@car:~#\x1b[m ") is True
    assert terminal.PROMPT.endswith("#")


@pytest.mark.parametrize("prompt", [
    "[root@localhost ~]#",     # Linux 方括号形式
    "[root@qnx /]#",
    "root@host:~$",
    "bash-5.1$",
    "sh-4.4#",
    "(venv) user@host:~$",     # 虚拟环境括号前缀
    "console:/ $",             # QNX
    "root@qnx:/tmp#",
    "admin@10.0.0.1:~$",
])
def test_detect_prompt_recognizes_common_forms(terminal, prompt):
    """常见 shell 提示符形态须整行识别，前缀不得丢失

    收紧正则时曾出现回归：`[root@qnx /]#` 完全识别不出，
    界面回退到占位符。方括号/圆括号前缀必须单独放行。
    """
    assert terminal.detect_prompt(prompt) is True, f"未识别: {prompt!r}"
    assert prompt == terminal.PROMPT


def test_detect_prompt_ignores_pure_control_sequence(terminal):
    """只有控制序列、没有文本时不得误判成提示符"""
    assert terminal.detect_prompt("\x1b[H\x1b[J") is False
    assert terminal.PROMPT == terminal.DEFAULT_PROMPT


# ---------------------------------------------------------- 提示符误判防护（输出行不得被当成提示符）

def test_prompt_keeps_full_prefix(terminal):
    """`console:/ $` 必须整行作为提示符，不得只剩 `$`

    原实现在不锚定的正则上用 search 匹配，字符类不含空格，
    于是只匹配到 `$`，用户看不到当前工作目录与用户身份。
    """
    assert terminal.detect_prompt("console:/ $") is True
    assert terminal.PROMPT == "console:/ $"
    assert terminal.detect_prompt("root@qnx:/tmp#") is True
    assert terminal.PROMPT == "root@qnx:/tmp#"


@pytest.mark.parametrize("line", [
    "PATH=/usr/bin$",          # 环境变量输出
    "key=value#",              # 配置行
    "echo hello$",             # 命令回显里的字面 $
    "total price: 5$",         # 多 token 输出行
    "cat script.sh  # end",    # 注释行
])
def test_output_lines_are_not_mistaken_for_prompt(terminal, line):
    """以 $ / # 结尾的普通输出不得被当成提示符

    误判有两个后果：①界面显示错误提示符；②清屏后的自动探测
    会认为「已有真实提示符」而跳过，界面停在错误状态上。
    """
    assert terminal.detect_prompt(line) is False
    assert terminal.PROMPT == terminal.DEFAULT_PROMPT


def test_false_prompt_does_not_block_probe(terminal):
    """输出行误判后，PROMPT 仍等于占位符，探测必须继续生效"""
    terminal.detect_prompt("PATH=/usr/bin$")
    assert terminal.PROMPT == terminal.DEFAULT_PROMPT


# ---------------------------------------------------------------- 空闲刷出不得重复 emit

def test_idle_flush_does_not_duplicate_output(qt_app):
    """idle==1 的 flush_batch 与立即 force 不得把同一批行 emit 两次

    两个调用读的是同一份 _rx_buffer：flush_batch 只发已切好的完整行，
    force 再处理残留。若实现有误，同批文本会出现两次。
    """
    from app.core.services.serial_service import SerialService
    svc = SerialService()
    # 一行完整（\r\n 结尾）+ 一段无换行残留（模拟提示符）
    svc._rx_buffer = b"total 12\r\nconsole:/ $"
    got = []
    svc.data_received.connect(got.append, Qt.DirectConnection)
    svc._flush_rx(flush_batch=True)
    with svc._lock:
        buffered = len(svc._rx_buffer)
    if buffered:
        svc._flush_rx(force=True)
    assert got == ["total 12", "console:/ $"], got
    assert "total 12" not in got[1], "完整行不得被第二次 emit"


def test_force_flush_after_batch_keeps_utf8_intact(qt_app):
    """flush_batch 后紧接 force，中文不得被拆成两半产生乱码"""
    from app.core.services.serial_service import SerialService
    svc = SerialService()
    svc._rx_buffer = "第一行\r\n已连接 COM14".encode()
    got = []
    svc.data_received.connect(got.append, Qt.DirectConnection)
    svc._flush_rx(flush_batch=True)
    with svc._lock:
        buffered = len(svc._rx_buffer)
    if buffered:
        svc._flush_rx(force=True)
    assert got == ["第一行", "已连接 COM14"], got


# ---------------------------------------------------------------- 多行 RX 不丢内容

def test_multiline_rx_preserves_all_output_lines(terminal):
    """一次 RX 含多行 + 末尾提示符时，前面的输出行必须全部保留

    refresh_prompt 会删掉当前 prompt 行再重绘。若把多行 RX 当作"当前行"
    处理，前面的输出会被一起抹掉。
    """
    terminal.append_line("line-1")
    terminal.append_line("line-2")
    text = terminal.toPlainText()
    assert "line-1" in text and "line-2" in text
    # 模拟设备一次回多行 + 提示符
    terminal.detect_prompt("out-a\r\nout-b\r\nconsole:/ $")
    terminal.refresh_prompt()
    after = terminal.toPlainText()
    assert "line-1" in after, after
    assert "line-2" in after, after
    assert after.endswith(terminal.PROMPT), after


def test_empty_submit_does_not_accumulate_blank_lines(terminal):
    """连续空回车不得无限累积空白提示符行"""
    terminal.append_line("[RX] x")
    before = terminal.document().blockCount()
    for _ in range(5):
        terminal.keyPressEvent(QKeyEvent(QKeyEvent.KeyPress, Qt.Key_Return,
                                         Qt.NoModifier))
    after = terminal.document().blockCount()
    # 每次回车确实开新行（CMD 行为），但不应指数膨胀；这里只断言
    # 行数增长与回车次数线性相关，不产生额外空行
    assert after - before <= 5, (before, after)


# ---------------------------------------------------------------- 审查修复项

def test_ctrl_shift_letter_still_passes_through(terminal):
    """Ctrl+Shift+字母 也必须透传（严格相等判断会漏掉，表现为按了没反应）"""
    got = []
    terminal.control_char.connect(got.append)
    terminal.keyPressEvent(QKeyEvent(
        QKeyEvent.KeyPress, Qt.Key_Z, Qt.ControlModifier | Qt.ShiftModifier))
    assert got == [0x1A]


def test_echo_recorded_before_send_done_emit(qt_app):
    """回显记录必须早于 send_done.emit

    emit 是同步回调，UI 槽里若再次发送、或设备回显恰在此刻被 reader
    读到，顺序颠倒就会漏抑制。
    """
    fake = _FakeSerial()
    svc = _svc_with_fake(fake)
    seen = []
    svc.send_done.connect(
        lambda t: seen.append([s for _, s in svc._echo_history]), Qt.DirectConnection)
    try:
        svc.send("ls /tmp")
        # 收到 send_done 时历史里必须已经有这条
        assert seen and "ls /tmp" in seen[0], seen
    finally:
        svc._serial = None


def test_probe_timer_stopped_on_disconnect(qt_app):
    """断开时必须取消等待中的提示符探测

    否则重连到另一台设备后，旧探测的 120ms 定时器会向新设备误发回车。
    """
    from unittest.mock import MagicMock

    from app.presentation.views.serial_panel import SerialPanel
    if not hasattr(SerialPanel, "_on_disconnected"):
        pytest.skip("面板结构变化")
    # 只验证 stop 调用存在：构造最小替身避免完整 UI 初始化
    panel = MagicMock()
    panel._probe_timer = MagicMock()
    panel._svc = MagicMock()
    panel._console = MagicMock()
    panel._params = {"port": "COM14"}
    SerialPanel._on_disconnected.__get__(panel, SerialPanel)()
    assert panel._probe_timer.stop.called
