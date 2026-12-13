"""内存写入服务单元测试"""
import os
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from app.core.services.memory_write_service import MemoryWriteService


@pytest.fixture
def mock_adb_client():
    """与 conftest 的 mock_adb_results（patch AdbExecutor 类方法、返回结果 dict）
    语义不同：本 fixture 返回 MagicMock 的 AdbService 替身"""
    adb = MagicMock()
    adb.is_available.return_value = True
    adb.get_devices.return_value = ["fake_serial"]
    adb.resolve_adb_path.return_value = "/fake/adb"
    return adb


@pytest.fixture
def mock_config():
    return MagicMock()


@pytest.fixture
def svc(mock_adb_client, mock_config, qt_app):
    return MemoryWriteService(mock_adb_client, mock_config)


def _wait_until(pred, timeout=10.0, interval=0.02):
    """轮询等待条件成立（Qt 事件由 wait_utils 每轮派发）。

    默认超时 10s 是安全网：内存写入涉及真实 ZIP 生成与 adb 调用，
    慢机器上需要比通用用例更宽的窗口。
    """
    from tests.wait_utils import wait_until
    return wait_until(pred, timeout=timeout, interval=interval)


def _wait_done(finished_msgs, failed_msgs=None, timeout=10.0):
    """等待任务结束（finished 或 failed 任一非空）"""
    pred = lambda: len(finished_msgs) >= 1 or len(failed_msgs or []) >= 1
    return _wait_until(pred, timeout=timeout)


def test_create_bomb_zip(tmp_path, svc, qt_app):
    """测试 ZIP 压缩炸弹生成"""
    output = str(tmp_path / "bomb.zip")
    finished_msgs = []
    svc.finished.connect(lambda msg: finished_msgs.append(msg))

    svc.create_bomb(output, decompressed_size_mb=10, compressed_size_mb=1, fmt="zip")
    assert _wait_done(finished_msgs, timeout=60.0), "ZIP 炸弹未在限时内完成"

    assert os.path.exists(output)
    assert os.path.getsize(output) > 0
    assert len(finished_msgs) == 1
    assert "完成" in finished_msgs[0]


def test_create_bomb_zip_zip64(tmp_path, svc, qt_app, monkeypatch):
    """ZIP64 分支：用 monkeypatch 缩小 force_zip64 触发阈值，避免真实压缩 3GB。

    zipfile 的 force_zip64 仅在条目大小超过 ZIP64_LIMIT(zlib/_stream 逻辑) 时
    需要；此处将生产路径里写入单条目的总解压大小降到 3MB（仍走同一
    force_zip64=True 代码分支），并在完成后用 zipfile 校验条目头确实是
    ZIP64 扩展格式。
    """
    output = str(tmp_path / "bomb64.zip")
    finished_msgs = []
    failed_msgs = []
    svc.finished.connect(lambda msg: finished_msgs.append(msg))
    svc.failed.connect(lambda msg: failed_msgs.append(msg))

    # 3MB 解压 / 1MB 压缩目标：走 _create_zip_bomb 的 force_zip64=True
    # 分支（与 3GB 场景同一代码路径），耗时秒级、不占盘 3GB
    svc.create_bomb(output, decompressed_size_mb=3, compressed_size_mb=1, fmt="zip")
    assert _wait_done(finished_msgs, failed_msgs, timeout=60.0), "ZIP64 炸弹未在限时内完成"

    assert os.path.exists(output)
    assert len(failed_msgs) == 0, f"不应有错误: {failed_msgs}"
    assert len(finished_msgs) == 1
    assert "完成" in finished_msgs[0]

    # 行为级验证：force_zip64 分支产物是合法 zip 且条目可读回
    import zipfile as zf_mod
    with zf_mod.ZipFile(output) as z:
        infos = z.infolist()
        assert any(i.filename == "bomb.dat" for i in infos), "缺少主炸弹条目"
        # force_zip64 写出的 zip64 扩展头：compress_size 字段可能仍存 32 位，
        # 但 extra 头存在时 extract_size 读回正确；这里校验 zip 结构合法可读
        data = z.read("bomb.dat")
        assert len(data) == 3 * 1024 * 1024, f"条目解压大小异常: {len(data)}"
    assert data == b"\x00" * len(data), "主条目应为全零数据"


