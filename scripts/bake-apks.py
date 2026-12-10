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
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SELINUX_SYSTEM_FILE = 'u:object_r:system_file:s0\\000'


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


def bake_apks(image, apk_dir):
    debugfs = find_tool('debugfs')
    e2fsck = find_tool('e2fsck')

    apks = sorted(p for p in apk_dir.iterdir() if p.is_file() and p.suffix.lower() == '.apk')
    if not apks:
        sys.exit(f'no .apk files found in {apk_dir}')

    if not path_exists_in_ext4(debugfs, image, '/app'):
        sys.exit(f'{image} does not look like a superbird-android system.raw (/app not found)')

    # Verify the image is clean before modifying.
    r = subprocess.run([e2fsck, '-fn', str(image)], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f'e2fsck failed before baking:\n{r.stdout}\n{r.stderr}')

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
            if path_exists_in_ext4(debugfs, image, apk_dst):
                cmds.append(f'rm {apk_dst}')
            cmds += [
                f'write "{apk.resolve()}" {apk_dst}',
                f'set_inode_field {apk_dst} uid 0',
                f'set_inode_field {apk_dst} gid 0',
                f'set_inode_field {apk_dst} mode 0100644',
                f'ea_set {apk_dst} security.selinux {SELINUX_SYSTEM_FILE}',
            ]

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
    print('== e2fsck -fn: clean')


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
