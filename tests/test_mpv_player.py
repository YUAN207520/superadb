"""MpvPlayer 单元测试

libmpv 是原生库，CI/开发机未必可用，因此测试用 fake mpv 模块注入
（monkeypatch _load_mpv_module），只验证纯 Python 侧的缓冲/状态机/
线程安全语义。真实解码路径由集成测试覆盖。

覆盖重点（这些是历史上出过问题的地方）：
- 缓冲超限裁剪不能持续越界增长（原"删最旧一半"逻辑在单包较大时失效）
- 懒起播不能重复触发，且 terminate 后不得再 play（悬空句柄 = 段错误）
- _reader 在 terminate 后必须退出，不能永久阻塞
"""
import threading
import time

import pytest

from app.core.services import mpv_player as mpvmod
from app.core.services.mpv_player import MpvPlayer, MpvUnavailableError


class FakePlayer:
    """够用的 mpv.MPV 替身：记录 play/terminate/属性读写"""

    def __init__(self, **opts):
        self.opts = opts
        self.play_count = 0
        self.terminate_count = 0
        self.props: dict = {}
        self._stream_fn = None
        self.on_play = None
        self.calls: list = []

    def python_stream(self, name):
        def deco(fn):
            self._stream_fn = fn
            return fn
        return deco

    def observe_property(self, name, cb):
        self.props.setdefault('_observers', {})[name] = cb

    def play(self, uri):
        self.play_count += 1
        if self.on_play:
            self.on_play(uri)

    def terminate(self):
        self.terminate_count += 1
        self.calls.append("terminate")

    def quit(self):
        self.calls.append("quit")

    def wait_for_shutdown(self, timeout=None):
        self.calls.append(("wait_for_shutdown", timeout))

    def __getitem__(self, key):
        return self.props.get(key)

    def __setitem__(self, key, value):
        self.props[key] = value

    def screenshot_raw(self):
        return "fake-image"


class FakeMpvModule:
    def __init__(self):
        self.instances: list[FakePlayer] = []
        self.MPV = self._factory

    def _factory(self, **opts):
        p = FakePlayer(**opts)
        self.instances.append(p)
        return p


@pytest.fixture
def fake_mpv(monkeypatch):
    mod = FakeMpvModule()
    monkeypatch.setattr(mpvmod, "_load_mpv_module", lambda: mod)
    monkeypatch.setattr(mpvmod, "_mpv", mod)
    monkeypatch.setattr(mpvmod, "_IMPORT_ERR", None)
    return mod


@pytest.fixture
def player(fake_mpv):
    p = MpvPlayer(wid=None, codec="h264")
    yield p
    p.terminate()


# ---------------- 构造与不可用路径 ----------------

def test_raises_when_mpv_unavailable(monkeypatch):
    monkeypatch.setattr(mpvmod, "_load_mpv_module", lambda: None)
    monkeypatch.setattr(mpvmod, "_IMPORT_ERR", ImportError("no mpv"))
    with pytest.raises(MpvUnavailableError):
        MpvPlayer()


def test_invalid_codec_falls_back_to_h264(fake_mpv):
    p = MpvPlayer(codec="vp9")
    try:
        assert p._codec == "h264"
    finally:
        p.terminate()


def test_stream_registered_once_on_construct(player, fake_mpv):
    assert fake_mpv.instances[0]._stream_fn is not None


# ---------------- 缓冲管理 ----------------

def test_push_accumulates_data(player):
    player.push(b"abc")
    assert bytes(player._buf) == b"abc"


def test_push_after_terminate_is_noop(player):
    player.terminate()
    player.push(b"ignored")
    assert len(player._buf) == 0


def test_push_oversized_single_packet_keeps_tail(player):
    """单包超上限时只保留末尾，保证流内不留半包"""
    payload = b"x" * (MpvPlayer.MAX_BUF + 1024)
    player.push(payload)
    assert len(player._buf) == MpvPlayer.MAX_BUF
    assert bytes(player._buf) == payload[-MpvPlayer.MAX_BUF:]


def test_push_overflow_trims_exact_amount(player):
    """多次 push 累积超限时精确裁掉超出量（不是删一半）"""
    big = b"a" * (MpvPlayer.MAX_BUF - 100)
    player.push(big)
    player.push(b"b" * 300)
    # 上限内总长，超出 200 字节被裁掉
    assert len(player._buf) == MpvPlayer.MAX_BUF
    assert bytes(player._buf)[-300:] == b"b" * 300


