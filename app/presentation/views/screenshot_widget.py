"""截图控件"""
import logging

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout

from ..widgets import style_factory as sf
from ..widgets.base_panel import BasePanel
from ..widgets.icon_library import IconLib
from ..widgets.styled_combo_box import StyledComboBox
from ..widgets.ui_helpers import open_in_explorer

logger = logging.getLogger("超级ADB.ScreenshotWidget")


class ScreenshotWidget(BasePanel):
    """截图控件：路径显示、截图按钮、打开文件夹、屏幕选择"""

    def __init__(self, screenshot_service, parent=None):
        super().__init__(parent)
        self._svc = screenshot_service
        self._colors = {}
        self._init_ui()
        self._refresh_dir_label()
        # 截图完成/失败时恢复按钮状态
        # 本 widget 由 AdbPanel 构造时创建一次、随应用
        # 退出销毁（AdbPanel.refresh_groups 只重建分组 widget，不重建
        # 本控件）。UniqueConnection 防重复连接，也免去 disconnect
        # 未连接时打印 RuntimeWarning 的噪音。
        for sig, slot in [
            (self._svc.captured, self._on_capture_done),
            (self._svc.failed, self._on_capture_done),
            # 顺序有意义：_on_capture_done 先复位按钮并刷新目录标签，
            # 随后成功提示才不会被 _refresh_dir_label 覆盖
            (self._svc.captured, self._on_captured_copy),
        ]:
            sig.connect(slot, Qt.UniqueConnection)

    def _init_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(*sf.PANEL_MARGIN)
        layout.setSpacing(6)

        # 屏幕选择行：居中，紧贴顶部
        screen_row = QHBoxLayout()
        screen_row.setContentsMargins(0, 0, 0, 0)
        screen_row.setSpacing(4)
        screen_row.addStretch()

        self._screen_combo = StyledComboBox()
        # 与 style_factory.INPUT_H 对齐：combo_box QSS 的字体 12px + 上下
        # 3px padding，22px 高度会把文字上下裁切
        self._screen_combo.setFixedHeight(sf.INPUT_H)
        self._screen_combo.setMinimumWidth(210)
        self._screen_combo.setMaximumWidth(770)
        self._screen_combo.setCursor(Qt.PointingHandCursor)
        self._screen_combo.setToolTip("选择截图目标屏幕（多屏设备生效）")
        self._screen_combo.setPopupMinWidth(196)
        self._screen_combo.setPopupMaxHeight(120)
        # 初始占位项
        self._screen_combo.addItem("默认", None)
        screen_row.addWidget(self._screen_combo)
        screen_row.addStretch()
        layout.addLayout(screen_row)

