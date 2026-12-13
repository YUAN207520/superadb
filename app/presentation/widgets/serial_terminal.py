"""CMD 式串口终端控件
单可编辑 QPlainTextEdit：历史输出只读保护，最后一行为活动输入行（> 提示符），
回车提交、↑↓ 翻历史、粘贴仅限输入区；RX 输出插入时保留用户正在输入的内容。
"""
import re

from PySide6.QtCore import QMimeData, Qt, Signal
from PySide6.QtGui import QKeyEvent, QTextCursor
from PySide6.QtWidgets import QPlainTextEdit


class SerialTerminal(QPlainTextEdit):
    """类 CMD 终端：输出与输入同区，提示符后可直接键入指令"""

    command_submitted = Signal(str)   # 回车提交（已 strip，空行不提交）
    # Ctrl+字母 的控制字符（0x01~0x1A）：终端不做文本编辑，直接透传给设备。
    # 交互式程序（dtach 的 Ctrl+Z detach、vi、top、串口 login）都依赖它
    control_char = Signal(int)

    # 未探测到真实提示符时的占位符。设备串口 shell 不主动推送提示符，
    # 只有收到回车才回显真实的 "# "/"$ "。此处不伪造 shell 提示符：
    # 若写死 "> "、"$ " 或 "# "，用户在真实提示符到达前看到的是假提示符
    # （QNX 显示 "$" 会让人以为进了普通用户，Android 显示 "#" 会让人以为
    # 还是 root 的 QNX）。用省略号表示「未知，等待设备回显」——它不属于
    # 任何 shell，不会被误读成某台设备的用户状态。
    DEFAULT_PROMPT = "... "
    PROMPT = DEFAULT_PROMPT
    # 识别 RX 中的 shell 提示符（"# "、"$ "、"console:/ $"、"root@qnx:/tmp#"、
