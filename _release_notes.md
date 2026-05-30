## 超级ADB v1.1.0

车机测试工具箱：ADB 调试、Monkey 稳定性测试、串口终端、UDS 诊断、屏幕投屏。

### 下载

- **`SuperADB_v1.1.0_win64.7z`**（89 MiB，解压后约 310 MB）
  免安装绿色版，解压到任意可写目录，双击 `SuperADB.exe` 运行。
  无需安装 Python 或任何运行时。
- `SuperADB_v1.1.0_win64.7z.sha256`：SHA256 校验值

校验后解压：

```powershell
Get-FileHash .\SuperADB_v1.1.0_win64.7z -Algorithm SHA256
```

### 本版重点：发行包不再内置周立功驱动

`zlgcan.dll` 等 ZLG CAN 驱动版权归周立功所有，本项目不具备再分发授权，
因此发行包**只支持同星（TOSUN）CAN 硬件**，CAN 配置弹窗的厂商下拉
只有「同星 TOSUN」。

需要周立功（ZLG）硬件支持，有两种方式：

1. **源码运行**：按
   [README「可选：周立功（ZLG）CAN 支持」](https://github.com/YUAN207520/superadb#可选周立功zlgcan-支持)
   自行从上游获取 `library/` 驱动目录，再从源码启动
2. **自行构建**：按 README「打包」章节，**不带** `SUPERADB_WITHOUT_ZLG=1`
   重新打包（需本机安装 `zlgcan` 并有 `library/`）

### 其他变更

- ADB 截图成功后自动写入系统剪贴板，可直接 Ctrl+V 粘贴
- 首次启动的旧配置迁移改为静默执行，不再弹窗询问
- 修复 CAN 生命周期竞态、Monkey 报告导出、串口终端等多处问题
- 完整变更见 [CHANGELOG](https://github.com/YUAN207520/superadb/blob/master/CHANGELOG.md)

### 环境要求

- Windows 10 / 11（串口、注册表自启、托盘依赖 Windows 原生接口）
- Android 设备已开启 USB 调试
- 随包已内置 adb / scrcpy，无需另装