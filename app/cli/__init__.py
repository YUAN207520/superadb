"""命令行界面（CLI）自动化模式。

设计要点：CLI 入口使用 QCoreApplication 而非 QApplication——需要 Qt 的
事件循环来接收工作线程通过 Signal 回传的结果，但不需要任何窗口系统对象。
这样现有 core/services 下的 44 个 Signal 可以零改造复用（实测验证：
无事件循环时工作线程 emit 会被丢弃，有 QCoreApplication + 事件循环则正常）。

与 GUI 的关系：完全独立。CLI 不导入任何 app.presentation 模块，因此不会
触发 QApplication、主题系统、托盘等 GUI 初始化。
"""
