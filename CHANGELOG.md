# 变更日志

本文件记录本项目的所有重要变更。
格式参考 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [1.1.0] - 2026-12-14

### 变更（发行包不再内置周立功 ZLG 驱动）

- **`library/` 驱动目录移出仓库**：`zlgcan.dll` 等文件版权归周立功所有，
  本项目不具备再分发授权。仓库不再跟踪该目录，`.gitignore` 增加
  `library/` 规则；README「可选：周立功（ZLG）CAN 支持」给出从
  rust-can 仓库 `zlg-lib` 分支自行获取的完整命令与目标目录布局，
  `vendor-manifest.json` 两个条目的 `source` 改为明确 URL 并注明
  「需自行下载，不在本仓库内」
- **新增构建开关 `SUPERADB_WITHOUT_ZLG=1`**：产出「不含周立功支持」的
  发行版。开关同时保证三件事——不收集 `library/`、把 `zlgcan` /
  `zlgcan_driver` / `can` 从 hiddenimports 移除并加入 excludes（防止
  构建机装了这些包时被静态分析收进产物）、在产物内写入 `_no_zlg`
  标记文件
- **运行期按标记隐藏厂商**：`can_service_factory` 检测到 `_no_zlg`
  标记时不注册 ZLG 厂商，CAN 配置弹窗的厂商下拉只剩「同星 TOSUN」。
  旧配置里残留 `vendor="zlg"` 时按未知厂商回落 `tosun` 并记 warning，
  不会启动失败
- 本案 1.1.0 发行包即为无周立功构建（体积 426MB → 310MB）

### 新增（ADB 截图成功后自动写入系统剪贴板）

- **截图成功后图片直接进入系统剪贴板**，可在任意应用 Ctrl+V 粘贴
  （`ScreenshotWidget._on_captured_copy`）。实现放在控件层而非
  `ScreenshotService`：服务在 worker 线程发信号，`QClipboard` 只能在
  GUI 线程访问，Qt 的跨线程 QueuedConnection 天然把槽调度回主线程；
  服务保持「只管截/存」的职责不变。解码用 `QImage`（PNG 原生支持），
  不引入新依赖
- 控件「保存到:」标签追加「（已复制到剪贴板）」；解码失败只提示
  「复制失败」并记 warning，不影响截图已落盘这一事实
- 新增 `tests/test_screenshot_widget.py`（3 项）：成功写入剪贴板并校验
  尺寸、坏文件不污染剪贴板且按钮仍复位、`failed` 信号不触碰剪贴板

### 变更（首次启动的旧配置迁移改为静默执行）

- **便携模式首次启动不再弹窗询问是否迁移 `%APPDATA%\超级ADB` 下的旧配置，
  改为自动复制**（`app/main.py::_offer_legacy_migration`）。迁移本身是
  复制语义（原数据保留不删），失败也只回落到「使用全新配置」的原有行为，
  没有任何需要用户决策的破坏性后果；打包版首次启动就被对话框打断反而更差。
  结果只记日志（成功 info / 失败 warning）
- 新增 `tests/test_paths.py::TestOfferLegacyMigrationIsSilent`（2 项）：
  用 `QMessageBox.exec/information/warning/question` 全部替换为抛异常来
  锁死「迁移过程不得弹任何窗」，并验证迁移后数据库内容与原文件保留

### 修复（第二轮全量代码审查）

- **`MonkeyService._row_field` 重复 `@staticmethod` 装饰器**：上一轮把该
  方法改为委托 `monkey_report.row_field` 时误留了两行装饰器。Python 3.11+
  允许 staticmethod 对象被再次包裹，因此不报错、不崩，属静默冗余
  （`MonkeyService._row_field` 仍可调用）。已去重，并用 AST 全项目扫描
  确认无其他同类问题

### 测试（补齐重构产出的直接覆盖）

- 新增 `tests/test_monkey_excel_export.py`（25 项）：`sanitize_cell` 控制
  字符清理/32767 截断/公式前缀转义、`col_letter` 到 AAA 的进制边界、
  `write_xlsx` 表头与列宽冻结真实落盘、**`layout` 钩子必须被调用**
  （服务层 patch 链依赖此行为）、注入失败不破坏报告、`apply_xlsx_layout`
  对已有 `<cols>` 的替换、`write_csv` 公式转义与写失败不抛
- 新增 `tests/test_monkey_report.py`（23 项）：`row_field` 的 list/dict
  双形态、五个段落各自的崩溃/无崩溃分支、复现命令回调注入与缺省回退、
  附件清单只列实际存在文件、六个段落顺序固定、写入失败返回 None

### 重构（大文件按职责拆分）

- **`MonkeyService` 拆分出两个纯逻辑模块**（服务本体 2975 → 约 2620 行）：
  - `app/core/services/monkey_excel_export.py`：崩溃汇总表导出。
    `sanitize_cell()`（控制字符清理 + 32767 截断 + 公式注入防护）、
    `col_letter()`、`apply_xlsx_layout()`（write_only 模式下注入列宽与
    冻结窗格的 sheet XML 改写）、`write_xlsx()`、`write_csv()`、
    `export_report()`。原实现散落在服务类里，与进程管理、日志抓取、
    UI 信号混杂；`_write_xlsx` 等旧方法名保留为委托钩子（测试依赖）
  - `app/core/services/monkey_report.py`：BUG_REPORT.md 生成。
    `row_field()` 与 5 个 `section_*()` 段落构建函数，复现命令由调用方
    以 `build_repro_cmd` 回调注入（服务侧持有 seed/throttle/事件数）
- **`DiagPanel` 拆出 `app/presentation/views/diag_report.py`**：CSV 报告
  写出（原子替换、公式注入防护、结果列状态映射）与导入跳过明细格式化。
  原 `_on_export` 内联 60 行写盘代码，现为纯数据驱动的
  `write_report_csv(path, cases, results, ...)`，可脱离 Qt 测试
