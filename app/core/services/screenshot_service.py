"""
截图服务
默认存到用户主目录 超级ADB/截图/（跨平台），文件名自动带时间戳
文件夹不存在则创建，已存在则不重建
路径可在设置中修改
支持多屏幕截图：
  普通屏幕用 screencap -d N -p
  FLAG_SECURE / HWC 直连屏幕用 su 0 screencap -d N 获取 raw 再转 PNG
"""

import logging
import os
import re
import struct
import threading
import uuid
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, Signal

from ... import mask_serial
from .adb_service import AdbService
from .config_service import ConfigService

logger = logging.getLogger("超级ADB.ScreenshotService")


class ScreenshotService(QObject):
    """截图服务"""

    captured = Signal(str)   # 保存成功，传出文件路径
    failed = Signal(str)     # 失败，传出错误信息

    SUBDIR = "截图"
    # 黑图判定的 PNG 文件大小下限基值；实际阈值按分辨率自适应
    # （见 _black_png_threshold），小屏（总像素低于 _SMALL_SCREEN_PIXELS）
    # 直接跳过该启发，防止纯色但合法的小分辨率截图被误判为黑图
    BLACK_PNG_THRESHOLD_BASE = 2048
    _SMALL_SCREEN_PIXELS = 300000  # 总像素低于此值视为小屏，禁用大小启发

    def __init__(self, adb_service: AdbService, config_service: ConfigService, parent=None):
        super().__init__(parent)
        self._adb = adb_service
        self._config = config_service
        # 截图进行中标志：重复请求直接忽略（capture 无并发去重时
        # 多请求并发会互相覆盖远端/本地临时文件）
        self._capture_lock = threading.Lock()

    def _default_dir(self) -> Path:
        """默认目录：用户主目录下/超级ADB/截图/（跨平台兼容）"""
        return Path.home() / "超级ADB" / self.SUBDIR

    def get_target_dir(self) -> Path:
        """获取截图保存目录，不存在则创建。

        创建失败（配置目录指向文件/已移除的盘符/无写权限）不抛异常：
        该方法被 UI 槽直接调用（刷新"保存到"标签、打开文件夹），异常
        冒泡进 Qt 槽会中断槽执行并丢失后续 UI 复位。失败时回退到默认
        目录（用户主目录一定可写），连默认目录也建不了才退化为返回路径
        （写盘阶段会给出明确错误）。
        """
        configured = self._config.get_screenshot_dir()
        target = Path(configured) if configured else self._default_dir()
        try:
            target.mkdir(parents=True, exist_ok=True)
            return target
        except OSError as e:
            logger.warning(f"创建截图目录失败（{target}）: {e}，回退默认目录")
        fallback = self._default_dir()
        try:
            fallback.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            logger.warning(f"创建默认截图目录也失败（{fallback}）: {e}")
        return fallback

    def capture(self, device: str | None = None, display_id: str | None = None) -> None:
        """执行截图，后台线程执行，通过信号通知结果"""
        # 并发去重：截图进行中时忽略新请求（两个 worker 并发会互相
        # 干扰 screencap/pull 流程），标志由 _capture_worker finally 释放
        if not self._capture_lock.acquire(blocking=False):
            logger.info("截图进行中，忽略重复请求")
            # 用户需感知请求被忽略，否则界面无任何反馈
            self.failed.emit("截图进行中，请稍候再试")
            return
        # 校验 display_id 防止命令注入
        if display_id is not None:
            try:
                int(display_id)
            except (ValueError, TypeError):
                self._capture_lock.release()
                self.failed.emit(f"无效的屏幕 ID: {display_id}")
                return
        logger.info(f"capture 开始: device={mask_serial(device)}, display_id={display_id}")
        try:
            # is_available 不在此处调用：冷缓存下 find_adb 会试跑多次子进程
            # （内置 adb 最多 3 次重试 × 0.8s），UI 线程同步执行会卡顿数秒。
            # 校验移到 _capture_worker（后台线程）开头。
            t = threading.Thread(
                target=self._capture_worker,
                args=(device, display_id),
                daemon=True,
                name="ScreenshotWorker",
            )
            t.start()
        except Exception as e:
            # 起线程前异常（线程资源不足等）必须释放锁，
            # 否则截图功能永久卡在"进行中"
            self._capture_lock.release()
            logger.exception("截图 worker 启动失败")
            self.failed.emit(f"截图启动失败: {e}")

    def _capture_worker(self, device: str | None, display_id: str | None):
        """后台执行截图，多策略链。
        远端临时文件带唯一后缀：并发截图会话互不覆盖，清理也不会误删他人在途文件
        """
        uid = uuid.uuid4().hex[:8]
        remote_path = f"/sdcard/super_adb_screenshot_{uid}.png"
        remote_raw = f"/sdcard/super_adb_screenshot_{uid}.raw"
        try:
            if not self._adb.is_available():
                logger.warning("ADB 不可用")
                self.failed.emit(self._adb.MSG_NO_ADB)
                return
            devices = self._adb.get_devices()
            if not devices:
                logger.warning("未检测到设备")
                self.failed.emit(self._adb.MSG_NO_DEVICE)
                return
            logger.info(f"可用设备: {[mask_serial(d) for d in devices]}, 当前设备: {mask_serial(device or devices[0])}")

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            unique_suffix = uuid.uuid4().hex[:8]
            target_dir = self.get_target_dir()
            save_path = target_dir / f"screenshot_{timestamp}_{unique_suffix}.png"
            logger.info(f"截图 worker 开始: device={mask_serial(device)}, display_id={display_id}, save={save_path}")

            # 策略1：screencap -d N -p（PNG）
            if self._try_screencap_png(device, display_id, remote_path, save_path):
                logger.info(f"截图已保存(PNG模式): {save_path}")
                self.captured.emit(str(save_path))
                return  # 设备端临时文件统一由 finally 清理

            # PNG 失败（命令失败或黑图）→ 尝试 raw 模式
            self._cleanup_local(save_path)

            # 策略2：su 0 screencap -d N（raw 转 PNG）
            if self._try_screencap_raw(device, display_id, remote_raw, save_path):
                logger.info(f"截图已保存(RAW模式): {save_path}")
                self.captured.emit(str(save_path))
                return  # 设备端临时文件统一由 finally 清理

            # 两种策略都失败
            self._cleanup_local(save_path)
            if display_id is not None:
                msg = f"屏幕 {display_id} 截图失败：该屏幕可能由硬件合成器直连输出，ADB 无法捕获"
            else:
                msg = "截图失败，可能设备未正确连接或 screencap 不可用"
            logger.warning(msg)
            self.failed.emit(msg)

        except Exception as e:
            msg = f"截图异常: {e}"
            logger.exception(msg)
            self.failed.emit(msg)
        finally:
            # 释放并发去重标志，允许下一次截图
            self._capture_lock.release()
            # 确保设备端临时文件被清理（覆盖所有异常路径）
            for remote in (remote_path, remote_raw):
                try:
                    self._adb.run_command_args(
                        ["shell", "rm", "-f", remote], device=device, timeout=5)
                except Exception:
                    pass

    @staticmethod
    def _to_str(data, limit: int = 200) -> str:
        """日志辅助：bytes/str 统一转 str 并截断"""
        if data is None:
            return ""
        if isinstance(data, bytes):
            data = data.decode("utf-8", "replace")
        return data[:limit]

    @classmethod
    def _black_png_threshold(cls, w: int, h: int) -> int:
        """按分辨率自适应黑图 PNG 大小阈值。
        小屏（总像素过小）返回 0 表示跳过该启发（纯色合法小图易被误判）；
        否则取 max(基值, 总像素/16)——黑图的 PNG 压缩率极高，彩色真实
        画面几乎不可能小于该值"""
        if w <= 0 or h <= 0 or w * h < cls._SMALL_SCREEN_PIXELS:
            return 0
        return max(cls.BLACK_PNG_THRESHOLD_BASE, w * h // 16)

    def _try_screencap_png(self, device, display_id, remote_path, save_path) -> bool:
        """策略1：普通 PNG 模式截图"""
        try:
            cmd = ["shell", "screencap"]
            if display_id is not None:
                cmd += ["-d", str(display_id)]
            cmd += ["-p", remote_path]
            logger.info(f"PNG策略: {cmd}, device={mask_serial(device)}")
            result = self._adb.run_command_args(cmd, device=device, timeout=15)
            logger.info(f"PNG策略: rc={result.returncode}, stdout={self._to_str(result.stdout)}, stderr={self._to_str(result.stderr)}")
            if result.returncode != 0:
                return False

            local_str = str(save_path).replace("\\", "/")
            logger.info(f"PNG pull: pull {remote_path} {local_str}")
            # 列表参数传递：含空格的本地路径不被拆分（shlex.quote 是 POSIX
            # 语义，Windows 下 adb 不解析单引号，空格路径会被破坏）
            result2 = self._adb.run_command_args(
                ["pull", remote_path, local_str], device=device, timeout=30)
            logger.info(f"PNG pull: rc={result2.returncode}, stderr={self._to_str(result2.stderr)}")
            if result2.returncode != 0:
                return False

            fsize = os.path.getsize(save_path) if os.path.exists(save_path) else 0
            logger.info(f"PNG 文件大小: {fsize}")
            # 大小阈值按分辨率自适应（小屏禁用该启发，防误判）
            w, h = self._query_display_size(device, display_id)
            threshold = self._black_png_threshold(w, h)
            if threshold and fsize < threshold:
                return False
            # 像素级黑图检测：网格采样（四角+中心区域各采若干像素）
            return not self._is_black_image(save_path)
        except Exception as e:
            logger.debug(f"PNG 策略异常（转 RAW 策略）: {e}")
            return False

    def _try_screencap_raw(self, device, display_id, remote_raw, save_path) -> bool:
        """策略2：su 0 screencap -d N 获取 raw，PC 端转 PNG"""
        local_raw = save_path.with_suffix('.raw')
        try:
            cmd = ["shell", "su", "0", "screencap"]
            if display_id is not None:
                cmd += ["-d", str(display_id)]
            cmd += [remote_raw]
            logger.info(f"RAW策略: {cmd}, device={mask_serial(device)}")
            result = self._adb.run_command_args(cmd, device=device, timeout=20)
            logger.info(f"RAW策略: rc={result.returncode}, stderr={result.stderr[:200] if result.stderr else ''}")
            if result.returncode != 0:
                logger.warning(f"raw 截图失败: rc={result.returncode}")
                return False

            local_str = str(local_raw).replace("\\", "/")
            pull_result = self._adb.run_command_args(
                ["pull", remote_raw, local_str], device=device, timeout=30)
            if pull_result.returncode != 0 or not os.path.exists(local_str):
                return False

            # 查询真实分辨率：raw header 异常时的猜测序列按序匹配
            # （1080p 屏会先命中 1920x720 候选 → 花屏），真实分辨率
            # 优先，猜测仅作设备信息不可得时的回退
            real_w, real_h = self._query_display_size(device, display_id)
            return self._raw_to_png(local_str, str(save_path),
                                    hint_size=(real_w, real_h))
        except Exception as e:
            logger.warning(f"raw 截图异常: {e}")
            return False
        finally:
            # 本地 raw 中转文件必须在所有路径清理：pull 失败会留下半截文件，
            # _raw_to_png 抛异常也会跳过删除（原实现把 remove 写在成功路径
            # 之后，失败分支直接 return —— 反复截图失败会累积 .raw 垃圾）
            self._cleanup_local(local_raw)

    def _query_display_size(self, device, display_id) -> tuple:
        """查询目标屏幕真实分辨率 (width, height)，失败返回 (0, 0)"""
        try:
            # wm size 输出如 "Physical size: 1920x720"；带 -d 时为指定屏
            cmd = ["shell", "wm", "size"]
            if display_id is not None:
                cmd += ["-d", str(display_id)]
            r = self._adb.run_command_args(cmd, device=device, timeout=8)
            if r.returncode != 0:
                return (0, 0)
            out = r.stdout.decode("utf-8", "replace") if isinstance(r.stdout, bytes) else (r.stdout or "")
            # 优先 "Physical size:"；多屏设备可能有 "Override size:"
            m = re.search(r"(?:Physical|Override) size:\s*(\d+)x(\d+)", out)
            if m:
                return int(m.group(1)), int(m.group(2))
        except Exception as e:
            logger.debug(f"查询屏幕分辨率失败: {e}")
        return (0, 0)

    @staticmethod
    def _is_black_image(png_path: str, samples_per_region: int = 64) -> bool:
        """检测 PNG 是否为全黑图（网格采样：四角+中心区域，每处采若干像素）"""
        try:
            from PIL import Image
            # Image.open 持有文件句柄，convert 返回的是新对象、原对象仍开着一份 fd。
            # 高频截图（黑图重试会连拍多张）下靠 GC 回收会累积句柄，用 with 显式关。
            with Image.open(png_path) as src:
                img = src.convert('RGB')
            w, h = img.size
            # 5 个采样区域中心：四角（内缩 5% 防裁切边）+ 图像中心
            mx, my = max(1, w // 20), max(1, h // 20)
            centers = [(mx, my), (w - mx, my), (mx, h - my),
                       (w - mx, h - my), (w // 2, h // 2)]
            total = 0
            non_black = 0
            for cx, cy in centers:
                x0 = max(0, cx - samples_per_region // 2)
                y0 = max(0, cy - samples_per_region // 2)
                box = (x0, y0, min(w, x0 + samples_per_region),
                       min(h, y0 + samples_per_region))
                for p in img.crop(box).getdata():
                    total += 1
                    if p[0] > 10 or p[1] > 10 or p[2] > 10:
                        non_black += 1
            return total > 0 and non_black < total * 0.01  # 非黑像素不到 1%
        except Exception:
            # 文件损坏或 PIL 读取失败时视为无效图（等价于黑图），触发后续降级策略
            return True

    @staticmethod
    def _raw_to_png(raw_path: str, png_path: str,
                    hint_size: tuple = (0, 0)) -> bool:
        """将 screencap raw 文件转为 PNG
        raw 格式：12 字节 header = width(u32) + height(u32) + pixelformat(u32)
        后面是 RGBA/RGB 像素数据，根据实际数据量判断模式
        某些设备的 raw 数据是 ABGR 字节序，需智能检测
        hint_size: 预先查询到的真实分辨率（wm size），header 异常时优先使用"""
        try:
            from PIL import Image

            with open(raw_path, 'rb') as f:
                header = f.read(12)
                if len(header) < 12:
                    return False
                width, height, pf = struct.unpack('<III', header)
                if width <= 0 or height <= 0 or width > 7680 or height > 4320:
                    # header 可能不标准，从文件大小推断
                    # 旧逻辑按序 >= 匹配：1080p 屏（8.3MB）会先命中
                    # 1920x720 候选（5.5MB）导致花屏，改为精确匹配优先
                    total = os.path.getsize(raw_path)
                    logger.warning(f"raw header 异常: w={width} h={height} pf={pf} total={total}")
                    width, height = ScreenshotService._guess_raw_size(
                        total, 12, hint_size)
                    if width == 0:
                        return False
                    f.seek(12)

                pixel_data = f.read()

            rgba_size = width * height * 4
            rgb_size = width * height * 3
            actual = len(pixel_data)

            if actual >= rgba_size:
                mode = 'RGBA'
                expected = rgba_size
            elif actual >= rgb_size:
                mode = 'RGB'
                expected = rgb_size
            else:
                logger.warning(f"raw 像素数据不足: got {actual}, need {rgb_size} or {rgba_size}")
                return False

            img = Image.frombytes(mode, (width, height), pixel_data[:expected])

            # ABGR 字节序检测：采样前 2000 像素
            if mode == 'RGBA':
                sample_size = min(2000, width * height)
                orig_pixels = list(img.getdata())[:sample_size]
                non_black = sum(1 for p in orig_pixels
                                if p[0] > 10 or p[1] > 10 or p[2] > 10)
                alpha_ok = sum(1 for p in orig_pixels if p[3] == 255)
                if non_black < 20 and alpha_ok > sample_size * 0.5:
                    # 原始数据全黑但 Alpha 正常 → 可能是 ABGR 字节序
                    ba = bytearray(pixel_data[:expected])
                    for i in range(0, len(ba), 4):
                        ba[i], ba[i + 3] = ba[i + 3], ba[i]
                        ba[i + 1], ba[i + 2] = ba[i + 2], ba[i + 1]
                    img_abgr = Image.frombytes(mode, (width, height), bytes(ba))
                    abgr_pixels = list(img_abgr.getdata())[:sample_size]
                    non_black_abgr = sum(1 for p in abgr_pixels
                                         if p[0] > 10 or p[1] > 10 or p[2] > 10)
                    # 反转后非黑像素大幅增加 且 颜色多样化 才采用
                    if non_black_abgr > non_black * 10:
                        unique_colors = set(abgr_pixels[:sample_size])
                        if len(unique_colors) > 5:
                            img = img_abgr

            img.save(png_path, 'PNG')
            return os.path.getsize(png_path) > 1000
        except Exception as e:
            logger.warning(f"raw 转 PNG 失败: {e}")
            return False

    # 常见车机/显示分辨率候选（按面积从小到大）
    _RAW_SIZE_CANDIDATES = [
        (800, 480), (1024, 600), (1280, 720), (1920, 720),
        (1920, 1080), (2560, 1440),
    ]

    @classmethod
    def _guess_raw_size(cls, total: int, header_len: int,
                        hint_size: tuple = (0, 0)) -> tuple:
        """从 raw 文件总字节数推断 (width, height)。

        精确匹配优先（候选数据量+header 恰好等于文件大小）；真实分辨率
        （wm size 查询）在数据量吻合时优先采用。无精确匹配时取数据量
        不超过文件大小的最大候选（宁可截断尾部，不可让行宽错位）。
        返回 (0, 0) 表示无法推断。
        """
        # 真实分辨率优先（数据量需与文件大小吻合，防 wm size 报告的是
        # 指定屏之外的分辨率）
        if hint_size[0] > 0 and hint_size[1] > 0:
            w, h = hint_size
            for offset, factor in ((header_len, 4), (header_len, 3),
                                    (0, 4), (0, 3)):
                if offset + w * h * factor == total:
                    return w, h
        # 候选精确匹配
        for offset in (header_len, 0):
            for factor in (4, 3):
                for w, h in cls._RAW_SIZE_CANDIDATES:
                    if offset + w * h * factor == total:
                        return w, h
        # 回退：数据量不超过文件大小的最大候选
        best = (0, 0)
        for offset in (header_len, 0):
            for factor in (4, 3):
                for w, h in cls._RAW_SIZE_CANDIDATES:
                    if offset + w * h * factor <= total:
                        if w * h > best[0] * best[1]:
                            best = (w, h)
        return best

    @staticmethod
    def _cleanup_local(path: Path):
        """删除本地临时文件"""
        try:
            if path.exists():
                path.unlink()
        except Exception:
            pass
