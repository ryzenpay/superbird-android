#!/usr/bin/env python3
# Copyright (C) 2026 The PlayThing Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Download or update the .apk files listed in apks/sources.json.

Usage:
  python3 apks/update-apks.py
  python3 apks/update-apks.py --bake
  python3 apks/update-apks.py --bake --terbium

Edit apks/sources.json to add or remove F-Droid package IDs or direct APK URLs.
"""

import argparse
import hashlib
import json
import subprocess
import sys
import urllib.request
from pathlib import Path

APKS_DIR = Path(__file__).resolve().parent
REPO = APKS_DIR.parent
SOURCES = APKS_DIR / 'sources.json'
USER_AGENT = 'superbird-android-apk-updater/1.0'


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(1 << 20), b''):
            h.update(chunk)
    return h.hexdigest()


def fetch_json(url):
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def download_file(url, dest):
    tmp = dest.with_suffix(dest.suffix + '.part')
    req = urllib.request.Request(url, headers={'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, open(tmp, 'wb') as out:
            while True:
                chunk = resp.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
        tmp.replace(dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def update_fdroid(pkg):
    api_url = f'https://f-droid.org/api/v1/packages/{pkg}'
    meta = fetch_json(api_url)
    code = meta.get('suggestedVersionCode')
    if not code:
        packages = meta.get('packages') or []
        if not packages:
            raise RuntimeError(f'no packages returned by F-Droid for {pkg}')
        code = max(p['versionCode'] for p in packages)
    filename = f'{pkg}_{code}.apk'
    dest = APKS_DIR / filename
    if dest.is_file():
        print(f'  [up-to-date] {filename}')
        changed = False
    else:
        apk_url = f'https://f-droid.org/repo/{filename}'
        print(f'  [download]   {filename} <- {apk_url}')
        download_file(apk_url, dest)
        changed = True
    # Remove older versions of this F-Droid package in apks/.
    for old in APKS_DIR.glob(f'{pkg}_*.apk'):
        if old != dest:
            print(f'  [remove old] {old.name}')
            old.unlink()
    return changed


def update_url(filename, url):
    dest = APKS_DIR / filename
    old_sha = sha256_file(dest) if dest.is_file() else None
    tmp = APKS_DIR / (filename + '.new')
    try:
        download_file(url, tmp)
        new_sha = sha256_file(tmp)
        if old_sha == new_sha:
            tmp.unlink()
            print(f'  [up-to-date] {filename}')
            return False
        tmp.replace(dest)
        status = 'updated' if old_sha else 'download'
        print(f'  [{status:10s}] {filename} <- {url}')
        return True
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def find_latest_release():
    rel_root = REPO / 'out' / 'release'
    if not rel_root.is_dir():
        return None
    dirs = sorted((p for p in rel_root.iterdir() if p.is_dir() and (p / 'manifest.json').is_file()),
                  key=lambda p: p.stat().st_mtime, reverse=True)
    return dirs[0] if dirs else None


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--sources', type=Path, default=SOURCES,
                        help='JSON file listing F-Droid package IDs and direct URLs (default: apks/sources.json)')
    parser.add_argument('--bake', action='store_true',
                        help='bake updated APKs into the release work/system.raw via scripts/bake-apks.py')
    parser.add_argument('--terbium', action='store_true',
                        help='repack the Terbium zip after --bake via scripts/make-terbium.py')
    parser.add_argument('--release', type=Path,
                        help='release folder for --bake/--terbium (default: latest under out/release/)')
    args = parser.parse_args()

    cfg = json.loads(args.sources.read_text())
    any_changed = False

    fdroid_pkgs = cfg.get('fdroid', [])
    if fdroid_pkgs:
        print('== F-Droid APKs')
        for pkg in fdroid_pkgs:
            if update_fdroid(pkg):
                any_changed = True

    url_map = cfg.get('urls', {})
    if url_map:
        print('== Direct URL APKs')
        for filename, url in url_map.items():
            if update_url(filename, url):
                any_changed = True

    if args.bake or args.terbium:
        rel = args.release.resolve() if args.release else find_latest_release()
        if not rel:
            sys.exit('no release folder found under out/release/; pass --release <folder>')
        print(f'== Baking APKs into {rel}')
        subprocess.run([sys.executable, str(REPO / 'scripts' / 'bake-apks.py'),
                        '--release', str(rel), '--apks', str(APKS_DIR)], check=True)
        if args.terbium:
            out_zip = rel.parent / f'{rel.name}-terbium.zip'
            print(f'== Repacking Terbium zip: {out_zip}')
            subprocess.run([sys.executable, str(REPO / 'scripts' / 'make-terbium.py'),
                            '--release', str(rel), '--out', str(out_zip)], check=True)
    elif any_changed:
        print('APKs updated. Run with --bake (or --bake --terbium) to update your flashable image.')
    else:
        print('All APKs are already up to date.')


if __name__ == '__main__':
    main()
