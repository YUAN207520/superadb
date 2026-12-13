"""智能 Monkey 驱动：基于 uiautomator2 的界面感知事件注入

**与盲发 monkey 的区别**

盲发模式走 AOSP 的 `adb shell monkey`：往系统里塞随机坐标事件，
不知道界面上有什么，大量事件落在空白区域。智能模式在设备端跑
uiautomator2 server（`u2.jar` + `app_process`，无需安装 APK、无需 root），
读取完整 UI 树后选择真实存在的可点击控件下发事件。

**关键设计：Popen 兼容**

`SmartMonkeyDriver` 实现 `subprocess.Popen` 所需的最小接口
（`stdout` / `poll` / `terminate` / `kill` / `wait`），stdout 用
`os.pipe()` 手工构造并输出与 AOSP monkey 完全相同的 `// Monkey: Sending
Touch ...` 事件行。因此 MonkeyService 现有的日志读线程、EventTimeline
操作序列、崩溃现场取证、报告导出链路**全部原样复用**，无需改动。

**回退**

uiautomator2 的连接/启动任何一步失败（车机 ROM 禁用 Accessibility、
jar 推送被拒等），由调用方捕获异常后回退到盲发 monkey，不影响测试。
"""

import hashlib
import logging
import os
import random
import re
import threading
import time
from dataclasses import dataclass

logger = logging.getLogger("超级ADB.SmartMonkey")

# uiautomator2 server 在设备端的默认端口（u2.jar 内的 HTTP/JSONRPC 服务）
DEFAULT_U2_PORT = 9008

# 单次 UI 树解析后最多考虑的可点击节点数（防超大列表页拖慢决策）
MAX_CLICKABLE_NODES = 200

# 轨迹记录上限：崩溃分析只需崩溃前若干步，长期压测防内存膨胀
MAX_TRACE_ENTRIES = 2000


# --------------------------------------------------------------------- UI 树解析

