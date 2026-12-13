"""统一样式工厂 - 集中所有 panel 的 QSS 模板

各 Panel 的 apply_colors() 不再手写拼接 QSS，统一从这里取模板，
保证按钮尺寸/圆角/边距一致。
当前 ThemeService 内置的 3 套主题均为浅色（颜色字典无 is_dark 键，
且主题名只能从内置列表选取，外部无法注入），故不再保留深色分支。

设计约束（沿用项目既有结论）：
- 不使用窗口级全局 QSS（拖动抖动 bug），样式只作用于各控件自身
"""

# ---- UI 统一基准（全软件唯一取值来源，面板不得硬编码）----
# 按钮高度五级体系：大操作 34 / 主操作 30 / 普通 28 / 紧凑 24 / 行内 22
BTN_H_LARGE = 34    # 主操作大按钮（截图/录屏）
BTN_H = 30          # 标准按钮（开始/停止/扫描/执行/连接）
BTN_H_MID = 28      # 普通按钮（清空/导入导出/全屏/投屏控制）
BTN_H_SMALL = 24    # 紧凑按钮（日志/新增分组/胶囊类）
BTN_H_TINY = 22     # 行内微型按钮（控制台小工具/清空）
# 输入框统高
INPUT_H = 28
# 字号五级体系：计时器/主标题/区块标题/正文/辅助
FONT_TIMER = 15     # 计时器数字
FONT_HEAD = 14      # 面板主标题（加粗）
FONT_TITLE = 13     # 区块标题、卡片标题（加粗）
FONT_BODY = 12      # 正文、按钮、输入框、列表
FONT_HINT = 11      # 辅助说明/提示/复选框/进度文字/状态小字
FONT_TINY = 10      # 微提示
# 圆角：按钮/输入 6，卡片/表格/控制台 8，滚动条/进度条 4
RADIUS_BTN = 6
RADIUS_CARD = 8
RADIUS_BAR = 4
# 图标尺寸（按钮内图标唯一值）
ICON = 14
# 布局：面板边距 (16,12,16,12)、间距 8；卡片内边距 (12,10,12,10)
PANEL_MARGIN = (16, 12, 16, 12)
PANEL_SPACING = 8
CARD_MARGIN = (12, 10, 12, 10)

def _hint_fg(colors: dict) -> str:
    """辅助文字颜色（浅色灰）"""
    return colors.get("hint_fg", "#90A4AE")


def _disabled_fg(colors: dict) -> str:
    """禁用态文字/边框颜色"""
    return colors.get("disabled_fg", "#B0BEC5")


def disabled_bg(colors: dict) -> str:
    """禁用态背景色（主按钮 disabled 时）"""
    return colors.get("disabled_fg", "#B0BEC5")


def scroll_bar(colors: dict) -> str:
    """细滚动条（竖+横）"""
    handle = colors.get("card_border", "#E0E8F0")
    hover = colors.get("accent", "#64B5F6")
    return (
        "QScrollBar:vertical{background:transparent;width:8px;margin:2px 2px 2px 0px;}"
        f"QScrollBar::handle:vertical{{background:{handle};border-radius:4px;min-height:30px;}}"
        f"QScrollBar::handle:vertical:hover{{background:{hover};}}"
        "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0px;}"
        "QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{background:transparent;}"
        "QScrollBar:horizontal{background:transparent;height:8px;margin:0px 0px 2px 0px;}"
        f"QScrollBar::handle:horizontal{{background:{handle};border-radius:4px;min-width:30px;}}"
        f"QScrollBar::handle:horizontal:hover{{background:{hover};}}"
        "QScrollBar::add-line:horizontal,QScrollBar::sub-line:horizontal{width:0px;}"
        "QScrollBar::add-page:horizontal,QScrollBar::sub-page:horizontal{background:transparent;}"
    )


def hint_text(colors: dict) -> str:
    """辅助文字颜色（公开接口，panel 可直接用于 label 样式）"""
    return _hint_fg(colors)


# ---- 状态语义色（深浅色自适应，panel 统一从此取，不再硬编码）----

def status_color(colors: dict, kind: str) -> str:
    """状态色：ok/fail/warn/run/idle/disabled

    热路径（每条用例完成都要取 2~3 次，几万次/批）：固定色值不构造
    dict，只有依赖主题的 idle/未知才去算 hint_text。
    """
    if kind == "ok":
        return "#43A047"
    if kind == "fail":
        return "#C62828"
    if kind in ("warn", "run"):
        return "#FB8C00"
    if kind == "disabled":
        return "#78909C"
    return hint_text(colors)


