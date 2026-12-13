"""ScrcpyService 离线单元验证：v1.25 协议常量、消息打包、帧头/AVCC 解析

导入路径统一由 conftest.py 的 sys.path 设置提供。

触摸消息布局测试改为行为级：通过 socketpair 捕获 _inject_touch_bytes
实际写入 socket 的字节做断言（mock 侵入最小的 sock 层，比 mock 大段
服务内部更稳健）。帧头标志位为纯协议常量组合（生产代码在视频流解析
时逐字节 recv，需 socket 流环境，此处保留布局文档化断言并注明性质）。
"""
import contextlib
import socket
import struct
from typing import ClassVar

from app.core.services.scrcpy_service import (
    JAR_V32,
    JAR_V125,
    PACKET_FLAG_CONFIG,
    PACKET_FLAG_KEY_FRAME,
    SERVER_CLASSNAME,
    TYPE_INJECT_TOUCH_EVENT,
    ScrcpyService,
)


def _make_service(tmp_config, qt_app):
    from app.core.services.adb_service import AdbService
    adb = AdbService(tmp_config)
    return ScrcpyService(adb)


class _FakeSock:
    """最小 socket 替身：记录 sendall 写入的字节"""

    def __init__(self):
        self.sent = b""

    def sendall(self, data):
        self.sent += data


def _inject_and_capture(svc, action, x, y, **kw):
    """在受控 socket 上执行 _inject_touch_bytes，返回写入的完整消息"""
    fake = _FakeSock()
    svc._ctrl_sock = fake
    assert svc._inject_touch_bytes(action, x, y, **kw) is True
    return fake.sent


def test_touch_message_layout(tmp_config, qt_app):
    """v1.25 触摸控制消息：28 字节（含 4B buttons），字段顺序符合
    v2.x ControlMessageReader：
    type(1) action(1) pointerId(8) x(4) y(4)
    screenWidth(2) screenHeight(2) pressure(2) buttons(4)
    """
    svc = _make_service(tmp_config, qt_app)
    svc._proto = "1.25"  # v1.25 vendor 魔改 jar：v2.x 代码构建，读 28B
    msg = _inject_and_capture(svc, 0, 100, 200)  # ACTION_DOWN

    assert len(msg) == 28, f"消息长度 {len(msg)} != 28"
    assert msg[0] == TYPE_INJECT_TOUCH_EVENT
    assert msg[1] == 0  # ACTION_DOWN
    assert struct.unpack_from(">q", msg, 2)[0] == -1   # pointer_id（默认 -1）
    assert struct.unpack_from(">i", msg, 10)[0] == 100  # x
    assert struct.unpack_from(">i", msg, 14)[0] == 200  # y
    # screenWidth/screenHeight 未知分辨率时为 0（坐标映射由 panel 提供）
    assert struct.unpack_from(">H", msg, 18)[0] == 0
    assert struct.unpack_from(">H", msg, 20)[0] == 0
    assert struct.unpack_from(">H", msg, 22)[0] == 0xFFFF  # pressure=1.0 → 满量程
    assert struct.unpack_from(">I", msg, 24)[0] == 1      # buttons=1（SDK<36 组合）


def test_touch_message_v32_layout(tmp_config, qt_app):
    """v3.2 触摸消息：32 字节（actionButton 4B 在 buttons 之前）"""
    svc = _make_service(tmp_config, qt_app)
    svc._proto = "3.2"
    msg = _inject_and_capture(svc, 0, 10, 20)
    assert len(msg) == 32, f"v3.2 消息长度 {len(msg)} != 32"
    assert struct.unpack_from(">i", msg, 24)[0] == 0   # actionButton（手指注入=0）
    assert struct.unpack_from(">I", msg, 28)[0] == 1   # buttons


def test_touch_sdk36_semantics(tmp_config, qt_app):
    """SDK>=36：pointerId 非负 + buttons=0；ACTION_UP 时 pressure=0"""
    svc = _make_service(tmp_config, qt_app)
    svc._proto = "3.2"
    svc._dev_sdk = 36
    down = _inject_and_capture(svc, 0, 10, 20)
    assert struct.unpack_from(">q", down, 2)[0] >= 0
    assert struct.unpack_from(">I", down, 28)[0] == 0  # buttons=0
    up = _inject_and_capture(svc, 1, 10, 20)
    assert struct.unpack_from(">H", up, 22)[0] == 0   # UP 时 pressure=0


