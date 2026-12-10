#!/usr/bin/env python3
# Copyright (C) 2026 The PlayThing Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Bake .apk files from apks/ directly into a prepared system.raw ext4 image (no AOSP rebuild).

Each APK is placed at /app/<AppDir>/<AppDir>.apk (with any armeabi-v7a/armeabi native .so
libraries extracted to /app/<AppDir>/lib/arm/) with uid/gid 0, standard modes (0755/0644), and
the exact SELinux security.selinux xattr used by /app/Droidify so SELinux enforcing stays happy.

If --release is given, this script also updates manifest.json's final_sha256 so that
`python3 flash.py install` and `python3 flash.py terbium` accept the baked work/system.raw.

Requires e2fsprogs (macOS: `brew install e2fsprogs`; Linux: `e2fsprogs`).

Usage:
  python3 scripts/bake-apks.py --release out/release/superbird-android-0.2.0-beta
  python3 scripts/bake-apks.py --image path/to/system.raw --apks apks
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SELINUX_SYSTEM_FILE = 'u:object_r:system_file:s0\\000'
ANDROID_SDK_LEVEL = 28  # Android 9 (Pie)


def find_tool(name):
    for candidate in (
        shutil.which(name),
        f'/opt/homebrew/opt/e2fsprogs/sbin/{name}',
        f'/usr/local/opt/e2fsprogs/sbin/{name}',
        f'/sbin/{name}',
        f'/usr/sbin/{name}',
    ):
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    sys.exit(f'{name} not found. Install e2fsprogs (macOS: brew install e2fsprogs).')


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(2**20), b''):
            h.update(chunk)
    return h.hexdigest()


def safe_app_name(apk_path):
    """Turn an APK filename into a clean ASCII directory/file stem."""
    stem = re.sub(r'[^A-Za-z0-9._-]+', '_', apk_path.stem).strip('._-')
    return stem or 'ExtraApp'


def run_debugfs(debugfs, image, commands, write=False):
    with tempfile.NamedTemporaryFile('w', suffix='.debugfs', delete=False) as tf:
        tf.write('\n'.join(commands) + '\n')
        cmd_file = tf.name
    try:
        argv = [debugfs] + (['-w'] if write else []) + ['-f', cmd_file, str(image)]
        r = subprocess.run(argv, capture_output=True, text=True)
        return r
    finally:
        os.unlink(cmd_file)


def path_exists_in_ext4(debugfs, image, ext4_path):
    r = subprocess.run([debugfs, '-R', f'stat {ext4_path}', str(image)],
                       capture_output=True, text=True)
    return 'Inode:' in r.stdout


def extract_arm_libs(apk_path, dest_dir):
    """Extract 32-bit ARM native libs (preferring armeabi-v7a over armeabi) if present."""
    libs = {}
    with zipfile.ZipFile(apk_path) as zf:
        for abi in ('armeabi', 'armeabi-v7a'):
            prefix = f'lib/{abi}/'
            for info in zf.infolist():
                if info.filename.startswith(prefix) and info.filename.endswith('.so'):
                    so_name = Path(info.filename).name
                    libs[so_name] = info.filename
        extracted = []
        for so_name, member in sorted(libs.items()):
            out = dest_dir / so_name
            with zf.open(member) as src, open(out, 'wb') as dst:
                shutil.copyfileobj(src, dst)
            extracted.append(out)
    return extracted


def inspect_apk(apk_path):
    """Return (package, min_sdk, abis) from an APK's binary AndroidManifest.xml and lib/ entries."""
    pkg = None
    min_sdk = None
    abis = set()
    with zipfile.ZipFile(apk_path) as zf:
        for info in zf.infolist():
            if info.filename.startswith('lib/') and info.filename.endswith('.so'):
                parts = info.filename.split('/')
                if len(parts) >= 3:
                    abis.add(parts[1])
        data = zf.read('AndroidManifest.xml')
    off = 8
    strings = []
    while off + 8 <= len(data):
        ctype, _hlen, csize = struct.unpack_from('<HHI', data, off)
        if csize == 0:
            break
        if ctype == 0x0001:  # RES_STRING_POOL_TYPE
            scount, _style_count, flags, sstart, _ = struct.unpack_from('<IIIII', data, off + 8)
            utf8 = bool(flags & (1 << 8))
            offsets = struct.unpack_from(f'<{scount}I', data, off + 28)
            base = off + sstart
            for o in offsets:
                p = base + o
                if utf8:
                    l1 = data[p]
                    p += 2 if (l1 & 0x80) else 1
                    l2 = data[p]
                    p += 2 if (l2 & 0x80) else 1
                    end = data.find(b'\x00', p)
                    strings.append(data[p:end].decode('utf-8', 'replace'))
                else:
                    l = struct.unpack_from('<H', data, p)[0]
                    p += 2
                    strings.append(data[p:p + l * 2].decode('utf-16le', 'replace'))
            break
        off += csize
    off = 8
    while off + 8 <= len(data):
        ctype, _hlen, csize = struct.unpack_from('<HHI', data, off)
        if csize == 0:
            break
        if ctype == 0x0102:  # START_ELEMENT
            _ns, name_idx = struct.unpack_from('<II', data, off + 16)
            attr_start, attr_size, attr_count = struct.unpack_from('<HHH', data, off + 24)
            tag = strings[name_idx] if name_idx < len(strings) else ''
            aoff = off + 16 + attr_start
            for i in range(attr_count):
                _ans, aname_i, raw_i, _vs, _res, _vt, vdata = struct.unpack_from(
                    '<IIIHBBi', data, aoff + i * attr_size)
                aname = strings[aname_i] if aname_i < len(strings) else ''
                if tag == 'manifest' and aname == 'package' and raw_i < len(strings):
                    pkg = strings[raw_i]
                elif tag == 'uses-sdk' and aname == 'minSdkVersion':
                    min_sdk = vdata
        off += csize
    return pkg, min_sdk, abis