def status_label_style(colors: dict, kind: str, font_px: int = 12) -> str:
    """状态文字样式一步到位：status_color + 字号"""
    return f"font-size:{font_px}px; color:{status_color(colors, kind)};"


def console_fg(colors: dict) -> str:
    """控制台正文色（跟随主题 console_fg，缺省为深灰）"""
    return colors.get("console_fg", "#263238")


def console_bg(colors: dict) -> str:
    """控制台背景色（跟随主题 console_bg，缺省为白）"""
    return colors.get("console_bg", "#FFFFFF")


# --------------------------------------------------------------- 按钮

def primary_button(colors: dict, font_size: int = FONT_BODY) -> str:
    """主按钮（执行/连接等核心操作）：accent 底 + 白字
    font_size 可调（大操作按钮传 13，与次要按钮体系区分）"""
    accent = colors.get("accent", "#2196F3")
    hover = colors.get("accent_hover", "#64B5F6")
    return (
        f"QPushButton{{background-color:{accent};color:#FFFFFF;border:none;"
        f"border-radius:6px;font-size:{font_size}px;font-weight:600;padding:0 14px;}}"
        f"QPushButton:hover{{background-color:{hover};}}"
        f"QPushButton:disabled{{background-color:#78909C;}}"
    )


def secondary_button(colors: dict, font_size: int = 12, padding: int = 14) -> str:
    """次按钮（导入/导出/新增等）：浅底 + accent 描边。
    font_size/padding 可调（小尺寸按钮如快捷指令传 11/6）"""
    accent = colors.get("accent", "#2196F3")
    pressed = colors.get("accent_pressed", "#1565C0")
    btn_bg = colors.get("button_bg", "#E8F1FA")
    btn_hover = colors.get("accent", "#2196F3")
    fg = pressed
    border = accent
    disabled_fg = _disabled_fg(colors)
    return (
        f"QPushButton{{background-color:{btn_bg};color:{fg};"
        f"border:1px solid {border};border-radius:6px;"
        f"font-size:{font_size}px;font-weight:600;padding:0 {padding}px;}}"
        f"QPushButton:hover{{background-color:{btn_hover};color:#FFFFFF;}}"
        f"QPushButton:disabled{{color:{disabled_fg};border-color:#78909C;}}"
    )


def stop_button() -> str:
    """停止按钮：红色警示（语义色，深浅主题通用）
    禁用态用深灰 #78909C：红底按钮的禁用需要有足够对比，浅灰会糊成一片"""
    return (
        "QPushButton{background-color:#C62828;color:#FFFFFF;border:none;"
        "border-radius:6px;font-size:12px;font-weight:600;padding:0 14px;}"
        "QPushButton:hover{background-color:#EF5350;}"
        "QPushButton:disabled{background-color:#78909C;}"
    )


def success_button(colors: dict) -> str:
    """成功/快速启动按钮：绿色强调"""
    disabled_bg = _disabled_fg(colors)
    return (
        f"QPushButton{{background-color:#43A047;color:#FFFFFF;border:none;"
        f"border-radius:6px;font-size:12px;font-weight:600;padding:0 12px;}}"
        f"QPushButton:hover{{background-color:#66BB6A;}}"
        f"QPushButton:pressed{{background-color:#2E7D32;}}"
        f"QPushButton:disabled{{background-color:{disabled_bg};}}"
    )


# --------------------------------------------------------------- 输入/选择

def line_edit(colors: dict) -> str:
    bg = colors.get("background", "#F5F8FC")
    border = colors.get("card_border", "#E0E8F0")
    fg = colors.get("panel_fg", "#37474F")
    return (
        f"QLineEdit{{background-color:{bg};border:1px solid {border};"
        f"border-radius:6px;padding:4px 8px;font-size:12px;color:{fg};}}"
    )


def apply_placeholder_color(widget, colors: dict):
    """占位符文字色随主题（QSS 无法设置 placeholder，须用 QPalette；
    深色主题下默认占位色近乎不可见）"""
    from PySide6.QtGui import QColor, QPalette
    pal = widget.palette()
    pal.setColor(QPalette.PlaceholderText,
                 QColor(colors.get("hint_fg", "#90A4AE")))
    widget.setPalette(pal)