# 标题行：标题左 + 文件夹按钮右
        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        title = QLabel("截图")
        title.setStyleSheet(f"font-size:{sf.FONT_HEAD}px; font-weight:bold;")
        header.addWidget(title)
        header.addStretch()
        self._folder_btn = QPushButton()
        self._folder_btn.setFixedSize(26, 26)
        self._folder_btn.setIconSize(QSize(14, 14))
        self._folder_btn.setCursor(Qt.PointingHandCursor)
        self._folder_btn.setToolTip("打开截图文件夹")
        self._folder_btn.setIcon(IconLib.folder())
        self._folder_btn.setStyleSheet(sf.folder_icon_button(self._colors))
        self._folder_btn.clicked.connect(self._on_open_folder)
        header.addWidget(self._folder_btn)
        layout.addLayout(header)

        self._dir_label = QLabel("")
        self._dir_label.setStyleSheet(sf.hint_label_style(self._colors))
        self._dir_label.setWordWrap(True)
        layout.addWidget(self._dir_label)
        layout.addStretch()
        self._capture_btn = QPushButton("截图")
        self._capture_btn.setFixedHeight(sf.BTN_H_LARGE)
        self._capture_btn.setCursor(Qt.PointingHandCursor)
        self._capture_btn.clicked.connect(self._on_capture)
        layout.addWidget(self._capture_btn)

    def refresh_display_ids(self, display_infos):
        """刷新屏幕下拉框，display_infos 为 DisplayInfo 列表"""
        current = self._screen_combo.currentData()
        self._screen_combo.blockSignals(True)
        self._screen_combo.clear()

        if display_infos:
            for info in display_infos:
                did = info.display_id
                label = info.label
                self._screen_combo.addItem(label, did)
            self._screen_combo.setEnabled(True)
            # 优先保留当前选择，其次选主屏，最后选第一个
            idx = self._screen_combo.findData(current)
            if idx < 0:
                # 找主屏(is_primary=True)
                for i in range(self._screen_combo.count()):
                    info = display_infos[i]
                    if info.is_primary:
                        idx = i
                        break
            if idx < 0:
                idx = 0
            self._screen_combo.setCurrentIndex(idx)
        else:
            # 未检测到：显示"默认"
            self._screen_combo.addItem("默认", None)
            self._screen_combo.setEnabled(True)
        self._screen_combo.blockSignals(False)

    def get_selected_display_id(self):
        """返回当前选中的屏幕 ID，选'默认'返回 None"""
        return self._screen_combo.currentData()

    def _refresh_dir_label(self):
        target = self._svc.get_target_dir()
        self._dir_label.setText("保存到: " + str(target))
        # 复位样式：_on_open_folder 失败时会把 dir_label 染红，
        # 不复位会导致后续每次刷新都保持红色错误样式
        self._dir_label.setStyleSheet(sf.hint_label_style(self._colors))

    def _on_capture(self):
        device = None
        if self._device_provider:
            try:
                dev = self._device_provider()
                device = dev if dev else None
            except Exception:
                device = None
        if not device:
            # 无可用设备：给出可见提示，不进入截图流程
            self._dir_label.setText("未识别到设备，请先连接 ADB 设备")
            self._dir_label.setStyleSheet(sf.error_label_style())
            return
        self._capture_btn.setEnabled(False)
        self._capture_btn.setText("截图中...")
        self._screen_combo.setEnabled(False)
        display_id = self.get_selected_display_id()
        self._svc.capture(device=device, display_id=display_id)

    def _on_capture_done(self, *args):
        """截图完成或失败后恢复按钮"""
        self._capture_btn.setEnabled(True)
        self._capture_btn.setText("截图")
        self._screen_combo.setEnabled(True)
        self._refresh_dir_label()

    def _on_captured_copy(self, path: str):
        """截图成功后把图片写入系统剪贴板，可直接 Ctrl+V 粘贴。

        信号从 worker 线程发出，本槽在 GUI 线程执行（QueuedConnection），
        QClipboard 只能在 GUI 线程访问。QImage 直接按 PNG 文件头解析，
        无需经过 PIL。
        """
        try:
            image = QImage(path)
            if image.isNull():
                raise ValueError("图片解码失败，文件可能损坏")
            QGuiApplication.clipboard().setImage(image)
            self._dir_label.setText(self._dir_label.text() + "（已复制到剪贴板）")
            logger.info(f"截图已写入剪贴板: {image.width()}x{image.height()}")
        except Exception as e:
            # 剪贴板失败不影响截图已保存这一事实，仅提示复制未成功
            logger.warning(f"写入剪贴板失败: {e}")
            self._dir_label.setText("截图已保存，但复制到剪贴板失败")
            self._dir_label.setStyleSheet(sf.error_label_style())

    def _on_open_folder(self):
        """用系统资源管理器打开截图保存目录"""
        target = self._svc.get_target_dir()
        path = str(target)
        try:
            open_in_explorer(path)
        except Exception as e:
            # 打开失败时给出可见提示，而非静默吞掉
            self._dir_label.setText(f"打开文件夹失败: {e}")
            self._dir_label.setStyleSheet(sf.error_label_style())

    def on_dir_changed(self):
        self._refresh_dir_label()

    def apply_colors(self, colors):
        self._colors = colors
        accent = colors.get("accent", "#2196F3")
        button_bg = colors.get("button_bg", "#E8F1FA")
        panel_bg = colors.get("panel_bg", "#FFFFFF")
        card_border = colors.get("card_border", "#E0E8F0")
        self._capture_btn.setStyleSheet(sf.primary_button(colors, font_size=13))
        self._folder_btn.setStyleSheet(sf.folder_icon_button(colors))
        self._folder_btn.setIcon(IconLib.folder(QColor(colors.get("hint_fg", "#90A4AE"))))
        self._dir_label.setStyleSheet(sf.hint_label_style(colors))
        self._screen_combo.setStyleSheet(f"""
            QComboBox {{
                background-color: {button_bg};
                color: {colors.get("panel_fg", "#263238")};
                border: 1px solid {card_border};
                border-radius: 12px;
                font-size: 11px;
                font-weight: 500;
                padding: 0px 20px 0px 8px;
            }}
            QComboBox:hover {{
                border: 1px solid {accent};
                background-color: {panel_bg};
            }}
            QComboBox:on {{
                border: 1px solid {accent};
            }}
            QComboBox::drop-down {{ width: 16px; border: none; background: transparent; }}
            QComboBox::arrow {{ image: none; width: 0px; height: 0px; }}
        """)
        self._screen_combo.setPopupColors(
            panel_bg, card_border, accent,
            colors.get("panel_fg", "#263238"))
