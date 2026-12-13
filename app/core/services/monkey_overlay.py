"""Monkey 悬浮窗统计层（PC 端控制）

**用途**

monkey 压测时在车机屏幕上叠加一个**不可点击**的小面板，实时显示
包名/模式/事件数/界面数等。因为 `FLAG_NOT_TOUCHABLE`，它不会拦截
monkey 注入的触摸事件，也不影响目标应用。

**为什么需要 APK**

纯 adb 只能跑无界面进程（u2.jar / monkey），创建 overlay window
必须由设备端应用申请 `SYSTEM_ALERT_WINDOW`。因此这里用
`vendor/monkey-overlay.apk`（10KB，源码在 vendor/overlay-src/）。

**数据通路**

不依赖网络与 atx-agent：PC 端把统计写成 JSON 推送到
`/data/local/tmp/monkey_overlay_state.json`，设备端服务每 800ms 轮询。
断网、USB 抖动都不影响显示，且不需要设备端开放端口。

**失败一律静默**

任何一步失败（设备不支持 overlay、权限被拒、APK 安装被 ROM 拦截）
都只记 debug 日志，绝不打断 monkey 主流程——可视化是锦上添花。
"""

import json
import logging
import threading
import time
from pathlib import Path

logger = logging.getLogger("超级ADB.MonkeyOverlay")

PACKAGE = "com.superadb.monkeyoverlay"
SERVICE = f"{PACKAGE}/.OverlayService"
STATE_PATH = "/data/local/tmp/monkey_overlay_state.json"
REMOTE_APK = "/data/local/tmp/monkey-overlay.apk"
# 设备端 watchdog 自检文件（getExternalFilesDir 下，shell 可读无需 root）。
# 路径与 OverlayService.WATCHDOG_NAME 对应，改一处必须同步改另一处
WATCHDOG_PATH = f"/sdcard/Android/data/{PACKAGE}/files/watchdog.json"
WATCHDOG_FALLBACK_PATH = f"/storage/emulated/0/Android/data/{PACKAGE}/files/watchdog.json"
# 与 AndroidManifest 的 android:versionName 保持一致：版本不同则重装 APK
OVERLAY_VERSION = "2.0"

# 状态写入最小间隔：设备端 800ms 轮询，PC 端 1s 写一次足够，
# 且避免高频 adb push 拖慢正在进行的 monkey 测试
MIN_PUSH_INTERVAL = 1.0


def apk_path() -> Path:
    """overlay APK 的位置（随程序分发的 vendor 目录）。

    PyInstaller 打包后 `__file__` 指向临时解压目录或不存在，
    `parents[3]` 的相对推算必然错，必须优先用 sys._MEIPASS。
    与 seedkey_provider / zlg_can_service 的兜底方式一致。
    """
    import sys
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        return Path(meipass) / "vendor" / "monkey-overlay.apk"
    if getattr(sys, "frozen", False):
        # frozen 但无 _MEIPASS（非标准打包器）：回退 exe 同级 vendor
        return Path(sys.executable).resolve().parent / "vendor" / "monkey-overlay.apk"
    return Path(__file__).resolve().parents[3] / "vendor" / "monkey-overlay.apk"


def apk_available() -> bool:
    return apk_path().is_file()


