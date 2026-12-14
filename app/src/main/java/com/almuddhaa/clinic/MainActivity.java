package com.almuddhaa.clinic;

import android.Manifest;
import android.app.Activity;
import android.app.Dialog;
import android.content.Intent;
import android.content.pm.PackageManager;
import android.graphics.Color;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Message;
import android.view.Gravity;
import android.view.View;
import android.webkit.WebChromeClient;
import android.webkit.JsResult;
import android.webkit.WebResourceRequest;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.LinearLayout;
import android.widget.ImageView;
import android.widget.ProgressBar;
import android.widget.TextView;
import android.widget.Button;
import android.net.Uri;
import android.database.sqlite.SQLiteDatabase;
import android.database.Cursor;
import java.io.InputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.BufferedInputStream;
import java.util.zip.ZipInputStream;
import java.util.zip.ZipEntry;
import java.io.IOException;

public class MainActivity extends Activity {
    private static final int REQUEST_NOTIFICATIONS = 301;
    private static final int REQUEST_SMS = 302;
    private static final int PICK_CLINIC_BACKUP = 303;
    private final Handler handler = new Handler();
    private WebView webView;
    private LinearLayout loading;
    private TextView status;
    private int attempts = 0;
    private boolean startupStarted = false;

    @Override protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        buildScreen();
        requestSmsPermissionsIfNeeded();
        if (hasClinicDatabase()) {
            status.setText("تم العثور على بيانات العيادة؛ يجري تشغيل الخادم المحلي…");
            startClinicService();
        } else {
            status.setText("لم يتم العثور على قاعدة بيانات. استورد نسخة Termux أولاً، أو ابدأ عيادة جديدة.");
        }
    }

    @Override public void onRequestPermissionsResult(int requestCode, String[] permissions, int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQUEST_NOTIFICATIONS) { /* notification permission is optional */ }
        if (requestCode == REQUEST_SMS) {
            // SMS is an optional transport; LAN and email synchronization remain available without it.
        }
    }

    private void requestSmsPermissionsIfNeeded() {
        if (checkSelfPermission(Manifest.permission.SEND_SMS) == PackageManager.PERMISSION_GRANTED &&
            checkSelfPermission(Manifest.permission.RECEIVE_SMS) == PackageManager.PERMISSION_GRANTED &&
            checkSelfPermission(Manifest.permission.READ_PHONE_STATE) == PackageManager.PERMISSION_GRANTED) return;
        requestPermissions(new String[]{Manifest.permission.SEND_SMS, Manifest.permission.RECEIVE_SMS, Manifest.permission.READ_PHONE_STATE}, REQUEST_SMS);
    }

    private void startClinicService() {
        if (startupStarted) return;
        startupStarted = true;
        if (Build.VERSION.SDK_INT >= 33 && checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            requestPermissions(new String[]{Manifest.permission.POST_NOTIFICATIONS}, REQUEST_NOTIFICATIONS);
        }
        Intent service = new Intent(this, ClinicServerService.class);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) startForegroundService(service); else startService(service);
        waitForServer();
    }

    private void buildScreen() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(Color.rgb(247, 248, 245));
        webView = new WebView(this);
        webView.getSettings().setJavaScriptEnabled(true);
        webView.getSettings().setDomStorageEnabled(true);
        webView.getSettings().setDatabaseEnabled(true);
        webView.getSettings().setSupportMultipleWindows(true);
        webView.getSettings().setJavaScriptCanOpenWindowsAutomatically(true);
        webView.getSettings().setAllowFileAccess(false);
        webView.getSettings().setAllowContentAccess(true);
        webView.addJavascriptInterface(new PdfDownloadBridge(this), "AndroidPdfBridge");
        webView.setWebChromeClient(createClinicChromeClient());
        webView.setWebViewClient(new WebViewClient() {
            @Override public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest request) {
                return !isLocalClinicUrl(request.getUrl().toString());
            }
            @Override public void onPageFinished(WebView view, String url) {
                loading.setVisibility(View.GONE);
                webView.setVisibility(View.VISIBLE);
            }
        });
        loading = new LinearLayout(this);
        loading.setGravity(Gravity.CENTER);
        loading.setOrientation(LinearLayout.VERTICAL);
        ImageView logo = new ImageView(this);
        logo.setImageResource(com.almuddhaa.clinic.R.drawable.almuddaa_logo);
        logo.setAdjustViewBounds(true);
        logo.setMaxHeight(150);
        loading.addView(logo, new LinearLayout.LayoutParams(220, 150));
        TextView title = new TextView(this);
        title.setText("المَضّاء"); title.setTextSize(26); title.setTextColor(Color.rgb(62, 82, 54));
        title.setGravity(Gravity.CENTER);
        status = new TextView(this); status.setText("يجري تجهيز قاعدة البيانات وتشغيل الخادم المحلي…");
        status.setTextSize(15); status.setTextColor(Color.DKGRAY); status.setGravity(Gravity.CENTER);
        TextView contact = new TextView(this);
        contact.setText("للتواصل مع المطوّر: maherrsehlydent@gmail.com  |  +963981985499");
        contact.setTextSize(11); contact.setTextColor(Color.GRAY); contact.setGravity(Gravity.CENTER);
        ProgressBar progress = new ProgressBar(this);
        loading.addView(title); loading.addView(progress);
        loading.addView(status); loading.addView(contact);
        Button importButton = new Button(this);
        importButton.setText("استيراد نسخة العيادة من Termux (.db أو .zip)");
        importButton.setOnClickListener(v -> pickClinicBackup());
        loading.addView(importButton);
        Button newClinicButton = new Button(this);
        newClinicButton.setText("بدء عيادة جديدة دون استيراد");
        newClinicButton.setOnClickListener(v -> startClinicService());
        loading.addView(newClinicButton);
        root.addView(loading, new LinearLayout.LayoutParams(-1, -1));
        root.addView(webView, new LinearLayout.LayoutParams(-1, -1));
        webView.setVisibility(View.GONE);
        setContentView(root);
    }


    private boolean isLocalClinicUrl(String url) {
        return url.startsWith("http://127.0.0.1:5000/") || url.startsWith("http://localhost:5000/") ||
               url.startsWith("http://127.0.0.1:5001/") || url.startsWith("http://localhost:5001/") ||
               url.startsWith("http://127.0.0.1:5002/") || url.startsWith("http://localhost:5002/");
    }

    private WebChromeClient createClinicChromeClient() {
        return new WebChromeClient() {
            @Override public boolean onCreateWindow(WebView view, boolean isDialog, boolean isUserGesture, Message resultMsg) {
                WebView popup = new WebView(MainActivity.this);
                popup.getSettings().setJavaScriptEnabled(true);
                popup.getSettings().setDomStorageEnabled(true);
                popup.getSettings().setDatabaseEnabled(true);
                popup.getSettings().setSupportMultipleWindows(true);
                popup.getSettings().setJavaScriptCanOpenWindowsAutomatically(true);
                popup.getSettings().setAllowFileAccess(false);
                popup.getSettings().setAllowContentAccess(true);
                popup.addJavascriptInterface(new PdfDownloadBridge(MainActivity.this), "AndroidPdfBridge");
                Dialog dialog = new Dialog(MainActivity.this);
                dialog.setContentView(popup);
                dialog.setCancelable(true);
                popup.setWebViewClient(new WebViewClient() {
                    @Override public boolean shouldOverrideUrlLoading(WebView child, WebResourceRequest request) {
                        return !isLocalClinicUrl(request.getUrl().toString());
                    }
                });
                popup.setWebChromeClient(new WebChromeClient() {
                    @Override public void onCloseWindow(WebView window) {
                        dialog.dismiss(); window.destroy();
                    }
                    @Override public boolean onJsAlert(WebView child, String url, String message, JsResult result) {
                        new android.app.AlertDialog.Builder(MainActivity.this).setMessage(message)
                            .setPositiveButton("حسناً", (d, w) -> result.confirm())
                            .setOnCancelListener(d -> result.cancel()).show();
                        return true;
                    }
                    @Override public boolean onJsConfirm(WebView child, String url, String message, JsResult result) {
                        new android.app.AlertDialog.Builder(MainActivity.this).setMessage(message)
                            .setPositiveButton("موافق", (d, w) -> result.confirm())
                            .setNegativeButton("إلغاء", (d, w) -> result.cancel())
                            .setOnCancelListener(d -> result.cancel()).show();
                        return true;
                    }
                });
                dialog.show();
                if (dialog.getWindow() != null) dialog.getWindow().setLayout(-1, -1);
                WebView.WebViewTransport transport = (WebView.WebViewTransport) resultMsg.obj;
                transport.setWebView(popup);
                resultMsg.sendToTarget();
                if (dialog.getWindow() != null) dialog.getWindow().setLayout(-1, -1);
                return true;
            }

            @Override public boolean onJsAlert(WebView view, String url, String message, JsResult result) {
                new android.app.AlertDialog.Builder(MainActivity.this).setMessage(message)
                    .setPositiveButton("حسناً", (d, w) -> result.confirm())
                    .setOnCancelListener(d -> result.cancel()).show();
                return true;
            }

            @Override public boolean onJsConfirm(WebView view, String url, String message, JsResult result) {
                new android.app.AlertDialog.Builder(MainActivity.this).setMessage(message)
                    .setPositiveButton("موافق", (d, w) -> result.confirm())
                    .setNegativeButton("إلغاء", (d, w) -> result.cancel())
                    .setOnCancelListener(d -> result.cancel()).show();
                return true;
            }
        };
    }

    private boolean hasClinicDatabase() {
        File dir = new File(getFilesDir(), "clinicdata");
        File[] files = dir.listFiles();
        if (files == null) return false;
        for (File f : files) if (f.isFile()) {
            String n=f.getName().toLowerCase();
            if (n.endsWith(".db") || n.endsWith(".sqlite") || n.endsWith(".sqlite3")) return true;
        }
        return false;
    }

    private void pickClinicBackup() {
        Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT);
        intent.addCategory(Intent.CATEGORY_OPENABLE);
        intent.setType("*/*");
        intent.putExtra(Intent.EXTRA_MIME_TYPES, new String[]{"application/zip", "application/octet-stream", "application/x-sqlite3"});
        startActivityForResult(intent, PICK_CLINIC_BACKUP);
    }

    @Override protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == PICK_CLINIC_BACKUP && resultCode == RESULT_OK && data != null && data.getData() != null) {
            Uri uri = data.getData();
            new Thread(() -> {
                String result;
                try { result = importClinicBackup(uri); }
                catch (Exception e) { result = "فشل الاستيراد: " + e.getMessage(); }
                final String message = result;
                runOnUiThread(() -> new android.app.AlertDialog.Builder(this).setTitle("استيراد بيانات العيادة").setMessage(message).setPositiveButton("حسناً", null).show());
            }, "ClinicBackupImport").start();
        }
    }

    private String importClinicBackup(Uri uri) throws Exception {
        File dataDir = new File(getFilesDir(), "clinicdata");
        if (!dataDir.exists() && !dataDir.mkdirs()) throw new IOException("تعذر إنشاء مجلد البيانات");
        if (hasClinicDatabase()) return "توجد قاعدة بيانات بالفعل. أوقف الاستيراد حفاظاً على البيانات الحالية؛ لا يتم استبدال قاعدة موجودة تلقائياً.";
        File targetDb = new File(dataDir, "clinic.db");
        String name = "clinic-backup";
        try (android.database.Cursor c = getContentResolver().query(uri, null, null, null, null)) {
            if (c != null && c.moveToFirst()) { int ix=c.getColumnIndex(android.provider.OpenableColumns.DISPLAY_NAME); if(ix>=0) name=c.getString(ix); }
        }
        File tempDb = new File(dataDir, "clinic_import.tmp");
        if (name.toLowerCase().endsWith(".zip")) {
            try (InputStream raw = getContentResolver().openInputStream(uri); ZipInputStream zin = new ZipInputStream(new BufferedInputStream(raw))) {
                ZipEntry entry;
                boolean foundDb=false;
                while ((entry=zin.getNextEntry()) != null) {
                    String path=entry.getName().replace('\\','/');
                    if (path.startsWith("/") || path.contains("../") || path.equals("..")) throw new IOException("مسار غير آمن داخل ملف النسخة الاحتياطية");
                    String lower=path.toLowerCase();
                    if (!entry.isDirectory() && (lower.endsWith(".db") || lower.endsWith(".sqlite") || lower.endsWith(".sqlite3")) && !foundDb) {
                        copyStream(zin,tempDb); foundDb=true;
                    } else if (!entry.isDirectory() && (lower.startsWith("photos/") || lower.startsWith("patient_photos/") || lower.startsWith("patient_reports/") || lower.startsWith("fonts/") ||
                        java.util.Arrays.asList(".clinic_id", ".clinic_registration.json", ".clinic_trial_state.json", ".device_id", ".license_device_id", "clinic_license.json", "clinic_trial_token.json", "license_client.json", "license_public.pem", "license_state.json").contains(lower))) {
                        File out=new File(dataDir,path);
                        String base=dataDir.getCanonicalPath()+File.separator;
                        if(!out.getCanonicalPath().startsWith(base)) throw new IOException("مسار غير آمن");
                        File parent=out.getParentFile(); if(parent!=null) parent.mkdirs();
                        copyStream(zin,out);
                    }
                    zin.closeEntry();
                }
                if(!foundDb) throw new IOException("لم نعثر على ملف قاعدة بيانات داخل ZIP");
            }
        } else {
            try (InputStream in=getContentResolver().openInputStream(uri)) { if(in==null) throw new IOException("تعذر قراءة الملف"); copyStream(in,tempDb); }
        }
        validateClinicDb(tempDb);
        if (!tempDb.renameTo(targetDb)) { copyFile(tempDb,targetDb); tempDb.delete(); }
        runOnUiThread(() -> startClinicService());
        return "تم استيراد قاعدة البيانات والتحقق من سلامتها. بدأ تشغيل العيادة. احتفظ بنسخة Termux القديمة حتى تتأكد من ظهور المرضى والجلسات والمرفقات.";
    }

    private void validateClinicDb(File dbFile) throws Exception {
        SQLiteDatabase db=SQLiteDatabase.openDatabase(dbFile.getAbsolutePath(),null,SQLiteDatabase.OPEN_READONLY);
        try (Cursor c=db.rawQuery("PRAGMA integrity_check",null)) {
            if(!c.moveToFirst() || !"ok".equalsIgnoreCase(c.getString(0))) throw new IOException("قاعدة البيانات غير سليمة");
        }
        boolean patients=false, sessions=false;
        try(Cursor c=db.rawQuery("SELECT name FROM sqlite_master WHERE type='table'",null)) {
            while(c.moveToNext()) { String t=c.getString(0); if("patients".equalsIgnoreCase(t)) patients=true; if("sessions".equalsIgnoreCase(t)) sessions=true; }
        }
        if(!patients || !sessions) throw new IOException("الملف ليس قاعدة بيانات العيادة المتوقعة (جداول المرضى والجلسات غير موجودة)");
        db.close();
    }

    private void copyStream(InputStream in, File out) throws IOException {
        try(FileOutputStream fos=new FileOutputStream(out)) { byte[] b=new byte[16384]; int n; while((n=in.read(b))>0) fos.write(b,0,n); fos.getFD().sync(); }
    }
    private void copyFile(File src, File dst) throws IOException { try(InputStream in=new java.io.FileInputStream(src)){ copyStream(in,dst); } }

    private void waitForServer() {
        handler.postDelayed(new Runnable() {
            @Override public void run() {
                attempts++;

                if (attempts == 41) {
                    status.setText("بانتظار اكتمال الترخيص أو بدء العيادة...");
                }

                new Thread(() -> {
                    int readyPort = 0;

                    for (int port : new int[]{5000, 5002}) {
                        try {
                            java.net.HttpURLConnection c =
                                (java.net.HttpURLConnection) new java.net.URL(
                                    "http://127.0.0.1:" + port + "/"
                                ).openConnection();
                            c.setConnectTimeout(700);
                            c.setReadTimeout(700);
                            int code = c.getResponseCode();
                            c.disconnect();

                            if (code > 0) {
                                readyPort = port;
                                if (port == 5000) break;
                            }
                        } catch (Exception ignored) { }
                    }

                    final int port = readyPort;

                    runOnUiThread(() -> {
                        String current = webView.getUrl();

                        if (port == 5000) {
                            if (webView.getVisibility() != View.VISIBLE ||
                                current == null ||
                                !current.startsWith("http://127.0.0.1:5000/")) {
                                webView.setVisibility(View.VISIBLE);
                                webView.loadUrl("http://127.0.0.1:5000/");
                            }
                        } else if (port == 5002) {
                            if (webView.getVisibility() != View.VISIBLE ||
                                current == null ||
                                !current.startsWith("http://127.0.0.1:5002/")) {
                                webView.setVisibility(View.VISIBLE);
                                webView.loadUrl("http://127.0.0.1:5002/");
                            }
                        }

                        if (port != 5000) {
                            handler.postDelayed(this, 2500);
                        }
                    });
                }, "ServerHealthCheck").start();
            }
        }, 500);
    }

    @Override public void onBackPressed() {
        if (webView != null && webView.canGoBack()) webView.goBack(); else super.onBackPressed();
    }

    @Override protected void onDestroy() {
        if (webView != null) webView.destroy();
        super.onDestroy();
    }
}