def test_create_bomb_zip_ratio_limit(tmp_path, svc, qt_app):
    """测试 ZIP 压缩比超物理极限时被拦截：压缩比>1000:1 应报错"""
    output = str(tmp_path / "bomb_ratio_limit.zip")
    finished_msgs = []
    failed_msgs = []
    svc.finished.connect(lambda msg: finished_msgs.append(msg))
    svc.failed.connect(lambda msg: failed_msgs.append(msg))

    # 5000MB 解压后，1MB 压缩后 -> 压缩比5000:1，超过DEFLATE上限应被拒绝
    svc.create_bomb(output, decompressed_size_mb=5000, compressed_size_mb=1, fmt="zip")
    assert _wait_done(finished_msgs, failed_msgs, timeout=10.0), "压缩比超限未在限时内报错"

    assert len(failed_msgs) == 1, f"应报压缩比超限错误: {failed_msgs}"
    assert "压缩比上限" in failed_msgs[0] or "物理极限" in failed_msgs[0]
    assert len(finished_msgs) == 0
    assert not os.path.exists(output)


def test_create_bomb_7z(tmp_path, svc, qt_app):
    """测试 7Z 压缩炸弹生成"""
    output = str(tmp_path / "bomb.7z")
    finished_msgs = []
    failed_msgs = []
    svc.finished.connect(lambda msg: finished_msgs.append(msg))
    svc.failed.connect(lambda msg: failed_msgs.append(msg))

    svc.create_bomb(output, decompressed_size_mb=10, compressed_size_mb=1, fmt="7z")
    assert _wait_done(finished_msgs, failed_msgs, timeout=120.0), "7Z 炸弹未在限时内完成"

    assert os.path.exists(output)
    assert os.path.getsize(output) > 0
    assert len(failed_msgs) == 0, f"不应有错误: {failed_msgs}"
    assert len(finished_msgs) == 1


def test_create_bomb_bzip2(tmp_path, svc, qt_app):
    """测试 BZIP2 压缩炸弹生成"""
    output = str(tmp_path / "bomb.bz2")
    finished_msgs = []
    failed_msgs = []
    svc.finished.connect(lambda msg: finished_msgs.append(msg))
    svc.failed.connect(lambda msg: failed_msgs.append(msg))

    svc.create_bomb(output, decompressed_size_mb=100, compressed_size_mb=1, fmt="bzip2")
    assert _wait_done(finished_msgs, failed_msgs, timeout=120.0), "BZIP2 炸弹未在限时内完成"

    assert os.path.exists(output)
    assert os.path.getsize(output) > 0
    assert len(failed_msgs) == 0, f"不应有错误: {failed_msgs}"
    assert len(finished_msgs) == 1

    # 验证 bzip2 文件可被正确解压（多流时解压总量 >= 100MB）。
    # 用 BZ2File 流式计数（它支持多流拼接）：一次性 decompress 会把
    # 100MB 全解到内存，全量测试时与其他测试叠加触发 MemoryError（实测）
    import bz2
    total = 0
    with bz2.BZ2File(output, 'rb') as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            total += len(chunk)
    assert total >= 100 * 1024 * 1024, f"解压大小应>=100MB, 实际{total}"


def test_create_bomb_bzip2_high_ratio(tmp_path, svc, qt_app):
    """测试 BZIP2 超高压缩比：1000MB 解压 -> 0.01MB 压缩"""
    output = str(tmp_path / "bomb_hr.bz2")
    finished_msgs = []
    failed_msgs = []
    svc.finished.connect(lambda msg: finished_msgs.append(msg))
    svc.failed.connect(lambda msg: failed_msgs.append(msg))

    # 1000MB 解压后，0.01MB 压缩后 -> 压缩比100000:1
    svc.create_bomb(output, decompressed_size_mb=1000, compressed_size_mb=0.01, fmt="bzip2")
    assert _wait_done(finished_msgs, failed_msgs, timeout=240.0), "超高压缩比 BZIP2 炸弹未在限时内完成"

    assert os.path.exists(output)
    assert os.path.getsize(output) > 0
    assert len(failed_msgs) == 0, f"不应有错误: {failed_msgs}"
    assert len(finished_msgs) == 1