def combo_box(colors: dict) -> str:
    bg = colors.get("background", "#F5F8FC")
    border = colors.get("card_border", "#E0E8F0")
    fg = colors.get("panel_fg", "#37474F")
    popup_bg = colors.get("panel_bg", "#FFFFFF")
    popup_sel = colors.get("button_bg", "#E8F1FA")
    accent = colors.get("accent", "#2196F3")
    hover_border = accent
    return (
        f"QComboBox{{background-color:{bg};border:1px solid {border};"
        f"border-radius:6px;padding:3px 8px;font-size:12px;color:{fg};"
        # StyledComboBox 自绘箭头：原生箭头必须隐藏（padding 预留自绘区），
        # 否则双箭头。drop-down 保留 20px 可点击区域。
        f"padding-right:24px;}}"
        f"QComboBox:hover{{border:1px solid {hover_border};}}"
        f"QComboBox::drop-down{{width:20px;border:none;background:transparent;}}"
        f"QComboBox::arrow{{image:none;width:0px;height:0px;}}"
        f"QComboBox QAbstractItemView{{background-color:{popup_bg};"
        f"color:{fg};selection-background-color:{popup_sel};"
        f"selection-color:{fg};border:1px solid {border};}}"
    )


def spin_box(colors: dict) -> str:
    """QDoubleSpinBox/QSpinBox 与 QLineEdit 同风格"""
    return line_edit(colors)


def check_box(colors: dict) -> str:
    fg = colors.get("panel_fg", "#37474F")
    hover = colors.get("accent", "#2196F3")
    return (
        f"QCheckBox{{color:{fg};font-size:11px;}}"
        f"QCheckBox::indicator{{width:14px;height:14px;border:1px solid "
        f"{colors.get('card_border', '#E0E8F0')};border-radius:3px;"
        f"background:transparent;}}"
        f"QCheckBox:hover{{color:{hover};}}"
        f"QCheckBox::indicator:hover{{border:1px solid {hover};}}"
        f"QCheckBox::indicator:checked{{background-color:{hover};"
        f"border:1px solid {hover};}}"
    )


def radio_button(colors: dict) -> str:
    """QRadioButton 与 QCheckBox 同风格"""
    return check_box(colors)


def pill_button(colors: dict) -> str:
    """小型切换按钮（HEX/换行/清空类，checkable）：无边框胶囊，checked 高亮"""
    btn_bg = colors.get("button_bg", "#E8F1FA")
    accent = colors.get("accent", "#2196F3")
    fg = colors.get("panel_fg", "#37474F")
    return (
        f"QPushButton{{background-color:{btn_bg};color:{fg};border:none;"
        f"border-radius:4px;font-size:11px;padding:2px 10px;}}"
        f"QPushButton:hover{{background-color:{accent};color:#FFFFFF;}}"
        f"QPushButton:checked{{background-color:{accent};color:#FFFFFF;"
        f"font-weight:600;}}"
    )


def section_title(colors: dict) -> str:
    """区块标题（13px 加粗）"""
    fg = colors.get("panel_fg", "#37474F")
    return f"font-size:13px;font-weight:bold;color:{fg};"


def badge(colors: dict) -> str:
    """分组徽章：accent 底白字圆角（视觉层级高于指令按钮）"""
    accent = colors.get("accent", "#2196F3")
    return (f"background-color:{accent};color:#FFFFFF;border-radius:6px;"
            f"font-size:11px;font-weight:700;padding:0 10px;")


def group_box(colors: dict) -> str:
    border = colors.get("card_border", "#E0E8F0")
    fg = colors.get("panel_fg", "#37474F")
    bg = colors.get("panel_bg", "#FFFFFF")
    return (
        f"QGroupBox{{color:{fg};font-size:12px;font-weight:600;"
        f"border:1px solid {border};border-radius:8px;"
        f"background-color:{bg};margin-top:8px;}}"
        f"QGroupBox::title{{subcontrol-origin:margin;left:10px;padding:0 4px;}}"
    )


# --------------------------------------------------------------- 数据展示

def tree(colors: dict) -> str:
    bg = colors.get("background", "#F5F8FC")
    panel_bg = colors.get("panel_bg", "#FFFFFF")
    border = colors.get("card_border", "#E0E8F0")
    fg = colors.get("panel_fg", "#37474F")
    return (
        f"QTreeWidget{{background-color:{panel_bg};border:1px solid {border};"
        f"border-radius:8px;font-size:12px;color:{fg};}}"
        f"QTreeWidget::item{{padding:3px 2px;}}"
        f"QTreeWidget::item:selected{{background-color:"
        f"{colors.get('button_bg', '#E8F1FA')};color:{fg};}}"
        f"QHeaderView::section{{background-color:{bg};color:{fg};border:none;"
        f"border-bottom:1px solid {border};padding:4px;font-size:11px;}}"
    )


