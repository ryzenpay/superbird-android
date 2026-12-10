/*
 * Copyright (C) 2026 The PlayThing Authors
 * SPDX-License-Identifier: GPL-3.0-or-later
 */
package com.plaything.manager;

import android.app.PendingIntent;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.ApplicationInfo;
import android.content.pm.PackageInfo;
import android.content.pm.PackageInstaller;
import android.content.pm.PackageManager;
import android.os.Environment;
import android.os.storage.StorageManager;
import android.os.storage.StorageVolume;
import android.util.Log;

import java.io.File;
import java.io.FileInputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Set;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * Discovers installable .apk files (USB drives, /sdcard/apks, /sdcard/Download, /vendor/preinstall)
 * and installs them silently via PackageInstaller (requires platform-signed INSTALL_PACKAGES).
 */
final class Apks {
    private static final String TAG = "CptManager";
    private static final String ACTION_INSTALLED = "com.plaything.manager.INSTALLED";
    private static final String EXTRA_ID = "com.plaything.manager.INSTALL_ID";
    private static final long INSTALL_TIMEOUT_S = 180;
    private static final AtomicInteger NEXT_ID = new AtomicInteger(1000);

    static final File PREINSTALL_DIR = new File("/vendor/preinstall");

    static final class Item {
        File file;
        String label;
        String pkg;
        String versionName;
        String source;
        long bytes;
    }

    static final class Result {
        final boolean ok;
        final String error;

        Result(boolean ok, String error) {
            this.ok = ok;
            this.error = error;
        }
    }

    /** Scans mounted USB drives, internal storage folders, and /vendor/preinstall for .apk files. */
    static List<Item> scan(Context context) {
        PackageManager pm = context.getPackageManager();
        List<Item> out = new ArrayList<>();
        Set<String> seen = new HashSet<>();

        // 1. Mounted external/USB storage volumes (root and apks/ subfolder).
        StorageManager sm = context.getSystemService(StorageManager.class);
        if (sm != null) {
            for (StorageVolume vol : sm.getStorageVolumes()) {
                if (!Environment.MEDIA_MOUNTED.equals(vol.getState())) {
                    continue;
                }
                File root = vol.getPathFile();
                if (root == null || !root.isDirectory()) {
                    continue;
                }
                if (vol.isPrimary()) {
                    scanDir(pm, new File(root, "apks"), "apks", seen, out);
                    scanDir(pm, new File(root, "Download"), "Download", seen, out);
                } else {
                    String desc = vol.getDescription(context);
                    String src = (desc != null && !desc.isEmpty()) ? desc : "USB";
                    scanDir(pm, root, src, seen, out);
                    scanDir(pm, new File(root, "apks"), src + "/apks", seen, out);
                    scanDir(pm, new File(root, "APKs"), src + "/APKs", seen, out);
                }
            }
        }

        // 2. Fallback paths for primary external storage.
        File ext = Environment.getExternalStorageDirectory();
        if (ext != null && ext.isDirectory()) {
            scanDir(pm, new File(ext, "apks"), "apks", seen, out);
            scanDir(pm, new File(ext, "Download"), "Download", seen, out);
        }

        // 3. Preinstalled APKs bundled from apks/ at build time.
        scanDir(pm, PREINSTALL_DIR, "Preinstall", seen, out);

        out.sort((a, b) -> a.label.compareToIgnoreCase(b.label));
        return out;
    }

    private static void scanDir(PackageManager pm, File dir, String source, Set<String> seen,
            List<Item> out) {
        if (dir == null || !dir.isDirectory()) {
            return;
        }
        File[] files = dir.listFiles();
        if (files == null) {
            return;
        }
        for (File f : files) {
            if (!f.isFile() || !f.getName().toLowerCase(Locale.US).endsWith(".apk")) {
                continue;
            }
            String key;
            try {
                key = f.getCanonicalPath();
            } catch (IOException e) {
                key = f.getAbsolutePath();
            }
            if (!seen.add(key)) {
                continue;
            }
            Item item = new Item();
            item.file = f;
            item.source = source;
            item.bytes = f.length();
            item.label = f.getName();
            PackageInfo pi = pm.getPackageArchiveInfo(f.getAbsolutePath(), 0);
            if (pi != null) {
                item.pkg = pi.packageName;
                item.versionName = pi.versionName;
                ApplicationInfo ai = pi.applicationInfo;
                if (ai != null) {
                    ai.sourceDir = f.getAbsolutePath();
                    ai.publicSourceDir = f.getAbsolutePath();
                    CharSequence cs = ai.loadLabel(pm);
                    if (cs != null && cs.length() > 0) {
                        item.label = cs.toString();
                    }
                }
            }
            out.add(item);
        }
    }

    /** Silently installs a single APK via PackageInstaller.Session and waits for the result. */
    static Result installSync(Context context, File apk) {
        Context app = context.getApplicationContext();
        if (apk == null || !apk.isFile()) {
            return new Result(false, "file not found");
        }
        int id = NEXT_ID.incrementAndGet();
        CountDownLatch latch = new CountDownLatch(1);
        final boolean[] ok = {false};
        final String[] err = {null};

        BroadcastReceiver rx = new BroadcastReceiver() {
            @Override
            public void onReceive(Context c, Intent intent) {
                if (intent.getIntExtra(EXTRA_ID, 0) != id) {
                    return;
                }
                int status = intent.getIntExtra(PackageInstaller.EXTRA_STATUS,
                        PackageInstaller.STATUS_FAILURE);
                ok[0] = (status == PackageInstaller.STATUS_SUCCESS);
                err[0] = intent.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE);
                if (!ok[0] && (err[0] == null || err[0].isEmpty())) {
                    err[0] = "status " + status;
                }
                latch.countDown();
            }
        };

        PackageInstaller installer = app.getPackageManager().getPackageInstaller();
        PackageInstaller.Session session = null;
        int sessionId = -1;
        app.registerReceiver(rx, new IntentFilter(ACTION_INSTALLED));
        try {
            PackageInstaller.SessionParams params = new PackageInstaller.SessionParams(
                    PackageInstaller.SessionParams.MODE_FULL_INSTALL);
            params.setSize(apk.length());
            sessionId = installer.createSession(params);
            session = installer.openSession(sessionId);
            try (InputStream in = new FileInputStream(apk);
                 OutputStream out = session.openWrite("base.apk", 0, apk.length())) {
                byte[] buf = new byte[65536];
                int n;
                while ((n = in.read(buf)) >= 0) {
                    out.write(buf, 0, n);
                }
                session.fsync(out);
            }
            Intent cb = new Intent(ACTION_INSTALLED)
                    .setPackage(app.getPackageName())
                    .putExtra(EXTRA_ID, id);
            PendingIntent pi = PendingIntent.getBroadcast(app, id, cb,
                    PendingIntent.FLAG_UPDATE_CURRENT);
            session.commit(pi.getIntentSender());
            session.close();
            session = null;

            if (!latch.await(INSTALL_TIMEOUT_S, TimeUnit.SECONDS)) {
                return new Result(false, "timeout");
            }
            return new Result(ok[0], err[0]);
        } catch (IOException | RuntimeException e) {
            Log.w(TAG, "install failed for " + apk.getName(), e);
            if (session != null) {
                session.abandon();
            } else if (sessionId >= 0) {
                try {
                    installer.abandonSession(sessionId);
                } catch (RuntimeException ignored) {
                }
            }
            return new Result(false, e.getMessage());
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            return new Result(false, "interrupted");
        } finally {
            try {
                app.unregisterReceiver(rx);
            } catch (IllegalArgumentException ignored) {
            }
        }
    }
}