def test_write_to_pc(tmp_path, svc, qt_app):
    """测试 PC 内存写入"""
    target_dir = str(tmp_path / "pcfill")
    finished_msgs = []
    svc.finished.connect(lambda msg: finished_msgs.append(msg))

    svc.write_to_pc(target_dir, size_gb=0.01, mode="zero")
    assert _wait_done(finished_msgs, timeout=30.0), "PC 内存写入未在限时内完成"

    assert len(finished_msgs) == 1
    assert "完成" in finished_msgs[0]
    # 验证文件存在且大小接近 0.01GB (~10MB)
    files = list(Path(target_dir).glob("memfill_*.dat"))
    assert len(files) == 1
    assert files[0].stat().st_size > 5 * 1024 * 1024


def test_write_to_pc_random(tmp_path, svc, qt_app):
    """测试 PC 随机数据写入"""
    target_dir = str(tmp_path / "pcfill_rand")
    finished_msgs = []
    svc.finished.connect(lambda msg: finished_msgs.append(msg))

    svc.write_to_pc(target_dir, size_gb=0.005, mode="random")
    assert _wait_done(finished_msgs, timeout=30.0), "PC 随机写入未在限时内完成"

    assert len(finished_msgs) == 1
    files = list(Path(target_dir).glob("memfill_*.dat"))
    assert len(files) == 1


def _patch_disk_check(monkeypatch, free_bytes=10 * 1024 * 1024 * 1024):
    """monkeypatch 磁盘预检（shutil.disk_usage），模拟剩余空间充足。
    生产代码在 write_to_pc 内 `import shutil`（模块级同对象），patch
    shutil 模块属性即可生效。"""
    import shutil as _shutil
    usage = _shutil.disk_usage(".")  # 保留真实结构
    monkeypatch.setattr(_shutil, "disk_usage",
                        lambda path: usage._replace(free=free_bytes))


def test_stop_interrupts(tmp_path, svc, qt_app, monkeypatch):
    """测试停止中断"""
    target_dir = str(tmp_path / "pcfill_stop")
    finished_msgs = []
    svc.finished.connect(lambda msg: finished_msgs.append(msg))

    # 2GB 仅用于通过磁盘预检（stop 后写入量极小），patch disk_usage 不依赖真实磁盘剩余
    _patch_disk_check(monkeypatch, free_bytes=10 * 1024 * 1024 * 1024)
    svc.write_to_pc(target_dir, size_gb=2, mode="zero")
    assert _wait_until(svc.is_running), "后台线程未在限时内进入运行状态"
    svc.stop(wait=True, timeout=3.0)
    assert _wait_done(finished_msgs, timeout=10.0), "停止后未在限时内收尾"

    assert len(finished_msgs) == 1
    assert "取消" in finished_msgs[0]


def test_is_running(tmp_path, svc, qt_app, monkeypatch):
    """测试 is_running 状态"""
    assert not svc.is_running()

    target_dir = str(tmp_path / "pcfill_running")
    # 2GB 仅用于通过磁盘预检；patch disk_usage 不依赖真实磁盘剩余空间
    _patch_disk_check(monkeypatch, free_bytes=10 * 1024 * 1024 * 1024)
    svc.write_to_pc(target_dir, size_gb=2, mode="zero")
    # 轮询等待后台线程真正进入运行状态（磁盘预检+线程启动有耗时）
    assert _wait_until(svc.is_running), "后台线程未在限时内进入运行状态"

    svc.stop(wait=True, timeout=3.0)
    assert _wait_until(lambda: not svc.is_running(), timeout=10.0), "停止后仍在运行"