def test_frame_header_flags():
    """v1.25 帧头：8B PTS（高位 flags）+ 4B size。
    注：帧头剥离发生在 _video_worker 的流式 recv 路径（需 socket 流环境），
    此处为协议常量的文档化布局断言，非生产函数行为级测试。"""
    header = struct.pack(">QI", PACKET_FLAG_CONFIG, 100)
    pts, size = struct.unpack(">QI", header)
    assert size == 100
    assert bool(pts & PACKET_FLAG_CONFIG) is True
    assert bool(pts & PACKET_FLAG_KEY_FRAME) is False
    header2 = struct.pack(">QI", PACKET_FLAG_KEY_FRAME | 12345, 500)
    pts2, size2 = struct.unpack(">QI", header2)
    assert size2 == 500
    assert bool(pts2 & PACKET_FLAG_CONFIG) is False
    assert bool(pts2 & PACKET_FLAG_KEY_FRAME) is True
    assert pts2 & 0x3FFFFFFFFFFFFFFF == 12345  # PTS 本体不受影响


def test_avcc_to_annexb():
    """AVCC 长度前缀格式应转成 Annex-B 起始码"""
    nal1 = b"\x67" + b"\x11" * 8   # 伪 SPS
    nal2 = b"\x68" + b"\x22" * 4   # 伪 PPS
    avcc = struct.pack(">I", len(nal1)) + nal1 + struct.pack(">I", len(nal2)) + nal2
    annexb = ScrcpyService._avcc_to_annexb(avcc)
    assert annexb.startswith(b"\x00\x00\x00\x01\x67")
    assert b"\x00\x00\x00\x01\x68" in annexb
    # 非 AVCC 数据原样返回
    raw = b"\x00\x00\x00\x01\x67abc"
    assert ScrcpyService._avcc_to_annexb(raw) == raw


def test_find_nal_type():
    """能从 AVCC 和 Annex-B 两种格式找到 SPS(7)/PPS(8)"""
    sps = b"\x67" + b"\x00" * 6
    pps = b"\x68" + b"\x00" * 3
    avcc = struct.pack(">I", len(sps)) + sps + struct.pack(">I", len(pps)) + pps
    assert ScrcpyService._find_nal_type(avcc, 7) is not None
    assert ScrcpyService._find_nal_type(avcc, 8) is not None
    annexb = b"\x00\x00\x00\x01" + sps + b"\x00\x00\x00\x01" + pps
    assert ScrcpyService._find_nal_type(annexb, 7) is not None
    # IDR(5) 不存在
    assert ScrcpyService._find_nal_type(avcc, 5) is None


def test_recv_exact_eof():
    """EOF 时抛 ConnectionError"""
    a, b = socket.socketpair()
    a.close()  # 对端关闭
    try:
        ScrcpyService._recv_exact(b, 4)
        assert False, "应抛 ConnectionError"
    except ConnectionError:
        pass
    finally:
        b.close()


def test_signals_present():
    """ScrcpyService 必须具备面板依赖的全部对外信号"""
    required = {"frame_ready", "fps_changed", "started", "stopped",
                "error", "resolution_detected"}
    sig_type = type(ScrcpyService.started)  # PySide6 SignalInstance
    s2 = {s for s in dir(ScrcpyService) if not s.startswith("_") and
          isinstance(getattr(ScrcpyService, s, None), sig_type)}
    missing = required - s2
    assert not missing, f"ScrcpyService 缺少信号: {missing}"


