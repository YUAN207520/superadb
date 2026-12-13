"""libmpv 硬解视频渲染封装。

架构：scrcpy_service 收包线程解析 12B 帧头后把 h264 裸流 push 进
本模块的缓冲，mpv 通过 python_stream 回调从缓冲拉取解码——解码与
渲染全部在 libmpv（d3d11va 硬解 + GPU 渲染），CPU 只剩网络收包。

可移植性：hwdec=auto-safe 候选链 d3d11va→nvdec→vaapi→d3d11va-copy
→软解自动降级，任何 Win10/11 均可用，最坏退化为软解（等价旧路径）。

初始化失败（DLL 缺失等）抛 MpvUnavailableError，service 捕获后走
PyAV 回退路径。
"""

import logging
import os
import sys
import threading
import time

logger = logging.getLogger("超级ADB.MpvPlayer")

# libmpv 延迟加载：import mpv 前必须先 ensure_mpv_dll()（把 _mpvdev
# 加入 PATH），否则 ctypes 在模块导入时就找 DLL → 找不到直接置 None。
# 因此这里不 import，改由 _load_mpv_module() 在 DLL 路径就绪后加载。
_mpv = None
_IMPORT_ERR = None


class MpvUnavailableError(RuntimeError):
    """libmpv 不可用（未安装 python-mpv 或 libmpv-2.dll 加载失败）"""


def ensure_mpv_dll():
    """让 ctypes 能找到 libmpv-2.dll（开发目录或打包内置的 _mpvdev/）"""
    candidates = []
    exe_dir = os.path.dirname(sys.executable)
    candidates.append(os.path.join(exe_dir, '_mpvdev'))
    here = os.path.dirname(os.path.abspath(__file__))
    candidates.append(os.path.join(here, '..', '..', '..', '_mpvdev'))
    for d in candidates:
        d = os.path.normpath(d)
        if os.path.exists(os.path.join(d, 'libmpv-2.dll')):
            try:
                os.add_dll_directory(d)
            except (AttributeError, OSError):
                pass
            os.environ['PATH'] = d + os.pathsep + os.environ.get('PATH', '')
            return d
    return None


def _load_mpv_module():
    """DLL 路径就绪后加载 python-mpv（幂等，失败记原因）"""
    global _mpv, _IMPORT_ERR
    if _mpv is not None or _IMPORT_ERR is not None:
        return _mpv
    ensure_mpv_dll()
    try:
        import mpv as _m
        _mpv = _m
    except (ImportError, OSError) as e:
        _IMPORT_ERR = e
        logger.warning(f"libmpv 加载失败: {e}")
    return _mpv


