"""对话框主题化辅助：dialog 样式统一走 ThemeService 当前主题，
替代散落的硬编码 hex（切主题后对话框颜色同步变化）"""
import os
import subprocess
import sys

from PySide6.QtWidgets import QDialog, QPushButton

from ...core.services.theme_service import ThemeService


def open_in_explorer(path: str) -> None:
    """用系统文件管理器打开目录（跨平台）

    异常不在此处吞掉：各调用方对失败提示的位置/文案不同
    （状态标签、结果标签等），由调用方 try/except 处理。
    """
    if sys.platform == 'win32':
        os.startfile(path)
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', path])
    else:
        subprocess.Popen(['xdg-open', path])


def reveal_in_explorer(path: str) -> None:
    """打开文件所在目录并选中该文件；不支持的平台退回打开目录。

    用于「报告导出成功」后帮用户立刻定位 zip——导出目录里通常还堆着
    历史报告，光打开目录仍要用户自己找最新那个（文件名带时间戳和 uuid）。
    """
    if sys.platform == 'win32':
        subprocess.Popen(['explorer', '/select,', os.path.normpath(path)])
    elif sys.platform == 'darwin':
        subprocess.Popen(['open', '-R', path])
    else:
        open_in_explorer(os.path.dirname(path) or '.')


def dialog_style_sheet() -> str:
    """生成 dialog 全局样式表（背景/输入框/主次按钮），颜色取当前主题"""
    c = ThemeService().get_current_colors()
    accent = c.get("accent", "#2196F3")
    accent_hover = c.get("accent_hover", "#64B5F6")
    button_bg = c.get("button_bg", "#E8F1FA")
    button_hover = c.get("button_hover_bg", "#D6E6F5")
    panel_fg = c.get("panel_fg", "#37474F")
    card_border = c.get("card_border", "#E0E8F0")
    # 输入框底色跟随主题（当前三种主题均为白底，与写死 #FFFFFF 等效；
    # 走主题键后新增深色主题可自动适配，不再需要改此处）
    edit_bg = c.get("card_bg", "#FFFFFF")
    return f"""
QDialog {{ background-color: {c.get("panel_bg", "#FFFFFF")}; }}
QLineEdit {{
    padding: 6px 8px; border: 1px solid {card_border};
    border-radius: 6px; background: {edit_bg}; color: {panel_fg};
}}
QLineEdit:focus {{ border: 1px solid {accent}; }}
QPushButton[class='primary'] {{
    padding: 6px 28px; background-color: {accent}; color: #FFFFFF;
    border: none; border-radius: 6px; font-weight: 600;
}}
QPushButton[class='primary']:hover {{ background-color: {accent_hover}; }}
QPushButton[class='primary']:disabled {{ background-color: {c.get("tab_default", "#B0BEC5")}; }}
QPushButton[class='secondary'] {{
    padding: 6px 28px; background-color: {button_bg}; color: {panel_fg};
    border: none; border-radius: 6px;
}}
QPushButton[class='secondary']:hover {{ background-color: {button_hover}; }}
QPushButton[class='secondary']:disabled {{ color: #B0BEC5; }}
QLabel {{ color: {panel_fg}; }}
"""


def apply_dialog_theme(dialog: QDialog):
    """对 dialog 应用当前主题样式表"""
    dialog.setStyleSheet(dialog_style_sheet())
    # QSS 不作用于 placeholder：输入框占位文字色须走 QPalette
    from PySide6.QtGui import QColor, QPalette
    c = ThemeService().get_current_colors()
    pal = dialog.palette()
    pal.setColor(QPalette.PlaceholderText, QColor(c.get("hint_fg", "#90A4AE")))
    dialog.setPalette(pal)


def styled_primary(btn: QPushButton):
    btn.setProperty("class", "primary")
    return btn


def styled_secondary(btn: QPushButton):
    btn.setProperty("class", "secondary")
    return btn


# ---------------- 消息框统一入口 ----------------
# 为什么要封装：此前各面板直接调 QMessageBox.*，parent 有的传 self、有的传
# self.window()、有的干脆不传。不传或传错 parent 时消息框可能被压在主窗口
# 后面（用户以为程序卡了），模态行为也不一致。统一在这里决定 parent 策略，
# 调用方只需关心文案。

def _owner(widget) -> object:
    """消息框的属主窗口：优先顶层窗口，保证居中并置于最前。"""
    try:
        win = widget.window()
        return win if win is not None else widget
    except Exception:
        return widget


def show_info(widget, title: str, message: str) -> None:
    """信息提示（非阻塞语义的错误使用习惯：调用后立即返回）"""
    from PySide6.QtWidgets import QMessageBox
    QMessageBox.information(_owner(widget), title, message)


def show_warning(widget, title: str, message: str) -> None:
    """警告/业务错误提示"""
    from PySide6.QtWidgets import QMessageBox
    QMessageBox.warning(_owner(widget), title, message)


def show_error(widget, title: str, message: str) -> None:
    """错误提示（图标为 critical，用于导失败等需要用户注意的场合）"""
    from PySide6.QtWidgets import QMessageBox
    QMessageBox.critical(_owner(widget), title, message)


def ask_confirm(widget, title: str, message: str,
                yes_text: str = "确定", no_text: str = "取消") -> bool:
    """是/否确认，默认选「否」（防误触）。

    用自定义按钮文案而非 Yes/No：中文界面下 Qt 内置按钮文案随系统语言
    变化，会出现「Yes/No」夹在中文句子里。
    """
    from PySide6.QtWidgets import QMessageBox
    box = QMessageBox(_owner(widget))
    box.setIcon(QMessageBox.Question)
    box.setWindowTitle(title)
    box.setText(message)
    btn_yes = box.addButton(yes_text, QMessageBox.YesRole)
    btn_no = box.addButton(no_text, QMessageBox.NoRole)
    box.setDefaultButton(btn_no)
    box.exec()
    return box.clickedButton() is btn_yes