def test_server_version_param(tmp_config, qt_app):
    """启动参数必须是 key=value 且首参为版本号（Server.java 校验）

    _build_server_args 是纯函数，直接调用并解析其返回的命令行做行为断言。
    """
    svc = _make_service(tmp_config, qt_app)
    svc._scid = "0123abcd"
    # 协议 jar 元组：(本地路径, 设备路径, 版本号)
    assert JAR_V125[2] == "1.25"
    assert JAR_V32[2] == "3.2"

    def params_of(version):
        argv = svc._build_server_args(
            "/fake/adb", "SERIAL", version, "/dev/f.jar", 3, 30, 1280,
            8_000_000, "h264")
        # 返回 ["/fake/adb", "-s", "SERIAL", "shell", "<CLASSPATH=... app_process ...>"]
        assert argv[:4] == ["/fake/adb", "-s", "SERIAL", "shell"]
        shell_cmd = argv[4]
        _head, _, tail = shell_cmd.partition(SERVER_CLASSNAME)
        # 首个参数（版本号）必须紧跟在主类之后，且每个 token 都是 key=value
        tokens = tail.split()
        assert tokens[0] == version, f"首参必须是版本号，实际 {tokens[0]!r}"
        for t in tokens[1:]:
            assert "=" in t, f"参数不是 key=value: {t!r}"
        return dict(t.split("=", 1) for t in tokens[1:]), shell_cmd

    # v1.25：码率项为 bit_rate；无 scid/video_codec（老 server 不认识）
    p125, _ = params_of("1.25")
    assert p125["bit_rate"] == "8000000"
    assert "video_bit_rate" not in p125
    assert "scid" not in p125
    assert "video_codec" not in p125

    # v3.2：码率项改名为 video_bit_rate，且带 scid / video_codec
    p32, _ = params_of("3.2")
    assert p32["video_bit_rate"] == "8000000"
    assert "bit_rate" not in p32
    assert p32["scid"] == "0123abcd"
    assert p32["video_codec"] == "h264"
    assert p32["send_codec_meta"] == "true"

    # 两版本共有项
    for params in (p125, p32):
        assert params["tunnel_forward"] == "true"
        assert params["max_size"] == "1280"
        assert params["max_fps"] == "30"
        assert params["send_dummy_byte"] == "true"
        assert params["send_frame_meta"] == "true"
        assert params["clipboard_autosync"] == "false"
        # 未知 key 会让 server 启动即退出，dex 常量池无此参数
        assert "i_frame_interval" not in params

    # display_id 按整数写入；device 为空时无 -s；fps=0 不设上限
    assert p125["display_id"] == "3"
    assert p32["display_id"] == "3"
    argv = svc._build_server_args(
        "/fake/adb", None, "3.2", "/dev/f.jar", None, 0, 0, 1, "h264")
    assert argv[:2] == ["/fake/adb", "shell"], "device 为空时不应有 -s"
    assert len(argv) == 3, f"无设备时应为 [adb, shell, cmd]，实际 {argv}"
    cmd = argv[2]
    assert "display_id=" not in cmd, "display_id 为 None 时不应出现"
    assert "max_fps=" not in cmd, "target_fps=0 时不设上限"
    assert "max_size=0" in cmd, "max_size=0 表示原始分辨率"


def test_fps_clamped_to_30(tmp_config, qt_app):
    """帧率固定 30：任何更高请求都必须被夹回，不得下发到设备

    60 帧实测点击响应劣于 30 帧（设备编码器与呈现链路积压），UI 已
    移除选择项。此处锁死服务侧的两道夹取，防止回归：
    1. _resolve_start_params（配置/显式传参入口）
    2. _build_server_args（直接构造命令行的低层入口）
    """
    svc = _make_service(tmp_config, qt_app)
    svc._scid = "0123abcd"

    # 1. 显式传 60 → 夹到 30
    fps, _size, _br = svc._resolve_start_params(60, 0, None)
    assert fps == 30, f"显式传 60 应夹到 30，实际 {fps}"
    # 1b. 显式传 120 → 同样夹到 30
    fps, _size, _br = svc._resolve_start_params(120, 0, None)
    assert fps == 30, f"显式传 120 应夹到 30，实际 {fps}"
    # 1c. 30 本身不受影响；更低值（如 15）也应保持不放大
    assert svc._resolve_start_params(30, 0, None)[0] == 30
    assert svc._resolve_start_params(15, 0, None)[0] == 15, \
        "夹取只限上限，不应放大用户显式指定的低帧率"

    # 2. 低层入口同样夹取（绕过 _resolve_start_params 的路径）
    for requested in (60, 120):
        argv = svc._build_server_args(
            "/fake/adb", "SERIAL", "3.2", "/dev/f.jar", None,
            requested, 0, 8_000_000, "h264")
        cmd = argv[-1]
        assert "max_fps=30" in cmd, \
            f"请求 {requested} 时必须下发 max_fps=30，实际命令: {cmd}"
        assert f"max_fps={requested}" not in cmd


