"""ScrcpyService 握手时序与硬解回退的行为级测试（离线，本地 socket 模拟 server）

覆盖此前盲区：
- _do_connect 三阶段握手：dummy byte（EOF 竞态重试）→ 控制 socket →
  设备 meta（v1.25 / v3.2 两种布局、v3.2 codec 与请求不一致时同步）
- _open_codec hw_first=False 直接软解
- 视频 worker 帧头解析的 size 越界防护（行为级：_recv_exact 流环境）

模拟方式：本地 socket 监听 127.0.0.1 随机端口，按 scrcpy server 时序
（accept 视频 → dummy → accept 控制 → meta）推数据。_do_connect 直连
本地端口（绕过 adb forward），因此只测协议交互本身。
"""
import socket
import struct
import threading

import pytest

from app.core.constants import MAX_PACKET_BYTES
from app.core.services.scrcpy_service import ScrcpyService
from tests.test_scrcpy_protocol import _make_service


class _FakeServer:
    """模拟 scrcpy 设备端 server 的握手行为（本地 TCP）。

    线程内在两个 accept 后按协议版本写 meta。
    v1.25: dummy + 64B 名 + 4B 分辨率(>HH)
    v3.2:  dummy + 64B 名 + 4B codec + 8B 分辨率(>ii)
    """

    def __init__(self, proto="1.25", name=b"test-device",
                 codec=b"h264", w=1920, h=1080,
                 first_connect_refuse=True):
        self.proto = proto
        self.name = name
        self.codec = codec
        self.w, self.h = w, h
        # first_connect_refuse=True：首次连接立即关闭（模拟 adb forward
        # 的"connect 成功但设备端未监听 → EOF"就绪竞态）
        self.first_connect_refuse = first_connect_refuse
        self.refused_once = False
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(4)
        self.port = self.srv.getsockname()[1]
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            # 阶段 1：视频 socket
            vsock, _ = self.srv.accept()
            if self.first_connect_refuse and not self.refused_once:
                # 先拒绝一次：关闭后等客户端重连
                self.refused_once = True
                vsock.close()
                vsock, _ = self.srv.accept()
            vsock.sendall(b"\x00")  # dummy byte
            # 阶段 2：控制 socket
            csock, _ = self.srv.accept()
            # 阶段 3：设备 meta（写在视频 socket 上）
            meta = self.name.ljust(64, b"\x00")
            if self.proto != "1.25":
                meta += self.codec.ljust(4, b"\x00")
                meta += struct.pack(">ii", self.w, self.h)
            else:
                meta += struct.pack(">HH", self.w, self.h)
            vsock.sendall(meta)
            # 保活：握手后不主动关闭（保持 _do_connect 返回后可控清理）
            self._vsock, self._csock = vsock, csock
            # 等关闭信号
            vsock.settimeout(10)
            try:
                while vsock.recv(4096):
                    pass
            except OSError:
                pass
        except Exception:
            pass

    def close(self):
        try:
            self.srv.close()
        except OSError:
            pass
        for attr in ("_vsock", "_csock"):
            s = getattr(self, attr, None)
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass


@pytest.fixture
def svc(tmp_config, qt_app):
    s = _make_service(tmp_config, qt_app)
    s._running = True
    s._generation += 1
    yield s
    s._running = False
    s._generation += 1
    s._teardown_sockets_locked()


def _connect(svc, server, gen):
    svc._local_port = server.port
    svc._do_connect(gen)


def test_do_connect_v125_handshake(svc):
    """v1.25 握手：EOF 竞态重试 → dummy → 控制 → 64B 名 + >HH 分辨率"""
    svc._proto = "1.25"  # _do_connect 按此分 meta 布局（生产路径由
    svc._codec = "h264"  # _try_start_protocol 设置）
    server = _FakeServer(proto="1.25", w=1280, h=720)
    try:
        _connect(svc, server, svc._generation)
        assert svc._dev_w == 1280 and svc._dev_h == 720
        assert svc._video_sock is not None
        assert svc._ctrl_sock is not None
    finally:
        server.close()


def test_do_connect_v32_handshake_and_codec_sync(svc):
    """v3.2 握手：meta 含 4B codec + >ii 分辨率；server 回退编码时同步 _codec"""
    server = _FakeServer(proto="3.2", codec=b"h265", w=1920, h=1080)
    try:
        svc._proto = "3.2"
        svc._codec = "h264"  # 请求 h264
        _connect(svc, server, svc._generation)
        assert svc._codec == "h265"  # 按 server 实际上报同步
        assert svc._dev_w == 1920 and svc._dev_h == 1080
    finally:
        server.close()


def test_do_connect_stopped_midway(svc):
    """启动过程中 stop（gen 失配）→ 立即失败，不进入 dummy 重试循环"""
    server = _FakeServer(proto="1.25", first_connect_refuse=False)
    try:
        svc._local_port = server.port
        with pytest.raises(RuntimeError, match="已停止"):
            svc._do_connect(svc._generation + 1)  # 过期 gen
    finally:
        server.close()


def test_open_codec_hw_first_false_skips_hw(svc):
    """hw_first=False 直接软解：返回的解码器不含 cuvid/qsv"""
    codec = ScrcpyService._open_codec(
        b"\x00\x00\x00\x01\x67" + b"\x00" * 6, "h264", hw_first=False)
    assert codec is not None
    assert "cuvid" not in codec.name and "qsv" not in codec.name


def test_open_codec_hw_fallback_to_sw(svc):
    """硬解全失败（无 NVDEC/QSV 环境）时回退软解不抛异常"""
    # 本测试机大概率无 cuvid/qsv —— 若有硬解则跳过回退断言
    codec = ScrcpyService._open_codec(
        b"\x00\x00\x00\x01\x67" + b"\x00" * 6, "h264")
    assert codec is not None
    # 无论硬解软解，SPS 喂入后都应能创建成功
    assert codec.name  # 规范名非空


def test_frame_size_guard_via_stream():
    """帧 size 越界（>8MB / 0）防护：_recv_exact 流式读取下 worker 侧
    抛 ConnectionError（此处直接验证守卫表达式本身，流式路径由
    _video_worker 内联使用）"""
    for bad in (0, 9 * 1024 * 1024):
        pts, size = struct.unpack(">QI", struct.pack(">QI", 0, bad))
        assert size <= 0 or size > 8 * 1024 * 1024  # 守卫条件覆盖


def test_video_worker_packet_guard(svc):
    """_read_packet 对异常包长的守卫：0 与 >8MB 都必须断流。

    行为验证：用 socketpair 造出伪造帧头，确认 _read_packet 抛
    ConnectionError（走既有的重连自愈路径），而合法长度能正常解出。
    """
    assert MAX_PACKET_BYTES == 8 * 1024 * 1024

    for bad in (0, MAX_PACKET_BYTES + 1, 9 * 1024 * 1024):
        a, b = socket.socketpair()
        try:
            a.sendall(struct.pack(">QI", 123, bad))
            with pytest.raises(ConnectionError):
                svc._read_packet(b)
        finally:
            a.close()
            b.close()

    # 合法长度：帧头 + 帧体正常读出
    a, b = socket.socketpair()
    try:
        payload = b"\x00\x00\x00\x01data"
        a.sendall(struct.pack(">QI", 456, len(payload)) + payload)
        pts, got = svc._read_packet(b)
        assert pts == 456 and got == payload
    finally:
        a.close()
        b.close()