@dataclass
class UIElement:
    """UI 树中的一个节点（只保留决策需要的字段）"""

    text: str = ""
    resource_id: str = ""
    cls: str = ""
    content_desc: str = ""
    clickable: bool = False
    enabled: bool = True
    bounds: tuple[int, int, int, int] = (0, 0, 0, 0)

    @property
    def center(self) -> tuple[int, int]:
        x1, y1, x2, y2 = self.bounds
        return ((x1 + x2) // 2, (y1 + y2) // 2)

    @property
    def label(self) -> str:
        """人类可读标识，用于运行日志与操作序列"""
        return self.text or self.content_desc or \
            self.resource_id.split("/")[-1] or self.cls.split(".")[-1] or "?"


_BOUNDS_RE = re.compile(r'\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]')


def _parse_bounds(s: str) -> tuple[int, int, int, int]:
    m = _BOUNDS_RE.search(s or "")
    if not m:
        return (0, 0, 0, 0)
    return tuple(int(g) for g in m.groups())  # type: ignore[return-value]


def parse_hierarchy(xml_text: str) -> list[UIElement]:
    """解析 uiautomator dump 的 XML，返回全部节点列表。

    用标准库 ElementTree：节点数量通常几百个，lxml 的性能优势在这里
    用不上，少一个依赖暴露面。
    """
    if not xml_text or "<hierarchy" not in xml_text:
        return []
    import xml.etree.ElementTree as ET

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    out: list[UIElement] = []
    for node in root.iter("node"):
        out.append(UIElement(
            text=(node.get("text") or "").strip(),
            resource_id=(node.get("resource-id") or "").strip(),
            cls=(node.get("class") or "").strip(),
            content_desc=(node.get("content-desc") or "").strip(),
            clickable=(node.get("clickable") == "true"),
            enabled=(node.get("enabled") != "false"),
            bounds=_parse_bounds(node.get("bounds") or ""),
        ))
    return out


def screen_signature(elements: list[UIElement]) -> str:
    """界面指纹：用于判断「这个界面是否访问过」。

    只取稳定的结构特征（类名 + 资源 id + 文本），不含坐标与索引——
    同一界面在滚动/重排后坐标会变，但特征集合基本稳定。
    """
    feats = sorted({
        f"{e.cls}|{e.resource_id}|{e.text[:40]}|{e.content_desc[:40]}"
        for e in elements if e.enabled
    })
    if not feats:
        return "empty"
    h = hashlib.md5("\n".join(feats).encode("utf-8", "replace"))
    return h.hexdigest()[:16]


def clickable_elements(elements: list[UIElement]) -> list[UIElement]:
    """筛出可用于点击的节点：clickable 且 enabled 且有非零面积。

    限制返回数量：超大列表页动辄上千节点，全部参与加权的性价比很低，
    取前 MAX_CLICKABLE_NODES 个即可（覆盖首屏可见区域）。
    """
    out = [
        e for e in elements
        if e.clickable and e.enabled
        and e.bounds[2] > e.bounds[0] and e.bounds[3] > e.bounds[1]
    ]
    return out[:MAX_CLICKABLE_NODES]


# --------------------------------------------------------------------- 覆盖率

class CoverageTracker:
    """记录已访问界面，引导事件优先探索新界面。

    跨包共享一个实例：同一应用的多个界面在不同包之间也可能重复，
    共享能避免重复探索。进程内单实例，不落盘（测试结束即丢弃）。
    """

    def __init__(self, max_signatures: int = 5000):
        self._seen: dict[str, int] = {}
        self._max = max_signatures
        self._lock = threading.Lock()

    def visit(self, sig: str) -> bool:
        """记录一次访问，返回是否为「首次进入该界面」"""
        with self._lock:
            if sig in self._seen:
                self._seen[sig] += 1
                return False
            if len(self._seen) >= self._max:
                # 淘汰访问次数最少的一半，避免无限增长
                keep = sorted(self._seen.items(), key=lambda kv: -kv[1])
                self._seen = dict(keep[: self._max // 2])
            self._seen[sig] = 1
            return True

    @property
    def explored(self) -> int:
        with self._lock:
            return len(self._seen)

    def clear(self):
        with self._lock:
            self._seen.clear()


# --------------------------------------------------------------------- 动作

@dataclass
class Action:
    """一次待执行的操作"""

    kind: str          # tap / long_tap / swipe / key / back
    x: int = 0
    y: int = 0
    x2: int = 0
    y2: int = 0
    label: str = ""
    keycode: str = ""


def choose_action(elements: list[UIElement], tracker: CoverageTracker,
                  rng: random.Random, width: int, height: int,
                  first_visit: bool) -> Action:
    """按权重挑选下一步动作。

    策略分层（对应「界面感知点击 + 覆盖率引导 + 保留随机性」）：
    1. 新界面（first_visit）→ 优先点未知元素，但避免立即返回
    2. 普通界面 → 在可点击控件中加权随机：
       - 有文本/描述的权重更高（更可能是有意义的按钮）
       - 列表项（含 item/list/recycler 类名）权重更高
    3. 固定保留约 8% 的纯随机坐标点击和 5% 的返回键，
       既兜住「可点击元素全被点过」的死界面，也保留盲发模式的
       时序随机性（真实用户不会只点标准控件）
    """
    roll = rng.random()
    clickables = clickable_elements(elements)

    # 5% 概率返回键：防止困在二级页面出不来
    if roll < 0.05:
        return Action(kind="back", keycode="KEYCODE_BACK", label="返回")

    # 8% 概率随机坐标点击：保留盲发模式的不确定性
    if roll < 0.13 or not clickables:
        if width > 0 and height > 0:
            # 避开顶部状态栏与底部导航区，落在内容区中段更可能有效
            x = rng.randint(int(width * 0.1), int(width * 0.9))
            y = rng.randint(int(height * 0.2), int(height * 0.85))
            return Action(kind="tap", x=x, y=y, label="随机坐标")
        return Action(kind="back", keycode="KEYCODE_BACK", label="返回")

    # 加权挑选目标控件
    weights = []
    for e in clickables:
        w = 1.0
        if e.text or e.content_desc:
            w += 3.0           # 有文字的更可能是功能入口
        if e.resource_id:
            w += 0.5
        cls_low = e.cls.lower()
        if any(k in cls_low for k in ("item", "list", "recycler", "grid")):
            w += 1.5           # 列表项能带出更多界面
        if first_visit:
            w += 1.0           # 新界面多给点击机会
        weights.append(w)

    pick = rng.choices(clickables, weights=weights, k=1)[0]
    x, y = pick.center
    # 10% 概率把有效点击升级为长按（触发长按菜单等隐藏入口）
    if rng.random() < 0.10:
        return Action(kind="long_tap", x=x, y=y, label=pick.label)
    return Action(kind="tap", x=x, y=y, label=pick.label)


def choose_swipe(rng: random.Random, width: int, height: int) -> Action:
    """生成一次纵向滑动（列表页浏览）"""
    x = rng.randint(int(width * 0.3), int(width * 0.7))
    y1 = rng.randint(int(height * 0.65), int(height * 0.8))
    y2 = rng.randint(int(height * 0.25), int(height * 0.4))
    return Action(kind="swipe", x=x, y=y1, x2=x, y2=y2, label="滑动")


# --------------------------------------------------------------------- 驱动

class SmartMonkeyDriver:
    """Popen 兼容的智能 monkey 驱动。

    调用方视角就是一个「会输出 monkey 事件行的进程」：
    - `stdout` 可 `read1()`，内容与 AOSP monkey 的 `-v -v -v` 格式一致
    - `poll()` 返回 None 表示仍在跑，返回 int 表示已结束
    - `terminate()` / `kill()` 停止驱动线程

    内部线程循环：
      读 UI 树 → 记录界面指纹 → 选动作 → 注入事件 → 写事件行 → 节流
    """

    def __init__(self, adb_service, device: str | None, package: str,
                 max_events: int, throttle_ms: int = 500,
                 tracker: CoverageTracker | None = None,
                 seed: str = "", u2_port: int = DEFAULT_U2_PORT,
                 snapshot_every: int = 20):
        self._adb = adb_service
        self._device = device
        self._package = package
        self._max_events = max(1, max_events)
        self._throttle = max(0, throttle_ms) / 1000.0
        self._tracker = tracker or CoverageTracker()
        self._u2_port = u2_port
        self._snapshot_every = max(1, snapshot_every)
        self._rng = random.Random(int(seed) if seed.isdigit() else None)

        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._exit_code: int | None = None

        # os.pipe 构造 stdout：驱动线程写，MonkeyService 的日志线程 read1
        r_fd, w_fd = os.pipe()
        self.stdout = os.fdopen(r_fd, "rb", buffering=0)
        self.stderr = None
        self.stdin = None
        self._write_fd = w_fd
        self._write_lock = threading.Lock()

        # 轨迹与统计（导出时可取）
        self.trace: list[dict] = []
        self.events_sent = 0
        self.screens_visited = 0
        self.new_screens = 0
        self.last_error = ""

    # -- Popen 兼容接口

    def poll(self) -> int | None:
        with self._lock:
            return self._exit_code

    def wait(self, timeout: float | None = None) -> int:
        t = self._thread
        if t is not None:
            t.join(timeout=timeout)
        with self._lock:
            return self._exit_code if self._exit_code is not None else -1

    def terminate(self):
        self._stop.set()

    def kill(self):
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=3.0)

    # -- 启动

    def start(self):
        """开始驱动线程（连接 uiautomator2 server 也在线程内完成，
        避免在 MonkeyService 的加锁启动路径里做长时间阻塞操作）"""
        self._thread = threading.Thread(
            target=self._worker, daemon=True, name="SmartMonkey")
        self._thread.start()

    def _worker(self):
        code = 0
        try:
            dev = self._connect()
            self._emit(f"// SmartMonkey: 已连接 uiautomator2 (port {self._u2_port})")
            width, height = self._window_size(dev)
            self._emit(f"// SmartMonkey: 屏幕 {width}x{height}，"
                       f"目标事件数 {self._max_events}")
            self._loop(dev, width, height)
        except Exception as e:
            code = 1
            self.last_error = str(e)
            logger.warning(f"智能 monkey 驱动异常退出: {e}")
            self._emit(f"// SmartMonkey: 驱动异常退出: {e}")
        finally:
            self._emit(f"// SmartMonkey: 结束，共注入 {self.events_sent} 个事件，"
                       f"访问 {self.screens_visited} 个界面"
                       f"（新界面 {self.new_screens}）")
            with self._write_lock:
                try:
                    os.close(self._write_fd)
                except OSError:
                    pass
                self._write_fd = -1
            with self._lock:
                self._exit_code = code

    def _connect(self):
        """连接 uiautomator2，返回 Device。失败抛异常由上层回退盲发。

        通过 ADBUTILS_ADB_PATH 让 adbutils 复用本项目配置的 adb 可执行文件，
        避免 adbutils 自带 adb 与项目 adb 版本冲突（server 版本不匹配会导致
        设备端连接失败）。
        """
        adb = None
        if hasattr(self._adb, "resolve_adb_path"):
            adb = self._adb.resolve_adb_path()
        if adb:
            os.environ["ADBUTILS_ADB_PATH"] = adb

        import uiautomator2 as u2

        serial = self._device
        if serial:
            return u2.connect(serial, port=self._u2_port)
        return u2.connect(port=self._u2_port)

    @staticmethod
    def _window_size(dev) -> tuple[int, int]:
        try:
            w, h = dev.window_size()
            if w > 0 and h > 0:
                return int(w), int(h)
        except Exception as e:
            logger.debug(f"获取屏幕尺寸失败: {e}")
        # 兜底：常见车机分辨率，随机坐标仍可用
        return (1280, 720)

    def _loop(self, dev, width: int, height: int):
        idle_rounds = 0
        started = time.monotonic()
        while not self._stop.is_set() and self.events_sent < self._max_events:
            # 绝对超时兜底：idle_rounds 只在**连续**失败时累积，设备「偶尔
            # 超时、偶尔成功」时会被反复清零，测试空转数小时而不报错。
            # 按 throttle 估算合理总时长（事件数 × 间隔）再留 3 倍余量。
            budget = self._max_events * (self._throttle + 1.0) * 3 + 60
            if time.monotonic() - started > budget:
                raise RuntimeError(
                    f"智能模式运行超过 {budget:.0f}s 仍未完成 "
                    f"（已注入 {self.events_sent}/{self._max_events} 个事件），"
                    f"疑似设备响应异常，终止本次测试")
            try:
                action, first_visit, sig = self._decide(dev, width, height)
            except Exception as e:
                # 单步决策失败（界面切换中 dump 失败等）不终止整体测试
                logger.debug(f"决策失败，重试: {e}")
                idle_rounds += 1
                if idle_rounds > 20:
                    raise RuntimeError(
                        f"连续 {idle_rounds} 次无法读取界面: {e}") from e
                self._stop.wait(0.5)
                continue
            idle_rounds = 0

            ok = self._execute(dev, action)
            self._record(action, sig, first_visit, ok)
            self._sleep_throttle()

    def _decide(self, dev, width: int, height: int):
        """读界面 → 更新覆盖率 → 选动作"""
        xml_text = dev.dump_hierarchy()
        elements = parse_hierarchy(xml_text)
        sig = screen_signature(elements)
        first_visit = self._tracker.visit(sig)
        self.screens_visited += 1
        if first_visit:
            self.new_screens += 1
            self._emit(f"// SmartMonkey: 进入新界面 {sig} "
                       f"(累计 {self._tracker.explored})")
        # 列表页偶尔滑动浏览，避免只在首屏点
        if not first_visit and self._rng.random() < 0.15:
            action = choose_swipe(self._rng, width, height)
        else:
            action = choose_action(elements, self._tracker, self._rng,
                                   width, height, first_visit)
        return action, first_visit, sig

    def _execute(self, dev, action: Action) -> bool:
        """执行动作并输出与 AOSP monkey 一致的事件行"""
        try:
            if action.kind == "tap":
                self._emit(f"// Monkey: Sending Touch (ACTION_DOWN): 0:"
                           f"({action.x}.0,{action.y}.0)")
                self._emit(f"// Monkey: Sending Touch (ACTION_UP): 0:"
                           f"({action.x}.0,{action.y}.0)")
                dev.click(action.x, action.y)
            elif action.kind == "long_tap":
                self._emit(f"// Monkey: Sending Touch (ACTION_DOWN): 0:"
                           f"({action.x}.0,{action.y}.0)")
                self._emit(f"// Monkey: Sending Touch (ACTION_UP): 0:"
                           f"({action.x}.0,{action.y}.0)")
                dev.long_click(action.x, action.y, 1.0)
            elif action.kind == "swipe":
                self._emit(f"// Monkey: Sending Touch (ACTION_DOWN): 0:"
                           f"({action.x}.0,{action.y}.0)")
                self._emit(f"// Monkey: Sending Touch (ACTION_MOVE): 0:"
                           f"({action.x2}.0,{action.y2}.0)")
                self._emit(f"// Monkey: Sending Touch (ACTION_UP): 0:"
                           f"({action.x2}.0,{action.y2}.0)")
                dev.swipe(action.x, action.y, action.x2, action.y2, 0.2)
            elif action.kind in ("back", "key"):
                code = action.keycode or "KEYCODE_BACK"
                self._emit(f"// Monkey: Sending Key (ACTION_DOWN): 3    {code}")
                self._emit(f"// Monkey: Sending Key (ACTION_UP): 3    {code}")
                dev.press(code)
            else:
                return False
            self.events_sent += 1
            return True
        except Exception as e:
            logger.debug(f"执行 {action.kind} 失败: {e}")
            return False

    def _record(self, action: Action, sig: str, first_visit: bool, ok: bool):
        """记录轨迹（崩溃分析用）"""
        self.trace.append({
            "ts": time.time(),
            "kind": action.kind,
            "label": action.label,
            "coord": (action.x, action.y, action.x2, action.y2),
            "screen": sig,
            "new_screen": first_visit,
            "ok": ok,
        })
        if len(self.trace) > MAX_TRACE_ENTRIES:
            del self.trace[: len(self.trace) - MAX_TRACE_ENTRIES]
        # 关键动作写日志，便于在运行日志里肉眼追踪
        desc = action.label
        if action.kind in ("tap", "long_tap"):
            desc += f" ({action.x},{action.y})"
        elif action.kind == "swipe":
            desc += f" ({action.x},{action.y})→({action.x2},{action.y2})"
        self._emit(f"// SmartMonkey: {action.kind} {desc} "
                   f"[{sig}{' NEW' if first_visit else ''}]")

    def _sleep_throttle(self):
        if self._throttle > 0:
            self._stop.wait(self._throttle)

    def _emit(self, line: str):
        """向 stdout 管道写一行（供日志线程读取）"""
        with self._write_lock:
            fd = self._write_fd
            if fd < 0:
                return
            try:
                os.write(fd, (line + "\n").encode("utf-8", "replace"))
            except OSError:
                # 管道已关闭（上层已切包/终止），停止写入
                pass
