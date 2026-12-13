"""跨服务共享的常量

只收录「多个模块使用且语义完全相同」或「单模块内多处重复同一语义」的值。
局部超时（如某条 shell 命令的特殊容忍度、线程 join / 信号量 / 进程 wait
的等待上限）留在调用点——前者的取值理由只在那一处成立，后者压根不是
adb 命令超时，集中它们只会让语义更难读。
"""

# ---------------- ADB 超时（秒） ----------------

# 设备可达性探测：adb devices 类查询，超时短，失败即判定断连
DEVICE_PROBE_TIMEOUT = 3

# 轻量 shell 命令：pkill / rm / logcat -c / input tap 等瞬时操作
QUICK_SHELL_TIMEOUT = 3

# 常规 shell 查询：df -k / mkdir / echo ok 等预期秒级返回的操作
SHELL_QUERY_TIMEOUT = 10

# 重查询/毁灭性清理：rm -rf 大目录、dumpsys 遍历等可能耗时数十秒
HEAVY_SHELL_TIMEOUT = 30

# 大文件传输：push / dd 写入镜像，耗时随体积线性增长，
# 仅作"卡死"判定的上限，正常完成远早于此
TRANSFER_TIMEOUT = 600

# adb 子进程终止：terminate 后等待退出的上限
PROC_TERMINATE_TIMEOUT = 3
PROC_KILL_TIMEOUT = 2

# ---------------- 投屏 ----------------

# 默认投屏码率（bps）。32000000 = 32Mbps
DEFAULT_MIRROR_BITRATE = 32000000

# 投屏默认帧率上限
DEFAULT_MIRROR_MAX_FPS = 30

# 视频流心跳超时：车辆静止画面合法地长时间 0 帧，超过此值无任何字节
# 才判定 adb forward 隧道死亡（无 FIN 时 TCP 不通知）
VIDEO_STREAM_HEARTBEAT_TIMEOUT = 30

# 单帧包长上限：超过即判定流错位（正常帧远小于此值）
MAX_PACKET_BYTES = 8 * 1024 * 1024