- **测试工具 `tests/wait_utils.py`**：统一 4 处各自实现的 `_wait_until`
  （原默认超时 2/3/10s 三套不一致），保留 `pump_events` 开关

### 重构（全量代码质量审核 — 静态检查与重复逻辑收敛）

- **`AdbExecutor` 三处重复的进程启动逻辑收敛为 `_spawn()`**：`run()`、
  `run_raw()`、`popen()` 原先各自复制了一段「Popen + EDR 拦截时 cmd.exe
  中转降级」的代码（约 70 行重复）。三份实现里的注释与错误文案已经开始
  漂移（例如 popen 的权限错误提示与新代码不一致），后续再改降级策略必然
  漏改其中一处。现统一由 `_spawn(args) -> (proc, 错误类别, 错误详情)`
  承担启动与降级，三个入口只保留各自的结果类型映射
- **类型标注补全**：`DiagTestService._seedkey` 与 `set_security_provider`
  标注为 `SeedKeyProvider | None`（mypy 报 `"None" has no attribute
  "compute"`，实际有 `_security_available()` 守卫，属标注缺失而非缺陷）；
  `main.get_icon_path()` 返回类型修正为 `str | None`
- 全量 `ruff check` 修复 29 项（未使用导入、import 排序、缺尾换行、
  Yoda 条件等），复查全部通过

### 测试

- 新增 `tests/test_monkey_xlsx_layout.py`（7 项），验证 Excel 报告的列宽/
  冻结首行真正落盘、数据与表头完整、注入后 zip 完整性、公式注入防护未被
  绕过、注入失败时报告本体仍可用、布局在崩溃现场补写后仍保留
- 新增 `tests/test_can_lifecycle_race.py`（4 项），实证覆盖 CAN 关闭竞态：
  轮询线程卡在驱动内时 open 不得补关闭、线程退出后能恢复、shutdown 不得
  在她仍存活时卸载驱动、正常路径只卸载一次
- 新增 `tests/test_monkey_service.py::test_start_survives_unwritable_export_dir`，
  验证导出目录不可写时启动不失败、不残留睡眠守卫
- 新增 `tests/test_new_modules_hardening.py`（12 项），覆盖新增模块的
  资源管理与健壮性：`_pump` 响应 stop、崩溃事件上限、停止时排空回调队列、
  adb 子进程窗口标志、APK 打包路径、CLI 编码容错、串口异常回收、
  智能模式绝对超时
- 新增提示符误判防护用例（`test_serial_chain.py`）：整行前缀保留、5 类
  普通输出行不得被当成提示符、误判后不得阻断探测
- 新增 `tests/test_serial_probe_e2e.py`（5 项端到端用例），覆盖清屏后的
  提示符探测链路：停留占位符时按期发回车、同批带回真实提示符时跳过探测、
  未连接时不发、断开时取消、清屏行显示为可读文本

### 修复（CAN 生命周期竞态 — 实证复现）

- **CAN 重连时补关闭硬件与卡死轮询线程并发访问驱动**：`close()` 在轮询
  线程 join 超时后**特意跳过** `_close_hardware()`（两个线程并发操作同一
  硬件句柄会崩溃），只置 `_hw_dirty=True` 留待下次补救；但 `open()` 的
  `hw_dirty` 分支恰恰直接调用 `_close_hardware()`——把刚规避掉的竞态原样
  制造出来。用可控探针实测确认并发进入驱动层（`max_in_driver=2`）。改为
  先 `join` 卡死线程、确认已退出才补关闭；仍存活则明确报错并要求稍后重试
- **CAN 退出时在卡死线程仍存活的情况下卸载驱动**：`shutdown()` 的
  `_join_workers()` 有超时，超时后仍无条件 `_finalize_driver()` 卸载 DLL，
  卡在驱动内部的线程返回地址即成野指针（正是历史上退出崩溃的路径）。改为
  卸载前检查存活线程，有则跳过卸载并记警告，交给操作系统在进程退出时回收
- 新增 `_stuck_poll_thread` 记录 join 超时的轮询线程，供上述两条路径判断

### 修复（Monkey 报告导出 — 深度审查发现）

- **Excel 报告的列宽与冻结首行从未生效**：`_write_xlsx` 用
  `Workbook(write_only=True)` 流式写盘，随后给 `ws.column_dimensions`
  和 `ws.freeze_panes` 赋值，但 write_only 模式只在 save 时序列化行数据，
  这两个属性不会被写出（实测回读为默认宽 13.0、`freeze_panes=None`），
  而代码注释却声称「列宽/冻结窗格仍支持」。改为 save 之后注入
  `xl/worksheets/sheetN.xml` 的 `<cols>` 与 `<pane>`，并用临时文件 +
  `os.replace` 原子替换，注入失败只记 debug 日志、不影响报告本体
- **tombstone 文件名白名单可被 `..` 绕过**：`re.match(r'^[\w.\-]+$')`
  会放行 `.`、`..`、`...`，而 `tdir / ".."` 会解析到导出目录之外。虽然
  `adb shell ls` 默认不列出这两个条目，但路径校验不应依赖该前提。改为
  `re.fullmatch(r'[A-Za-z0-9][\w.\-]*')` 并要求首字符为字母数字
- **导出目录不可写时系统永不休眠**：`start()` 里
  `Path(self._export_dir).mkdir()` 裸调用，异常直接冒泡；此时 `_running`
  已置 True 且 `_prevent_sleep()` 可能已执行，`_allow_sleep()` 永远不会被
  调用——`SetThreadExecutionState(ES_CONTINUOUS)` 期间电脑不睡眠、屏幕
  不熄灭。改为 mkdir 自身 try/except 告警：导出时 `_resolve_export_dir`
  本就会回退默认目录，提前建目录只为让用户尽早看到产物位置

### 修复（新增模块 — 深度审查发现）

