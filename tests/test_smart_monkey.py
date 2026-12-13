"""智能 Monkey 驱动单测（不依赖真机）

覆盖：
- UI 树解析与边界解析
- 界面指纹（稳定性：滚动改变坐标不应改变指纹）
- 可点击节点筛选
- 覆盖率跟踪（首次访问判定 / 上限淘汰）
- 动作选择策略（新界面优先、返回键概率、随机坐标兜底）
- Popen 兼容接口（poll/terminate/emit/管道关闭幂等）
"""
import os
import random

from app.core.services.smart_monkey import (
    CoverageTracker,
    SmartMonkeyDriver,
    choose_action,
    choose_swipe,
    clickable_elements,
    parse_hierarchy,
    screen_signature,
)

HIERARCHY = """<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout"
        package="com.demo" content-desc="" clickable="false" enabled="true"
        bounds="[0,0][1280,720]">
    <node index="1" text="首页" resource-id="com.demo:id/tab_home"
          class="android.widget.Button" package="com.demo" content-desc=""
          clickable="true" enabled="true" bounds="[100,600][300,700]" />
    <node index="2" text="" resource-id="com.demo:id/tab_list"
          class="android.widget.Button" package="com.demo" content-desc="列表"
          clickable="true" enabled="true" bounds="[400,600][600,700]" />
    <node index="3" text="禁用按钮" resource-id="com.demo:id/disabled"
          class="android.widget.Button" package="com.demo" content-desc=""
          clickable="true" enabled="false" bounds="[700,600][900,700]" />
    <node index="4" text="" resource-id="" class="android.widget.TextView"
          package="com.demo" content-desc="" clickable="false" enabled="true"
          bounds="[0,0][0,0]" />
    <node class="androidx.recyclerview.widget.RecyclerViewItem"
          text="项目一" resource-id="" content-desc="" clickable="true"
          enabled="true" bounds="[0,100][1280,200]" />
  </node>
</hierarchy>"""


def test_parse_hierarchy_extracts_nodes():
    elems = parse_hierarchy(HIERARCHY)
    assert len(elems) == 6
    home = next(e for e in elems if e.text == "首页")
    assert home.bounds == (100, 600, 300, 700)
    assert home.center == (200, 650)
    assert home.clickable is True
    assert home.resource_id == "com.demo:id/tab_home"
    assert home.label == "首页"

    desc = next(e for e in elems if e.content_desc == "列表")
    assert desc.label == "列表"
    # 无 text/desc 时退到资源 id 末段
    rid = next(e for e in elems if e.resource_id == "com.demo:id/tab_list")
    assert rid.label == "列表"  # content-desc 优先


def test_parse_hierarchy_bad_input():
    assert parse_hierarchy("") == []
    assert parse_hierarchy("not xml") == []
    assert parse_hierarchy("<hierarchy><node") == []  # 截断 XML


def test_screen_signature_stable_across_coordinate_changes():
    elems1 = parse_hierarchy(HIERARCHY)
    # 坐标变化（滚动/重排）但结构不变 → 指纹必须一致
    moved = HIERARCHY.replace("[100,600][300,700]", "[100,500][300,600]")
    elems2 = parse_hierarchy(moved)
    assert screen_signature(elems1) == screen_signature(elems2)

    # 结构变化（多了个按钮）→ 指纹变化
    more = HIERARCHY.replace(
        "</node>\n</hierarchy>",
        '<node text="新增" class="android.widget.Button" clickable="true" '
        'enabled="true" bounds="[0,0][10,10]" /></node>\n</hierarchy>')
    assert screen_signature(parse_hierarchy(more)) != screen_signature(elems1)


def test_clickable_elements_filters():
    elems = parse_hierarchy(HIERARCHY)
    clickables = clickable_elements(elems)
    labels = [e.label for e in clickables]
    assert "首页" in labels
    assert "禁用按钮" not in labels          # enabled=false 排除
    assert all(e.clickable for e in clickables)
    # 零面积节点被排除
    assert all(e.bounds[2] > e.bounds[0] and e.bounds[3] > e.bounds[1]
               for e in clickables)


def test_coverage_tracker_first_visit():
    tr = CoverageTracker()
    assert tr.visit("a") is True
    assert tr.visit("a") is False
    assert tr.visit("b") is True
    assert tr.explored == 2
    tr.clear()
    assert tr.explored == 0


def test_coverage_tracker_eviction():
    tr = CoverageTracker(max_signatures=10)
    for i in range(10):
        tr.visit(f"s{i}")
    assert tr.explored == 10
    # 超出上限触发淘汰（保留访问次数多的一半）
    tr.visit("s9")
    tr.visit("s9")
    tr.visit("new1")
    assert tr.explored <= 10


def test_choose_action_returns_back_sometimes():
    elems = parse_hierarchy(HIERARCHY)
    tr = CoverageTracker()
    rng = random.Random(0)
    kinds = set()
    for _ in range(400):
        a = choose_action(elems, tr, rng, 1280, 720, False)
        kinds.add(a.kind)
    # 长期看应包含返回键与点击
    assert "back" in kinds
    assert "tap" in kinds


def test_choose_action_without_clickables_falls_back():
    rng = random.Random(1)
    a = choose_action([], CoverageTracker(), rng, 1280, 720, False)
    assert a.kind in ("tap", "back")