class OverlayController:
    """悬浮窗的安装/启停/状态推送。

    生命周期由 MonkeyService 控制：
        start()  → 安装 APK（幂等）→ 授权 → 启动服务
        update() → 每次进度变化写状态（内部限流）
        stop()   → 停止服务卸载重（可选）
    """

    def __init__(self, adb_service, device: str | None):
        self._adb = adb_service
        self._device = device
        self._last_push = 0.0
        self._running = False
        self._installed = False
        # 本轮测试唯一标识：设备端据此判断是否开启新一轮（清零 watchdog 计数）
        self._run_id = ""
        # 推送工作线程：_push_file 是阻塞的 adb push（USB 100-300ms），
        # 调用方在 QTimer 主线程上，同步执行会让 UI 每秒卡顿一次。
        # 改为后台线程 + 「只保留最新状态」合并：慢的时候自然丢中间帧，
        # 设备端只关心最新统计，不需要补发历史。
        self._push_lock = threading.Lock()
        self._push_pending: str | None = None
        self._push_wake = threading.Event()
        self._push_thread: threading.Thread | None = None
        self._push_stop = False

    def set_run_id(self, run_id: str):
        """标记新一轮测试：设备端检测到 run_id 变化会重置采样计数与事件"""
        self._run_id = run_id or ""

    # -- 公共 API

    def start(self, timeout: int = 20) -> bool:
        """安装并启动悬浮层。返回是否成功（失败不影响调用方）。"""
        if not apk_available():
            logger.debug("overlay APK 不存在，跳过悬浮窗")
            return False
        if self._running:
            return True
        # 允许实例复用：上一轮 stop() 已 shutdown 推送线程，重启前复位
        with self._push_lock:
            self._push_stop = False
        try:
            if not self._ensure_installed():
                return False
            if not self._grant_overlay_permission():
                logger.info("悬浮窗权限未授予，跳过悬浮层")
                return False
            # 停止旧实例后再启动，避免多个 overlay 重叠
            self._shell(["am", "force-stop", PACKAGE], timeout=5)
            r = self._shell(
                ["am", "start-foreground-service", "-n", SERVICE],
                timeout=timeout)
            ok = r is not None and getattr(r, "returncode", 1) == 0
            if ok:
                self._running = True
                logger.info("Monkey 悬浮统计层已启动")
            else:
                detail = ""
                if r is not None:
                    detail = (getattr(r, "stderr", b"") or
                              getattr(r, "stdout", b"") or b"").decode(
                        "utf-8", "replace")[:200]
                logger.info(f"悬浮层启动失败（不影响测试）: {detail}")
            return ok
        except Exception as e:
            logger.info(f"悬浮层启动异常（不影响测试）: {e}")
            return False

    def update(self, state: dict, force: bool = False):
        """推送最新统计到设备端。内部按 MIN_PUSH_INTERVAL 限流。

        实际 adb push 在后台线程执行，本方法立即返回。
        """
        if not self._running:
            return
        now = time.monotonic()
        if not force and now - self._last_push < MIN_PUSH_INTERVAL:
            return
        self._last_push = now
        try:
            payload = {
                k: v for k, v in state.items() if v is not None
            }
            # 这两个字段决定设备端 watchdog 行为，必须每轮都写：
            # running=false 时设备端不计「PC 断连」，重启后也不自愈
            payload["running"] = self._running
            if self._run_id:
                payload["run_id"] = self._run_id
            self._enqueue_text(json.dumps(
                payload, ensure_ascii=False, indent=2))
        except Exception as e:
            logger.debug(f"推送悬浮层状态失败: {e}")

    def _enqueue_text(self, text: str):
        """把待推送内容交给后台线程（只保留最新一帧）"""
        with self._push_lock:
            self._push_pending = text
            self._ensure_push_thread()
        self._push_wake.set()

    def _ensure_push_thread(self):
        """启动推送线程（调用方须持 _push_lock）

        _push_stop 为真说明已 shutdown，不再重启：收尾后仍保留实例
        用于 fetch_watchdog / cleanup_device，此时不应再有推送线程。
        """
        if self._push_stop:
            return
        if self._push_thread is not None and self._push_thread.is_alive():
            return
        t = threading.Thread(target=self._push_worker, daemon=True,
                             name="OverlayPush")
        self._push_thread = t
        t.start()

    def _push_worker(self):
        """后台推送循环：合并中间帧，只发最新状态"""
        while True:
            self._push_wake.wait()
            self._push_wake.clear()
            if self._push_stop:
                return
            while True:
                with self._push_lock:
                    text = self._push_pending
                    self._push_pending = None
                if text is None:
                    break
                try:
                    self._push_text(text)
                except Exception as e:
                    logger.debug(f"后台推送失败: {e}")

    def flush(self, timeout: float = 5.0):
        """等待待推送内容发完（停止服务前调用，保证 running=false 落地）"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._push_lock:
                if self._push_pending is None:
                    return True
            time.sleep(0.02)
        return False

    def shutdown(self):
        """终止推送线程（收尾用，幂等）"""
        self.flush(timeout=3.0)
        with self._push_lock:
            self._push_stop = True
        self._push_wake.set()
        t = self._push_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._push_thread = None

    def stop(self, fade: bool = True):
        """停止悬浮层。

        fade=True 时先写 running=false 再停服务——设备端 BootReceiver 依赖
        该标记判断重启后是否自愈，必须先落盘再 force-stop，否则重启后
        会把已结束的测试误判为进行中而自动拉起。
        """
        if not self._running:
            return
        try:
            # 走队列推送 + flush：实际 adb push 在后台线程，必须等它
            # 真正写完 running=false 再 force-stop，否则设备端可能还没
            # 读到就随服务被杀，watchdog.json 留在过期的 running=true
            if fade:
                self._enqueue_text(json.dumps(
                    {"pkg": "已结束", "mode": "-", "events": "-",
                     "running": False},
                    ensure_ascii=False))
            else:
                self._enqueue_text(json.dumps({"running": False}))
            self.flush(timeout=5.0)
            # 设备端 poll 周期 800ms，且它收到 false 后会立即落盘
            time.sleep(1.2)
            self._shell(["am", "force-stop", PACKAGE], timeout=5)
        except Exception as e:
            logger.debug(f"停止悬浮层失败: {e}")
        finally:
            self._running = False
            self.shutdown()

    def fetch_watchdog(self) -> dict | None:
        """拉取设备端 watchdog 状态（需服务已运行过）。

        返回解析后的 dict（schema=1），失败返回 None。不抛异常——
        调用方在重连补录路径上，任何失败都应静默降级。
        """
        for path in (WATCHDOG_PATH, WATCHDOG_FALLBACK_PATH):
            # 设备端 fallback 路径是直接覆盖写，cat 可能撞上半截内容。
            # 重试两次即可覆盖：设备端每 3s 才写一次，重试间隔远小于
            # 写入窗口，不会读到同一个残缺快照
            for attempt in range(2):
                try:
                    r = self._shell(["cat", path], timeout=8)
                    if r is None or getattr(r, "returncode", 1) != 0:
                        break
                    raw = (getattr(r, "stdout", b"") or b"").decode(
                        "utf-8", "replace").strip()
                    if not raw.startswith("{"):
                        break
                    data = json.loads(raw)
                    if isinstance(data, dict) and data.get("schema") == 1:
                        return data
                    break
                except Exception as e:
                    if attempt == 0:
                        time.sleep(0.15)
                        continue
                    logger.debug(f"拉取 watchdog 失败（{path}）: {e}")
                    break
        return None

    def cleanup_device(self):
        """彻底清理设备端：停服务 → 卸载 APK → 删临时文件。

        **必须在拉取 watchdog 快照之后调用**：卸载会一并删除应用的
        外部数据目录，watchdog.json 随之消失。
        测试结束默认卸载，避免车机上长期残留一个带开机自启和常驻
        前台服务的应用。失败静默（卸载是收尾动作，不阻塞报告导出）。
        """
        try:
            self._shell(["am", "force-stop", PACKAGE], timeout=5)
        except Exception:
            pass
        self._running = False
        self._installed = False
        try:
            r = self._shell(["pm", "uninstall", PACKAGE], timeout=30)
            out = ""
            if r is not None:
                out = ((getattr(r, "stdout", b"") or b"") +
                       (getattr(r, "stderr", b"") or b"")).decode(
                    "utf-8", "replace")
            if "Success" in out:
                logger.info("已卸载车机端监控 APK")
            elif out.strip():
                logger.debug(f"卸载 overlay APK 未成功: {out[:200]}")
        except Exception as e:
            logger.debug(f"卸载 overlay APK 失败: {e}")
        try:
            self._shell(["rm", "-f", STATE_PATH, REMOTE_APK], timeout=5)
        except Exception:
            pass

    # -- 内部

    def _ensure_installed(self) -> bool:
        """安装 overlay APK。已安装且版本匹配则跳过（幂等）。

        版本必须比对：老版本（1.x，纯悬浮窗无 watchdog）装上后，
        仅凭 pm path 判存在就会永远不升级。
        """
        if self._installed:
            return True
        r = self._shell(["dumpsys", "package", PACKAGE], timeout=8)
        if r is not None and getattr(r, "returncode", 1) == 0:
            out = (getattr(r, "stdout", b"") or b"").decode(
                "utf-8", "replace")
            if f"versionName={OVERLAY_VERSION}" in out:
                self._installed = True
                return True

        local = apk_path()
        pushed = self._push_file(local, REMOTE_APK)
        if not pushed:
            logger.info("overlay APK 推送失败")
            return False
        r = self._shell(["pm", "install", "-g", "-r", REMOTE_APK],
                        timeout=60)
        out = ""
        if r is not None:
            out = ((getattr(r, "stdout", b"") or b"") +
                   (getattr(r, "stderr", b"") or b"")).decode(
                "utf-8", "replace")
        if "Success" in out:
            self._installed = True
            logger.info("Monkey 悬浮窗 APK 已安装")
            return True
        logger.info(f"overlay APK 安装失败（不影响测试）: {out[:200]}")
        return False

    def _grant_overlay_permission(self) -> bool:
        """授予 SYSTEM_ALERT_WINDOW。

        优先 appops（多数设备可用），失败再试 pm grant。
        Android 8+ 的 SYSTEM_ALERT_WINDOW 不支持 pm grant，必须走 appops。
        """
        for args in (
            ["appops", "set", PACKAGE, "SYSTEM_ALERT_WINDOW", "allow"],
            ["pm", "grant", PACKAGE, "android.permission.SYSTEM_ALERT_WINDOW"],
        ):
            r = self._shell(args, timeout=8)
            if r is None or getattr(r, "returncode", 1) != 0:
                continue
            err = (getattr(r, "stderr", b"") or b"").decode(
                "utf-8", "replace").lower()
            if "error" in err or "exception" in err:
                continue
            # 复核：部分 ROM appops 返回 0 但未生效
            chk = self._shell(
                ["appops", "get", PACKAGE, "SYSTEM_ALERT_WINDOW"], timeout=8)
            if chk is not None:
                text = (getattr(chk, "stdout", b"") or b"").decode(
                    "utf-8", "replace").lower()
                if "allow" in text:
                    return True
        return False

    def _shell(self, args: list[str], timeout: int = 10):
        """执行 adb shell 参数列表（不解码输出）"""
        runner = getattr(self._adb, "run_args_raw", None)
        if runner is None:
            return None
        return runner(["shell", *args], device=self._device, timeout=timeout)

    def _push_file(self, local: Path, remote: str) -> bool:
        """adb push 本地文件到设备"""
        adb = None
        if hasattr(self._adb, "resolve_adb_path"):
            adb = self._adb.resolve_adb_path()
        if not adb:
            return False
        import subprocess
        import sys
        args = [adb]
        if self._device:
            args += ["-s", self._device]
        # 远端路径固定，本地路径用引号防空格
        args += ["push", str(local), remote]
        try:
            r = subprocess.run(
                args, capture_output=True, text=True, timeout=30,
                creationflags=(subprocess.CREATE_NO_WINDOW
                               if sys.platform == "win32" else 0))
            return r.returncode == 0
        except Exception as e:
            logger.debug(f"push {local.name} 失败: {e}")
            return False

    def _push_text(self, text: str) -> bool:
        """写临时文件后 push（adb 无直接在设备写文件的能力）"""
        import tempfile
        # 用系统临时目录而非项目目录：打包后项目目录不可写（Program Files），
        # 且 __file__ 在 onefile 模式下指向只读解压目录
        tmp = Path(tempfile.gettempdir()) / "_superadb_overlay_state.json"
        try:
            tmp.write_text(text, encoding="utf-8")
            return self._push_file(tmp, STATE_PATH)
        except Exception as e:
            logger.debug(f"写 overlay 状态失败: {e}")
            return False