- **打包后 monkey 悬浮窗静默失效**：`monkey_overlay.apk_path()` 用
  `Path(__file__).parents[3]` 推算路径，PyInstaller onefile 下 `__file__`
  指向临时解压目录，结果永远找不到 APK → `start()` 直接返回 False，用户
  只看到「跳过悬浮窗」日志。改为优先 `sys._MEIPASS`，frozen 无 _MEIPASS
  时回退 exe 同级目录。**同时发现 `build_common.py` 根本没打包这个 APK**
  （只打包了 scrcpy jar），一并补入 datas——否则修好路径也没文件
- **悬浮窗状态文件写入项目目录**：`_push_text()` 写
  `项目/data/_overlay_state.json`，打包安装到 Program Files 后无写权限。
  改用系统临时目录
- **崩溃监控后台线程永不退出**：`_pump()` 直接阻塞在 `stream.read1()`，
  设备端 adb 假死时该调用永不返回，`stop()` 的 `proc.terminate()` 后线程
  仍滞留（join 超时）。改为设流为非阻塞 + 100ms 轮询停止标志
- **崩溃事件列表无上限**：`CrashMonitor.events` 是普通 list，长时压测下
  每条含完整原始日志行，持续增长可占满内存。加 `MAX_EVENTS=2000` 上限并
  保留最新（早期崩溃已过时）
- **Windows 上每次重连弹出控制台黑框**：`_run_once()` 依赖
  `adb.build_popen_kwargs()`，但 `AdbService` 并无此方法（hasattr 恒为
  False），kwargs 为空 → 未传 `CREATE_NO_WINDOW`。补默认 kwargs
- **停止时丢失最后一次崩溃截图**：`stop()` 先 `_cb_stop.set()` 再 join，
  worker 立即退出循环，队列里未取出的回调全部丢弃（实测 5 个入队只执行
  1 个）。改为先等队列自然清空（worker 仍在消费），超时才置停止标志
- **智能模式在设备半故障时永久空转**：`_loop` 只靠「连续 21 次决策失败」
  终止，而 `idle_rounds` 在每次成功时清零——设备「偶尔超时偶尔正常」时
  永远攒不到 21 次，测试可空转数小时。补绝对超时预算（事件数 × 间隔 × 3
  + 60s），超时抛错终止
- **CLI 遇非 GBK 字符抛 traceback**：Windows 控制台默认 cp936，CLI 会把
  用户输入原样回显（文件路径、设备输出），含 emoji/日韩文时抛
  `UnicodeEncodeError` 并把一条错误提示变成崩溃。入口统一
  `reconfigure(errors="replace")`
- **CLI diag run 异常时泄漏串口**：`serial.close()` 写在正常路径末尾，
  打开成功后到关闭前的任何异常（信号槽、CSV 写入、Ctrl+C）都不会关闭句柄，
  连续执行会耗尽 COM 口。改为 `try/finally` 无条件关闭

### 修复（提示符识别误判 — 深度审查发现）

- **提示符前缀被截断**：`PROMPT_RE` 原为不锚定的 `[\w:/.\-~@()]*[#$]\s*$`，
  `console:/ $` 因字符类不含空格只能从 `$` 开始匹配，实际提示符退化成
  `"$"`——用户看不到当前工作目录与用户身份。改为整行锚定（`fullmatch`），
  并单独放行方括号/圆括号前缀以保留 Linux 的 `[root@host ~]#`、
  venv 的 `(venv) user@host:~$` 等常见形态；正文仍不允许出现空格
- **普通输出被误判为提示符**：原 `search()` 会把任何以 `$`/`#` 结尾的输出行
  切成提示符——`PATH=/usr/bin$` → `/usr/bin$`、`key=value#` → `value#`、
  `echo hello$` → `hello$`。双重危害：①界面显示错误提示符；②误判后
  `PROMPT != DEFAULT_PROMPT`，清屏后的自动探测会认为「已有真实提示符」
  而直接跳过，界面永久停在错误状态上

### 修复（串口终端 — 全面审查遗留项）

- **探测定时器未随窗口销毁而停止**：`_probe_timer` 只在启动后依赖自身单次
  触发，`shutdown()` 里漏了 `stop()`。窗口销毁后若定时器仍激活，回调访问
  已释放控件会崩溃。已补 `shutdown()` 与 `_do_connect()` 的 stop
- **断开后旧探测误发回车到新设备**：清屏触发的 120ms 探测若跨了断开/重连，
  会向新连上的设备发一个回车，可能打断它正在跑的全屏程序。现在
  `_on_disconnected()` 立即取消等待中的探测
- **回显记录晚于 send_done 通知**：`send_done.emit` 在前、`_remember_echo`
  在后，emit 是同步回调，UI 槽里若再次发送或设备回显恰在此刻到达，就会
  漏抑制。改为先记录再 emit
- **Ctrl+Shift+字母 无法透传**：原判断用 `== Qt.ControlModifier` 严格相等，
  Ctrl+Shift 组合会被漏掉并落入默认编辑行为（表现为按了没反应）。改为位与
- **切换会话后要再操作一次才显示 `$`（主因）**：设备切到新会话后**不主动
  推送提示符**——shell 只有收到回车才回显。连接时软件已用发 `\r` 的手法
  探测过（`_on_connected`），但切换会话后没人再问。现检测到清屏序列即
  安排一次延迟探测；若 120ms 内同批数据已带回真实提示符则跳过，避免
  往设备多塞回车（在 vi/top 等全屏程序里注入回车会破坏用户编辑）
- **提示符被 ANSI 序列干扰时识别失败**：`detect_prompt` 原实现直接对原始
  RX 串匹配 `[\w:/.\-~@()]*[#$]\s*$`。设备在提示符后发 `ESC[K`（清行）、
  两侧发 `ESC[0m`（重置属性）都很常见，`$` 一旦不在行尾就失配。改为先
  剥离 CSI/OSC/字符集切换序列再匹配