def test_choose_action_prefers_labeled_buttons():
    """有文字的控件权重更高：统计命中率应明显超过均分"""
    elems = parse_hierarchy(HIERARCHY)
    tr = CoverageTracker()
    rng = random.Random(42)
    tapped = []
    for _ in range(300):
        a = choose_action(elems, tr, rng, 1280, 720, False)
        if a.kind in ("tap", "long_tap") and a.label != "随机坐标":
            tapped.append(a.label)
    assert tapped
    # 有文本/描述的节点占多数
    labeled = [x for x in tapped if x in ("首页", "列表", "项目一")]
    assert len(labeled) / len(tapped) > 0.7


def test_choose_swipe_within_screen():
    rng = random.Random(7)
    for _ in range(50):
        a = choose_swipe(rng, 1280, 720)
        assert a.kind == "swipe"
        assert a.x == a.x2
        assert 0 < a.x < 1280
        # 自下向上滑动
        assert a.y > a.y2
        assert 0 < a.y2 < a.y < 720


class FakeDev:
    def __init__(self, hierarchy=HIERARCHY):
        self._h = hierarchy
        self.calls = []

    def dump_hierarchy(self):
        return self._h

    def click(self, x, y):
        self.calls.append(("click", x, y))

    def long_click(self, x, y, duration=0.5):
        self.calls.append(("long_click", x, y))

    def swipe(self, fx, fy, tx, ty, duration=0.5):
        self.calls.append(("swipe", fx, fy, tx, ty))

    def press(self, key):
        self.calls.append(("press", key))


def _make_driver(**over):
    kw = dict(max_events=5, throttle_ms=0, seed="7")
    kw.update(over)
    return SmartMonkeyDriver(adb_service=object(), device="d",
                             package="com.demo", **kw)


def test_driver_emits_monkey_compatible_events():
    drv = _make_driver()
    dev = FakeDev()
    try:
        drv._loop(dev, 1280, 720)
    finally:
        drv._write_fd and os.close(drv._write_fd)
        drv._write_fd = -1
    assert drv.events_sent == 5
    assert len(dev.calls) == 5
    assert drv.screens_visited == 5
    # 首轮必是新界面
    assert drv.new_screens >= 1
    assert len(drv.trace) == 5
    assert drv.trace[0]["new_screen"] is True

    # stdout 里必须含 AOSP monkey 兼容事件行
    data = drv.stdout.read().decode("utf-8", "replace")
    assert "// Monkey: Sending" in data
    assert "// SmartMonkey:" in data


def test_driver_poll_lifecycle():
    drv = _make_driver(max_events=1)
    assert drv.poll() is None
    drv._worker_done = False

    class OneShotDev(FakeDev):
        pass

    # 直接走完整 worker：需要 mock u2.connect
    import app.core.services.smart_monkey as sm

    orig = drv._connect
    drv._connect = lambda: OneShotDev()
    drv._window_size = staticmethod(lambda dev: (1280, 720))
    try:
        drv.start()
        drv.wait(timeout=5)
    finally:
        drv._connect = orig
        try:
            drv.stdout.close()
        except Exception:
            pass
    assert drv.poll() == 0
    assert drv.events_sent == 1
    assert sm is not None


def test_driver_terminate_stops_loop():
    drv = _make_driver(max_events=10000)

    class SlowDev(FakeDev):
        def click(self, x, y):
            super().click(x, y)

    drv._throttle = 0.05
    import threading
    t = threading.Thread(target=lambda: drv._loop(
        SlowDev(), 1280, 720), daemon=True)
    t.start()
    import time
    time.sleep(0.15)
    drv.terminate()
    t.join(timeout=3)
    assert not t.is_alive()
    assert drv.events_sent < 10000
    try:
        drv.stdout.close()
    except Exception:
        pass


def test_driver_emit_after_close_is_safe():
    drv = _make_driver(max_events=1)
    os.close(drv._write_fd)
    drv._write_fd = -1
    # 管道关闭后写事件不应抛异常
    drv._emit("should not raise")
    try:
        drv.stdout.close()
    except Exception:
        pass


def test_driver_records_error_on_connect_failure():
    """连接失败时应记录错误、退出码非 0，且可通过 stdout 看到说明"""
    drv = _make_driver(max_events=1)

    def boom():
        raise RuntimeError("car head unit blocks accessibility")

    drv._connect = boom
    drv.start()
    drv.wait(timeout=5)
    assert drv.poll() == 1
    assert "accessibility" in drv.last_error
    data = drv.stdout.read().decode("utf-8", "replace")
    assert "驱动异常退出" in data
    drv.stdout.close()


def test_driver_handles_dump_failure_with_retry_limit():
    """连续 dump 失败超过阈值应中止而非死循环"""
    drv = _make_driver(max_events=100)

    class BrokenDev(FakeDev):
        def dump_hierarchy(self):
            raise RuntimeError("dump failed")

    drv._stop.wait = lambda t: False  # 不真正等待，加速测试
    try:
        drv._loop(BrokenDev(), 1280, 720)
    except RuntimeError as e:
        assert "无法读取界面" in str(e)
    else:
        raise AssertionError("应抛 RuntimeError")
    finally:
        try:
            drv.stdout.close()
        except Exception:
            pass
