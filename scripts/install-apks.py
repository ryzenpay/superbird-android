#!/usr/bin/env python3
# Copyright (C) 2026 The PlayThing Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Install all .apk files dropped in apks/ onto a running Car Thing over ADB.

Usage:
  python3 scripts/install-apks.py [--apks apks] [--host <car-thing-ip>] [--serial <adb-serial>]
"""

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--apks', type=Path, default=REPO / 'apks',
                        help='folder containing .apk files (default: apks/)')
    parser.add_argument('--host', help='Car Thing IP address for ADB over TCP (port 5555)')
    parser.add_argument('--serial', help='adb device serial (optional)')
    args = parser.parse_args()

    apk_dir = args.apks.resolve()
    if not apk_dir.is_dir():
        sys.exit(f'APK folder not found: {apk_dir}')
    apks = sorted(p for p in apk_dir.iterdir() if p.is_file() and p.suffix.lower() == '.apk')
    if not apks:
        sys.exit(f'no .apk files found in {apk_dir}')

    adb = shutil.which('adb')
    if not adb:
        sys.exit('adb not found in PATH. Install Android platform-tools and try again.')

    if args.host:
        target = args.host if ':' in args.host else f'{args.host}:5555'
        print(f'== Connecting to {target}')
        subprocess.run([adb, 'connect', target], check=True)

    adb_cmd = [adb] + (['-s', args.serial] if args.serial else [])
    failed = []
    for i, apk in enumerate(apks, 1):
        print(f'== [{i}/{len(apks)}] Installing {apk.name}')
        r = subprocess.run(adb_cmd + ['install', '-r', str(apk)])
        if r.returncode != 0:
            failed.append(apk.name)

    if failed:
        sys.exit('failed to install: ' + ', '.join(failed))
    print(f'DONE: installed {len(apks)} APK(s).')


if __name__ == '__main__':
    main()