class MpvPlayer:
    """libmpv 实例 + 流缓冲喂包（线程安全）。

    用法：
        p = MpvPlayer(wid=int(widget.winId()), codec='h264'|'hevc')
        p.push(bytes) ... p.push_eof()
        p.terminate()
    """

    # 懒起播：首包数据到达即 play（空流 play 会探测失败）。
    # 注意首包必须是 SPS/PPS config 包（service 保证先于帧数据）
    START_BYTES = 1
    START_DELAY = 1.0  # 秒（兜底：万一首包后 play 失败可重试）
    # 流缓冲上限：mpv 停止拉取（demuxer 失败/驱动异常但未终止）时
    # 防止 worker 无限累积（32Mbps 下 1 分钟 ~240MB）。超限丢弃最旧
    # 数据——画面会花到下个 I 帧，但内存安全优先
    MAX_BUF = 8 * 1024 * 1024

    # 一次性诊断开关（定位真实 app 黑屏）：push/yield 计数 + mpv 日志。
    # 排障期临时置 True；正式版关闭（每秒一条 info 日志 + mpv 内部
    # 日志洪泛，_app.log 持续膨胀）
    DIAG = False

    def __init__(self, wid=None, on_hwdec=None, on_start_play=None,
                 codec: str = 'h264'):
        if _load_mpv_module() is None:
            raise MpvUnavailableError(f"python-mpv/libmpv 不可用: {_IMPORT_ERR}")
        ensure_mpv_dll()
        # 裸流 demuxer 格式必须与实际编码一致（h265 流配 h264 格式
        # 会让 lavf 按错误 NAL 解析 → 探测失败黑屏）。调用方按协议
        # 协商结果传入 "h264"/"hevc"
        self._codec = codec if codec in ('h264', 'hevc') else 'h264'
        self._cond = threading.Condition()
        # mpv API 互斥锁：python-mpv 的 ctypes 调用（get_property/
        # play/observe 回调）在多线程并发下不安全（实测并发读属性 +
        # push 直接崩 mpv 事件循环 → 黑屏/闪退），所有 mpv 属性访问
        # 必须串行化
        self._api_lock = threading.Lock()
        self._buf = bytearray()
        self._eof = False
        self._terminated = False
        self._started = False  # 攒够启动数据后才真正 play（懒起播）
        self._first_push_ts = None  # 首包时间戳（START_DELAY 兜底用）
        self._on_hwdec = on_hwdec
        # play 派发回调：实验证实 mpv.play 在 worker 线程调用时
        # demuxer 打开不稳定（0/5 成功），在 GUI/主线程调用稳定
        # （5/5）。注入后 play 全部经由此回调（如 QTimer.singleShot
        # 派发到 GUI 线程）；None 则在当前线程直接 play
        self._on_start_play = on_start_play
        opts = dict(hwdec='auto-safe',
                    # 实证组合：vo=gpu + gpu-context=d3d11 曾在真实
                    # app 出画面（vo=direct3d 反而黑屏——它的 bitblt
                    # 输出在 child window + 兄弟 layered label 下
                    # 不可见）。保留 gpu 路线。
                    vo='gpu', gpu_context='d3d11',
                    osc=False,
                    input_default_bindings=False, input_vo_keyboard=False,
                    # 注意：不可设 terminal=False——python-mpv 的
                    # python_stream/事件回调依赖 terminal 日志通道，
                    # 关掉后 play 打不开流（idle/vo 全 None，黑屏）
                    demuxer_lavf_format=self._codec,
                    # 车机静止时按内容出帧（可能长时间 0 新帧），mpv
                    # 默认 demuxer readahead/预填冲不足会卡在等数据不
                    # 起播。流式直播语义：最小预读
                    demuxer_readahead_secs=0,
                    stream_buffer_size=4096,
                    # lavf h264 裸流探测默认要分析 ~5s 流数据才提交
                    # demux 配置（车机 11fps 慢速流攒不够 → 黑屏到
                    # 断流）。analyzeduration=0 不表示禁用（=lavf 默认），
                    # 必须给非零小值；probesize 同步压小
                    demuxer_lavf_analyzeduration=0.1,
                    demuxer_lavf_probesize='1k',
                    # 低延迟：不解交错帧缓存（来一帧显一帧）+ 放弃追帧
                    # 时等待。触控反馈链路 里 mpv 缓冲是最大可压缩环节
                    untimed='yes',
                    video_latency_hacks='yes',
                    cache='no',
                    # 渲染跟不上就丢帧不积压（低延迟）
                    framedrop='vo')
        if wid is not None:
            # [diag] 分岔实验：MPV_OWN_WINDOW=1 时忽略 wid，mpv 开自己的
            # 顶层窗口——独立窗口出画面 = 问题在 Qt host 子窗口嵌入
            import os
            if os.environ.get('MPV_OWN_WINDOW') == '1':
                logger.info("[diag] MPV_OWN_WINDOW=1：mpv 独立顶层窗口实验")
            else:
                opts['wid'] = str(int(wid))
        if self.DIAG:
            # mpv 内部日志（demuxer/vo 错误直接暴露为什么不起播）。
            # python-mpv 1.0.8 接口：MPV(log_handler=fn, loglevel=...)
            def _mpv_log(level, prefix, text):
                logger.info("[mpv] %s", text.rstrip())
            opts['log_handler'] = _mpv_log
            opts['loglevel'] = 'info'
        self._player = _mpv.MPV(**opts)
        self._hwdec_name = None
        if self.DIAG:
            self._push_count = 0
            self._push_bytes = 0
            self._yield_count = 0
            self._yield_bytes = 0
            self._diag_ts = time.monotonic()
        # python_stream 同名只能注册一次（重连 reset_stream 再注册会抛
        # KeyError 'already registered'），故在构造时注册一次终身复用
        self._player.python_stream('scrcpy')(lambda: self._reader())

        def _hwdec_obs(_name, value):
            # 解码器选定（d3d11va / d3d11va-copy / no）回调
            self._hwdec_name = value
            if self._on_hwdec:
                try:
                    self._on_hwdec(value)
                except Exception:
                    logger.exception("hwdec 回调异常")

        self._player.observe_property('hwdec-current', _hwdec_obs)

    # ---- 流喂入（service 收包线程调用）----

    def push(self, data: bytes):
        """worker 收包线程调用；攒够启动数据量再 play（懒起播）。

        首包即 play 时缓冲仅几百字节，mpv 打开流后 demuxer 探测
        在极小数据上不稳定（时序竞态，黑屏/等到 EOF 才出画面）。
        攒到 START_BYTES 或首包后 START_DELAY 秒再 play，保证
        打开时已有成帧数据可读。play 在锁外（锁内调会与
        _reader 死锁）。
        """
        need_start = False
        with self._cond:
            if self._terminated:
                return
            # 超限时按"装入本次 data 后的剩余空间"精确裁剪尾部。
            # 原来的"删最旧一半"在 data 本身较大时腾不出足够空间：
            # buf 5MB + 单包 8MB → 删 2.5MB 后仍是 10.5MB > 8MB 上限，
            # 缓冲会持续越界增长（每次 push 只有一半概率被裁）。
            if len(data) >= self.MAX_BUF:
                # 单包就超上限（异常情况）：只保留该包末尾，防整块丢弃
                # 造成 mpv 流内出现半包而反复解码失败
                self._buf = bytearray(data[-self.MAX_BUF:])
                logger.warning("[mpv] 单包 %dKB 超过缓冲上限，仅保留末尾",
                               len(data) // 1024)
            else:
                overflow = len(self._buf) + len(data) - self.MAX_BUF
                if overflow > 0:
                    del self._buf[:overflow]
                    logger.warning(
                        "[mpv] 流缓冲超限（mpv 未拉取?），丢弃最旧 %dKB",
                        overflow // 1024)
                self._buf += data
            # 关键：唤醒 _reader 生成器——不 notify 的话 mpv read 拿到
            # 首包后生成器永久沉睡，后续数据永远送不进去（黑屏直到 EOF）
            self._cond.notify_all()
            if self.DIAG:
                self._push_count += 1
                self._push_bytes += len(data)
                now = time.monotonic()
                if now - self._diag_ts >= 1.0:
                    logger.info(
                        "[diag] push: %d 次 / %d 字节 (mpv已拉取 %d 次 / %d 字节)",
                        self._push_count, self._push_bytes,
                        self._yield_count, self._yield_bytes)
                    self._push_count = self._push_bytes = 0
                    self._diag_ts = now
            if not self._started:
                if self._first_push_ts is None:
                    self._first_push_ts = time.monotonic()
                    # START_DELAY 兜底：静止画面数据不足 START_BYTES
                    # 时，定时到点也起播（play 在锁外执行，见下）
                    t = threading.Timer(
                        self.START_DELAY, self._lazy_start)
                    t.daemon = True
                    t.start()
                if len(self._buf) >= self.START_BYTES:
                    need_start = True  # started 由 _lazy_start 抢占置位
        if need_start:
            self._lazy_start()

    def _lazy_start(self):
        """执行 play（锁外：play 会同步调 _reader，需同一把锁）。

        play 的执行线程经 _on_start_play 回调决定（默认当前线程）；
        GUI 场景注入 QTimer 派发，保证 play 在 GUI 线程执行。
        """
        with self._cond:
            if self._started or self._terminated:
                return
            self._started = True
        logger.info("mpv 懒起播触发（派发 play）")
        def _do_play():
            # terminate 后 mpv 句柄已销毁，play 落在悬空句柄上是
            # ctypes 层 use-after-free（except 捕不住，直接段错误）
            if self.terminated:
                logger.info("mpv 已终止，取消起播")
                return
            try:
                with self._api_lock:
                    if self.terminated:
                        return
                    self._player.play('python://scrcpy')
                logger.info("mpv play 已执行")
            except Exception:
                logger.exception("mpv 懒起播 play 异常")
                # play 派发失败（回调抛错/定时器丢失）：回退 _started
                # 允许后续 START_DELAY/push 路径重试，避免永不起播
                with self._cond:
                    if not self.terminated:
                        self._started = False
                        self._cond.notify_all()
        if self._on_start_play is not None:
            try:
                self._on_start_play(_do_play)
            except Exception:
                logger.exception("play 派发回调异常，回退当前线程执行")
                _do_play()
        else:
            _do_play()

    def push_eof(self):
        with self._cond:
            self._eof = True
            self._cond.notify_all()

    def reset_stream(self, codec: str = 'h264'):
        """新会话复用实例：清空缓冲/EOF 标记并重新 play。

        stream 注册已在 __init__ 完成（同名只能注册一次），
        这里只重置状态并重新拉起播放。由 service worker 启动时
        调用（worker 线程）。mpv API 线程安全。
        codec 变化（重连协商出不同编码）时更新 demuxer 格式。
        同时清 _hwdec_name：旧会话的 d3d11va 残留会让新会话
        stats 上报错误的解码器名。
        """
        with self._cond:
            self._buf.clear()
            self._eof = False
            self._started = False  # 等 worker 首包攒够再懒起播
            self._first_push_ts = None
        new_codec = codec if codec in ('h264', 'hevc') else 'h264'
        if new_codec != self._codec:
            # demuxer_lavf_format 是启动期属性；运行中 play 新流前
            # 可安全改写（下一次 play 生效）。注意 mpv.__setitem__ 不做
            # 下划线→横线转换（那是 __setattr__ 的行为），必须传
            # mpv 原生的横线命名，否则属性写入静默失败
            try:
                with self._api_lock:
                    self._player['demuxer-lavf-format'] = new_codec
                self._codec = new_codec
                logger.info("[mpv] demuxer 格式切换为 %s（会话编码变化）",
                            new_codec)
            except Exception:
                logger.warning("[mpv] demuxer 格式切换失败", exc_info=True)
        self._hwdec_name = None

    @property
    def terminated(self):
        return self._terminated

    # ---- python_stream 拉取（mpv 线程调用，阻塞等数据）----

    def _reader(self):
        """mpv 流读取生成器：阻塞等新数据，EOF/终止后结束。

        首包须含 SPS/PPS（Annex-B），service 侧保证 config 先于
        帧数据 push。wait 不带超时（超时空转返回会让 mpv 流读取层
        拿到"0 字节可读"状态放弃 demuxer）。挂起安全：push/
        push_eof/terminate 都 notify_all 唤醒。

        关键：yield 必须在锁外——生成器在 yield 处挂起时若持有
        锁，mpv 在其内部线程 resume/close 生成器（GeneratorExit）
        会跨线程释放同一把锁 → RuntimeError 崩掉 mpv 事件循环。
        """
        while True:
            try:
                chunk = None
                eof = False
                with self._cond:
                    while (not self._buf and not self._eof
                           and not self._terminated):
                        if self.DIAG and not getattr(self, '_reader_tid', None):
                            self._reader_tid = threading.get_ident()
                            logger.info(
                                "[diag] reader 启动 tid=%s 首块 %dB",
                                self._reader_tid, len(self._buf))
                        self._cond.wait()
                    if self._buf:
                        chunk = bytes(self._buf)
                        self._buf.clear()
                    elif self._eof or self._terminated:
                        eof = True
                if chunk:
                    if self.DIAG:
                        self._yield_count += 1
                        self._yield_bytes += len(chunk)
                        if self._yield_count <= 5 or self._yield_count % 50 == 0:
                            logger.info(
                                "[diag] yield#%d %dB tid=%s",
                                self._yield_count, len(chunk),
                                threading.get_ident())
                    yield chunk
                    continue
                if eof:
                    if self.DIAG:
                        logger.info("[diag] reader EOF 结束 tid=%s",
                                    threading.get_ident())
                    return
            except GeneratorExit:
                # mpv 关闭流/终止时会在其线程 close 生成器
                if self.DIAG:
                    logger.info("[diag] reader GeneratorExit tid=%s",
                                threading.get_ident())
                raise

    # ---- 生命周期 ----

    @property
    def hwdec(self):
        return self._hwdec_name

    def screenshot_raw(self):
        """全分辨率当前帧（PIL Image），无则 None"""
        try:
            with self._api_lock:
                return self._player.screenshot_raw()
        except Exception:
            return None

    def get_property(self, name):
        """线程安全属性读取（api_lock 串行化所有 mpv 调用）"""
        try:
            with self._api_lock:
                return self._player[name]
        except Exception:
            return None

    def terminate(self):
        """优雅关闭 mpv：先 quit 触发 core shutdown，再 destroy。

        mpv.py 的 terminate() 内部直接 _mpv_terminate_destroy + join 事件
        线程。destroy 会让 mpv 事件线程正在阻塞的 _mpv_wait_event(handle,
        -1) 拿到失效 handle → 访问冲突（实测退出/停止投屏时偶发
        Windows fatal exception 0xe24c4a02，崩溃栈固定在 mpv.py
        _event_generator）。官方推荐顺序是 quit() → wait_for_shutdown()
        让事件线程收到 SHUTDOWN 事件自然退出，再 destroy。

        先置 _terminated + notify_all 唤醒 reader 生成器（否则 mpv 关闭
        流时会在 reader 的 cond.wait 上一直等），再走优雅关闭序列。
        """
        with self._cond:
            if self._terminated:
                return
            self._terminated = True
            self._cond.notify_all()
        player = self._player
        try:
            # quit 只发退出请求，不销毁 handle。持锁最短化：只包 quit 本身
            with self._api_lock:
                player.quit()
        except Exception:
            logger.debug("mpv quit 异常，直接 destroy")
        try:
            # 锁外等待：wait_for_shutdown 依赖 mpv 事件线程处理
            # SHUTDOWN 事件；事件回调可能需 _api_lock，持锁等待会死锁。
            # 超时取 1s：正常 quit 后事件线程毫秒级收到 SHUTDOWN 立即返回，
            # 只有事件线程已死的异常场景才会等满超时——该调用在 GUI 线程
            # 的停止路径上（_teardown_mpv），超时值直接表现为界面卡顿
            player.wait_for_shutdown(timeout=1.0)
        except Exception:
            logger.debug("mpv wait_for_shutdown 超时/异常，直接 destroy")
        try:
            with self._api_lock:
                player.terminate()
        except Exception:
            logger.exception("mpv terminate 异常")