- **提示符残留在行缓冲里多等一轮**：设备发完提示符后静默等输入，原逻辑
  要等第二个 idle 轮次才 force 刷出；若期间有零散数据到达把计数清零，
  force 永远等不到。改为 idle==1 时若缓冲有残留就立即 force
- **提示符占位行成片累积**：`refresh_prompt()` 原实现走 `_new_prompt()`，
  每调用一次就插入一个换行 + 提示符。dtach 切换会话后设备连发多个提示符，
  每来一次就多一行，实测累积出 12 行 `...`。改为 `_finish_line("")`
  原位重绘当前输入行——位置不变、不新增换行
- **清屏后错过同批到达的新提示符**：上一版在清屏分支直接 `return`，
  而设备常把 `ESC[H ESC[J` 和新提示符放在同一批数据里（`...$ `），
  于是 `$` 被跳过，界面停在占位符上不更新。改为清屏后继续走提示符识别
- **切换会话后提示符仍是上一个 shell 的**：终端里的提示符由软件本地绘制，
  不是设备回显。`dtach` 从 QNX 切到 Android 只发清屏序列（`ESC[J`），
  不发新提示符，于是 QNX 的 `#` 会一直显示到 Android 回显首个提示符为止，
  让人以为还在 QNX 或切换失败。现在检测到清屏序列即重置本地提示符
- **中性占位符不再是 `$ `**：`$` 是 Android/mksh 的提示符，在 QNX 设备上
  显示会误导。改用 `... `（不属于任何 shell，明确表示"等待设备回显"）
- **ANSI 控制序列看不懂**：上一条已把 `ESC[H`、`ESC[J` 转成 `\x1B` 可见
  形式，但 `\x1B[H\x1B[J` 对用户仍是天书，容易被误判为乱码或命令失败。
  现在解析 CSI 序列并显示人类可读语义，如「[终端控制] 光标归位 +
  清除屏幕（设备在刷新界面，非报错）」。序列与文本混排时剥掉序列只留
  文本；未识别的序列退回 `\xNN` 形式，绝不静默吞掉原始信息
- **ANSI 控制序列显示成方框乱码**：设备在 `dtach` 挂起/恢复、界面刷新时
  会发 `ESC[H`、`ESC[J`、`ESC[999H` 等终端控制序列。这些字节本身完好
  （`0x1B` 是合法 ASCII），但 Qt 字体没有对应字形，渲染成 □，看起来像
  解码失败。现在在显示出口统一把不可打印的 C0 控制码与 DEL 转成 `\x1B`
  可见形式，保留 `\t` 与换行；线上数据与设备交互完全不受影响
- **发送指令后 RX 重复显示同一条指令**：设备端 tty 默认开启 ECHO，会把
  收到的字符原样回显，终端里表现为 TX 之后紧跟一条内容完全相同的 RX
  （如发 `dtach -a /tmp/android` 后回显同名行）。现在记录最近 500ms 内
  发送的文本，RX 行与之完全相等则判定为回显并丢弃。规则刻意保守：
  必须完全相等（不去空白、不折叠大小写），命中后从历史移除（连发两条
  相同指令时各自消费一次），HEX 二进制帧不参与匹配，重连时清空历史

### 修复（串口终端 Ctrl 组合键）

- **Ctrl+Z 等控制字符无法透传给设备**：终端是 `QPlainTextEdit`，
  Ctrl+A~Z 被 Qt 当作撤销/粘贴等文本编辑快捷键消费。由于
  `setUndoRedoEnabled(False)`，Ctrl+Z 既不撤销也不外发，按键被静默
  丢弃——用户在「切换安卓」后按 Ctrl+Z 无法从 dtach 会话 detach 回 QNX。
  改为在终端聚焦时把 Ctrl+字母 转成控制字符 0x01~0x1A 直接发给设备
  （与 SecureCRT/PuTTY 一致），并在终端回显 `^Z` 等可见标记。
  例外保留本地编辑习惯：有选中文本时 Ctrl+C 复制、Ctrl+V 粘贴

### 修复（证据包代码审查）

- **截图回调线程爆炸**：原实现每次崩溃起一个 `crash-cb` 线程去做
  `screencap`（耗时可达数十秒）。高频崩溃（100 次/分钟）会累积数百线程，
  并把 adb server 打爆。改为常驻单 worker + 有界队列（容量 32），
  队列满时丢最旧任务且只告警一次——保证 logcat 采集永不阻塞
- **崩溃截图归错包**：回调在独立线程裸读 `self._current_pkg`，包切换
  窗口期会读到下一个包。改为启动时把 pkg 快照后作为闭包参数传入
- **跨包脏数据**：换包后上一包晚到的截图会写进新包的候选池。引入
  generation 代次号，`_finalize` 只取本代次的图，迟到写入直接丢弃
- **同一张截图被多个崩溃复用**：原匹配取「第一个落在 ±60s 内的」而非
  最近邻，且不消费。两个崩溃相距 <60s 时会拿到同一张图。改为最近邻
  匹配 + 命中后从候选池移除，并记录 `screenshot_delta` 差值
- **导出失败丢失已生成数据**：`finally` 里把 staging 目录整个删掉，
  但此时 Excel/日志/现场已完整落盘，仅因后续某步（如 bugreport）
  抛异常就全没了。改为重命名为 `<base>_partial` 保留，用户可抢救
- **导出失败无法重试**：`_exported` 幂等标志在失败后不回滚，用户点
  「导出」永远提示已导出过。改为异常时回滚 `_exported=False`
- **打包失败的半成品不可见**：隐藏的 `.{base}_tmp` 用户找不到，
  改为重命名为 `<base>_partial` 并在日志中明确告知路径
- **崩溃目录名未净化**：`type` 含 Windows 非法字符时 `mkdir` 失败会
  静默丢弃整个崩溃现场。增加文件名净化（保留空格以维持可读性）
- **returncode 默认值不一致**：设备信息采集里 `getattr(r,"returncode",0)`
  与文件其它处的默认值 1 相反，缺属性时会误判成功

