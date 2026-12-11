package com.almuddhaa.clinic;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.telephony.SmsMessage;
import android.provider.Telephony;

/** Receives SMS broadcasts and queues only clinic synchronization messages. */
public class ClinicSmsReceiver extends BroadcastReceiver {
    @Override public void onReceive(Context context, Intent intent) {
        if (!Telephony.Sms.Intents.SMS_RECEIVED_ACTION.equals(intent.getAction())) return;
        AndroidSmsBridge.initialize(context);
        try {
            SmsMessage[] parts = Telephony.Sms.Intents.getMessagesFromIntent(intent);
            if (parts == null || parts.length == 0) return;
            String sender = parts[0].getOriginatingAddress();
            long timestamp = parts[0].getTimestampMillis();
            StringBuilder body = new StringBuilder();
            for (SmsMessage part : parts) {
                if (part == null) continue;
                if (sender != null && part.getOriginatingAddress() != null &&
                    !sender.equals(part.getOriginatingAddress())) return;
                body.append(part.getMessageBody() == null ? "" : part.getMessageBody());
            }
            AndroidSmsBridge.enqueueIncoming(sender, body.toString(), timestamp);
        } catch (Throwable ignored) { }
    }
}