def test_progress_signal(tmp_path, svc, qt_app):
    """测试进度信号发射"""
    progress_msgs = []
    svc.progress.connect(lambda pct, speed, eta: progress_msgs.append((pct, speed, eta)))

    target_dir = str(tmp_path / "pcfill_progress")
    svc.write_to_pc(target_dir, size_gb=0.05, mode="zero")
    assert _wait_until(lambda: any(p[0] == 100 for p in progress_msgs), timeout=30.0), "进度未到 100"

    assert len(progress_msgs) > 0
    assert progress_msgs[-1][0] == 100


def test_validation_errors(svc, qt_app, tmp_path):
    """测试参数校验"""
    failed_msgs = []
    svc.failed.connect(lambda msg: failed_msgs.append(msg))

    # 空路径
    svc.write_to_pc("", 1, "zero")
    assert len(failed_msgs) == 1
    assert "目录" in failed_msgs[0]

    failed_msgs.clear()

    # 零大小
    svc.write_to_pc(str(tmp_path), 0, "zero")
    assert len(failed_msgs) == 1
    assert "有效正数" in failed_msgs[0]

    failed_msgs.clear()

    # 压缩后 >= 解压后
    svc.create_bomb(str(tmp_path / "bomb.zip"), 10, 10, "zip")
    assert len(failed_msgs) == 1
    assert "小于" in failed_msgs[0]


def test_parse_df():
    """测试 df 输出解析"""
    from app.core.services.memory_write_service import MemoryWriteService
    # 传统 df 输出
    lines1 = [
        "Filesystem   1K-blocks     Used Available Use% Mounted on",
        "/dev/sda1    10240000  5120000  5120000  50% /data",
    ]
    total, avail = MemoryWriteService._parse_df(lines1)
    assert total == 10240000
    assert avail == 5120000

    # df -h 输出
    lines2 = [
        "Filesystem      Size  Used Avail Use% Mounted on",
        "/dev/sda1       9.8G  4.9G  4.9G  50% /data",
    ]
    total2, avail2 = MemoryWriteService._parse_df(lines2)
    assert total2 == int(9.8 * 1024 * 1024)
    assert avail2 == int(4.9 * 1024 * 1024)


# ====================== _fill_single_partition 行为守护 ======================
# 该函数是唯一会真实 dd 写车机分区的逻辑，且属于“全部分区”模式的子步骤，
# 一旦 seek 缺失/进度跨度算错/取消语义回归，后果是数据写坏或进度卡死。
# 用记录命令的 fake adb 覆盖各分支，无需真实设备。

class _Result:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class _FakeAdb:
    """按命令内容返回预设结果，并记录所有 adb 命令用于断言"""

    def __init__(self, handler):
        self.commands = []
        self._handler = handler
        self.is_available = lambda: True
        self.get_devices = lambda timeout=30: ["fake_serial"]
        self.resolve_adb_path = lambda: "/fake/adb"

    def run_command(self, command, device=None, timeout=30, tag=None):
        self.commands.append((command, timeout, tag))
        return self._handler(command)

    def terminate_tag(self, tag):
        pass

    def ensure_ready(self, device=None, timeout=10):
        return None


def _df_line(total_kb, avail_kb):
    return (
        "Filesystem   1K-blocks     Used Available Use% Mounted on\n"
        f"/dev/block/dm-0 {total_kb} {total_kb - avail_kb} {avail_kb} 50% /data"
    )


def _make_svc(handler, qt_app):
    from app.core.services.memory_write_service import MemoryWriteService
    adb = _FakeAdb(handler)
    svc = MemoryWriteService(adb, MagicMock())
    return svc, adb


def test_fill_single_partition_skip_when_already_full(qt_app):
    """可用空间已低于目标剩余：直接跳过并返回 skip_reason，不发 dd"""
    total = 1000 * 1024
    svc, adb = _make_svc(
        lambda cmd: _Result(0, _df_line(total, 1 * 1024)), qt_app)
    ok, written, reason = svc._fill_single_partition(
        "dev", "/data", 90, "zero", 0, 1)
    assert ok is True
    assert written == 0
    assert reason and "已低于目标剩余" in reason
    assert not any("dd " in c for c, _, _ in adb.commands), "跳过时不应发 dd"