### 修复（UI/CLI 联动）

- 导出结果的完整路径常被标签换行折断，补 `setToolTip` 便于复制
- 「打开报告目录」在有最近报告时改为直接选中该 zip
  （`explorer /select`），免去用户在一堆历史报告里找最新那个
- CLI 导出失败文案由「可能未产生崩溃记录」（已过时：无崩溃也会出报告）
  改为「报告导出失败」，且退出码由 0 改为 1

### 验证（无人值守自动化）

经端到端排查确认，Monkey 可完整无人值守运行：

- **CLI 路径无任何人工干预点**：`python -m app.cli monkey run -p <pkg>`
  从设备校验 → 启动 → 压测 → 崩溃取证 → 导出 zip → 退出全程自动。
  通过 `QCoreApplication` 独立运行，不经过 GUI 的 `main()`
- **不受 GUI 单实例锁影响**：单实例锁（`QSharedMemory`）与便携模式迁移
  弹窗都只在 `app/main.py` 的 GUI 入口里，CLI 完全不导入
  `app.presentation`，不会触发
- **overlay 安装/授权失败自动降级**：`pm install` 失败、
  `appops` 授权被拒、`am start-service` 失败均返回 False 只记日志，
  monkey 主流程照常继续（仅失去车机端悬浮统计）
- **多设备需显式指定**：`resolve_device` 在零台或多台设备时报错退出
  （退出码 2），避免打错机器；单设备时自动选中
- **超时自动收尾**：CLI 默认给「时长 + 20 分钟」余量，超时后自动
  `svc.stop()` 并导出已有报告，返回退出码 1
- **退出码语义明确**：0 成功 / 1 执行失败或超时 / 2 参数或前置检查错误

唯一的人工交互点是 GUI 模式点「开始」时的二次确认框（提示压测风险），
确认后全程无需介入。自动化场景应使用 CLI。

### 优化（内存 / adb 往返 / I-O）

- **崩溃截图改为落盘**：原实现把 PNG 字节存在 `_incidents` 里直到导出，
  长测 + 频繁崩溃时会累积到几百 MB。改为采集时即写入系统临时目录，
  `_finalize` 时读入再删除；换包、孤儿、整轮结束三处都有清理路径。
  实测 100 张 1MB 截图的 Python 堆增量从约 100MB 降到 **0.2MB**
- **dropbox / ANR traces 去重**：`dumpsys dropbox` 一次输出含全部历史
  条目（数百 KB），多个崩溃时原本每个都拉一遍。改为同一轮导出内复用
  首次结果——N 个崩溃从 2N 次 adb 往返降到 2 次
- **tombstone 按需拉取**：原本无论有无 Native 崩溃都拉设备上最近 10 个
  历史 tombstone（可能几十 MB、与本次无关）。改为仅当本次确捕获到
  Native 崩溃时才拉
- **完整日志流式写入**：`"\n\n".join(raw_logs)` 会在内存里再复制一份
  完整文本（最多 50 条 × 数百 KB）。改为逐条流式写入文件

### 修复（深度优化期间发现）

- **Excel 崩溃行与证据张冠李戴**：原实现按「行序与采集顺序一致」填充
  附件三列，但个别崩溃现场创建失败（mkdir 失败被 continue）时会整体
  错位，把 A 崩溃的截图目录填到 B 崩溃的行上。改为按崩溃时间戳精确
  匹配行，时间对不上才退回「只占用未使用行」的顺序填充

### 新增

- **单文件证据包（一次点击，直接提 bug）**：monkey 结束后不再散落一堆
  文件，而是产出一个 `monkey_report_<时间>_<随机>.zip`。用户确认存在
  问题后，把这个 zip 直接作为附件提交即可。
  - **BUG_REPORT.md 正文**：包内自带可直接粘贴到缺陷系统的 Markdown，
    含标题、结论、环境信息、复现步骤、实际结果（逐条崩溃摘要与现场
    目录）、预期结果、附件清单
  - **设备与应用环境信息**：采集设备型号/厂商/Android 版本/SDK/Build
    ID/构建类型/硬件平台/ABI、渲染分辨率（含 override）、内存、电量、
    温度，以及每个被测包的 versionName/versionCode/安装与更新时间，
    落盘为 `<报告名>_device_info.json`。全程容错，取不到就留空
  - **崩溃瞬间实时截图**：`CrashMonitor` 新增 `on_crash` 回调，在捕获到
    崩溃日志的同一刻立刻 `screencap` 缓存；现场固化时优先使用该图
    （`screenshot_source=crash_moment`），缺失才回退到包结束补抓。
    这是因为崩溃后应用会被系统迅速清理，等到包结束往往只能拍到桌面
  - **导出改为临时目录 + 打包**：所有产物先写 `.<报告名>_tmp/`，
    压缩成功后删除临时目录并返回 zip 路径；打包失败则保留临时目录并
    回退到原文件路径，避免白跑一趟

- **设备端 watchdog（断连/重启盲区补录）**：`monkey-overlay.apk` 从纯显示层
  升级为常驻监控（版本 2.0），USB 断开或车机重启期间由设备侧自行记录，
  PC 重连后补录进报告。
  - 每 3s 采样：扫描 `/proc/<pid>/cmdline` 探活 monkey、判断 PC 是否仍在
    写状态（3 个周期无更新即判定断连）、对比 `/proc/sys/kernel/random/boot_id`
    识别设备重启。结果写 `getExternalFilesDir/watchdog.json`（shell 可读，
    无需 root）
  - 服务启动时对比上次记录：`boot_id` 变化记 `device_reboot`，
    上次 `running=true` 但本次是新实例记 `svc_interrupted`，另记
    `pc_lost` / `probe_unsupported`
  - 新增 `BootReceiver`：收到 `BOOT_COMPLETED` 时若上次仍标记
    `running=true`，自动拉起服务自愈（正常停止会先写 `running=false`）
  - PC 端在「设备重连」「测试结束」「导出前」三个时机拉取快照，导出为
    `<报告名>_watchdog.json` + 可读的 `.txt`，状态栏实时提示设备端事件
  - 悬浮层新增「状态 / 崩溃数 / 设备端探活」三行，PC 断连时面板仍持续刷新
  - `OverlayController` 安装判定由 `pm path` 改为比对 `versionName`，
    确保老版本（1.x）用户能升级到带 watchdog 的新版
  - **测试结束自动卸载**：报告落盘后 `pm uninstall` 移除车机端 APK，
    避免长期残留一个带开机自启与常驻前台服务的应用。顺序严格保证
    「先拉 watchdog 快照 → 导出报告 → 再卸载」，因为卸载会删除
    应用数据目录，watchdog.json 随之消失
  - 修复既有缺陷：`_push_text` 因缩进错误被定义在类外，
    `update()` 推送状态时必然抛 `AttributeError` 并被静默吞掉，
    悬浮窗自发布起实际从未收到过统计数据

