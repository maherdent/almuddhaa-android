package com.almuddhaa.clinic;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.Service;
import android.content.Intent;
import android.os.Build;
import android.os.IBinder;
import android.util.Log;
import android.net.wifi.WifiManager;

import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;

import com.chaquo.python.PyObject;
import com.chaquo.python.Python;
import com.chaquo.python.android.AndroidPlatform;

public class ClinicServerService extends Service {
    private static final String TAG = "AlMuddhaa";
    private static final String CHANNEL = "almuddhaa_server";
    private static final int NOTIFICATION_ID = 4101;
    private WifiManager.MulticastLock multicastLock;

    @Override public void onCreate() {
        super.onCreate();
        createNotificationChannel();
        startForeground(NOTIFICATION_ID, buildNotification("يتم تشغيل خادم العيادة محلياً"));
        acquireMulticastLock();
        startEmbeddedServer();
    }


    private void updateStartupStatus(String message) {
        NotificationManager nm = getSystemService(NotificationManager.class);
        if (nm != null) {
            nm.notify(NOTIFICATION_ID, buildNotification(message));
        }
        Log.i(TAG, message);
    }

    private void startEmbeddedServer() {
        new Thread(() -> {
            try {
                updateStartupStatus("المرحلة 1/5: تجهيز ملفات الترخيص...");
                seedAssetIfMissing("license_client.json", "clinicdata/license_client.json");
                seedAssetIfMissing("license_public.pem", "clinicdata/license_public.pem");

                updateStartupStatus("المرحلة 2/5: تهيئة رسائل SMS...");
                AndroidSmsBridge.initialize(getApplicationContext());

                updateStartupStatus("المرحلة 3/5: تشغيل محرك Python...");
                if (!Python.isStarted()) {
                    Python.start(new AndroidPlatform(getApplicationContext()));
                }

                updateStartupStatus("المرحلة 4/5: تحميل خادم العيادة...");
                PyObject module = Python.getInstance().getModule("android_entry");

                updateStartupStatus("المرحلة 5/5: بدء خادم العيادة والترخيص...");
                PyObject result = module.callAttr(
                    "start_server",
                    getFilesDir().getAbsolutePath()
                );

                updateStartupStatus("بدأ تشغيل Python: " + result.toString());

            } catch (Throwable error) {
                Log.e(TAG, "Unable to start embedded Python server", error);
                updateStartupStatus("فشل التشغيل: " +
                    error.getClass().getSimpleName());
            }
        }, "PythonBootstrap").start();
    }

    private void acquireMulticastLock() {
        try {
            WifiManager wifi = (WifiManager) getApplicationContext().getSystemService(WIFI_SERVICE);
            if (wifi != null) {
                multicastLock = wifi.createMulticastLock("AlMuddhaaLanDiscovery");
                multicastLock.setReferenceCounted(false);
                multicastLock.acquire();
            }
        } catch (Exception error) {
            Log.w(TAG, "Could not acquire Wi-Fi multicast lock", error);
        }
    }

    private void seedAssetIfMissing(String assetName, String relativePath) {
        File target = new File(getFilesDir(), relativePath);
        if (target.exists()) return;
        try (InputStream in = getAssets().open(assetName)) {
            File parent = target.getParentFile();
            if (parent != null) parent.mkdirs();
            try (FileOutputStream out = new FileOutputStream(target)) {
                byte[] buffer = new byte[8192];
                int count;
                while ((count = in.read(buffer)) != -1) out.write(buffer, 0, count);
            }
        } catch (java.io.IOException optionalAssetMissing) {
            Log.i(TAG, "Optional asset not bundled: " + assetName);
        }
    }

    private void createNotificationChannel() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationChannel channel = new NotificationChannel(CHANNEL, "خادم المَضّاء", NotificationManager.IMPORTANCE_LOW);
            channel.setDescription("إبقاء خادم العيادة والمزامنة المحلية قيد التشغيل");
            getSystemService(NotificationManager.class).createNotificationChannel(channel);
        }
    }

    private Notification buildNotification(String message) {
        Notification.Builder builder = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                ? new Notification.Builder(this, CHANNEL) : new Notification.Builder(this);
        return builder.setContentTitle("المَضّاء")
                .setContentText(message)
                .setSmallIcon(android.R.drawable.stat_notify_sync)
                .setOngoing(true)
                .build();
    }

    @Override public int onStartCommand(Intent intent, int flags, int startId) {
        return START_STICKY;
    }

    @Override public IBinder onBind(Intent intent) { return null; }

    @Override public void onDestroy() {
        if (multicastLock != null && multicastLock.isHeld()) multicastLock.release();
        super.onDestroy();
    }
}
