"""
内存写入面板 - 第三功能页
三大功能：ADB分区写入 / 磁盘填充 / 压缩炸弹制作
界面风格与 Monkey/ADB 面板统一
"""
import os
import re
import time
from datetime import datetime

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QButtonGroup,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QVBoxLayout,
)

from app.core.services.memory_write_service import ALL_PARTITIONS_OPTION, ALLOWED_PARTITIONS
from app.presentation.widgets import style_factory as sf
from app.presentation.widgets import ui_helpers
from app.presentation.widgets.base_panel import BasePanel
from app.presentation.widgets.icon_library import IconLib
from app.presentation.widgets.styled_combo_box import StyledComboBox
from app.presentation.widgets.ui_helpers import open_in_explorer


class MemoryWritePanel(BasePanel):
    """内存写入页面：ADB分区写入 / 磁盘填充 / 压缩炸弹"""

    def __init__(self, memory_write_service, parent=None):
        super().__init__(parent)
        self._svc = memory_write_service
        self._colors: dict[str, str] = {}
        self._init_ui()
        self._connect_signals()


    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 12, 16, 12)  # sf.PANEL_MARGIN 基准
        layout.setSpacing(8)

        # ---- 顶部：全局进度 + 停止按钮 ----
        top_row = QHBoxLayout()
        top_row.setSpacing(8)
        self._progress_bar = QProgressBar()
        # 高度与右侧「停止」按钮（30px）对齐，避免顶部行上下边缘参差
        self._progress_bar.setFixedHeight(30)
        self._progress_bar.setTextVisible(True)
        self._progress_bar.setFormat("就绪")
        self._progress_bar.setValue(0)
        top_row.addWidget(self._progress_bar, 1)
        self._stop_btn = QPushButton("停止")
        self._stop_btn.setFixedHeight(30)
        self._stop_btn.setFixedWidth(90)
        self._stop_btn.setEnabled(False)
        self._stop_btn.setCursor(Qt.PointingHandCursor)
        self._stop_btn.clicked.connect(self._on_stop)
        top_row.addWidget(self._stop_btn)
        layout.addLayout(top_row)

        # ---- 进度信息行 ----
        info_row = QHBoxLayout()
        self._speed_label = QLabel("")
        self._speed_label.setStyleSheet(sf.body_label_style())  # 颜色由 apply_colors 刷新
        info_row.addWidget(self._speed_label)
        info_row.addStretch()
        self._eta_label = QLabel("")
        self._eta_label.setStyleSheet(sf.body_label_style())  # 颜色由 apply_colors 刷新
        info_row.addWidget(self._eta_label)
        layout.addLayout(info_row)

        # ---- 三功能区横向布局 ----
        funcs_row = QHBoxLayout()
        funcs_row.setSpacing(10)

        # 功能1: ADB分区写入
        funcs_row.addWidget(self._build_device_card(), 1)
        # 功能2: 磁盘填充
        funcs_row.addWidget(self._build_pc_card(), 1)
        # 功能3: 压缩炸弹制作
        funcs_row.addWidget(self._build_bomb_card(), 1)
        layout.addLayout(funcs_row, 1)

        # ---- 底部日志区 ----
        self._log_view = QPlainTextEdit()
        self._log_view.setReadOnly(True)
        self._log_view.setMaximumBlockCount(500)
        self._log_view.setPlaceholderText("操作日志...")
        self._log_view.setFixedHeight(100)
        layout.addWidget(self._log_view)

        # ---- 结果标签 ----
        self._result_label = QLabel("")
        self._result_label.setStyleSheet(sf.body_label_style())  # 颜色由 apply_colors 刷新
        self._result_label.setWordWrap(True)
        layout.addWidget(self._result_label)

    def _build_device_card(self):
        """ADB分区写入卡片"""
        frame = QFrame()
        frame.setObjectName("deviceCard")
        fl = QVBoxLayout(frame)
        fl.setContentsMargins(12, 10, 12, 10)
        fl.setSpacing(8)

        title = QLabel("ADB分区写入")
        title.setStyleSheet(sf.section_title(self._colors))
        fl.addWidget(title)

        # 分区选择
        row1 = QHBoxLayout()
        row1.addWidget(QLabel("分区:"))
        self._partition_combo = StyledComboBox()
        # 下拉列表由服务白名单生成（排除 /dev/null，不适合作为写入目标展示），
        # 首项为"全部分区"哨兵选项：自动检测并逐个填充所有可写分区
        self._partition_combo.addItem(ALL_PARTITIONS_OPTION)
        self._partition_combo.addItems(sorted(ALLOWED_PARTITIONS - {"/dev/null"}))
        self._partition_combo.setEditable(True)
        row1.addWidget(self._partition_combo, 1)
        fl.addLayout(row1)

        # 占用百分比
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("占用%:"))
        self._percent_combo = StyledComboBox()
        self._percent_combo.addItems(["50", "70", "80", "90", "95"])
        self._percent_combo.setEditable(True)
        self._percent_combo.setCurrentText("80")
        row2.addWidget(self._percent_combo, 1)
        fl.addLayout(row2)

        # 写入模式
        row3 = QHBoxLayout()
        row3.addWidget(QLabel("模式:"))
        self._device_mode_group = QButtonGroup()
        self._device_zero_radio = QRadioButton("零字节(快)")
        self._device_random_radio = QRadioButton("随机数据")
        self._device_zero_radio.setChecked(True)
        self._device_mode_group.addButton(self._device_zero_radio)
        self._device_mode_group.addButton(self._device_random_radio)
        row3.addWidget(self._device_zero_radio)
        row3.addWidget(self._device_random_radio)
        row3.addStretch()
        fl.addLayout(row3)

        # 开始按钮
        self._device_start_btn = QPushButton("开始写入")
        self._device_start_btn.setFixedHeight(30)
        self._device_start_btn.setCursor(Qt.PointingHandCursor)
        self._device_start_btn.clicked.connect(self._on_device_write_start)
        fl.addWidget(self._device_start_btn)

        # 清理按钮：删除设备端 memfill 目录
        self._device_clean_btn = QPushButton("清理设备")
        self._device_clean_btn.setFixedHeight(28)
        self._device_clean_btn.setCursor(Qt.PointingHandCursor)
        self._device_clean_btn.setToolTip("删除设备端写入的 memfill 目录，释放分区空间")
        self._device_clean_btn.clicked.connect(self._on_device_clean)
        fl.addWidget(self._device_clean_btn)

        fl.addStretch()
        return frame

    def _build_pc_card(self):
        """磁盘填充卡片"""
        frame = QFrame()
        frame.setObjectName("pcCard")
        fl = QVBoxLayout(frame)
        fl.setContentsMargins(12, 10, 12, 10)
        fl.setSpacing(8)

        title = QLabel("磁盘填充")
        title.setStyleSheet(sf.section_title(self._colors))
        fl.addWidget(title)

        # 目标目录
        row1 = QHBoxLayout()
        row1.addWidget(QLabel("目录:"))
        self._pc_dir_edit = QLineEdit()
        self._pc_dir_edit.setPlaceholderText(f"留空则 {self._svc.get_default_pc_dir()}")
        self._pc_dir_btn = QPushButton("...")
        # 40px：secondary 样式左右 padding 14×2 + 省略号宽度，32px 会裁切
        self._pc_dir_btn.setFixedWidth(40)
        self._pc_dir_btn.setCursor(Qt.PointingHandCursor)
        self._pc_dir_btn.clicked.connect(self._on_browse_pc_dir)
        row1.addWidget(self._pc_dir_edit, 1)
        row1.addWidget(self._pc_dir_btn)
        fl.addLayout(row1)

        # 写入大小 + 打开目录小图标（右对齐）
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("大小GB:"))
        self._pc_size_edit = QLineEdit()
        self._pc_size_edit.setPlaceholderText("如 10")
        self._pc_size_edit.setFixedWidth(80)
        row2.addWidget(self._pc_size_edit)
        row2.addStretch()
        self._pc_open_dir_btn = QPushButton()
        self._pc_open_dir_btn.setFixedSize(26, 26)
        self._pc_open_dir_btn.setIconSize(QSize(14, 14))
        self._pc_open_dir_btn.setCursor(Qt.PointingHandCursor)
        self._pc_open_dir_btn.setToolTip("打开当前目录（不存在时自动创建）")
        self._pc_open_dir_btn.setIcon(IconLib.folder())
        self._pc_open_dir_btn.clicked.connect(self._on_open_pc_dir)
        row2.addWidget(self._pc_open_dir_btn)
        fl.addLayout(row2)

        # 写入模式
        row3 = QHBoxLayout()
        row3.addWidget(QLabel("模式:"))
        self._pc_mode_group = QButtonGroup()
        self._pc_zero_radio = QRadioButton("零字节(快)")
        self._pc_random_radio = QRadioButton("随机数据")
        self._pc_zero_radio.setChecked(True)
        self._pc_mode_group.addButton(self._pc_zero_radio)
        self._pc_mode_group.addButton(self._pc_random_radio)
        row3.addWidget(self._pc_zero_radio)
        row3.addWidget(self._pc_random_radio)
        row3.addStretch()
        fl.addLayout(row3)

        # 开始按钮
        self._pc_start_btn = QPushButton("开始写入")
        self._pc_start_btn.setFixedHeight(30)
        self._pc_start_btn.setCursor(Qt.PointingHandCursor)
        self._pc_start_btn.clicked.connect(self._on_pc_write_start)
        fl.addWidget(self._pc_start_btn)

        # 清理按钮：删除目录内 memfill_*.dat 文件
        self._pc_clean_btn = QPushButton("清理PC文件")
        self._pc_clean_btn.setFixedHeight(28)
        self._pc_clean_btn.setCursor(Qt.PointingHandCursor)
        self._pc_clean_btn.setToolTip("删除目录内写入的 memfill_*.dat 文件")
        self._pc_clean_btn.clicked.connect(self._on_pc_clean)
        fl.addWidget(self._pc_clean_btn)

        fl.addStretch()
        return frame

    def _build_bomb_card(self):
        """压缩炸弹制作卡片"""
        frame = QFrame()
        frame.setObjectName("bombCard")
        fl = QVBoxLayout(frame)
        fl.setContentsMargins(12, 10, 12, 10)
        fl.setSpacing(8)

        title = QLabel("压缩炸弹制作")
        title.setStyleSheet(sf.section_title(self._colors))
        fl.addWidget(title)

        # 格式选择
        row0 = QHBoxLayout()
        row0.addWidget(QLabel("格式:"))
        self._bomb_fmt_combo = StyledComboBox()
        self._bomb_fmt_combo.addItems(["ZIP", "BZIP2", "7Z"])
        row0.addWidget(self._bomb_fmt_combo, 1)
        fl.addLayout(row0)

        # 解压后大小
        row1 = QHBoxLayout()
        row1.addWidget(QLabel("解压后GB:"))
        self._bomb_decomp_edit = QLineEdit()
        self._bomb_decomp_edit.setPlaceholderText("如 1")
        self._bomb_decomp_edit.setFixedWidth(80)
        row1.addWidget(self._bomb_decomp_edit)
        row1.addStretch()
        fl.addLayout(row1)

        # 压缩后大小 + 打开目录小图标（右对齐）
        row2 = QHBoxLayout()
        row2.addWidget(QLabel("压缩后MB:"))
        self._bomb_comp_edit = QLineEdit()
        self._bomb_comp_edit.setPlaceholderText("如 10")
        self._bomb_comp_edit.setFixedWidth(80)
        row2.addWidget(self._bomb_comp_edit)
        row2.addStretch()
        self._bomb_open_dir_btn = QPushButton()
        self._bomb_open_dir_btn.setFixedSize(26, 26)
        self._bomb_open_dir_btn.setIconSize(QSize(14, 14))
        self._bomb_open_dir_btn.setCursor(Qt.PointingHandCursor)
        self._bomb_open_dir_btn.setToolTip("打开当前目录（不存在时自动创建）")
        self._bomb_open_dir_btn.setIcon(IconLib.folder())
        self._bomb_open_dir_btn.clicked.connect(self._on_open_bomb_dir)
        row2.addWidget(self._bomb_open_dir_btn)
        fl.addLayout(row2)

        # 输出路径
        row3 = QHBoxLayout()
        row3.addWidget(QLabel("输出:"))
        self._bomb_path_edit = QLineEdit()
        self._bomb_path_edit.setPlaceholderText(f"留空则 {self._svc.get_default_pc_dir()}")
        self._bomb_path_btn = QPushButton("...")
        # 40px：secondary 样式左右 padding 14×2 + 省略号宽度，32px 会裁切
        self._bomb_path_btn.setFixedWidth(40)
        self._bomb_path_btn.setCursor(Qt.PointingHandCursor)
        self._bomb_path_btn.clicked.connect(self._on_browse_bomb_path)
        row3.addWidget(self._bomb_path_edit, 1)
        row3.addWidget(self._bomb_path_btn)
        fl.addLayout(row3)

        # 制作按钮
        self._bomb_start_btn = QPushButton("制作炸弹")
        self._bomb_start_btn.setFixedHeight(30)
        self._bomb_start_btn.setCursor(Qt.PointingHandCursor)
        self._bomb_start_btn.clicked.connect(self._on_create_bomb)
        fl.addWidget(self._bomb_start_btn)

        fl.addStretch()
        return frame

    def _connect_signals(self):
        for signal, slot in [
            (self._svc.progress, self._on_progress),
            (self._svc.finished, self._on_finished),
            (self._svc.failed, self._on_failed),
            (self._svc.log, self._on_log),
        ]:
            signal.connect(slot, Qt.UniqueConnection)

    # ---- 操作回调 ----

    def _on_device_write_start(self):
        partition = self._partition_combo.currentText().strip()
        if not partition:
            self._result_label.setText("请输入或选择分区")
            return
        if not self._valid_partition(partition):
            return
        try:
            percent = int(self._percent_combo.currentText().strip())
        except ValueError:
            self._result_label.setText("占用百分比必须是数字")
            return
        if percent < 1 or percent > 99:
            self._result_label.setText("占用百分比范围 1-99")
            return
        mode = "random" if self._device_random_radio.isChecked() else "zero"
        device = None
        if self._device_provider:
            try:
                dev = self._device_provider()
                device = dev if dev else None
            except Exception as e:
                self._result_label.setText(f"获取设备失败: {e}")
                return
        if self._svc.is_running():
            self._result_label.setText("已有任务正在执行")
            return
        # 高危分区二次确认：/data_fota 写满会导致车机无法 OTA 升级；
        # /data 写满会让系统应用无法写配置/日志，可能触发 ANR、应用反复重启，
        # 部分车型甚至无法正常关机——比 /data_fota 更直接地影响可用性。
        if partition == ALL_PARTITIONS_OPTION:
            if not ui_helpers.ask_confirm(
                self, "高危操作确认",
                "即将写入全部可写分区（含 /data 与 /data_fota）。\n\n"
                "· /data_fota 写满 → 车机无法接收/安装 OTA 升级包\n"
                "· /data 写满 → 系统应用无法写配置，可能崩溃、反复重启，"
                "甚至无法关机\n\n"
                "测试完成后必须用\"清理设备\"恢复，确认继续？",
                yes_text="写入"):
                return
        elif partition == "/data_fota":
            if not ui_helpers.ask_confirm(
                self, "高危操作确认",
                "即将写入 /data_fota（OTA 升级预留分区）。\n\n"
                "写满该分区将导致车机无法接收/安装系统升级包，"
                "影响后续 OTA 推送与安全补丁部署。\n\n"
                "测试完成后必须用\"清理设备\"恢复，确认继续？",
                yes_text="写入"):
                return
        elif partition == "/data":
            if not ui_helpers.ask_confirm(
                self, "高危操作确认",
                "即将写入 /data（应用数据与系统运行分区）。\n\n"
                "该分区写满后，系统应用无法写入配置与缓存，可能出现"
                "应用崩溃、反复重启、界面卡死，甚至无法正常关机。\n\n"
                "测试完成后必须用\"清理设备\"恢复，确认继续？",
                yes_text="写入"):
                return
        self._set_running_ui(True)
        try:
            # 服务方法抛异常时 failed/finished 信号不会发出，需在此恢复按钮，防止卡灰显
            self._svc.write_to_device(device, partition, percent, mode)
        except Exception as e:
            self._set_running_ui(False)
            self._result_label.setText(f"启动失败: {e}")

    def _valid_partition(self, partition: str) -> bool:
        """设备端分区文本校验：仅允许绝对路径安全字符，防 shell 注入。
        不匹配时在结果标签提示并返回 False"""
        # "全部分区"哨兵选项直接放行（非真实路径，服务端枚举真实分区）
        if partition == ALL_PARTITIONS_OPTION:
            return True
        if not re.fullmatch(r'/[A-Za-z0-9_./-]*', partition) \
                or re.search(r'\.\.', partition):
            self._result_label.setText(
                "分区格式无效：仅允许以 / 开头的字母数字及 _./- 字符（不允许 .. 路径穿越）")
            return False
        # 与服务端白名单提前对齐，避免启动后才被拒绝
        if partition not in ALLOWED_PARTITIONS:
            allowed = ', '.join(sorted(ALLOWED_PARTITIONS))
            self._result_label.setText(
                f"不允许的分区: {partition}，仅支持: {allowed}")
            return False
        return True

    def _on_pc_write_start(self):
        target_dir = self._pc_dir_edit.text().strip() or self._svc.get_default_pc_dir()
        try:
            size_gb = float(self._pc_size_edit.text().strip())
        except ValueError:
            self._result_label.setText("写入大小必须是数字")
            return
        if size_gb <= 0:
            self._result_label.setText("写入大小必须大于 0")
            return
        if size_gb > 2048:
            self._result_label.setText("写入大小不能超过 2048GB")
            return
        mode = "random" if self._pc_random_radio.isChecked() else "zero"
        if self._svc.is_running():
            self._result_label.setText("已有任务正在执行")
            return
        self._set_running_ui(True)
        try:
            self._svc.write_to_pc(target_dir, size_gb, mode)
        except Exception as e:
            self._set_running_ui(False)
            self._result_label.setText(f"启动失败: {e}")

    def _on_create_bomb(self):
        try:
            decomp_gb = float(self._bomb_decomp_edit.text().strip())
        except ValueError:
            self._result_label.setText("解压后大小必须是数字")
            return
        try:
            comp_mb = float(self._bomb_comp_edit.text().strip())
        except ValueError:
            self._result_label.setText("压缩后大小必须是数字")
            return
        if decomp_gb <= 0 or comp_mb <= 0:
            self._result_label.setText("大小必须大于 0")
            return
        if decomp_gb > 1024:
            self._result_label.setText("解压后大小不能超过 1TB(1024GB)")
            return
        if comp_mb > 10240:
            self._result_label.setText("压缩后大小不能超过 10GB(10240MB)")
            return
        # 预检 a)：压缩后应小于解压后（面板 decomp 为 GB、comp 为 MB，统一到 MB 比较）
        if comp_mb >= decomp_gb * 1024:
            self._result_label.setText("压缩后大小应小于解压后大小")
            return
        # 预检 b)：压缩比不得超过所选格式的物理极限（与服务端一致提前报错）
        fmt_text = self._bomb_fmt_combo.currentText().strip()
        fmt_map = {"ZIP": "zip", "BZIP2": "bzip2", "7Z": "7z"}
        fmt = fmt_map.get(fmt_text, "zip")
        ratio = decomp_gb * 1024 / comp_mb
        limit = self._svc.FORMAT_RATIO_LIMITS.get(fmt, 1000)
        if ratio > limit:
            self._result_label.setText(
                f"{fmt.upper()} 格式压缩比上限约 {limit}:1，"
                f"当前请求 {ratio:.0f}:1 超出物理极限，请降低压缩比或换用 BZIP2 格式")
            return
        # is_running 检查须在 makedirs 之前：拒绝重复任务的同时不产生
        # 创建目录的副作用
        if self._svc.is_running():
            self._result_label.setText("已有任务正在执行")
            return
        out_dir = self._bomb_path_edit.text().strip() or self._svc.get_default_pc_dir()
        os.makedirs(out_dir, exist_ok=True)
        timestamp = time.strftime("%Y%m%d_%H%M%S")
        ext_map = {"zip": "zip", "bzip2": "bz2", "7z": "7z"}
        ext = ext_map.get(fmt, "zip")
        output_path = os.path.join(out_dir, f"bomb_{timestamp}.{ext}")
        self._set_running_ui(True)
        try:
            self._svc.create_bomb(output_path, decomp_gb * 1024, comp_mb, fmt)
        except Exception as e:
            self._set_running_ui(False)
            self._result_label.setText(f"启动失败: {e}")

    def _on_stop(self):
        if not self._svc.is_running():
            return
        self._svc.stop()
        self._result_label.setText("正在停止...")

    def _on_device_clean(self):
        """清理设备端写入的 memfill 目录"""
        partition = self._partition_combo.currentText().strip()
        if not partition:
            self._result_label.setText("请先选择要清理的分区")
            return
        if not self._valid_partition(partition):
            return
        device = None
        if self._device_provider:
            try:
                dev = self._device_provider()
                device = dev if dev else None
            except Exception as e:
                self._result_label.setText(f"获取设备失败: {e}")
                return
        if self._svc.is_running():
            self._result_label.setText("已有任务正在执行")
            return
        self._set_running_ui(True)
        try:
            self._svc.clean_device(device, partition)
        except Exception as e:
            self._set_running_ui(False)
            self._result_label.setText(f"启动失败: {e}")

    def _on_pc_clean(self):
        """清理 PC 端写入的 memfill_*.dat 文件"""
        target_dir = self._pc_dir_edit.text().strip() or self._svc.get_default_pc_dir()
        if self._svc.is_running():
            self._result_label.setText("已有任务正在执行")
            return
        self._set_running_ui(True)
        try:
            self._svc.clean_pc(target_dir)
        except Exception as e:
            self._set_running_ui(False)
            self._result_label.setText(f"启动失败: {e}")

    def _on_browse_pc_dir(self):
        path = QFileDialog.getExistingDirectory(self, "选择磁盘填充目录", os.path.expanduser("~"))
        if path:
            self._pc_dir_edit.setText(path)

    def _on_browse_bomb_path(self):
        path = QFileDialog.getExistingDirectory(self, "选择炸弹输出目录", os.path.expanduser("~"))
        if path:
            self._bomb_path_edit.setText(path)

    def _on_open_pc_dir(self):
        """打开磁盘填充当前选择的目录"""
        path = self._pc_dir_edit.text().strip() or self._svc.get_default_pc_dir()
        self._open_path_in_explorer(path, create=True)

    def _on_open_bomb_dir(self):
        """打开压缩炸弹当前选择的输出目录"""
        path = self._bomb_path_edit.text().strip() or self._svc.get_default_pc_dir()
        self._open_path_in_explorer(path, create=True)

    def _open_path_in_explorer(self, path, create: bool = False):
        """在系统文件管理器中打开目录。
        create=True：目录不存在时自动创建（用户显式点打开按钮，
        意图明确——想要这个目录，创建后打开符合预期）"""
        path = os.path.abspath(path)
        if not os.path.exists(path):
            if not create:
                self._result_label.setText(f"目录不存在: {path}")
                return
            try:
                os.makedirs(path, exist_ok=True)
            except OSError as e:
                self._result_label.setText(f"目录创建失败: {e}")
                return
        try:
            open_in_explorer(path)
        except Exception as e:
            self._result_label.setText(f"打开目录失败: {path} ({e})")

    # ---- 信号回调 ----

    def _on_progress(self, pct, speed, eta):
        self._progress_bar.setValue(pct)
        self._progress_bar.setFormat(f"{pct}%")
        self._speed_label.setText(f"速度: {speed}" if speed else "")
        self._eta_label.setText(f"剩余: {eta}" if eta else "")

    def _on_finished(self, msg):
        self._set_running_ui(False)
        self._progress_bar.setValue(100)
        self._progress_bar.setFormat("完成")
        self._result_label.setText(msg)
        self._speed_label.setText("")
        self._eta_label.setText("")

    def _on_failed(self, msg):
        self._set_running_ui(False)
        self._result_label.setText(f"错误: {msg}")
        self._speed_label.setText("")
        self._eta_label.setText("")

    def _on_log(self, text):
        ts = datetime.now().strftime("%H:%M:%S")
        # 仅当用户已在底部附近时才跟随滚动（参考 adb_panel.append_output）
        sb = self._log_view.verticalScrollBar()
        at_bottom = sb.value() >= sb.maximum() - sb.singleStep() * 2
        self._log_view.appendPlainText(f"[{ts}] {text}")
        if at_bottom:
            sb.setValue(sb.maximum())

    def _set_running_ui(self, running: bool):
        self._stop_btn.setEnabled(running)
        self._device_start_btn.setEnabled(not running)
        self._pc_start_btn.setEnabled(not running)
        self._bomb_start_btn.setEnabled(not running)
        self._device_clean_btn.setEnabled(not running)
        self._pc_clean_btn.setEnabled(not running)
        if running:
            self._progress_bar.setValue(0)
            self._progress_bar.setFormat("进行中...")
            self._result_label.setText("")

    # ---- 主题 ----

    def apply_colors(self, colors: dict[str, str]):
        from PySide6.QtGui import QColor  # 函数级一次导入，供画布与图标共用
        self._colors = colors
        bg = colors.get("background", "#F5F8FC")
        card_bg = colors.get("card_bg", "#FFFFFF")
        card_border = colors.get("card_border", "#E0E8F0")
        panel_fg = colors.get("panel_fg", "#37474F")
        accent = colors.get("accent", "#2196F3")
        button_bg = colors.get("button_bg", "#E8F1FA")

        self.setAutoFillBackground(True)
        pal = self.palette()
        pal.setColor(QPalette.Window, QColor(bg))
        self.setPalette(pal)

        # 卡片样式
        for name in ("deviceCard", "pcCard", "bombCard"):
            card = self.findChild(QFrame, name)
            if card:
                card.setStyleSheet(sf.card(colors, name))

        # 按钮样式
        for btn in (self._device_start_btn, self._pc_start_btn, self._bomb_start_btn):
            btn.setStyleSheet(sf.primary_button(colors))
        self._stop_btn.setStyleSheet(sf.stop_button())
        self._pc_dir_btn.setStyleSheet(sf.secondary_button(colors))
        self._bomb_path_btn.setStyleSheet(sf.secondary_button(colors))
        # 清理按钮用 secondary 样式（边框色调，区别于主操作按钮）
        self._device_clean_btn.setStyleSheet(sf.secondary_button(colors))
        self._pc_clean_btn.setStyleSheet(sf.secondary_button(colors))
        # 图标按钮：无边框，hover 微亮；图标色随主题（矢量图标非 emoji，
        # 需按当前主题重设，否则始终是浅色主题的灰色）
        folder_btn_style = (
            f"QPushButton{{border:none;border-radius:6px;"
            f"background:transparent;}}"
            f"QPushButton:hover{{background-color:{button_bg};}}"
        )
        self._pc_open_dir_btn.setStyleSheet(folder_btn_style)
        self._bomb_open_dir_btn.setStyleSheet(folder_btn_style)
        folder_icon = IconLib.folder(QColor(colors.get("hint_fg", "#90A4AE")))
        self._pc_open_dir_btn.setIcon(folder_icon)
        self._bomb_open_dir_btn.setIcon(folder_icon)

        # 单选按钮（深色适配）
        radio_style = sf.radio_button(colors)
        for w in (self._device_zero_radio, self._device_random_radio,
                  self._pc_zero_radio, self._pc_random_radio):
            w.setStyleSheet(radio_style)

        # 进度条样式
        self._progress_bar.setStyleSheet(sf.progress_bar(colors))

        # 输入控件
        line_style = sf.line_edit(colors)
        combo_style = sf.combo_box(colors)
        for w in (self._pc_dir_edit, self._bomb_path_edit, self._pc_size_edit,
                  self._bomb_decomp_edit, self._bomb_comp_edit):
            w.setStyleSheet(line_style)
        for w in (self._partition_combo, self._percent_combo, self._bomb_fmt_combo):
            w.setStyleSheet(combo_style)
        for cb in (self._partition_combo, self._percent_combo, self._bomb_fmt_combo):
            cb.setPopupColors(card_bg, card_border, accent, panel_fg)

        # 日志区
        self._log_view.setStyleSheet(sf.console(colors))

        # 进度信息标签（初始仅字号，颜色在此统一注入）
        acc = colors.get("accent_pressed", "#1565C0")
        self._speed_label.setStyleSheet(sf.body_label_style() + f"color:{acc};")
        self._eta_label.setStyleSheet(sf.body_label_style() + f"color:{acc};")
        # 结果标签随主题（初始硬编码 #37474F 深色下不可见）
        self._result_label.setStyleSheet(sf.body_label_style() + f"color:{panel_fg};")
        # 占位符文字色随主题（QSS 不作用于 placeholder）
        for w in (self._log_view, self._pc_dir_edit, self._pc_size_edit,
                  self._bomb_decomp_edit, self._bomb_comp_edit,
                  self._bomb_path_edit):
            sf.apply_placeholder_color(w, colors)