### 修复（watchdog 代码审查）

- **重启检测结果被首帧抹掉**：`detectGap()` 在 `onCreate` 写入的
  `device_reboot` / `svc_interrupted` 存在 `events` 里，而 `applyState()`
  收到首个 `run_id` 时清空了整个 `events`，导致这两条关键事件永远到不了
  PC。拆出 `bootEvents` 独立数组，代表上次会话结尾，跨 run 保留
- **PC 断连检测永不触发**：原判据是「读状态文件的时刻」，但断连后文件
  仍在磁盘且能正常解析，每 800ms 都读成功，`pc_connected` 恒为 true。
  改为跟踪文件 `mtime` 的推进（只有对端 push 能改写），并用挂钟记录
  mtime 变化时刻，避免与 `elapsedRealtime` 基准混用
- **`/proc` 扫描阻塞主线程**：每 3s 全量遍历所有 pid 读 cmdline 数百次，
  在主线程执行会卡 UI 甚至 ANR。改为 `HandlerThread` 独立线程
- **UI 每秒卡顿**：`_on_tick`（QTimer 主线程）同步调用 `adb push`
  （USB 100-300ms）。改为后台推送线程 + 只保留最新帧合并，慢时丢中间帧
- **探活能力误判**：原用「本次扫描一个 cmdline 都没读到」推断 ROM 限制，
  设备刚启动或恰好全被拒时会误报「不支持」而放弃整个测试周期的探活。
  改为单独探测「能否读到任一外部进程 cmdline」，结果缓存
- **计数器跨线程写**：`applyState`（主线程）重置 `samples`，`sampleOnce`
  （watchdog 线程）自增，存在竞态。改为置标志由 watchdog 线程单线程清零
- **重复方法定义**：`_ensure_push_thread` 被定义两次，后者（缺线程创建
  逻辑的空壳）覆盖前者，导致推送线程永不启动、`flush()` 恒失败
- **写文件并发**：`writeWatchdog` 同时被主线程与 watchdog 线程调用，
  加 `writeLock` 串行化；PC 端 `fetch_watchdog` 增加一次重试，
  覆盖 fallback 直接覆盖写时的半截读取
  - 已知限制：Android 10+ 部分 ROM 限制跨 uid 读取 `/proc`，此时探活
    降级为「不支持」并显式标注；智能模式跑的是 uiautomator2 进程，
    与系统其它 `app_process` 无法区分，该模式下不探活

- **Monkey 智能模式（界面感知事件注入）**：新增 `app/core/services/smart_monkey.py`，
  基于 uiautomator2 读取完整 UI 树后选择真实可点击控件下发事件，替代纯随机坐标盲点。
  - 设备端通过 `app_process` 运行 `u2.jar`，**无需安装 APK、无需 root**；
    PC 端经 adb 通信，jar 首次自动推送并做 md5 校验（后续复用）
  - 三种策略同时生效：界面感知点击（有文本/描述的控件加权 ×4）、
    覆盖率引导（界面指纹记录，新界面优先）、保留随机性
    （8% 随机坐标 + 5% 返回键 + 10% 长按 + 15% 滑动）
  - 驱动实现 Popen 兼容接口（`stdout`/`poll`/`terminate`/`kill`/`wait`），
    输出与 AOSP monkey 完全一致的 `// Monkey: Sending ...` 事件行，
    因此操作序列、崩溃现场取证、报告导出链路对两种模式完全通用
  - 智能模式不可用时（uiautomator2 未装、车机禁用 Accessibility、
    jar 推送失败）自动回退到经典盲发 monkey，并在运行日志打出可见告警
  - 覆盖率统计：`CoverageTracker` 跨包共享，界面指纹只取结构特征
    （类名+资源 id+文本），滚动/重排不影响判定
  - GUI 新增「事件模式」下拉（经典盲发 / 界面感知），配置键
    `monkey_mode`；确认弹窗显示当前模式
  - 新增 `tests/test_smart_monkey.py` 16 项（解析/指纹/覆盖率/动作策略/
    驱动生命周期），`tests/test_monkey_service.py` 追加 2 项模式集成测试