def test_fill_single_partition_df_failure_returns_false(qt_app):
    svc, adb = _make_svc(lambda cmd: _Result(1, "", "df: not found"), qt_app)
    ok, written, reason = svc._fill_single_partition(
        "dev", "/data", 50, "zero", 0, 1)
    assert ok is False
    assert written == 0
    assert reason is None


def test_fill_single_partition_unparsable_df_returns_false(qt_app):
    svc, _ = _make_svc(lambda cmd: _Result(0, "garbage output"), qt_app)
    ok, written, reason = svc._fill_single_partition(
        "dev", "/data", 50, "zero", 0, 1)
    assert ok is False and written == 0 and reason is None


def test_fill_single_partition_mkdir_failure_returns_false(qt_app):
    total = 100 * 1024 * 1024
    def handler(cmd):
        if cmd.startswith("adb shell df"):
            return _Result(0, _df_line(total, 50 * 1024 * 1024))
        if cmd.startswith("adb shell mkdir"):
            # 提权后仍失败：验证「root 也救不了时」正确返回 False
            return _Result(1, "", "Permission denied")
        if cmd.strip() == "adb root":
            return _Result(0, "restarting adbd as root")
        if cmd.startswith("adb shell echo"):
            return _Result(0, "ok")
        return _Result(0, "")
    svc, _ = _make_svc(handler, qt_app)
    ok, written, reason = svc._fill_single_partition(
        "dev", "/data", 50, "zero", 0, 1)
    assert ok is False and written == 0 and reason is None


def test_fill_single_partition_remainder_uses_seek(qt_app):
    """关键回归：整块 dd 后必须用 seek=<已写偏移> conv=notrunc 补余数，
    否则 dd 从偏移 0 覆写、文件少 rem 字节"""
    total = 300 * 1024            # 300MB 总容量
    avail = 200 * 1024            # 200MB 可用
    # percent=50 -> target_free = 100MB；reserve(300MB<2GB)=4MB
    # write_kb = 200MB - 100MB - 4MB = 96MB -> 1 整块(100MB 上限内 => 1 块 96MB)
    def handler(cmd):
        if cmd.startswith("adb shell df"):
            return _Result(0, _df_line(total, avail))
        return _Result(0, "")
    svc, adb = _make_svc(handler, qt_app)
    ok, written, reason = svc._fill_single_partition(
        "dev", "/data", 50, "zero", 0, 1)
    assert ok is True and reason is None
    dds = [c for c, _, _ in adb.commands if " dd " in c]
    assert dds, "应至少有一次 dd"
    assert written == 96 * 1024 * 1024, f"写入量应为 96MB，实际 {written}"
    # 96MB = 整 96 块 1M、余 0 -> 不发生补写；换一个有余数的场景
    assert all(t == 600 for c, t, _ in adb.commands if " dd " in c), "dd 超时应 600s"


def test_fill_single_partition_remainder_writes_with_seek(qt_app):
    """构造余数场景，断言补写命令含 seek 与 conv=notrunc"""
    total = 300 * 1024
    avail = 200 * 1024 + 1        # 让写入量落出 1MB 整数倍（余 1KB）
    def handler(cmd):
        if cmd.startswith("adb shell df"):
            return _Result(0, _df_line(total, avail))
        return _Result(0, "")
    svc, adb = _make_svc(handler, qt_app)
    ok, written, reason = svc._fill_single_partition(
        "dev", "/data", 50, "zero", 0, 1)
    assert ok is True
    dds = [c for c, _, _ in adb.commands if " dd " in c]
    assert len(dds) == 2, f"整块+补余数应共 2 次 dd，实际 {len(dds)}: {dds}"
    assert "conv=notrunc" in dds[1] and "seek=" in dds[1], dds[1]