def test_buffer_never_exceeds_limit_under_repeated_push(player):
    """连续 push 下缓冲不得持续越界（回归：旧实现会单调增长）"""
    chunk = b"z" * (MpvPlayer.MAX_BUF // 3)
    for _ in range(20):
        player.push(chunk)
        assert len(player._buf) <= MpvPlayer.MAX_BUF


# ---------------- 懒起播状态机 ----------------

def test_lazy_start_plays_once(player, fake_mpv):
    fp = fake_mpv.instances[0]
    player.push(b"seed")
    player._lazy_start()
    player._lazy_start()
    assert fp.play_count == 1


def test_lazy_start_skipped_after_terminate(player, fake_mpv):
    fp = fake_mpv.instances[0]
    player.terminate()
    player._lazy_start()
    assert fp.play_count == 0


def test_play_failure_resets_started_for_retry(player, fake_mpv):
    """play 抛错时必须回退 _started，否则永不起播"""
    fp = fake_mpv.instances[0]

    def boom(uri):
        raise RuntimeError("play failed")

    fp.on_play = boom
    player._lazy_start()
    assert player._started is False


def test_start_play_callback_exception_falls_back(player, fake_mpv):
    """派发回调抛错时回退当前线程执行，不能丢失起播"""

    def bad_dispatch(_fn):
        raise RuntimeError("timer dispatch failed")

    p2 = MpvPlayer(on_start_play=bad_dispatch)
    try:
        p2.push(b"seed")
        p2._lazy_start()
        assert fake_mpv.instances[-1].play_count == 1
    finally:
        p2.terminate()


# ---------------- EOF / reset_stream ----------------

def test_push_eof_wakes_reader_and_ends_it(player):
    """EOF 后 reader 生成器必须结束（不能永久阻塞）"""
    results = []
    reader = player._reader()

    def consume():
        try:
            for chunk in reader:
                results.append(chunk)
            results.append("DONE")
        except Exception as e:  # pragma: no cover
            results.append(f"ERR:{e}")

    t = threading.Thread(target=consume, daemon=True)
    t.start()
    time.sleep(0.05)
    player.push(b"payload")
    player.push_eof()
    t.join(timeout=3)
    assert not t.is_alive(), "reader 未在 EOF 后退出"
    chunks = [r for r in results if isinstance(r, bytes)]
    assert b"payload" in b"".join(chunks)
    assert "DONE" in results


def test_reset_stream_clears_state(player):
    player.push(b"old")
    player._started = True
    player._eof = True
    player.reset_stream("h264")
    assert len(player._buf) == 0
    assert player._started is False
    assert player._eof is False
    assert player._first_push_ts is None


def test_reset_stream_switches_codec(player, fake_mpv):
    fp = fake_mpv.instances[0]
    player.reset_stream("hevc")
    assert player._codec == "hevc"
    assert fp.props["demuxer-lavf-format"] == "hevc"


def test_reset_stream_clears_hwdec_name(player):
    player._hwdec_name = "d3d11va"
    player.reset_stream()
    assert player.hwdec is None


# ---------------- terminate 语义 ----------------

def test_terminate_is_idempotent(player, fake_mpv):
    fp = fake_mpv.instances[0]
    player.terminate()
    player.terminate()
    assert fp.terminate_count == 1
    assert player.terminated is True


def test_terminate_uses_graceful_quit_sequence(player, fake_mpv):
    """关闭必须走 quit → wait_for_shutdown → terminate。

    回归缺陷：直接 terminate() 会 destroy mpv handle，而事件线程还阻塞
    在 _mpv_wait_event(handle, -1) —— 拿到失效 handle 触发访问冲突
    （Windows fatal exception 0xe24c4a02，崩溃栈固定在 mpv.py
    _event_generator）。必须先 quit 让 core 正常 shutdown，事件线程
    收到 SHUTDOWN 事件自然退出，再 destroy。
    """
    fp = fake_mpv.instances[0]
    player.terminate()
    kinds = [c if isinstance(c, str) else c[0] for c in fp.calls]
    assert kinds == ["quit", "wait_for_shutdown", "terminate"], \
        f"关闭序列错误: {kinds}"


def test_terminate_proceeds_when_quit_raises(fake_mpv):
    """quit 抛错时仍必须 destroy，不能泄漏 handle"""
    p = MpvPlayer(wid=None, codec="h264")
    fp = fake_mpv.instances[0]
    fp.quit = lambda: (_ for _ in ()).throw(RuntimeError("bad handle"))
    p.terminate()
    assert "terminate" in fp.calls, "quit 失败后未执行 destroy"


def test_terminate_proceeds_when_wait_times_out(fake_mpv):
    """wait_for_shutdown 超时也要继续 destroy（不能卡死在清理路径）"""
    p = MpvPlayer(wid=None, codec="h264")
    fp = fake_mpv.instances[0]
    fp.wait_for_shutdown = lambda timeout=None: (_ for _ in ()).throw(
        TimeoutError("timeout"))
    p.terminate()
    assert "terminate" in fp.calls, "wait 超时后未执行 destroy"


def test_terminate_wakes_blocked_reader(player):
    """reader 阻塞在 wait 时 terminate 必须唤醒它（否则线程泄漏）"""
    exited = threading.Event()

    def consume():
        for _ in player._reader():
            pass
        exited.set()

    t = threading.Thread(target=consume, daemon=True)
    t.start()
    time.sleep(0.05)
    player.terminate()
    assert exited.wait(timeout=3), "terminate 未唤醒阻塞的 reader"


def test_terminate_swallows_player_exception(fake_mpv):
    """底层 terminate 抛错时不能向上传播（清理路径必须走完）"""
    p = MpvPlayer()
    fake_mpv.instances[0].terminate = lambda: (_ for _ in ()).throw(
        RuntimeError("boom"))
    p.terminate()  # 不抛异常即通过
    assert p.terminated is True


# ---------------- 属性访问 ----------------

def test_get_property_returns_none_on_error(player, fake_mpv):
    fp = fake_mpv.instances[0]

    def boom(key):
        raise KeyError(key)

    fp.__getitem__ = boom
    assert player.get_property("width") is None


def test_screenshot_raw_returns_none_on_error(player, fake_mpv):
    fp = fake_mpv.instances[0]

    def boom():
        raise RuntimeError("no frame")

    fp.screenshot_raw = boom
    assert player.screenshot_raw() is None


def test_screenshot_raw_passes_through_value(player):
    assert player.screenshot_raw() == "fake-image"