def table(colors: dict) -> str:
    """QTableView/QTableWidget 与树同风格"""
    return tree(colors)


def console(colors: dict) -> str:
    """终端/日志类 QPlainTextEdit、QTextEdit"""
    panel_bg = console_bg(colors)
    fg = console_fg(colors)
    return (
        f"QPlainTextEdit{{background-color:{panel_bg};color:{fg};border:none;"
        f"border-radius:8px;font-family:Consolas,monospace;font-size:12px;"
        f"padding:6px;}}"
        f"QTextEdit{{background-color:{panel_bg};color:{fg};border:none;"
        f"border-radius:8px;font-family:Consolas,monospace;font-size:12px;"
        f"padding:6px;}}"
    )


def progress_bar(colors: dict) -> str:
    accent = colors.get("accent", "#2196F3")
    track = colors.get("card_border", "#E0E8F0")
    fg = console_fg(colors)
    return (
        f"QProgressBar{{background-color:{track};border:none;border-radius:4px;"
        f"color:{fg};font-size:11px;text-align:center;}}"
        f"QProgressBar::chunk{{background-color:{accent};border-radius:4px;}}"
    )


def card(colors: dict, object_name: str) -> str:
    """QFrame 卡片容器（objectName 定向）"""
    border = colors.get("card_border", "#E0E8F0")
    bg = colors.get("panel_bg", "#FFFFFF")
    return (
        f"QFrame#{object_name}{{border:1px solid {border};"
        f"border-radius:8px;background-color:{bg};}}"
    )


def status_label(colors: dict, ok: bool) -> str:
    """状态小标签：ok=绿色 已连接；否则灰色 未连接"""
    color = "#43A047" if ok else _hint_fg(colors)
    weight = "600" if ok else "400"
    return f"font-size:12px;color:{color};font-weight:{weight};"


def hint_label_style(colors: dict) -> str:
    """辅助提示文字样式（路径提示、说明小字）：11px + hint_fg"""
    return f"font-size:{FONT_HINT}px; color:{_hint_fg(colors)};"


def body_label_style(font_px: int = FONT_BODY) -> str:
    """只设字号、颜色留给 apply_colors 刷新的正文标签。

    这类标签在构造时先占位（避免字体跳动），切主题时再由 apply_colors
    统一上色——若在此处写死颜色，切主题后会有残留。
    """
    return f"font-size:{font_px}px;"


def bold_label_style(colors: dict, font_px: int = FONT_TITLE,
                     color_key: str = "panel_fg") -> str:
    """加粗标题标签（区块标题 / 计时器数字）：字号 + 字重 + 主题前景色"""
    fg = colors.get(color_key, "#37474F")
    return f"font-size:{font_px}px; font-weight:bold; color:{fg};"


def menu_style(font_px: int = FONT_BODY) -> str:
    """QMenu 下拉菜单样式（弹出色板缺少统一工厂，此前散落硬编码）"""
    return f"QMenu {{ font-size:{font_px}px; }}"


def card_frame_style(colors: dict, radius: int = 16) -> str:
    """圆角卡片边框（空状态页/占位页的白色卡片）"""
    border = colors.get("card_border", "#E0E8F0")
    bg = colors.get("card_bg", "#FFFFFF")
    return (f"QFrame {{ background-color:{bg}; border: 1px solid {border};"
            f" border-radius:{radius}px; }}")


def big_icon_label_style(colors: dict, color_key: str | None = None) -> str:
    """大号图标字形标签（空状态页 56px 图标）"""
    fg = colors.get(color_key, _hint_fg(colors)) if color_key else _hint_fg(colors)
    return f"font-size: 56px; color: {fg};"


def error_label_style() -> str:
    """错误提示文字样式：11px + 语义红（红色在各主题下均清晰，不随主题）"""
    return f"font-size:{FONT_HINT}px; color:#C62828;"


def folder_icon_button(colors: dict) -> str:
    """文件夹图标按钮（透明底 + hover 浅底），多处复用的无边框图标按钮"""
    hover_bg = colors.get("button_bg", "#E8F1FA")
    return (
        "QPushButton{border:none;border-radius:6px;background:transparent;}"
        f"QPushButton:hover{{background-color:{hover_bg};}}"
    )
