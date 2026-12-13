package com.superadb.monkeyoverlay;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.os.Build;
import android.provider.Settings;
import android.util.Log;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.File;
import java.io.FileReader;

/**
 * 车机重启后自愈：上次测试仍标记 running=true 时，自动拉起 OverlayService。
 *
 * 目的：无人值守长跑场景下，车机若因底层崩溃重启，PC 侧重连后
 * 悬浮统计层无需人工恢复（PC 端重连时也会再 start 一次，此处是兜底）。
 *
 * 只认 running=true：正常停止后 PC 会写 running=false，重启后不会自启。
 */
public class BootReceiver extends BroadcastReceiver {

    private static final String TAG = "MonkeyOverlay";

    @Override
    public void onReceive(Context context, Intent intent) {
        String action = intent == null ? null : intent.getAction();
        if (!Intent.ACTION_BOOT_COMPLETED.equals(action)
                && !Intent.ACTION_LOCKED_BOOT_COMPLETED.equals(action)) {
            return;
        }
        if (!lastRunActive(context)) {
            return;
        }
        if (!Settings.canDrawOverlays(context)) {
            // 权限被 ROM 收回（部分车机每次重启都重置 appops），放弃自愈
            Log.w(TAG, "重启后缺少悬浮窗权限，跳过自愈");
            return;
        }
        try {
            Intent svc = new Intent(context, OverlayService.class);
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                context.startForegroundService(svc);
            } else {
                context.startService(svc);
            }
            Log.i(TAG, "重启后自动恢复悬浮统计层");
        } catch (Exception e) {
            Log.w(TAG, "重启自愈启动服务失败: " + e);
        }
    }

    private boolean lastRunActive(Context context) {
        File dir = context.getExternalFilesDir(null);
        if (dir == null) {
            dir = context.getFilesDir();
        }
        if (dir == null) {
            return false;
        }
        File f = new File(dir, OverlayService.WATCHDOG_NAME);
        if (!f.exists()) {
            return false;
        }
        StringBuilder raw = new StringBuilder();
        try (BufferedReader r = new BufferedReader(new FileReader(f))) {
            String line;
            while ((line = r.readLine()) != null) {
                raw.append(line).append('\n');
            }
            return new JSONObject(raw.toString()).optBoolean("running", false);
        } catch (Exception e) {
            return false;
        }
    }
}