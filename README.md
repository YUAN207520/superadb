# 超级ADB

车机测试工具箱桌面应用。基于 Python + PySide6，面向 Android 车机的 ADB 调试、Monkey 稳定性测试、串口终端、UDS 诊断与屏幕投屏。

[功能](#功能) · [环境要求](#环境要求) · [安装](#安装) · [运行](#运行) · [CLI](#命令行模式cli) · [协议](#开源协议)

[**⬇ 下载最新版本**](https://github.com/YUAN207520/superadb/releases/latest) ·
发布包为免安装绿色版，解压即用（无需 Python 环境）。

> 主要目标平台 Windows 10 / 11。串口、注册表自启、系统托盘等能力依赖 Windows 原生接口。

## 功能

| 模块 | 说明 |
|------|------|
| ADB 面板 | 指令执行、快捷键分组、输出控制台 |
| 截图 / 录屏 | 多屏选择截图（自动复制到剪贴板）、限时录屏并拉取到本地 |
| Monkey 测试 | 按应用/模块下发随机事件；支持经典盲发与界面感知（uiautomator2）两种模式，实时捕获崩溃现场（操作序列 + 前后时间窗日志 + 截图 + 复现命令），自动抓取崩溃日志与 tombstone |
| 内存写入 | ADB 分区写入、磁盘填充、压缩包生成 |
| 串口面板 | 串口终端、HEX 模式、快捷指令、日志落盘 |
| 诊断测试 | UDS 诊断用例树、Excel 导入导出、周期保活 |
| 投屏 | scrcpy 协议直连，libmpv 硬解优先、PyAV 软解回退 |

## 环境要求

- Windows 10/11（主要目标平台；串口、注册表自启、托盘依赖 Windows）
- Python 3.13+（周立功 zlgcan 0.3.0 的 Rust 扩展 zlgcan_driver 只有
  cp310+ 的 wheel，其 cp 标签是 CPython ABI 硬约束，3.9/3.10 无法加载）
- Android 设备已开启 USB 调试

## 安装

```bash
pip install -r requirements.txt
# 或安装为包（含开发依赖）
pip install -e ".[dev]"
```

可选硬解投屏支持：安装 `python-mpv` 并将 `libmpv-2.dll` 放入项目根的 `_mpvdev/` 目录。缺失时自动回退 PyAV 软解，不影响使用。

### 可选：周立功（ZLG）CAN 支持

CAN 诊断页支持同星（TOSUN）与周立功（ZLG）两家硬件，在「连接设置」里切换厂商。周立功是可选能力，未配置时程序照常启动，仅该厂商不可选。

> **驱动库不随本仓库分发**。`zlgcan.dll` 等驱动文件版权归周立功所有，
> 本仓库不包含其再分发授权，因此需要你自行从上游获取。

1. 安装 Python 依赖：`pip install -e ".[zlg]"`（或 `pip install zlgcan python-can`）

2. 获取 `library` 驱动目录。PyPI 的 wheel 里**不含**驱动文件，需从
   [rust-can](https://github.com/jesses2025smith/rust-can) 仓库的
   [`zlg-lib`](https://github.com/jesses2025smith/rust-can/tree/zlg-lib) 分支下载：

   ```bash
   git clone --depth 1 --branch zlg-lib https://github.com/jesses2025smith/rust-can.git
   cp -r rust-can/library ./library
   ```

   也可直接从该分支下载 `library/` 目录后解压到项目根，最终布局为：

   ```
   library/
     ├── bitrate.cfg.yaml
     ├── windows/
     │   └── x86_64/
     │       ├── zlgcan.dll
     │       └── kerneldlls/...
     └── linux/            （Windows 上可整目录删除，打包时也会跳过）
   ```

3. 或用环境变量 `SUPERADB_ZLGCAN_LIBRARY` 指向已有的驱动目录，无需放进项目。

4. 校验是否配置成功：`python scripts/ci.py --check-binaries`，
   已放置时该条目会显示哈希匹配，未放置时提示「跳过可选文件」。

支持的型号：USBCANFD-100U / 200U / 400U / 800U / MINI，以及经典 CAN 的 USBCAN-2E-U。型号在弹窗的「设备」下拉里选择，通道数由型号自动决定（无需探测）。

打包时若项目根存在 `library/` 目录，会自动一并打进去；不存在则跳过。

> **发布版不含周立功支持**。Releases 页的发行包以
> `SUPERADB_WITHOUT_ZLG=1` 构建（见「打包」），厂商下拉只有同星 TOSUN。
> 需要 ZLG 请按上一节自行获取驱动并从源码运行，或按「打包」章节
> 不带该开关自行构建。

## 运行

```bash
python main.py
```

## 打包

产物用 PyInstaller 构建，打包内容集中在 `build_common.py`（唯一事实来源），
两个 spec 只是薄壳：

```bash
# 单目录版（启动快，便于排障/换 adb）
python -m PyInstaller superadb_onedir.spec --noconfirm

# 单文件版（单 exe 分发，启动稍慢）
python -m PyInstaller superadb_onefile.spec --noconfirm
```

**构建无周立功支持的发行包**（本项目对外发布采用的方式）：

```bash
set SUPERADB_WITHOUT_ZLG=1
python -m PyInstaller superadb_onedir.spec --noconfirm
```

该开关做三件事：不收集 `library/`、把 `zlgcan`/`zlgcan_driver`/`can`
从 hiddenimports 移除并加入 excludes、在产物内写入 `_no_zlg` 标记。
运行期检测到标记就不注册 ZLG 厂商，CAN 配置弹窗的厂商下拉只剩
「同星 TOSUN」。

带硬解投屏（体积增加约 120MB）：

```bash
set SUPERADB_BUNDLE_MPV=1
python -m PyInstaller superadb_onedir.spec --noconfirm
```

## 测试

```bash
pytest                                      # 全量
pytest tests/test_adb_executor.py           # 单个文件
pytest --deselect tests/test_memory_write_service.py  # 跳过耗时较长的压缩包生成测试
```

测试通过 `QT_QPA_PLATFORM=offscreen` 运行，无需显示环境。

## 命令行模式（CLI）

除 GUI 外，也可用命令行无人值守执行 ADB 指令、Monkey 测试与 UDS 诊断，
适合流水线、批量回归与远程运维场景。

### 推荐入口：`cli.bat`

Windows 上 `python` 常常不在 PATH，且本项目路径可能含中文与空格，直接敲
`python` 容易遇到「不是内部或外部命令」或中文乱码。项目根
提供的 `cli.bat` 已封装好工作目录与 UTF-8 代码页，解释器按
`SUPERADB_PYTHON` → `PATH` 里的 `python` 的顺序解析：

```bat
cli.bat adb devices
```

若 Python 不在 PATH，先设置环境变量即可，无需改脚本：

```bat
set SUPERADB_PYTHON=C:\Python313\python.exe
cli.bat adb devices
```

> 注意：`cli.bat` 内**不要写中文注释**——cmd 在 `chcp` 生效前就按 ANSI
> 解析批处理文件，中文注释会被当作命令执行并报错。

### 子命令

```bat
REM ADB：查询设备 / 执行指令 / 传文件
cli.bat adb devices
cli.bat adb shell "pm list packages" --device ABC123
cli.bat adb push local.apk /sdcard/ --timeout 300
cli.bat adb pull /sdcard/log.txt ./

REM Monkey 稳定性测试（等待导出完成后返回）
cli.bat monkey packages
cli.bat monkey run --packages com.x,com.y --duration 480 --out ./reports
cli.bat monkey run --packages all --events 20000

REM UDS 诊断（串口链路）
cli.bat diag list --cases cases.xlsx
cli.bat diag run --cases cases.xlsx --port COM3 --out result.csv
cli.bat diag run --cases cases.xlsx --dry-run   # 不连串口，只校验用例
```

退出码约定：`0` 成功、`1` 任务执行失败（如诊断用例未全通过）、
`2` 参数错误或环境问题（设备不在线、串口打开失败等）。多设备时必须用
`--device` 指定序列号；`--verbose` 可把 INFO 级日志打到 stderr。

CLI 只依赖 `app/core`，不导入任何 `app.presentation` 代码——GUI 与 CLI
复用同一套服务层，行为一致（有测试强制校验这条边界）。

## Monkey 崩溃现场取证

Monkey 运行期间并行订阅 `logcat -v threadtime` 的 main/system/crash 三个
buffer，一旦识别到 Java 崩溃 / ANR / Native 崩溃，立刻把「开发分析所需
的最小证据集」固化下来，而不是事后只扫出一句「这个包崩过」。

**一次测试只产出一个 zip**，直接作为附件提交即可：

```
monkey_report_20261202_214024_ab12cd34.zip
├── BUG_REPORT.md            可直接粘贴的缺陷正文（标题/环境/步骤/结果/附件）
├── monkey_report_..._.xlsx  崩溃汇总表（含「操作序列」sheet）
├── monkey_report_..._full_log.txt       完整原始 logcat
├── monkey_report_..._run_log.txt        monkey 运行日志
├── monkey_report_..._device_info.json   设备与应用环境原始数据
├── monkey_report_..._watchdog.json      设备端补录时间线（如存在）
└── monkey_report_..._incidents/         每个崩溃一个子目录
    └── crash_001_Java 崩溃_345123/
        ├── scene.txt          崩溃类型/时刻/PID/包名/复现命令
        ├── window.log         崩溃前后各 N 秒的全量日志（含完整堆栈）
        ├── operations.txt     崩溃前的 monkey 操作序列（触摸/按键坐标）
        ├── screenshot.png     崩溃瞬间屏幕（详见下方）
        ├── anr_traces.txt     ANR 时设备端 /data/anr/ 抓取
        └── dropbox.txt        dumpsys dropbox 崩溃留痕（尾部 20KB）
```

有崩溃时还会附带 `*_bugreport.txt`（系统完整状态快照，分析 ANR 和资源
问题的关键证据，通常 20–100MB，占包体绝大部分）。

**崩溃瞬间截图**：截图发生在识别到崩溃日志的那一刻，而不是等这个包
跑完。崩溃后系统会很快清理进程并回到桌面，包结束时再截往往只剩桌面。
若瞬间抓取失败会自动回退到包结束补抓。

配套的报告 Excel 会多出三列「崩溃时刻 / 现场目录 / 复现命令」，以及
第二个 sheet「操作序列」（含相对崩溃点的秒级偏移）。

导出实现上，所有产物先写入隐藏临时目录 `.<报告名>_tmp/`，压缩成功后
删除临时目录只留 zip；若打包失败则保留临时目录并回退到原文件路径，避免
白跑一趟。

可调参数：设置页「崩溃日志窗口」（配置键 `monkey_capture_window`，
默认 30 秒，范围 5–300）。窗口越大内存占用越高（缓冲默认保留 2 万行
日志）；车机高负载下 30 秒约 2–5k 行，默认值足够。

监控采用流式 logcat，断流（设备重启/adb 抖动）自动指数退避重连，
最多 10 次，不影响 monkey 主流程；重连耗尽后退化为原有的整段扫描。

已知限制：复现命令里的 `-s` 只有在显式设置了 seed 时才可复现；
monkey 的随机 seed 默认不写回报告。

## 设备端 watchdog（断连/重启盲区补录）

USB 断开会连带杀掉 `adb shell` 会话，monkey 进程随之终止——这段时间
PC 端完全看不见设备发生了什么。为此在车机里常驻一个极小的监控程序
（即 `vendor/monkey-overlay.apk` 的 2.0 版，复用悬浮窗的安装/授权链路）。

**设备端做什么**（每 3 秒一次）：

- 扫描 `/proc/<pid>/cmdline` 探活 `monkey` 进程
- 检查 PC 是否还在写状态文件，3 个周期无更新即判定断连
- 读 `/proc/sys/kernel/random/boot_id` 判断是否发生过重启
- 全部写入 `Android/data/com.superadb.monkeyoverlay/files/watchdog.json`
  （shell 用户可读，不需要 root）

**车机重启后**：`BootReceiver` 收到 `BOOT_COMPLETED`，若上次仍标记
`running=true` 就自动拉起悬浮层。正常停止时 PC 会先写 `running=false`，
所以不会误自愈。

**PC 端做什么**：在「设备重连」「测试结束」「导出前」三个时机
`adb shell cat` 拉取存档，导出为 `<报告名>_watchdog.json` 和可读的
`.txt`，并在运行日志里提示设备端事件（`device_reboot` /
`svc_interrupted` / `pc_lost`）。

**限制**：Android 10+ 部分 ROM 限制跨 uid 读 `/proc`，此时探活降级为
「不支持」而非报错；智能模式跑的是 uiautomator2 进程，无法与系统其它
`app_process` 区分，故该模式下不探活。断连期间 monkey 本身也会被杀，
所以这里补的是「断连发生在何时、设备是否重启过」的时间线，而不是
断连期间的崩溃明细。

**运行影响与清理**：

- 对被测应用零干扰：悬浮窗 `FLAG_NOT_TOUCHABLE`，不拦截触摸；只申请
  悬浮窗/前台服务/通知/开机自启权限，**无 INTERNET、无 WAKE_LOCK、
  无 READ_LOGS**，不联网、不阻止休眠、不读日志
- 有持续开销：每 3s 扫描一次 `/proc` 并写一个数百字节的 JSON
- 测试结束会自动 `pm uninstall` 移除 APK（报告落盘之后才卸载，保证
  watchdog 数据不丢）。恢复出厂设置同样会清除——APK 装在 `/data` 分区
- 若需临时手工卸载：`adb uninstall com.superadb.monkeyoverlay`

## 智能 Monkey（界面感知模式）

除了 AOSP 的经典盲发 monkey，面板上「事件模式」还可选**界面感知（智能）**。

**原理**：设备端运行 `u2.jar`（uiautomator2 server，用 `app_process` 启动，
**无需安装 APK、无需 root**），PC 端通过 adb 与之通信，读取完整 UI 树后
选择真实存在的可点击控件下发事件，而不是往屏幕上乱点。

**和盲发的差别**：

| | 经典盲发 | 界面感知 |
|---|---|---|
| 知道界面有什么 | 否 | 是（UI 树） |
| 事件落点 | 随机坐标，大量空点 | 优先真实按钮/列表项 |
| 卡在二级页面 | 无法感知 | 5% 概率按返回键脱困 |
| 覆盖率引导 | 无 | 有（记录界面指纹，新界面优先） |
| 轨迹记录 | 只有 seed | 每步操作 + 界面指纹 |

**三种策略同时生效**（都是可调权重，非常量）：

- **界面感知点击**：`text` / `content-desc` 非空的控件权重 ×4，
  列表项类名（`item`/`list`/`recycler`/`grid`）额外加权
- **覆盖率引导**：`CoverageTracker` 记录界面指纹（类名+资源 id+文本，
  不含坐标——滚动重排后仍判定为同一界面），首次进入的界面给更高权重，
  并输出 `// SmartMonkey: 进入新界面 xxx` 到运行日志
- **保留随机性**：固定 8% 纯随机坐标点击 + 5% 返回键 + 10% 长按、
  15% 滑动，避免退化成固定脚本而丢失时序类问题

**自动回退**：智能模式依赖 `pip install -e ".[smart]"`（uiautomator2）。
未安装、或车机 ROM 禁用 Accessibility、或 jar 推送失败时，
自动回退到经典盲发并在运行日志里打一行可见告警，测试不中断。

**日志兼容**：驱动输出与 AOSP monkey 完全一致的
`// Monkey: Sending Touch ...` 格式，因此操作序列、崩溃现场取证、
报告导出等链路对两种模式完全通用，不需要分别处理。

## 质量门禁

提交前跑一条命令即可完成「静态检查 + 二进制清单校验 + 测试」：

```bash
python scripts/ci.py              # 全量（当前约 3 分钟）
python scripts/ci.py --fast       # 跳过压缩包生成/投屏集成等耗时用例
python scripts/ci.py --lint-only  # 只跑 ruff
python scripts/ci.py --check-binaries  # 只校验二进制清单
```

任一步骤失败即停止（fail-fast），退出码非 0，可直接串进 git hook 或
其他自动化脚本。`.github/workflows/ci.yml` 在推送/PR 时跑同一套检查。

### 二进制供应商清单

`vendor-manifest.json` 记录所有随程序分发的第三方二进制（adb、scrcpy、
libmpv、FFmpeg DLL、zlgcan、scrcpy-server jar 等）的版本、来源、
获取日期与 SHA256。

**为什么需要**：这些文件都不由 pip 管理。最常见的事故是车机 Android
版本升级后旧版 `adb.exe` 无法连接，而现场只能看到「连不上设备」，无从
判断是驱动、线材还是 adb 版本问题。对照清单里的 `update_hint` 可立刻
定位。

**替换二进制后**：

1. 重新计算哈希：`certutil -hashfile <文件> SHA256`（或 Python `hashlib`）
2. 更新清单对应的 `sha256` / `size` / `version` / `obtained_at`
3. 若替换的是 scrcpy-server jar，**还必须**同步
   `app/core/services/scrcpy_service.py` 的 `JAR_SHA256`
   （运行时 fail-closed 校验，不一致会拒绝启动）
4. 跑 `python scripts/ci.py --check-binaries` 确认

清单里 `required: false` 的条目（`_mpvdev/libmpv-2.dll`、`library/` 下的
ZLG 驱动）属于可选能力，本机缺失时校验只跳过不报错。这两项都**不入库**，
需自行获取，获取方式见上文对应章节。

## 目录结构

```
app/
  main.py                  应用入口（日志、异常钩子、生命周期）
  cli/                     命令行模式（adb / monkey / diag 子命令）
cli.bat                    CLI 启动包装（解释器路径 / UTF-8 代码页）
  core/
    models/                数据模型（快捷键、命令分组、诊断用例）
    services/              业务服务（ADB、执行引擎、Monkey、串口、投屏、诊断等）
  infrastructure/
    system/                系统适配（subprocess 封装、注册表自启、窗口置顶、托盘）
  presentation/
    controllers/           主控制器（服务与视图的协调层）
    views/                 各功能面板与对话框
    widgets/               复用控件（样式工厂、图标库、终端、下拉框）
tests/                     pytest 测试
scripts/                   开发/质量门禁脚本（ci.py）
scripts/ci.py              本地质量门禁：ruff + 二进制清单 + pytest
vendor-manifest.json       第三方二进制版本与 SHA256 清单
vendor/                    scrcpy-server jar（运行时 push 到设备）
_mpvdev/                   libmpv 运行时 DLL（本地放置，不入库）
```

## 说明

- `dist/`、`build/` 为 PyInstaller 打包产物，不入库。
- `vendor/*.jar` 启动时会做 sha256 校验，替换 jar 需同步更新 `scrcpy_service.JAR_SHA256`。
- `library/`（周立功 CAN 驱动）不入库，需自行从上游获取，见「可选：周立功（ZLG）CAN 支持」。

## 开源协议

本项目代码采用 [MIT License](LICENSE) 发布。

仓库内 `adb.exe`、`scrcpy.exe`、`vendor/` 下的 scrcpy-server 等第三方二进制
分别归属各自版权方，分发与使用受其原始许可约束，详见 `vendor-manifest.json`。

周立功 CAN 驱动（`zlgcan.dll` 及 `library/` 目录）**不在本仓库内**，版权归
广州周立功单片机科技有限公司所有，需由使用者自行获取，本项目不提供再分发。