def test_deep_upgrade_apis(tmp_config, qt_app):
    """深度升级后的新接口/信号/行为验证

    全部为行为级：信号/接口存在性、候选表、config 包状态机、
    丢帧策略、帧转换的 buffer 保活。不再断言源码文本。
    """
    # 1. 新信号 stats_changed 存在
    assert hasattr(ScrcpyService, "stats_changed")
    # 2. 流式拖动接口存在
    for name in ("send_motion_start", "send_motion_move", "send_motion_stop"):
        assert hasattr(ScrcpyService, name), f"缺少 {name}"
    # 3. 硬解候选字典
    assert ScrcpyService.HW_DECODER_CANDIDATES["h264"] == ["h264_cuvid", "h264_qsv"]
    assert ScrcpyService.HW_DECODER_CANDIDATES["hevc"] == ["hevc_cuvid", "hevc_qsv"]

    svc = _make_service(tmp_config, qt_app)

    # 4. config 包状态机（_handle_config_packet）
    #    4a. 首个 config：解码器未就绪 -> 累积到 pending_meta
    codec, pending = svc._handle_config_packet(b"SPS1", None, b"")
    assert codec is None and pending == b"SPS1"
    #    4b. 同一 config 重复到达：重置而非追加（防无限增长）
    codec, pending = svc._handle_config_packet(b"SPS1", None, b"SPS1")
    assert pending == b"SPS1", f"重复 config 应重置，实际 {pending!r}"
    #    4c. 解码器已就绪 + 新 config：关闭旧解码器并要求重建
    closed = []
    svc._close_codec = lambda c: closed.append(c)
    fake_codec = object()
    codec, pending = svc._handle_config_packet(b"SPS2", fake_codec, b"SPS1")
    assert codec is None, "新 config 必须让 codec 置 None 触发重建"
    assert pending == b"SPS2", "旧缓冲应丢弃，只保留触发重建的新 config"
    assert closed == [fake_codec], "旧解码器必须被关闭，否则句柄泄漏"
    #    4d. 累积超过 1MB 时重置，防止 MB 级膨胀
    big = b"x" * (512 * 1024)
    codec, pending = svc._handle_config_packet(big, None, big)
    assert len(pending) <= len(big), "超限时应重置为最新一份而非继续累加"

    # 5. 丢帧策略（_display_decoded_frames）：只丢昂贵的转换，fps 计数照常
    shown = []
    svc._frame_to_qimage = lambda f, raw=False: shown.append(raw) or "img"
    svc._frame_pending = True
    svc._skipped_count = 0
    svc._disp_w = svc._disp_h = 0
    class _F:  # 最小帧替身
        width = height = 2
    # 5a. 首帧允许显示（_frame_pending=True 时消费）
    #     显示帧 + 每 30 帧一次的全分辨率缓存帧各调用一次 _frame_to_qimage
    fc, ft = svc._display_decoded_frames([_F()], 0, 0.0)
    assert len(shown) == 2, f"首帧应显示并附带一次全分辨率缓存，实际 {len(shown)}"
    assert True in shown, "必须有一次 raw=True 的全分辨率缓存"
    shown.clear()
    # 5b. 紧接着的帧被丢弃（GUI 未消费），不进入昂贵的转换
    fc, ft = svc._display_decoded_frames([_F()], fc, ft)
    assert shown == [], "GUI 未消费时应丢帧，完全不调用 _frame_to_qimage"
    # 5c. 连续丢满 30 帧后强制显示一帧保活
    for _ in range(30):
        fc, ft = svc._display_decoded_frames([_F()], fc, ft)
    assert shown, "连续丢 30 帧后应强制显示一帧保活"

    # 6. _frame_to_qimage：bytes 引用挂在 img 上保活（无第二次全量 copy）
    del svc.__dict__["_frame_to_qimage"]   # 撤掉上面的替身，用真实实现
    class _Plane:
        line_size = 8
        @staticmethod
        def __bytes__():
            return b"\x00" * 16
    class _Bgra:
        planes: ClassVar[list] = [_Plane()]
        width = 2
        height = 2
    class _Frame:
        width = height = 2
        def reformat(self, **kw):
            return _Bgra()
    img = svc._frame_to_qimage(_Frame(), raw=True)
    assert img is not None and not img.isNull()
    assert hasattr(img, "_buf_ref"), "QImage 必须持有 bytes 引用，否则悬垂指针"
    assert isinstance(img._buf_ref, bytes) and len(img._buf_ref) == 16

    # 7. stop() 的会话失效语义：置 _running=False 并递增代次
    #    （后续线程/worker 靠代次失配自行退出，等价于原文本断言
    #     "_join_threads 在 stop 里" 想保证的"退出后线程不会继续跑"）
    svc._running = True
    gen_before = svc._generation
    with contextlib.suppress(Exception):
        svc.stop()
    assert svc._running is False, "stop 后必须置 _running=False"
    assert svc._generation == gen_before + 1, "stop 必须递增代次使旧 worker 失配退出"
    assert svc._threads == [], "stop 后线程登记表必须清空（防长期累积）"
    assert svc._server_proc is None, "stop 后不应残留 server 进程引用"


