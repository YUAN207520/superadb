package com.superadb.monkeyoverlay;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Intent;
import android.graphics.Color;
import android.graphics.PixelFormat;
import android.graphics.Typeface;
import android.os.Build;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.IBinder;
import android.os.Looper;
import android.os.SystemClock;
import android.provider.Settings;
import android.util.Log;
import android.view.Gravity;
import android.view.WindowManager;
import android.widget.LinearLayout;
import android.widget.TextView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileOutputStream;
import java.io.FileReader;

/**
 * 不可点击的 Monkey 实时统计悬浮层 + 设备端 watchdog。
 *
 * 显示层：
 * - FLAG_NOT_TOUCHABLE | FLAG_NOT_FOCUSABLE：不拦截触摸，不影响 monkey 事件注入
 * - TYPE_APPLICATION_OVERLAY：普通应用悬浮窗，需要 SYSTEM_ALERT_WINDOW
 * - 前台服务：长时间压测下避免被系统回收
 * - 数据来源：PC 端 adb push 的 /data/local/tmp/monkey_overlay_state.json（800ms 轮询）
 *
 * watchdog 层：
 * - 每 WATCHDOG_MS 采样：monkey 进程存活（扫描 /proc）、PC 是否仍在写状态
 * - 结果写到 getExternalFilesDir(null)/watchdog.json。USB 断开期间 adb 不可用，
 *   但本进程仍存活并持续记录；PC 重连后用 adb shell cat 拉取，补齐断连盲区
 * - 服务启动时对比上次记录：boot_id 变化 → 设备重启；上次 running 但本次是新
 *   实例 → 服务中断。两者都记入 events
 * - BOOT_COMPLETED 后若上次标记 running=true，由 BootReceiver 拉起本服务自愈
 */
public class OverlayService extends Service {

    private static final String TAG = "MonkeyOverlay";
    // 与 PC 端 monkey_overlay.py 保持一致，改一处必须同步改另一处
    static final String STATE_PATH = "/data/local/tmp/monkey_overlay_state.json";
    static final String WATCHDOG_NAME = "watchdog.json";
    private static final String CHANNEL_ID = "monkey_overlay";
    private static final int NOTIFY_ID = 1001;
    private static final long POLL_MS = 800;
    private static final long WATCHDOG_MS = 3000;
    private static final int MAX_EVENTS = 50;

    private WindowManager wm;
    private TextView statsView;
    private Handler handler;
    // watchdog 独立线程：每 3s 全量扫描 /proc（数百次文件读）+ 写 JSON，
    // 放在主线程会与 UI 事件竞争，车机进程多时有卡顿/ANR 风险
    private HandlerThread watchdogThread;
    private Handler watchdogHandler;
    private Runnable poller;
    private Runnable watchdog;
    private boolean attached = false;
    private boolean polling = false;
    // 探活结果缓存：watchdog 每 3s 扫描一次 /proc，显示层复用避免每
    // 800ms 重复扫描（车机 /proc 条目多，频繁扫描无谓耗电）
    private volatile int cachedMonkeyPids = 0;

    // watchdog 累计状态（仅在状态文件变化时重置计数）
    private String runId = "";
    private String mode = "";
    private volatile boolean stateRunning = false;
    private long lastStateReadElapsed = -1;
    // 状态文件的修改时间。PC 断连后文件仍留在磁盘且可正常解析，
    // 只凭「能否读到」无法判断连接状态，必须看内容是否还在被改写
    private long lastStateFileMtime = -1;
    // mtime 最后一次变化时的挂钟时刻。不能用 elapsedRealtime 与文件
    // mtime 直接比较（两者基准不同），也不能记录「读取成功」的时刻
    private long lastStateChangeWallMs = -1;
    private int samples = 0;
    private int aliveSamples = 0;
    private String lastAliveAt = "";
    private volatile boolean probeUnsupported = false;
    private int restarts = 0;
    // 计数器只由 watchdog 线程写。主线程发现新 run 时置此标志，
    // 由 watchdog 线程在下一轮采样开始清零，避免两个线程同时改 samples
    private volatile boolean resetCounters = false;
    // writeWatchdog 同时被 watchdog 线程（周期采样）和主线程
    // （applyState 收到 running=false 时立即落盘）调用，必须串行化
    private final Object writeLock = new Object();
    private final String bootId = readBootId();
    // 本轮事件（pc_lost / pc_stop 等），run_id 变化时清空
    private final JSONArray events = new JSONArray();
    // 启动期事件（device_reboot / svc_interrupted）：代表上次会话的结尾，
    // 必须跨 run 保留，否则第一条状态推送就会把重启证据擦掉
    private final JSONArray bootEvents = new JSONArray();