# "[root@localhost ~]#"、"(venv) user@host:~$"），匹配到就切换提示符。
    #
    # 必须锚定整行（fullmatch）且**不允许正文中出现空格**：
    #   - 不锚定时 `console:/ $` 因字符类不含空格只能匹配到 `$`，前缀
    #     `console:/` 丢失，用户看不到当前工作目录与用户身份
    #   - 不锚定时任何以 $/# 结尾的普通输出都会被误判成提示符——
    #     `PATH=/usr/bin$` → `/usr/bin$`、`key=value#` → `value#`。
    #     误判后 PROMPT != DEFAULT_PROMPT，清屏后的自动探测会以为
    #     「已有真实提示符」而跳过，界面永久停在错误状态
    #   - 方括号/圆括号前缀（Linux 的 `[root@host ~]#`、venv 的
    #     `(venv) user@host:~$`）单独用可选前缀处理，正文仍不许有空格：
    #     这样 `echo hello$`、`total price: 5$` 这类输出行依然被挡住。
    #     `=` 不在字符类中，环境变量/配置行也一并排除
    PROMPT_RE = re.compile(
        r"^\s*(?:\[[^\]\n]{0,40}\]\s*|\([^)\n]{0,20}\)\s*)?"
        r"[\w:/.\-~@()+]*\s?[#$]\s*$")
    MAX_BLOCKS = 5000                 # 行数上限（手动裁剪，不用 maximumBlockCount——
                                      # Qt 自动裁剪会移动字符位置，破坏输入区跟踪）
    MAX_PASTE_LINES = 100             # 多行粘贴最多提交的行数（防止误粘贴巨量文本刷屏）

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setUndoRedoEnabled(False)
        self.setLineWrapMode(QPlainTextEdit.WidgetWidth)
        # 禁右键菜单：绕过 keyPressEvent 的粘贴会破坏输入区限制
        self.setContextMenuPolicy(Qt.NoContextMenu)
        self._prompt_start = 0    # 提示符起始 position
        self._input_start = 0     # 输入区起始 position（提示符之后）
        self._history = []
        self._history_idx = -1
        self._new_prompt(first=True)

    # ANSI CSI / OSC 序列：设备在提示符前后常夹带这些控制序列
    # （`console:/ $\x1b[K` 清行、`\x1b[0mconsole:/ $\x1b[0m` 重置属性）。
    # 识别提示符前必须剥离，否则 `$` 不落在行尾导致正则失配——
    # 表现为"切换会话后提示符不更新，必须再操作一次才刷出来"。
    # CSI: ESC [ 参数 终止符 ；OSC: ESC ] ... BEL/ST
    _ANSI_STRIP_RE = re.compile(
        r"\x1b\[[0-9;?]*[A-Za-z]"          # CSI
        r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)"   # OSC
        r"|\x1b[()][A-Za-z0-9]"            # 字符集切换 ESC(0 / ESC(B
        r"|\x1b[=>]"                       # 键pad 模式
    )

    def detect_prompt(self, rx_text: str) -> bool:
        """从 RX 文本中识别 shell 提示符（# / $ 结尾），成功则更新提示符

        rx_text 是设备原始输出，常夹带 ANSI 控制序列。必须先剥离——
        设备在提示符后发 ESC[K（清行）、在两侧发 ESC[0m（重置属性）都很
        常见，直接对原串匹配会让 `$` 不在行尾，判定失败（真实故障：
        dtach 切换后第一次不显示 $，要再发一次才出现）。
        """
        if not rx_text:
            return False
        cleaned = self._ANSI_STRIP_RE.sub("", rx_text)
        if not cleaned.strip():
            return False
        last = cleaned.rstrip().splitlines()[-1] if cleaned.rstrip() else ""
        # 用 fullmatch 而非 search：search 会把任何以 $/# 结尾的普通输出
        # 切出一个「提示符」（`PATH=/usr/bin$` → `/usr/bin$`），既显示错误
        # 的提示符，也会让清屏后的自动探测误以为已拿到真实提示符而跳过
        m = self.PROMPT_RE.fullmatch(last)
        if m and m.group(0).strip():
            new_prompt = m.group(0)
            if new_prompt != self.PROMPT:
                self.PROMPT = new_prompt
                return True
        return False

    def refresh_prompt(self, preserved: str = None):
        """按当前提示符**原位重绘**当前输入行（提示符变化时调用）。

        必须原位重绘而不是新开一行：RX 里提示符变化的判定很频繁
        （ls 输出、命令回显、清屏后紧跟提示符都可能触发），每来一次
        就新开一行会累积出成片的空提示符行（实测一次 dtach 切换后
        出现 12 行 "..."）。_finish_line("") 正是「删掉当前 prompt 行
        再按新提示符重画」，位置不变、不引入换行。
        """
        if preserved is None:
            preserved = self._input_text()
        self._finish_line("", preserved)

    def reset_prompt(self):
        """恢复初始占位提示符（断开连接时调用）。

        否则上一台设备探测到的 "# " 会残留到下一次连接的另一台设备，
        直到新设备回显首个提示符——期间显示的提示符与当前设备无关。
        """
        self.PROMPT = self.DEFAULT_PROMPT
        self.refresh_prompt()

    # ---- 位置辅助 ----

    def _end(self) -> int:
        return max(0, self.document().characterCount() - 1)

    def _input_text(self) -> str:
        """取输入区文本。用 QTextCursor 只选区段，避免 toPlainText()
        复制整篇文档（万行输出时是全量 O(N) 拷贝，每次 append 都做"""
        doc = self.document()
        end = self._end()
        start = self._input_start
        if not (0 <= start <= end):
            return ""
        if start == end:
            return ""
        cursor = QTextCursor(doc)
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.KeepAnchor)
        # selectedText() 用 U+2029 表示段落分隔，输入区是单行故需还原
        return cursor.selectedText().replace("\u2029", "\n")

    def _cursor_to_end(self):
        c = self.textCursor()
        c.clearSelection()
        c.movePosition(QTextCursor.End)
        self.setTextCursor(c)

    # ---- prompt / 输出 ----

    def _finish_line(self, text: str, preserved: str):
        """在 prompt_start 处替换当前 prompt 行为 text，再开新 prompt 行"""
        cursor = self.textCursor()
        cursor.clearSelection()
        cursor.setPosition(self._prompt_start)
        cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
        cursor.removeSelectedText()          # 删掉 prompt + 半成品输入
        if text:
            cursor.insertText(text + "\n")
        # 用 Qt 文档坐标记录标记：len(str) 与 characterCount 在 Unicode
        # 代理对（emoji）和复杂格式块下不一致，超长粘贴后会让标记错位
        self._prompt_start = cursor.position()
        cursor.insertText(self.PROMPT)
        self._input_start = cursor.position()
        if preserved:
            cursor.insertText(preserved)
        self._cursor_to_end()
        self._trim()
        self._scroll_bottom()

    def _clamp_positions(self):
        """确保位置标记落在当前文档有效范围内（删除/清屏后旧标记可能越界）"""
        end = self._end()
        if self._input_start > end:
            self._input_start = end
        if self._prompt_start > self._input_start:
            self._prompt_start = self._input_start
        if self._prompt_start < 0:
            self._prompt_start = 0
        if self._input_start < self._prompt_start:
            self._input_start = self._prompt_start

    def _new_prompt(self, preserved: str = "", first: bool = False):
        """结束当前行，开启新的 prompt 行；preserved 为保留的半成品输入"""
        cursor = self.textCursor()
        cursor.clearSelection()
        cursor.movePosition(QTextCursor.End)
        if not first and self._end() > 0:
            cursor.insertText("\n")
        self._prompt_start = cursor.position()
        cursor.insertText(self.PROMPT)
        self._input_start = cursor.position()
        if preserved:
            cursor.insertText(preserved)
        self._cursor_to_end()
        self._trim()
        self._scroll_bottom()

    def append_line(self, text: str):
        """输出一行，保留用户正在输入的半成品指令"""
        if not text:
            return
        self._finish_line(text, self._input_text())

    def _trim(self):
        """超过行数上限时批量删除最旧的整块，并平移位置标记。

        原实现每个 block 建一次 QTextCursor 逐块删除：RX 风暴下超上限几十行
        就要几十次文档变更事件。改为一次选中「前 N 个 block」整体删除，
        只触发一次文档变更。
        """
        doc = self.document()
        excess = doc.blockCount() - self.MAX_BLOCKS
        if excess <= 0:
            return
        cursor = QTextCursor(doc)
        cursor.movePosition(QTextCursor.Start)
        # 一次选中 excess 个 block（NextBlock 逐块前进）
        for _ in range(excess):
            if not cursor.movePosition(QTextCursor.NextBlock, QTextCursor.KeepAnchor):
                break
        # 用删除前后的文档长度差平移标记：selectedText() 的 len 是 Python
        # 字符数，含代理对时与 Qt 字符坐标不一致，会造成标记错位
        before = doc.characterCount()
        cursor.removeSelectedText()
        removed = before - doc.characterCount()
        if removed <= 0:
            return
        self._prompt_start = max(0, self._prompt_start - removed)
        self._input_start = max(0, self._input_start - removed)
        self._clamp_positions()

    def _scroll_bottom(self):
        sb = self.verticalScrollBar()
        sb.setValue(sb.maximum())

    def clear_all(self):
        """清屏并重开 prompt（CMD 的 cls）"""
        self.clear()
        # clear() 后旧标记全部失效，先归零再重开 prompt，
        # 避免任何中间状态下读到越界位置
        self._prompt_start = 0
        self._input_start = 0
        self._history_idx = -1
        self._new_prompt(first=True)

    # ---- 提交与历史 ----

    def _submit(self):
        cmd = self._input_text().strip()
        if cmd:
            self._history.append(cmd)
            if len(self._history) > 100:
                self._history.pop(0)
        self._history_idx = -1
        # 当前 prompt 行（含输入）留在文档作为记录，开新行
        self._new_prompt()
        if cmd:
            self.command_submitted.emit(cmd)

    def _show_control_char(self, code: int):
        """在终端里回显控制字符的可见形式（^Z / ^C / ^D），便于用户确认
        自己按了什么。与控制台惯例一致：0x01~0x1A → '^' + 大写字母"""
        if not 1 <= code <= 26:
            return
        self.append_line("^" + chr(ord("A") + code - 1))

    def _set_input(self, text: str):
        """替换输入区内容（历史翻阅）"""
        cursor = self.textCursor()
        cursor.clearSelection()
        cursor.setPosition(self._input_start)
        cursor.movePosition(QTextCursor.End, QTextCursor.KeepAnchor)
        cursor.removeSelectedText()
        if text:
            cursor.insertText(text)
        self._cursor_to_end()

    # ---- 键盘/粘贴控制 ----

    def keyPressEvent(self, e: QKeyEvent):
        key = e.key()
        if key in (Qt.Key_Return, Qt.Key_Enter):
            self._submit()
            return
        if key == Qt.Key_Up:
            if self._history:
                self._history_idx = (len(self._history) - 1 if self._history_idx < 0
                                     else max(0, self._history_idx - 1))
                self._set_input(self._history[self._history_idx])
            return
        if key == Qt.Key_Down:
            if self._history and self._history_idx >= 0:
                self._history_idx += 1
                if self._history_idx >= len(self._history):
                    self._history_idx = -1
                    self._set_input("")
                else:
                    self._set_input(self._history[self._history_idx])
            return
        # Ctrl+C：有选中文本时仍是复制（本地剪贴板高频操作），
        # 无选区时作为 0x03 中断发给设备——终端里 Ctrl+C 本就该中断
        if key == Qt.Key_C and e.modifiers() & Qt.ControlModifier:
            if self.textCursor().hasSelection():
                super().keyPressEvent(e)
                return
        # Ctrl+字母 → 控制字符透传（0x01~0x1A）。终端的 Ctrl 键属于设备，
        # 不属于本地文本编辑：dtach 的 Ctrl+Z detach、Ctrl+C 中断、Ctrl+D
        # EOF、vi/top 等交互程序全靠它。交给 QPlainTextEdit 会被当成
        # Undo/Paste 等编辑快捷键吃掉（Ctrl+Z 因禁用撤销直接静默丢弃）。
        # 用位与判断而非严格相等：Ctrl+Shift+字母也应透传（严格相等会漏掉，
        # 落入默认编辑行为，表现为"按了没反应"）。
        # 例外：Ctrl+V（含 Shift）保留本地粘贴——剪贴板是高频操作，
        # 不影响设备交互
        if e.modifiers() & Qt.ControlModifier:
            if key == Qt.Key_V:
                super().keyPressEvent(e)
                return
            if Qt.Key_A <= key <= Qt.Key_Z:
                code = key - Qt.Key_A + 1
                self._show_control_char(code)
                self.control_char.emit(code)
                return
        # 其余编辑键：光标/选区不得落在历史区（CMD 行为——只能编辑当前行）
        cursor = self.textCursor()
        sel_start = cursor.selectionStart() if cursor.hasSelection() else cursor.position()
        if sel_start < self._input_start:
            c = self.textCursor()
            c.clearSelection()
            c.movePosition(QTextCursor.End)
            self.setTextCursor(c)
            cursor = c
        # 退格不许吃掉提示符
        if (key == Qt.Key_Backspace and not cursor.hasSelection()
                and cursor.position() == self._input_start):
            return
        super().keyPressEvent(e)
        # 编辑键可能把光标移到历史区（Home/PageUp/左移等使 position 落在
        # 提示符之前），此处统一拉回输入区起点，防止误改/误删历史行。
        # 有选区时不动——允许选中历史区复制
        c = self.textCursor()
        if not c.hasSelection() and c.position() < self._input_start:
            c.setPosition(self._input_start)
            self.setTextCursor(c)

    def insertFromMimeData(self, source: QMimeData):
        """粘贴只进输入区；多行粘贴按行拆成多条指令依次提交"""
        text = source.text()
        if text and ("\n" in text or "\r" in text):
            # 终端只有一个活动输入行。若把含换行的文本整段插入，
            # 文档会变成多 block 而 _prompt_start/_input_start 仍指向旧位置，
            # 后续输出与输入全部错位（实测粘贴 3 行后 blockCount=4）。
            # 与 CMD 行为对齐：每行作为独立指令提交
            lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
            while lines and not lines[-1].strip():
                lines.pop()
            for ln in lines[:self.MAX_PASTE_LINES]:
                self._set_input(ln)
                self._submit()
            return
        cursor = self.textCursor()
        if cursor.position() < self._input_start or (
                cursor.hasSelection() and cursor.selectionStart() < self._input_start):
            c = self.textCursor()
            c.clearSelection()
            c.movePosition(QTextCursor.End)
            self.setTextCursor(c)
        super().insertFromMimeData(source)