- **Monkey 崩溃现场自动取证**：运行期间并行订阅 `logcat -v threadtime`
  的 main/system/crash 三个 buffer（新增 `app/core/services/crash_monitor.py`），
  实时识别 Java 崩溃 / ANR / Native 崩溃，把开发分析所需的最小证据集
  按「一个崩溃一个目录」固化到 `<报告名>_incidents/crash_NNN_<类型>_<时分秒>/`：
  - `scene.txt`：崩溃类型、设备时间戳、PID、包名、原始行、复现命令
  - `window.log`：崩溃前后各 N 秒的全量日志。堆栈续行（无时间戳行）
    跟随上一行的窗口归属，避免只剩一行 `FATAL EXCEPTION` 标题
  - `operations.txt`：崩溃前的 monkey 操作序列（触摸/按键/坐标），
    由 `EventTimeline` 解析 monkey stdout 的 `Sending` 事件并打本地时间戳
  - `screenshot.png`：崩溃瞬间屏幕（校验 PNG 魔数，避免把 adb 报错存成图片）
  - `anr_traces.txt`：ANR 类型时抓取设备端 `/data/anr/` 最新 traces
  - `dropbox.txt`：`dumpsys dropbox data_app_crash` 留痕（尾部 20KB）
  - 报告 Excel 主表追加三列「崩溃时刻 / 现场目录 / 复现命令」，并新增
    第二个 sheet「操作序列」（含相对崩溃点的秒级偏移）
  - 窗口大小可配（`monkey_capture_window`，默认 30 秒，范围 5–300）
  - 流式 logcat 断流自动指数退避重连（最多 10 次），失败退化为原有的
    整段 `logcat -d` 扫描，不影响 monkey 主流程
  - 新增 `tests/test_crash_monitor.py`（11 项解析/时间窗/监控单测）、
    `tests/test_monkey_incidents.py`（11 项现场固化与报告增强）、
    `tests/test_monkey_export_e2e.py`（2 项完整导出流程演练）
- **命令行模式 `python -m app.cli`（阶段一）**：无需 GUI，无人值守执行
  ADB 指令、Monkey 稳定性测试与 UDS 诊断，便于接入流水线与批量回归。
  - `adb devices|shell|push|pull`：同步输出，支持 `--device` 指定序列号、
    `--timeout` 控制超时；退出码沿用 shell 语义。
  - `monkey packages|run`：支持按包名列表或 `all`（全部第三方应用）启动，
    以 `--duration`（分钟）/`--events`（次数）二选一定义结束条件，等待
    Monkey 结果**导出完成后**才返回，并打印导出目录。
  - `diag list|run`：从 Excel 导入诊断用例，可 `--dry-run` 只校验不连串口；
    `run` 结果写 UTF-8-BOM CSV（Excel 直接可读），存在失败用例时退出码为 1。
  - **新增 `cli.bat` 启动包装**：Windows 上 `python` 常不在 PATH，且项目
    路径含中文与空格，直接敲 `python -m app.cli` 会失败或中文乱码。bat 内
    固定解释器路径、`cd /d "%~dp0"` 与 `chcp 65001`，并透传退出码。文件内
    必须用 ASCII 注释——cmd 在 `chcp` 生效前按 ANSI 解析批处理，中文注释会
    被当作命令执行并报错（实测）。
  - 架构约束：CLI 只依赖 `app/core`，绝不导入 `app.presentation`；用
    `QCoreApplication` 提供事件循环以复用现有 Signal，无需窗口系统。
    配套 `tests/test_cli.py` 32 项测试，其中一条专门校验这条依赖边界。
  - 实测修掉两个隐性坑：无事件循环时工作线程 emit 的信号会被直接丢弃；
    信号在 `loop.exec()` 之前同步发出会导致等待永久阻塞（用状态标志兜底）。

### 工程化

- **新增本地质量门禁 `scripts/ci.py`**：一条命令完成 ruff 静态检查、
  二进制供应商清单校验、pytest 全量测试，任一步失败即停止并返回非 0
  退出码。支持 `--fast`（跳过压缩包生成、投屏集成等耗时用例）、
  `--lint-only`、`--check-binaries` 三种模式。此前 800+ 项测试与 ruff
  全靠人工记得执行，「改了有没有跑坏」只能靠记忆维持。
- **新增 GitHub Actions CI**（`.github/workflows/ci.yml`）：push/PR 时
  在 windows-latest 上跑 ruff + 清单校验 + pytest，失败时上传日志与崩溃
  栈。与本地门禁执行同一套检查，避免「本地过、CI 挂」的双轨。
- **新增二进制供应商清单 `vendor-manifest.json`**：登记 adb、scrcpy、
  FFmpeg DLL、libmpv、zlgcan、scrcpy-server jar 等 16 个第三方二进制的
  版本、来源、获取日期与 SHA256，每条附 `update_hint`。这些文件不经 pip
  管理，此前车机 Android 升级后无法快速判断「连不上设备」是否因 adb 版本
  过旧。配套 `tests/test_vendor_manifest.py` 在每次跑测试时校验存在性、
  大小与哈希，并强制清单与 `scrcpy_service.JAR_SHA256` 保持一致。
- **ruff 配置分层**：把 true-positive 类规则（F401 未使用导入、F841 未使用
  变量、B904 异常链断裂、E741 歧义命名等）修到零告警；对确属本项目风格的
  规则（SIM105 清理路径的 try/except/pass、RUF059 解包占位等）在
  `pyproject.toml` 中逐条 ignore 并注明理由，使门禁不再输出 217 条噪音。
  `app/main.py` 与 `main_controller.py` 的 E402 通过 per-file-ignores 豁免
  （启动顺序 / 延迟导入是刻意设计）。

### 修复

- **异常链断裂**：11 处 `except` 块内 `raise` 未带 `from`，导致包装后的
  异常丢失原始堆栈（影响 adb 命令构建、scrcpy server 启动与视频流读取、
  TOSUN DLL 加载、zlgcan 导入、诊断文件读取、7z 依赖缺失）。现分别用
  `from e` 保留因果链或 `from None` 明确切断（视频流断流属预期路径）。
- 清理未使用导入（`diagnostics.py` 的 shutil、`config_service.py` 的 sys）
  与未使用局部变量（`conftest.py`、`test_execution_service.py`）。
- `logcat_parser.py` 中歧义变量名 `l` 改为 `ln`。

### 变更