def test_motion_message_layout(tmp_config, qt_app):
    """流式拖动三种事件注入正确的 ACTION 码（行为级，捕获 socket 字节）"""
    svc = _make_service(tmp_config, qt_app)
    # send_motion_* 在 _running=False 时直接返回，手动置位以走注入路径
    svc._running = True
    try:
        svc._proto = "1.25"
        fake = _FakeSock()
        svc._ctrl_sock = fake
        svc.send_motion_start(None, 10, 20)
        svc.send_motion_move(None, 11, 21)
        svc.send_motion_stop(None, 12, 22)
        msgs = [fake.sent[i:i + 28] for i in range(0, len(fake.sent), 28)]
        assert len(msgs) == 3
        assert msgs[0][1] == 0  # start → ACTION_DOWN
        assert msgs[1][1] == 2  # move  → ACTION_MOVE
        assert msgs[2][1] == 1  # stop  → ACTION_UP
    finally:
        svc._running = False
        svc._ctrl_sock = None


# ---------------------------------------------------------- 空错误消息回归

def test_validate_codec_returns_none_on_success():
    """校验通过必须返回 None，不能返回空串。

    回归点：曾返回 ""，而 start() 的 finally 用 `is not None` 判断是否
    emit error——于是每次成功启动都多发一条空错误消息，_on_error 收到
    后调 stop() 把刚启动的会话代次作废，表现为每次点「开始」都失败在
    "端口分配阶段发现会话过期"，投屏完全不可用。
    """
    import os

    from app.core.services.scrcpy_service import JAR_V32, ScrcpyService

    svc = ScrcpyService.__new__(ScrcpyService)
    # h264 永远合法（只要有一个 jar 存在）
    codec, err = svc._validate_codec("h264")
    assert codec == "h264"
    if os.path.isfile(JAR_V32[0]):
        assert err is None, f"校验通过必须返回 None，实际 {err!r}"

    # 非法编码必须返回非空消息
    codec, err = svc._validate_codec("av1")
    assert codec == "av1"
    assert err, "非法编码必须给出错误消息"


def test_start_success_emits_no_error(tmp_config, qt_app, monkeypatch):
    """成功启动路径不得 emit error 信号。

    空消息会让 UI 的 _on_error 调 stop()，把启动中的会话作废。
    这里用替身拦掉真实网络/子进程，只验证信号语义。
    """
    from app.core.services.adb_service import AdbService
    from app.core.services.scrcpy_service import ScrcpyService

    svc = ScrcpyService(AdbService(tmp_config))
    errors = []
    svc.error.connect(lambda m: errors.append(m))

    # 拦掉真实启动：worker 什么都不做（模拟"尚未报错"的成功路径）
    monkeypatch.setattr(svc._adb, "resolve_adb_path", lambda: "/fake/adb")
    monkeypatch.setattr(svc, "_startup_worker", lambda *a, **k: None)

    svc.start(device="SERIAL")

    assert errors == [], f"成功启动不应 emit error，实际收到 {errors!r}"