    @Override
    public void onCreate() {
        super.onCreate();
        handler = new Handler(Looper.getMainLooper());
        wm = (WindowManager) getSystemService(WINDOW_SERVICE);
        detectGap();
        startForegroundSafe();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (!Settings.canDrawOverlays(this)) {
            Log.w(TAG, "缺少悬浮窗权限，无法显示 overlay");
            stopSelf();
            return START_NOT_STICKY;
        }
        if (!attached) {
            showOverlay();
        }
        startPolling();
        startWatchdog();
        pushEvent("svc_start");
        return START_STICKY;
    }

    @Override
    public void onDestroy() {
        if (handler != null && poller != null) {
            handler.removeCallbacks(poller);
        }
        if (watchdogThread != null) {
            watchdogThread.quitSafely();
            watchdogThread = null;
            watchdogHandler = null;
            watchdog = null;
        }
        if (attached && wm != null && statsView != null) {
            try {
                wm.removeView(statsView);
            } catch (Exception e) {
                Log.w(TAG, "移除悬浮窗失败: " + e);
            }
            attached = false;
        }
        super.onDestroy();
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    // ------------------------------------------------------------------ 悬浮窗

    private void showOverlay() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.argb(0xB0, 0x10, 0x10, 0x10));
        int pad = dp(10);
        root.setPadding(pad, dp(6), pad, dp(6));

        TextView title = new TextView(this);
        title.setText("MONKEY");
        title.setTextColor(Color.parseColor("#4CAF50"));
        title.setTextSize(11f);
        title.setTypeface(Typeface.DEFAULT_BOLD);
        root.addView(title);

        TextView body = new TextView(this);
        body.setText("等待数据...");
        body.setTextColor(Color.WHITE);
        body.setTextSize(11f);
        body.setTypeface(Typeface.MONOSPACE);
        root.addView(body);
        statsView = body;

        int type = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? WindowManager.LayoutParams.TYPE_APPLICATION_OVERLAY
                : WindowManager.LayoutParams.TYPE_SYSTEM_ALERT;

        WindowManager.LayoutParams params = new WindowManager.LayoutParams(
                WindowManager.LayoutParams.WRAP_CONTENT,
                WindowManager.LayoutParams.WRAP_CONTENT,
                type,
                // 关键：不可触摸、不可聚焦，绝不拦截 monkey 的事件
                WindowManager.LayoutParams.FLAG_NOT_TOUCHABLE
                        | WindowManager.LayoutParams.FLAG_NOT_FOCUSABLE
                        | WindowManager.LayoutParams.FLAG_LAYOUT_NO_LIMITS,
                PixelFormat.TRANSLUCENT);
        params.gravity = Gravity.TOP | Gravity.START;
        params.x = dp(12);
        params.y = dp(60);