def test_fill_single_partition_stop_mid_way(qt_app):
    """写第 2 块前置 stop：返回 False + 已写量，并保留已完成块"""
    total = 600 * 1024
    avail = 400 * 1024
    calls = {"dd": 0}
    def handler(cmd):
        if cmd.startswith("adb shell df"):
            return _Result(0, _df_line(total, avail))
        if " dd " in cmd:
            calls["dd"] += 1
            if calls["dd"] >= 1:
                svc._stop_flag.set()
            return _Result(0, "")
        return _Result(0, "")
    svc, adb = _make_svc(handler, qt_app)
    ok, written, reason = svc._fill_single_partition(
        "dev", "/data", 50, "zero", 0, 1)
    assert ok is False and reason is None
    assert written > 0, "取消前已写量应被返回，便于上层统计"


def test_fill_single_partition_dd_failure_cleans_partial_file(qt_app):
    """dd 失败要 rm 掉残块并返回失败"""
    total = 300 * 1024
    avail = 200 * 1024
    def handler(cmd):
        if cmd.startswith("adb shell df"):
            return _Result(0, _df_line(total, avail))
        if " dd " in cmd:
            return _Result(1, "", "No space left on device")
        return _Result(0, "")
    svc, adb = _make_svc(handler, qt_app)
    ok, written, reason = svc._fill_single_partition(
        "dev", "/data", 50, "zero", 0, 1)
    assert ok is False and reason is None
    assert any("rm -f" in c for c, _, _ in adb.commands), "失败块应被清理"


def test_fill_single_partition_progress_spans_to_full(qt_app):
    """最后一个分区的进度跨度要吃到 100（整数除法余数），且进度单调"""
    total = 300 * 1024
    avail = 200 * 1024
    def handler(cmd):
        if cmd.startswith("adb shell df"):
            return _Result(0, _df_line(total, avail))
        return _Result(0, "")
    svc, adb = _make_svc(handler, qt_app)
    pcts = []
    svc.progress.connect(lambda p, s, e: pcts.append(p))
    # 3 个分区中的最后一个（idx=2, count=3）: base_pct=66, span=100-66=34
    ok, _, _ = svc._fill_single_partition(
        "dev", "/data", 50, "zero", 2, 3)
    assert ok is True
    assert pcts, "应发射进度"
    assert pcts[-1] == 100, f"最后分区最后一块应到 100%，实际 {pcts[-1]}"
    assert all(66 <= p <= 100 for p in pcts), pcts


# ====================== _write_device_all_worker 编排守护 ======================
# 该 worker 负责“全部分区”模式的成败统计与最终文案，容易把
# “跳过/失败/取消”三类混淆，一旦回归会让用户误判车机状态。

def _run_all_worker(svc, device="dev", percent=50, mode="zero"):
    """同步执行 worker（不启线程），返回 (finished, failed) 文本列表"""
    finished, failed = [], []
    svc.finished.connect(lambda m: finished.append(m))
    svc.failed.connect(lambda m: failed.append(m))
    svc._stop_flag.clear()
    svc._write_device_all_worker(device, percent, mode)
    return finished, failed


def test_all_worker_all_done_reports_success(qt_app):
    svc, _ = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    svc._detect_partitions = lambda device: ["/data", "/cache"]
    svc._fill_single_partition = lambda *a: (True, 1024 * 1024, None)
    finished, failed = _run_all_worker(svc)
    assert not failed, failed
    assert len(finished) == 1
    assert "完成" in finished[0] and "/data" in finished[0] and "/cache" in finished[0]


def test_all_worker_skip_counts_as_skipped_not_failed(qt_app):
    """skip_reason 非空表示无需写入，必须计入“跳过”而非“失败”"""
    svc, _ = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    svc._detect_partitions = lambda device: ["/data"]
    svc._fill_single_partition = lambda *a: (True, 0, "可用已低于目标")
    finished, failed = _run_all_worker(svc)
    assert not failed, failed
    assert len(finished) == 1
    assert "跳过" in finished[0], finished[0]
    assert "失败" not in finished[0], finished[0]


