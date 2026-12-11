#!/usr/bin/env python3
# Copyright (C) 2026 The PlayThing Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""One-command setup for superbird-android: download release, prepare blobs, bake apks/, and pack Terbium zip.

Usage:
  python3 scripts/setup.py                   # download/prepare release, bake apks/, pack Terbium zip
  python3 scripts/setup.py --install         # same, then run flash.py install over USB
  python3 scripts/setup.py --update-apks     # also run apks/update-apks.py first
  python3 scripts/setup.py --no-apks         # skip baking apks/
  python3 scripts/setup.py --no-terbium      # skip packing Terbium zip
"""

import argparse
import ctypes.util
import json
import os
import shutil
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
OUT_RELEASE = REPO / 'out' / 'release'
APKS_DIR = REPO / 'apks'
RELEASES_API = 'https://api.github.com/repos/tatujan/superbird-android/releases'
USER_AGENT = 'superbird-android-setup/1.0'


def has_libusb():
    if ctypes.util.find_library('usb-1.0'):
        return True
    for p in (
        '/opt/homebrew/lib/libusb-1.0.dylib',
        '/usr/local/lib/libusb-1.0.dylib',
        '/usr/lib/x86_64-linux-gnu/libusb-1.0.so.0',
        '/usr/lib/aarch64-linux-gnu/libusb-1.0.so.0',
    ):
        if os.path.exists(p):
            return True
    return False


def has_e2fsprogs():
    for name in ('debugfs', 'e2fsck'):
        found = any(
            c and os.path.isfile(c) and os.access(c, os.X_OK)
            for c in (
                shutil.which(name),
                f'/opt/homebrew/opt/e2fsprogs/sbin/{name}',
                f'/usr/local/opt/e2fsprogs/sbin/{name}',
                f'/sbin/{name}',
                f'/usr/sbin/{name}',
            )
        )
        if not found:
            return False
    return True


def find_existing_release():
    if not OUT_RELEASE.is_dir():
        return None
    dirs = sorted(
        (p for p in OUT_RELEASE.iterdir()
         if p.is_dir() and (p / 'manifest.json').is_file() and (p / 'boot-area.img').is_file()),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    return dirs[0] if dirs else None


def download_latest_release():
    print('== Fetching latest superbird-android release metadata from GitHub')
    req = urllib.request.Request(RELEASES_API, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        releases = json.loads(resp.read().decode())
    asset = None
    for rel in releases:
        for a in rel.get('assets', []):
            name = a.get('name', '')
            if name.startswith('superbird-android-') and name.endswith('.zip'):
                asset = a
                break
        if asset:
            break
    if not asset:
        sys.exit('could not find a superbird-android-*.zip release asset on GitHub')

    OUT_RELEASE.mkdir(parents=True, exist_ok=True)
    zip_path = OUT_RELEASE / asset['name']
    if not zip_path.is_file() or zip_path.stat().st_size != asset.get('size'):
        url = asset['browser_download_url']
        print(f'== Downloading {asset["name"]} ({asset["size"] / 1048576:.1f} MiB)')
        tmp = zip_path.with_suffix('.zip.part')
        req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
        try:
            with urllib.request.urlopen(req, timeout=300) as resp, open(tmp, 'wb') as out:
                done = 0
                total = asset.get('size') or 0
                while True:
                    chunk = resp.read(1 << 20)
                    if not chunk:
                        break
                    out.write(chunk)
                    done += len(chunk)
                    if total:
                        print(f'\r  {done / 1048576:.1f}/{total / 1048576:.1f} MiB ({done * 100 // total}%)',
                              end='', flush=True)
            print()
            tmp.replace(zip_path)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    print(f'== Unpacking {zip_path.name}')
    with zipfile.ZipFile(zip_path) as zf:
        zf.extractall(OUT_RELEASE)
    rel_dir = OUT_RELEASE / zip_path.stem
    if not rel_dir.is_dir():
        rel_dir = find_existing_release()
    if not rel_dir:
        sys.exit(f'unpacked {zip_path.name}, but could not locate release folder under {OUT_RELEASE}')
    return rel_dir


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--release', type=Path, help='use an existing unpacked release folder')
    parser.add_argument('--update-apks', action='store_true',
                        help='run apks/update-apks.py before baking')
    parser.add_argument('--no-apks', action='store_true', help='skip baking apks/*.apk')
    parser.add_argument('--no-terbium', action='store_true', help='skip packing the Terbium zip')
    parser.add_argument('--install', action='store_true',
                        help='run flash.py install over USB after preparing')
    args = parser.parse_args()

    # 1. Check prerequisites upfront.
    if args.install:
        if sys.platform not in ('darwin', 'linux'):
            sys.exit('USB flashing (--install) requires macOS or Linux. '
                     'Omit --install to generate a Terbium zip for https://terbium.app/ on Windows.')
        if not has_libusb():
            hint = 'brew install libusb' if sys.platform == 'darwin' else 'sudo apt install libusb-1.0-0'
            sys.exit(f'libusb not found. Install it first: {hint}')

    if args.update_apks:
        subprocess.run([sys.executable, str(APKS_DIR / 'update-apks.py')], check=True)

    apks = []
    if not args.no_apks and APKS_DIR.is_dir():
        apks = sorted(p for p in APKS_DIR.iterdir() if p.is_file() and p.suffix.lower() == '.apk')
    if apks and not has_e2fsprogs():
        hint = 'brew install e2fsprogs' if sys.platform == 'darwin' else 'sudo apt install e2fsprogs'
        sys.exit(f'e2fsprogs (debugfs/e2fsck) is needed to bake {len(apks)} APK(s). '
                 f'Install it first: {hint}\n(Or pass --no-apks to skip baking APKs.)')

    # 2. Locate or download release.
    rel_dir = args.release.resolve() if args.release else (find_existing_release() or download_latest_release())
    print(f'== Release folder: {rel_dir}')

    # 3. Sync our repo's updated scripts/flash.py into the release folder.
    shutil.copy2(REPO / 'scripts' / 'flash.py', rel_dir / 'flash.py')

    # 4. Prepare base image (downloads blobs and verifies SHA-256).
    print('== Preparing base image')
    subprocess.run([sys.executable, str(rel_dir / 'flash.py'), 'prepare'], check=True)

    # 5. Bake APKs from apks/ if present.
    if apks:
        print(f'== Baking {len(apks)} APK(s) from apks/')
        subprocess.run([sys.executable, str(REPO / 'scripts' / 'bake-apks.py'),
                        '--release', str(rel_dir), '--apks', str(APKS_DIR)], check=True)

    # 6. Pack Terbium zip.
    terbium_zip = None
    if not args.no_terbium:
        terbium_zip = rel_dir.parent / f'{rel_dir.name}-terbium.zip'
        print(f'== Packing Terbium zip: {terbium_zip}')
        subprocess.run([sys.executable, str(REPO / 'scripts' / 'make-terbium.py'),
                        '--release', str(rel_dir), '--out', str(terbium_zip)], check=True)

    # 7. Optionally launch interactive USB install.
    if args.install:
        print('== Launching flash.py install')
        subprocess.run([sys.executable, str(rel_dir / 'flash.py'), 'install'], cwd=rel_dir, check=True)
        return

    print()
    print('DONE! Ready to flash:')
    if terbium_zip:
        print(f'  Terbium (https://terbium.app/): {terbium_zip}')
    print(f'  USB CLI (macOS/Linux):          cd {rel_dir} && python3 flash.py install')


if __name__ == '__main__':
    main()
