package com.almuddhaa.clinic;

import android.content.Context;
import android.content.SharedPreferences;
import android.telephony.SmsManager;
import android.telephony.SmsMessage;
import android.telephony.TelephonyManager;
import android.util.Log;
import org.json.JSONArray;
import org.json.JSONObject;
import java.util.ArrayList;

/** Native SMS adapter used by the embedded Python clinic server. */
public final class AndroidSmsBridge {
    private static final String PREFS = "almuddhaa_sms";
    private static final String QUEUE = "inbox_queue";
    private static Context app;
    private AndroidSmsBridge() {}
    public static void initialize(Context context) { app = context.getApplicationContext(); }

    public static synchronized boolean sendSms(String number, String body) {
        try {
            if (app == null || number == null || number.trim().isEmpty()) return false;
            SmsManager manager;
            if (android.os.Build.VERSION.SDK_INT >= 31) {
                manager = app.getSystemService(SmsManager.class);
                if (manager == null) manager = SmsManager.getDefault();
            } else {
                manager = SmsManager.getDefault();
            }
            ArrayList<String> parts = manager.divideMessage(body == null ? "" : body);
            if (parts.size() > 1) manager.sendMultipartTextMessage(number, null, parts, null, null);
            else manager.sendTextMessage(number, null, body == null ? "" : body, null, null);
            return true;
        } catch (Throwable e) { Log.e("AlMuddhaaSMS", "send failed", e); return false; }
    }

    public static boolean hasReadySim() {
        try {
            if (app == null) return false;
            TelephonyManager tm = (TelephonyManager) app.getSystemService(Context.TELEPHONY_SERVICE);
            return tm != null && tm.getSimState() == TelephonyManager.SIM_STATE_READY;
        } catch (Throwable e) { return false; }
    }

    public static synchronized void enqueueIncoming(String sender, String body, long timestamp) {
        if (app == null || body == null || !body.startsWith("CLINICSYNC1|")) return;
        try {
            SharedPreferences p = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
            JSONArray old = new JSONArray(p.getString(QUEUE, "[]"));
            JSONObject item = new JSONObject();
            item.put("number", sender == null ? "" : sender);
            item.put("body", body == null ? "" : body);
            item.put("date", timestamp);
            String key = (sender == null ? "" : sender) + ":" + timestamp + ":" + (body == null ? "" : body).hashCode();
            item.put("_id", key);
            boolean duplicate = false;
            for (int i=0; i<old.length(); i++) if (key.equals(old.getJSONObject(i).optString("_id"))) duplicate=true;
            if (!duplicate) old.put(item);
            JSONArray trimmed = new JSONArray();
            int start = Math.max(0, old.length()-500);
            for (int i=start; i<old.length(); i++) trimmed.put(old.get(i));
            p.edit().putString(QUEUE, trimmed.toString()).apply();
        } catch (Throwable e) { Log.e("AlMuddhaaSMS", "queue failed", e); }
    }

    public static synchronized String getPendingMessages() {
        if (app == null) return "[]";
        return app.getSharedPreferences(PREFS, Context.MODE_PRIVATE).getString(QUEUE, "[]");
    }
    public static synchronized void acknowledgeMessages(String idsJson) {
        if (app == null) return;
        try {
            JSONArray ids = new JSONArray(idsJson == null ? "[]" : idsJson);
            java.util.HashSet<String> acknowledged = new java.util.HashSet<>();
            for (int i=0; i<ids.length(); i++) acknowledged.add(ids.getString(i));
            SharedPreferences p = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
            JSONArray old = new JSONArray(p.getString(QUEUE, "[]"));
            JSONArray keep = new JSONArray();
            for (int i=0; i<old.length(); i++) {
                JSONObject item=old.getJSONObject(i);
                if (!acknowledged.contains(item.optString("_id"))) keep.put(item);
            }
            p.edit().putString(QUEUE, keep.toString()).apply();
        } catch (Throwable e) { Log.e("AlMuddhaaSMS", "acknowledgement failed", e); }
    }
}