        try {
            wm.addView(root, params);
            statsView.setText("就绪");
            attached = true;
        } catch (Exception e) {
            // 某些车机 ROM 会拒绝 overlay，退化为静默不显示（watchdog 照常工作）
            Log.w(TAG, "添加悬浮窗失败: " + e);
            attached = false;
        }
    }

    private int dp(int v) {
        return (int) (v * getResources().getDisplayMetrics().density);
    }

    // ------------------------------------------------------------------ 状态文件

    private void startPolling() {
        if (polling) {
            return;
        }
        polling = true;
        poller = new Runnable() {
            @Override
            public void run() {
                JSONObject st = readStateJson();
                if (st != null) {
                    applyState(st);
                }
                if (attached && statsView != null) {
                    statsView.setText(renderStateText(st));
                }
                handler.postDelayed(this, POLL_MS);
            }
        };
        handler.post(poller);
    }

    /**
     * 解析状态并处理 run 切换（新一轮测试清零计数）
     */
    private void applyState(JSONObject st) {
        String incomingRun = st.optString("run_id", "");
        if (!incomingRun.isEmpty() && !incomingRun.equals(runId)) {
            runId = incomingRun;
            // samples/aliveSamples/lastAliveAt 由 watchdog 线程独占写，
            // 这里只置标志，避免本方法（主线程）与采样线程同时改计数器
            resetCounters = true;
            synchronized (events) {
                while (events.length() > 0) {
                    events.remove(0);
                }
            }
        }
        mode = st.optString("mode", mode);
        boolean wasRunning = stateRunning;
        stateRunning = st.optBoolean("running", false);
        lastStateReadElapsed = SystemClock.elapsedRealtime();
        if (wasRunning && !stateRunning) {
            // 立即落盘：PC 写完 running=false 后很快会 force-stop，
            // 若等下一个 3s 采样周期，重启后 BootReceiver 会读到过期的
            // running=true 而误自愈
            pushEvent("pc_stop");
            writeWatchdog(lastStateReadElapsed, true, 0);
        }
    }

    /** 状态文件是否仍在被对端改写（PC 存活判据） */
    private boolean pcAlive(long nowElapsed, long windowMs) {
        return lastStateChangeWallMs >= 0
                && nowElapsed - lastStateChangeWallMs < windowMs;
    }

    private String renderStateText(JSONObject st) {
        if (st == null) {
            return "等待 PC 写入...\n" + STATE_PATH;
        }
        StringBuilder sb = new StringBuilder();
        sb.append("状态: ").append(stateRunning ? "运行中" : "已停止").append('\n');
        appendLine(sb, "包名", st.optString("pkg", ""));
        appendLine(sb, "模式", st.optString("mode", ""));
        appendLine(sb, "事件数", st.optString("events", ""));
        appendLine(sb, "崩溃", st.optString("crashes", ""));
        appendLine(sb, "界面数", st.optString("screens", ""));
        appendLine(sb, "覆盖率", st.optString("coverage", ""));
        appendLine(sb, "已运行", st.optString("elapsed", ""));
        appendLine(sb, "最近动作", st.optString("last", ""));
        if (stateRunning) {
            if (probeUnsupported) {
                appendLine(sb, "设备端探活", "不支持");
            } else {
                int pids = cachedMonkeyPids;
                appendLine(sb, "设备端探活", pids > 0 ? ("存活(" + pids + ")") : "未发现");
            }
        }
        return sb.toString().trim();
    }

    private void appendLine(StringBuilder sb, String key, String val) {
        if (val == null || val.isEmpty() || "-".equals(val)) {
            return;
        }
        sb.append(key).append(": ").append(val).append('\n');
    }

    private JSONObject readStateJson() {
        File f = new File(STATE_PATH);
        if (!f.exists()) {
            return null;
        }
        // 记录 mtime 而不是「成功读到」的时刻：PC 断连后文件仍在磁盘上
        // 且内容完整可解析，每 800ms 都读成功会让断连检测永远失效。
        // mtime 只能由对端 push 改写，才是真正的「对端还活着」信号
        long mtime = f.lastModified();
        if (mtime > 0 && mtime != lastStateFileMtime) {
            lastStateFileMtime = mtime;
            lastStateChangeWallMs = SystemClock.elapsedRealtime();
        }
        StringBuilder raw = new StringBuilder();
        try (BufferedReader r = new BufferedReader(new FileReader(f))) {
            String line;
            while ((line = r.readLine()) != null) {
                raw.append(line).append('\n');
            }
            return new JSONObject(raw.toString());
        } catch (Exception e) {
            // PC 端写入瞬间可能读到半截内容，下一轮再试
            return null;
        }
    }

    // ------------------------------------------------------------------ watchdog

    private void startWatchdog() {
        if (watchdogThread != null) {
            return;
        }
        // 独立线程：/proc 全量扫描是数百次文件读，主线程执行会卡 UI
        watchdogThread = new HandlerThread("monkey-watchdog");
        watchdogThread.start();
        watchdogHandler = new Handler(watchdogThread.getLooper());
        watchdog = new Runnable() {
            @Override
            public void run() {
                try {
                    sampleOnce();
                } catch (Exception e) {
                    Log.w(TAG, "watchdog 采样异常: " + e);
                }
                Handler h = watchdogHandler;
                if (h != null) {
                    h.postDelayed(this, WATCHDOG_MS);
                }
            }
        };
        watchdogHandler.post(watchdog);
    }

    private void sampleOnce() {
        // overlay 被 ROM 拒绝时 poller 不跑，状态由 watchdog 自己刷新
        if (!attached) {
            JSONObject st = readStateJson();
            if (st != null) {
                applyState(st);
            }
        }
        long now = SystemClock.elapsedRealtime();
        // 新 run 的清零在此执行（本方法只在 watchdog 线程跑），
        // 保证 samples 等计数器单线程写入
        if (resetCounters) {
            resetCounters = false;
            samples = 0;
            aliveSamples = 0;
            lastAliveAt = "";
        }
        samples++;
        // 状态文件 3 个周期没被改写 → PC 侧已断连。
        // 注意判据是 mtime 是否推进，不是「能否读到」（断连后文件仍在）
        boolean pcConnected = pcAlive(now, WATCHDOG_MS * 3);
        int pids = 0;
        if (!probeUnsupported) {
            pids = countMonkeyProcs(mode);
            if (pids < 0) {
                probeUnsupported = true;
                pids = 0;
                pushEvent("probe_unsupported");
            }
        }
        if (pids > 0) {
            aliveSamples++;
            lastAliveAt = fmtSec(now);
        }
        cachedMonkeyPids = pids;
        if (stateRunning && !pcConnected && !hasRecentEvent("pc_lost", 60000)) {
            pushEvent("pc_lost");
        }
        writeWatchdog(now, pcConnected, pids);
    }

    private void writeWatchdog(long now, boolean pcConnected, int monkeyPids) {
        synchronized (writeLock) {
            writeWatchdogLocked(now, pcConnected, monkeyPids);
        }
    }

    private void writeWatchdogLocked(long now, boolean pcConnected, int monkeyPids) {
        try {
            JSONObject o = new JSONObject();
            o.put("schema", 1);
            o.put("run_id", runId);
            o.put("mode", mode);
            o.put("running", stateRunning);
            o.put("pc_connected", pcConnected);
            o.put("monkey_alive", stateRunning && monkeyPids > 0);
            o.put("monkey_pids", monkeyPids);
            o.put("probe_unsupported", probeUnsupported);
            o.put("samples", samples);
            o.put("alive_samples", aliveSamples);
            o.put("last_alive_at", lastAliveAt);
            o.put("boot_id", bootId);
            o.put("uptime_sec", now / 1000);
            o.put("restarts", restarts);
            o.put("device", Build.MODEL);
            o.put("sdk", Build.VERSION.SDK_INT);
            JSONArray allEvents = new JSONArray();
            synchronized (bootEvents) {
                for (int i = 0; i < bootEvents.length(); i++) {
                    allEvents.put(bootEvents.opt(i));
                }
            }
            synchronized (events) {
                for (int i = 0; i < events.length(); i++) {
                    allEvents.put(events.opt(i));
                }
            }
            o.put("events", allEvents);

            File out = watchdogFile();
            if (out == null) {
                return;
            }
            byte[] data = o.toString().getBytes("UTF-8");
            File tmp = new File(out.getParentFile(), WATCHDOG_NAME + ".tmp");
            try (FileOutputStream fos = new FileOutputStream(tmp)) {
                fos.write(data);
            }
            if (!tmp.renameTo(out)) {
                // 个别 ROM 的 FUSE 不支持 rename 覆盖，退化为直接写
                try (FileOutputStream fos = new FileOutputStream(out)) {
                    fos.write(data);
                }
                //noinspection ResultOfMethodCallIgnored
                tmp.delete();
            }
        } catch (Exception e) {
            Log.w(TAG, "写 watchdog 失败: " + e);
        }
    }

    private File watchdogFile() {
        File dir = getExternalFilesDir(null);
        if (dir == null) {
            dir = getFilesDir();
        }
        if (dir == null) {
            return null;
        }
        if (!dir.exists() && !dir.mkdirs()) {
            return null;
        }
        return new File(dir, WATCHDOG_NAME);
    }

    /** 启动时对比上一次 watchdog：boot_id 变化=重启，上次 running 但新实例=服务中断 */
    private void detectGap() {
        File f = watchdogFile();
        if (f == null || !f.exists()) {
            return;
        }
        StringBuilder raw = new StringBuilder();
        try (BufferedReader r = new BufferedReader(new FileReader(f))) {
            String line;
            while ((line = r.readLine()) != null) {
                raw.append(line).append('\n');
            }
            JSONObject old = new JSONObject(raw.toString());
            restarts = old.optInt("restarts", 0);
            String oldBoot = old.optString("boot_id", "");
            if (!oldBoot.isEmpty() && !bootId.isEmpty() && !oldBoot.equals(bootId)) {
                restarts += 1;
                pushBootEvent("device_reboot");
            } else if (old.optBoolean("running", false)) {
                pushBootEvent("svc_interrupted");
            }
        } catch (Exception e) {
            Log.w(TAG, "读取上次 watchdog 失败: " + e);
        }
    }

    private void pushEvent(String name) {
        pushInto(events, name);
    }

    /** 启动期事件：代表上次会话结尾，必须跨 run_id 保留 */
    private void pushBootEvent(String name) {
        pushInto(bootEvents, name);
    }

    private void pushInto(JSONArray target, String name) {
        try {
            JSONObject e = new JSONObject();
            e.put("t_sec", SystemClock.elapsedRealtime() / 1000.0);
            e.put("ev", name);
            synchronized (target) {
                target.put(e);
                while (target.length() > MAX_EVENTS) {
                    target.remove(0);
                }
            }
        } catch (Exception ignored) {
        }
    }

    private boolean hasRecentEvent(String name, long windowMs) {
        double nowSec = SystemClock.elapsedRealtime() / 1000.0;
        synchronized (events) {
            for (int i = events.length() - 1; i >= 0; i--) {
                JSONObject e = events.optJSONObject(i);
                if (e == null || !name.equals(e.optString("ev"))) {
                    continue;
                }
                double t = e.optDouble("t_sec", 0);
                return nowSec - t < windowMs / 1000.0;
            }
        }
        return false;
    }

    private static String fmtSec(long elapsedMs) {
        return String.format("%.1f", elapsedMs / 1000.0);
    }

    private static String readBootId() {
        File f = new File("/proc/sys/kernel/random/boot_id");
        try (BufferedReader r = new BufferedReader(new FileReader(f))) {
            String line = r.readLine();
            return line == null ? "" : line.trim();
        } catch (Exception e) {
            return "";
        }
    }

    /**
     * 统计设备端 monkey 进程数。返回 -1 表示探活不可靠
     * （Android 10+ 可能限制读取其他 uid 的 /proc/<pid>/cmdline）。
     *
     * 智能模式跑的是 uiautomator2（app_process + u2.jar），无法与系统其它
     * app_process 区分，因此该模式下不探活，直接返回 0。
     */
    private int countMonkeyProcs(String currentMode) {
        if ("智能".equals(currentMode) || "smart".equals(currentMode)) {
            return 0;
        }
        // 判定能力而非判定结果：先看能否读到自己以外的任意进程。
        // 用「扫描结果里一个都没读到」推断能力会误报——设备刚启动、
        // 权限恰好全被拒时都会触发，而 monkey 明明在跑却报「不支持」
        if (!canReadForeignCmdline()) {
            return -1;
        }
        File[] entries = new File("/proc").listFiles();
        if (entries == null) {
            return 0;
        }
        int hits = 0;
        for (File p : entries) {
            String name = p.getName();
            if (name.isEmpty() || !Character.isDigit(name.charAt(0))) {
                continue;
            }
            File cmdline = new File(p, "cmdline");
            try (BufferedReader r = new BufferedReader(new FileReader(cmdline))) {
                String line = r.readLine();
                if (line == null) {
                    continue;
                }
                String argv0 = line.split("\u0000")[0];
                String base = argv0.substring(argv0.lastIndexOf('/') + 1);
                if ("monkey".equals(base)
                        || argv0.contains("com.android.commands.monkey")) {
                    hits++;
                }
            } catch (Exception ignored) {
                // 单进程不可读属正常（权限/已退出），继续扫描
            }
        }
        return hits;
    }

    /**
     * 探测能否读取其他 uid 进程的 cmdline。
     * 遍历 /proc 找一个非自身 pid，尝试读 cmdline；至少成功一个即可。
     * 结果缓存：能力一旦确定不会中途改变，避免每 3s 重复探测。
     */
    private Boolean foreignCmdlineReadable = null;

    private boolean canReadForeignCmdline() {
        if (foreignCmdlineReadable != null) {
            return foreignCmdlineReadable;
        }
        int selfPid = android.os.Process.myPid();
        File[] entries = new File("/proc").listFiles();
        if (entries == null) {
            // 连 /proc 都列不出来，先不下结论（返回 true 让上层照常扫描，
            // 结果会是 0 命中，显示「未发现」，比误报「不支持」温和）
            return true;
        }
        for (File p : entries) {
            String name = p.getName();
            if (name.isEmpty() || !Character.isDigit(name.charAt(0))) {
                continue;
            }
            int pid;
            try {
                pid = Integer.parseInt(name);
            } catch (NumberFormatException e) {
                continue;
            }
            if (pid == selfPid) {
                continue;
            }
            File cmdline = new File(p, "cmdline");
            try (BufferedReader r = new BufferedReader(new FileReader(cmdline))) {
                if (r.readLine() != null) {
                    foreignCmdlineReadable = true;
                    return true;
                }
            } catch (Exception ignored) {
                // 该进程不可读，继续找下一个
            }
        }
        foreignCmdlineReadable = false;
        return false;
    }

    // ------------------------------------------------------------------ 前台服务

    private void startForegroundSafe() {
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                NotificationChannel ch = new NotificationChannel(
                        CHANNEL_ID, "Monkey Overlay",
                        NotificationManager.IMPORTANCE_LOW);
                ch.setShowBadge(false);
                NotificationManager nm = getSystemService(NotificationManager.class);
                if (nm != null) {
                    nm.createNotificationChannel(ch);
                }
            }
            Notification.Builder b = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                    ? new Notification.Builder(this, CHANNEL_ID)
                    : new Notification.Builder(this);
            Notification n = b.setContentTitle("Monkey 测试运行中")
                    .setContentText("悬浮统计层已启用")
                    .setSmallIcon(android.R.drawable.ic_menu_info_details)
                    .setOngoing(true)
                    .build();
            startForeground(NOTIFY_ID, n);
        } catch (Exception e) {
            // 无通知权限时仍继续，overlay 本身不依赖前台服务
            Log.w(TAG, "startForeground 失败: " + e);
        }
    }
}