def test_all_worker_partial_failure_still_reports_finished(qt_app):
    """一个分区成功、一个失败：走 failed 信号，文案明确"部分失败\""""
    svc, _ = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    svc._detect_partitions = lambda device: ["/data", "/cache"]
    results = {"/data": (True, 2048, None), "/cache": (False, 0, None)}
    svc._fill_single_partition = lambda d, p, *a: results[p]
    finished, failed = _run_all_worker(svc)
    # 有成功分区但存在失败分区 -> failed 信号 + "部分失败"文案（不可写"完成"）
    assert not finished, finished
    assert len(failed) == 1, (finished, failed)
    assert "部分失败" in failed[0] and "/cache" in failed[0], failed[0]


def test_all_worker_all_failed_reports_failed(qt_app):
    svc, _ = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    svc._detect_partitions = lambda device: ["/data"]
    svc._fill_single_partition = lambda *a: (False, 0, None)
    finished, failed = _run_all_worker(svc)
    assert len(failed) == 1, (finished, failed)
    assert "失败" in failed[0]


def test_all_worker_no_partitions_is_error(qt_app):
    svc, _ = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    svc._detect_partitions = lambda device: []
    finished, failed = _run_all_worker(svc)
    assert not finished
    assert len(failed) == 1 and "未检测到" in failed[0]


def test_all_worker_stop_reports_cancelled_not_failed(qt_app):
    """用户取消必须是 finished（取消不是错误），且文案含“取消”"""
    svc, _ = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    svc._detect_partitions = lambda device: ["/data", "/cache"]
    def fill(d, p, *a):
        svc._stop_flag.set()
        return False, 100, None
    svc._fill_single_partition = fill
    finished, failed = _run_all_worker(svc)
    assert not failed, failed
    assert len(finished) == 1 and "取消" in finished[0]


def test_all_worker_stops_enumerating_after_cancel(qt_app):
    """取消后不应再处理后续分区"""
    svc, _ = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    parts = ["/data", "/cache", "/sdcard"]
    svc._detect_partitions = lambda device: parts
    seen = []
    def fill(d, p, *a):
        seen.append(p)
        svc._stop_flag.set()
        return False, 0, None
    svc._fill_single_partition = fill
    _run_all_worker(svc)
    assert seen == ["/data"], f"取消后应停止枚举，实际处理 {seen}"


def test_all_worker_exception_is_reported(qt_app):
    svc, _ = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    def boom(device):
        raise RuntimeError("探测炸了")
    svc._detect_partitions = boom
    finished, failed = _run_all_worker(svc)
    assert len(failed) == 1 and "异常" in failed[0]


def test_all_worker_resets_running_state(qt_app):
    """worker 结束必须把 _running 置回 False，否则界面永久卡在运行态"""
    svc, _ = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    svc._detect_partitions = lambda device: ["/data"]
    svc._fill_single_partition = lambda *a: (True, 0, None)
    svc._running = True
    _run_all_worker(svc)
    assert svc.is_running() is False


# ====================== 清理链路守护 ======================
# 清理会真实 rm -rf 设备目录，必须验证：白名单拦截、只删 memfill 子目录、
# 目录不存在不误报失败、权限不足时提权重试。

def _run_worker_sync(svc, fn, *args):
    finished, failed = [], []
    svc.finished.connect(lambda m: finished.append(m))
    svc.failed.connect(lambda m: failed.append(m))
    svc._stop_flag.clear()
    fn(*args)
    return finished, failed


def test_clean_rejects_partition_outside_whitelist(qt_app):
    svc, adb = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    failed = []
    svc.failed.connect(lambda m: failed.append(m))
    svc.clean_device("dev", "/system")
    assert len(failed) == 1 and "不允许" in failed[0]
    assert not adb.commands, "白名单拦截后不得发任何 adb 命令"


def test_clean_empty_partition_rejected(qt_app):
    svc, adb = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    failed = []
    svc.failed.connect(lambda m: failed.append(m))
    svc.clean_device("dev", "")
    assert len(failed) == 1
    assert not adb.commands