def bake_apks(image, apk_dir):
    debugfs = find_tool('debugfs')
    e2fsck = find_tool('e2fsck')

    apks = sorted(p for p in apk_dir.iterdir() if p.is_file() and p.suffix.lower() == '.apk')
    if not apks:
        sys.exit(f'no .apk files found in {apk_dir}')

    # Validate Android 9 (API 28) + 32-bit ARM compatibility before modifying the image.
    compatible = []
    for apk in apks:
        pkg, min_sdk, abis = inspect_apk(apk)
        if min_sdk is not None and min_sdk > ANDROID_SDK_LEVEL:
            print(f'WARNING: skipping {apk.name} ({pkg or "unknown"}): requires API {min_sdk}, '
                  f'but superbird-android is Android 9 (API {ANDROID_SDK_LEVEL})')
            continue
        if abis and not (abis & {'armeabi-v7a', 'armeabi'}):
            print(f'WARNING: skipping {apk.name} ({pkg or "unknown"}): only has ABIs {sorted(abis)}, '
                  'needs armeabi-v7a/armeabi (32-bit ARM)')
            continue
        compatible.append(apk)
    apks = compatible
    if not apks:
        sys.exit('no compatible Android 9 (API <= 28, 32-bit ARM) .apk files to bake')

    if not path_exists_in_ext4(debugfs, image, '/app'):
        sys.exit(f'{image} does not look like a superbird-android system.raw (/app not found)')

    # Verify the image is clean before modifying.
    r = subprocess.run([e2fsck, '-fn', str(image)], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f'e2fsck failed before baking:\n{r.stdout}\n{r.stderr}')

    # Pre-remove existing target APKs first so their blocks are freed before writing larger updates.
    rm_cmds = []
    for apk in apks:
        name = safe_app_name(apk)
        apk_dst = f'/app/{name}/{name}.apk'
        if path_exists_in_ext4(debugfs, image, apk_dst):
            rm_cmds.append(f'rm {apk_dst}')
    if rm_cmds:
        run_debugfs(debugfs, image, rm_cmds, write=True)
        subprocess.run([e2fsck, '-fy', str(image)], capture_output=True, text=True)

    # Check free space in system.raw before writing (include 2 MiB headroom for metadata/xattrs).
    stats = subprocess.run([debugfs, '-R', 'stats', str(image)], capture_output=True, text=True).stdout
    m_fb = re.search(r'Free blocks:\s+(\d+)', stats)
    m_bs = re.search(r'Block size:\s+(\d+)', stats)
    if m_fb and m_bs:
        free_bytes = int(m_fb.group(1)) * int(m_bs.group(1))
        need_bytes = sum(a.stat().st_size for a in apks) + 2 * 1024 * 1024
        if need_bytes > free_bytes:
            sys.exit(f'not enough free space in {image.name}: APKs need ~{need_bytes / 1048576:.1f} MiB '
                     f'(including metadata), but only {free_bytes / 1048576:.1f} MiB is free.')

    verify_paths = []
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for apk in apks:
            name = safe_app_name(apk)
            app_dir = f'/app/{name}'
            apk_dst = f'{app_dir}/{name}.apk'
            print(f'== Baking {apk.name} -> {apk_dst}')

            cmds = []
            if not path_exists_in_ext4(debugfs, image, app_dir):
                cmds.append(f'mkdir {app_dir}')
            cmds += [
                f'set_inode_field {app_dir} uid 0',
                f'set_inode_field {app_dir} gid 0',
                f'set_inode_field {app_dir} mode 040755',
                f'ea_set {app_dir} security.selinux {SELINUX_SYSTEM_FILE}',
            ]
            verify_paths.append(app_dir)
            if path_exists_in_ext4(debugfs, image, apk_dst):
                cmds.append(f'rm {apk_dst}')
            cmds += [
                f'write "{apk.resolve()}" {apk_dst}',
                f'set_inode_field {apk_dst} uid 0',
                f'set_inode_field {apk_dst} gid 0',
                f'set_inode_field {apk_dst} mode 0100644',
                f'ea_set {apk_dst} security.selinux {SELINUX_SYSTEM_FILE}',
            ]
            verify_paths.append(apk_dst)

            lib_dir = tmp / name
            lib_dir.mkdir()
            libs = extract_arm_libs(apk, lib_dir)
            if libs:
                ext4_lib = f'{app_dir}/lib'
                ext4_arm = f'{app_dir}/lib/arm'
                for d in (ext4_lib, ext4_arm):
                    if not path_exists_in_ext4(debugfs, image, d):
                        cmds.append(f'mkdir {d}')
                    cmds += [
                        f'set_inode_field {d} uid 0',
                        f'set_inode_field {d} gid 0',
                        f'set_inode_field {d} mode 040755',
                        f'ea_set {d} security.selinux {SELINUX_SYSTEM_FILE}',
                    ]
                    verify_paths.append(d)
                for so in libs:
                    so_dst = f'{ext4_arm}/{so.name}'
                    if path_exists_in_ext4(debugfs, image, so_dst):
                        cmds.append(f'rm {so_dst}')
                    cmds += [
                        f'write "{so}" {so_dst}',
                        f'set_inode_field {so_dst} uid 0',
                        f'set_inode_field {so_dst} gid 0',
                        f'set_inode_field {so_dst} mode 0100644',
                        f'ea_set {so_dst} security.selinux {SELINUX_SYSTEM_FILE}',
                    ]
                    verify_paths.append(so_dst)
                print(f'   extracted {len(libs)} native lib(s) to {ext4_arm}/')

            res = run_debugfs(debugfs, image, cmds, write=True)
            if res.returncode != 0 or 'EXT2_ET_' in res.stderr or 'No space left' in res.stderr:
                sys.exit(f'debugfs failed for {apk.name}:\n{res.stdout}\n{res.stderr}')

    # Reclaim any EA blocks left over when replacing an existing file, then verify clean.
    r_fix = subprocess.run([e2fsck, '-fy', str(image)], capture_output=True, text=True)
    if r_fix.returncode not in (0, 1):
        sys.exit(f'e2fsck -fy failed after baking (rc={r_fix.returncode}):\n{r_fix.stdout}\n{r_fix.stderr}')
    r = subprocess.run([e2fsck, '-fn', str(image)], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f'e2fsck failed after baking:\n{r.stdout}\n{r.stderr}')

    # Verify every baked directory and file has the exact SELinux xattr (never unlabeled).
    missing_xattr = []
    for p in verify_paths:
        ev = subprocess.run([debugfs, '-R', f'ea_list {p}', str(image)],
                            capture_output=True, text=True)
        if 'security.selinux (26) = "u:object_r:system_file:s0\\000"' not in ev.stdout:
            missing_xattr.append(p)
    if missing_xattr:
        sys.exit('SELinux xattr missing (likely out of free blocks in system.raw) for:\n  ' +
                 '\n  '.join(missing_xattr))
    print(f'== e2fsck -fn: clean; SELinux labels verified on {len(verify_paths)} path(s)')


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--release', type=Path,
                        help='release folder (uses work/system.raw and updates manifest.json final_sha256)')
    parser.add_argument('--image', type=Path, help='path to system.raw (when not using --release)')
    parser.add_argument('--apks', type=Path, default=REPO / 'apks',
                        help='folder with .apk files to bake (default: apks/)')
    args = parser.parse_args()

    apk_dir = args.apks.resolve()
    if not apk_dir.is_dir():
        sys.exit(f'APK folder not found: {apk_dir}')

    if args.release:
        rel = args.release.resolve()
        image = rel / 'work' / 'system.raw'
        manifest_path = rel / 'manifest.json'
        if not image.is_file():
            sys.exit(f'{image} not found. Run "python3 flash.py prepare" in {rel} first.')
        bake_apks(image, apk_dir)
        new_sha = sha256_file(image)
        if manifest_path.is_file():
            manifest = json.loads(manifest_path.read_text())
            manifest['final_sha256'] = new_sha
            manifest_path.write_text(json.dumps(manifest, indent=1) + '\n')
            print(f'== Updated {manifest_path.name} final_sha256 -> {new_sha}')
        print(f'DONE: baked APKs into {image}')
        return

    if not args.image:
        sys.exit('pass --release <folder> or --image <system.raw>')
    bake_apks(args.image.resolve(), apk_dir)
    print(f'DONE: baked APKs into {args.image.resolve()}')


if __name__ == '__main__':
    main()
