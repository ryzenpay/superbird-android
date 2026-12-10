/*
 * Copyright (C) 2026 The PlayThing Authors
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
package com.plaything.manager;

import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.util.Log;

import java.io.File;
import java.util.Arrays;
import java.util.Locale;

/**
 * Installs any .apk files bundled into /vendor/preinstall/ (from the repository's apks/ drop
 * folder at build time) on first boot. Each installed APK is recorded by filename, size, and
 * mtime so it is not reinstalled on later boots if the user uninstalls it, unless the APK in
 * a newer image changes.
 */
public final class BootInstallReceiver extends BroadcastReceiver {
    private static final String TAG = "CptManager";
    private static final String PREFS = "preinstall";

    @Override
    public void onReceive(Context context, Intent intent) {
        if (!Intent.ACTION_BOOT_COMPLETED.equals(intent.getAction())) {
            return;
        }
        File dir = Apks.PREINSTALL_DIR;
        File[] files = dir.isDirectory() ? dir.listFiles() : null;
        if (files == null || files.length == 0) {
            return;
        }
        Arrays.sort(files);
        PendingResult pending = goAsync();
        Context app = context.getApplicationContext();
        new Thread(() -> {
            try {
                SharedPreferences prefs = app.getSharedPreferences(PREFS, Context.MODE_PRIVATE);
                for (File f : files) {
                    if (!f.isFile() || !f.getName().toLowerCase(Locale.US).endsWith(".apk")) {
                        continue;
                    }
                    String key = f.getName();
                    String stamp = f.length() + ":" + f.lastModified();
                    if (stamp.equals(prefs.getString(key, null))) {
                        continue;
                    }
                    Log.i(TAG, "preinstalling " + key);
                    Apks.Result res = Apks.installSync(app, f);
                    if (res.ok) {
                        prefs.edit().putString(key, stamp).apply();
                        Log.i(TAG, "preinstalled " + key);
                    } else {
                        Log.w(TAG, "preinstall failed for " + key + ": " + res.error);
                    }
                }
            } finally {
                pending.finish();
            }
        }, "CptPreinstall").start();
    }
}