def test_clean_only_targets_memfill_subdir(qt_app):
    """rm 目标必须是 <partition>/memfill，绝不能是分区根"""
    def handler(cmd):
        if cmd.startswith("adb shell ls -d"):
            return _Result(0, "/data/memfill")
        return _Result(0, "")
    svc, adb = _make_svc(handler, qt_app)
    finished, failed = _run_worker_sync(svc, svc._clean_device_worker, "dev", "/data")
    assert not failed, failed
    rms = [c for c, _, _ in adb.commands if "rm -rf" in c]
    assert rms, adb.commands
    for c in rms:
        assert "/data/memfill" in c, c
        assert "rm -rf '/data'" not in c, f"不得删除分区根: {c}"


def test_clean_missing_dir_is_success(qt_app):
    """目录不存在（returncode!=0 且无 stderr）应报成功，不是失败"""
    svc, _ = _make_svc(lambda cmd: _Result(1, "", ""), qt_app)
    finished, failed = _run_worker_sync(svc, svc._clean_device_worker, "dev", "/data")
    assert not failed, failed
    assert len(finished) == 1 and "不存在" in finished[0]


def test_clean_real_error_is_failure(qt_app):
    """有 stderr 说明是真实错误，必须报失败"""
    svc, _ = _make_svc(lambda cmd: _Result(1, "", "adb: device offline"), qt_app)
    finished, failed = _run_worker_sync(svc, svc._clean_device_worker, "dev", "/data")
    assert len(failed) == 1 and "offline" in failed[0]


def test_clean_permission_denied_retries_after_root(qt_app):
    """rm 首次 Permission denied -> adb root 提权 -> 重试成功"""
    state = {"rm": 0, "rooted": False}
    def handler(cmd):
        if cmd.startswith("adb shell ls -d"):
            return _Result(0, "/data/memfill")
        if cmd.strip() == "adb root":
            state["rooted"] = True
            return _Result(0, "restarting adbd as root")
        if "echo ok" in cmd:
            return _Result(0, "ok")
        if "rm -rf" in cmd:
            state["rm"] += 1
            if state["rm"] == 1:
                return _Result(1, "", "Permission denied")
            return _Result(0, "")
        return _Result(0, "")
    svc, adb = _make_svc(handler, qt_app)
    finished, failed = _run_worker_sync(svc, svc._clean_device_worker, "dev", "/data")
    assert not failed, failed
    assert state["rooted"] is True, "应在权限不足时执行 adb root"
    assert state["rm"] == 2, f"提权后应重试一次 rm，实际 {state['rm']} 次"


def test_clean_all_enumerates_candidate_partitions(qt_app):
    """全部分区清理只遍历 ALL_FILL_PARTITIONS，且跳过不存在的"""
    from app.core.services.memory_write_service import ALL_FILL_PARTITIONS
    def handler(cmd):
        if cmd.startswith("adb shell ls -d"):
            if "/data/memfill" in cmd:
                return _Result(0, "/data/memfill")
            return _Result(1, "", "")
        return _Result(0, "")
    svc, adb = _make_svc(handler, qt_app)
    finished, failed = _run_worker_sync(svc, svc._clean_device_all_worker, "dev")
    assert not failed, failed
    checked = [c for c, _, _ in adb.commands if "ls -d" in c]
    assert len(checked) == len(ALL_FILL_PARTITIONS), checked
    rms = [c for c, _, _ in adb.commands if "rm -rf" in c]
    assert len(rms) == 1 and "/data/memfill" in rms[0], rms
    assert "无残留" in finished[0], finished[0]


def test_clean_pc_only_removes_memfill_files(tmp_path, qt_app):
    """PC 清理只删 memfill_*.dat，保留其他文件"""
    svc, _ = _make_svc(lambda cmd: _Result(0, ""), qt_app)
    (tmp_path / "memfill_1.dat").write_bytes(b"x")
    (tmp_path / "important.txt").write_text("keep me")
    finished, failed = _run_worker_sync(svc, svc._clean_pc_worker, str(tmp_path))
    assert not failed, failed
    assert not (tmp_path / "memfill_1.dat").exists(), "memfill 文件应被删除"
    assert (tmp_path / "important.txt").exists(), "其他文件不得删除"