- **运行时从 Python 3.9 切换到 3.13**：`requires-python` 改为 `>=3.13`。
  原因：周立功 `zlgcan 0.3.0` 的 win_amd64 wheel 只有 cp310~cp314，
  真正的实现是 Rust 扩展 `zlgcan_driver.cpXXX-win_amd64.pyd`，文件名里的
  cp 标签是 CPython ABI 硬约束，无法改名绕过。3.9 上 `import zlgcan`
  必然 `ModuleNotFoundError`，ZLG CAN 诊断不可用。
  切换后实测：ZLG 型号表 6 款全部加载，`ZCAN_OpenDevice` 可真正调用
  （无硬件时返回 0 并提示未检测到 VID_3068 设备），TOSUN/串口/投屏/
  Monkey/截图/诊断等其余功能 570 项测试全部通过。
- `av` 约束保持 `>=14.0,<16`（3.13 环境用 15.1.0）。3.13 上游已发布
  av 18.x/19.x，但项目只用到 `Packet`/`CodecContext`/`VideoFrame`/
  `error.*` 等稳定接口，锁上限可避免上游破坏性变更。

### 修复

- **TOSUN 驱动异常回填帧数时静默丢帧**：SDK 回填 `c_int32` 负数时
  `range(负数)` 为空，所有 CAN/CANFD 帧被静默丢弃，表现为「CAN 一直
  无数据」却查不出原因。新增 `_clamp_count` 把帧数夹到 `[0, capacity]`，
  异常值留限流告警（最多 5 条），便于识别驱动结构体版本不匹配。
- **投屏启动时 UI 冻结十几秒**：`ScrcpyService.start()` 在持
  `_start_lock` 时调用 `resolve_adb_path()`，而该函数首次会启动子进程
  试跑 adb（最坏 8s x 2）。期间 UI 完全无响应，且用户点「停止」的
  `stop()` 也要拿同一把非重入锁，停止按钮彻底失效。现将 ADB 探测移到
  锁外，并合并两次重复调用为一次。
- **截图失败反复累积 .raw 临时文件**：`_try_screencap_raw()` 把本地中转
  文件 `os.remove()` 写在成功路径末尾，而 pull 失败、`_raw_to_png` 抛
  异常等分支都是直接 `return False`，跳过了删除。反复截图失败会持续在
  目标目录堆积未清理的半截 `.raw` 文件。改为 `finally` 块统一清理。

## [1.0.0] - 2026-11-25

首个带完整变更记录的版本。以下按类别列出本版修复与改进。

### 修复

- **串口显示假汉字**（P0）：`auto` 编码下 UTF-8 多字节字符被 TCP/串口
  包边界截断时，失败回退 GBK 会把半个 UTF-8 序列误读成合法 GBK 汉字
  （如「温」的 `E6 B8` 被读成「娓」），且错误级联影响后续整行。
  现在识别「截断型失败」，保留半字符等下一包拼接，不再误判编码；
  GBK 正常整句不受影响。
- **串口 stopbits 配置静默丢失**：保存值 `1.0`（float）经 `str()` 变
  `"1.0"`，而下拉项文本是 `"1"`；`QComboBox.setCurrentText` 无匹配时
  静默不选中，用户看到的选项与实际生效值不一致。新增
  `SerialConfigDialog._select_text` 做 findText 两次校验 + 回退。
- **monkey 测试误启动**：`MonkeyPanel` 点「开始」立即下发事件，误触会
  在车机上产生大量随机操作。现在先弹二次确认（含应用数/事件数/总时长），
  取消则不启动。
- **诊断面板信号重复连接**：`DiagPanel._connect_signals` 中 10 处信号
  连接加 `Qt.UniqueConnection`，防止重复进入 `_connect_signals` 时
  同一槽被触发多次。

### 改进

- **图标缓存线程安全**：`IconLibrary._make` 改为双检锁，避免 GUI 线程
  与后台线程同时首次生成同一图标时重复绘制或读到半成品 QPixmap。
- **样式常量去重**：`style_factory` 中重复定义的两组尺寸/字体常量合并为
  单区块，避免后续只改一处导致界面尺寸不一致。
- **`ScrcpyService._video_worker` 清理逻辑收敛**：会话终止的四条路径
  （PyAV 缺失 / 解码器致命错误 / 无重连上下文 / 重连耗尽）此前各自内联
  同一段「作废代次 + 释放资源 + error + stopped」逻辑，容易漏发
  `stopped` 使 UI 卡在「运行中」。统一抽取为 `_terminate_session`。

### 测试

- 新增串口 UTF-8 分块解码测试（逐字节、2 字节包、分段、含空包等 10 种
  真实分块场景），回归覆盖假汉字问题。
- 新增 `test_serial_config_dialog.py`：下拉项容错与弹窗往返。
- 新增 `test_shortcut_edit_dialog.py`：快捷指令编辑弹窗往返与非法输入拦截。
- 新增 `test_version_consistency.py`：强制 `app/__init__.py` 与
  `pyproject.toml` 版本号一致，并要求 CHANGELOG 记录当前版本。
- 修正 3 处随实现演进而失效的旧断言：`shutdown` 幂等化、`bus_frame`
  改为按批 emit、切换厂商必须重扫。
- 新增 `hardware` marker：需要真实设备的测试默认跳过，设
  `SUPERADB_HW_TESTS=1` 启用；配合 `--strict-markers` 防拼写错误。

### 工程化

- 新增 `.gitignore`：忽略构建产物、字节码缓存、运行时日志与临时验证文件。
- `requirements.txt` 改为从 `pyproject.toml` 派生，消除两套依赖声明不一致。
- `run.bat` 去掉硬编码解释器路径，改用 `%~dp0` 与 `SUPERADB_PYTHON`
  环境变量，换机器无需改脚本。
- 引入 `ruff` 静态检查配置（`pyproject.toml`），并清理既有告警。

### 移除

- 清理旧构建产物 `dist_old` / `build_old` / `dist_verify` / `build_verify`
  （共约 743 MB）。

## 说明

- 依赖版本均在 `pyproject.toml` 声明；`requirements.txt` 仅供不支持
  PEP 621 的旧工具使用，内容由其派生。
- 需要真实硬件的测试请设 `SUPERADB_HW_TESTS=1` 后运行。