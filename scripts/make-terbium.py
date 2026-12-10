#!/usr/bin/env python3
# Copyright (C) 2026 The PlayThing Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Build a Terbium (https://terbium.app/) flashable zip for superbird-android.

Terbium flashes a Spotify Car Thing from a Chromium-based browser (Chrome/Edge) over WebUSB on
Windows, macOS, or Linux. It reads meta.json (metadataVersion 2) from the root of a zip archive.

Usage:
  # From a local AOSP build (out/aosp/system.raw, boot-area.img, blobs.json):
  python3 scripts/make-terbium.py --version 0.2.0-beta

  # From an already-prepared release folder (manifest.json, system.raw.xz, boot-area.img):
  python3 scripts/make-terbium.py --release path/to/superbird-android-0.2.0-beta

  # Also generate a tiny restore-to-stock Terbium zip (restores stock bootcmd):
  python3 scripts/make-terbium.py --restore-only --out out/release/superbird-android-restore-stock-terbium.zip

Note on redistribution: the Terbium zip contains the assembled system.raw with the proprietary
Mali GPU driver and video decoder firmware patched in, because Terbium flashes the image directly
from the zip without downloading external blobs. Build it locally for your own Car Thing rather
than redistributing the assembled zip publicly (docs/release.md).
"""

import argparse
import json
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / 'scripts'))
sys.dont_write_bytecode = True
import flash  # noqa: E402

# Raw eMMC user-area LBAs (512-byte sectors) on the stock Car Thing layout (docs/boot.md).
# Using writeUserArea with raw LBAs works identically in both Terbium's default fastboot mode
# (mainline U-Boot) and vendor burn mode (Spotify U-Boot), without relying on MPT partition names.
ENV_LBA = flash.ENV_OFFSET // flash.SECTOR                        # 237568 (0x3a000, 116 MiB)
ENV_SECTORS = flash.ENV_SIZE // flash.SECTOR                      # 128 (0x80, 64 KiB)
SYSTEM_B_LBA = flash.SYSTEM_B[0] // flash.SECTOR                  # 1609816 (0x189058)
BOOT_AREA_LBA = (flash.SYSTEM_B[0] + flash.BOOT_AREA_OFFSET) // flash.SECTOR  # 2601136 (0x27b0b0)
ENV_ADDR = '0x08000000'


def install_meta(version, name=flash.PRODUCT):
    """Return the Terbium metadataVersion 2 dict for installing superbird-android."""
    # Update only cpt_boot and bootcmd inside the unit's existing 64 KiB stock U-Boot env so
    # unit-specific variables (panel_type, androidboot.dtbo_idx, serial#, ethaddr, active_slot)
    # stay intact. Terbium's fastboot translator maps "mmc dev 1 0" -> "mmc dev 0 0" automatically,
    # and vendor burn mode runs "mmc dev 1 0" natively.
    env_commands = [
        'mmc dev 1 0',
        f'mmc read {ENV_ADDR} 0x{ENV_LBA:x} 0x{ENV_SECTORS:x}',
        f'env import -d -c {ENV_ADDR} 0x{flash.ENV_SIZE:x}',
        f'setenv cpt_boot "{flash.CPT_BOOT}"',
        f'setenv bootcmd "{flash.BOOTCMD}"',
        f'env export -c -s 0x{flash.ENV_SIZE:x} {ENV_ADDR}',
        f'mmc write {ENV_ADDR} 0x{ENV_LBA:x} 0x{ENV_SECTORS:x}',
    ]
    for cmd in env_commands:
        if len(cmd) > flash.BULKCMD_MAX or '$' in cmd:
            raise ValueError(f'U-Boot bulkcmd exceeds {flash.BULKCMD_MAX} bytes or contains $: {cmd}')

    steps = [
        {
            'type': 'log',
            'value': f'Installing {name} {version} into slot B (system_b). Stock software in slot A stays intact.',
        },
        {
            'type': 'writeUserArea',
            'value': {
                'lba': SYSTEM_B_LBA,
                'data': {'filePath': 'system.raw'},
                'sparse': True,
            },
        },
        {
            'type': 'writeUserArea',
            'value': {
                'lba': BOOT_AREA_LBA,
                'data': {'filePath': 'boot-area.img'},
                'sparse': False,
            },
        },
        {
            'type': 'log',
            'value': 'Updating U-Boot boot command (hold preset 1 at power-on to boot stock)...',
        },
    ]
    for cmd in env_commands:
        steps.append({'type': 'bulkcmd', 'value': cmd})
    steps.append({
        'type': 'log',
        'value': f'Done! Disconnect the Car Thing and connect it through your USB-C hub to start {name}.',
    })

    return {
        'name': name,
        'version': version,
        'description': (f'{name} {version} (Android 9 Go) for the Spotify Car Thing. '
                        'Installs into stock slot B (system_b); hold preset 1 at power-on for stock.'),
        'metadataVersion': 2,
        'steps': steps,
    }


def restore_meta(name=flash.PRODUCT):
    """Return a Terbium metadataVersion 2 dict that restores the stock U-Boot bootcmd."""
    env_commands = [
        'mmc dev 1 0',
        f'mmc read {ENV_ADDR} 0x{ENV_LBA:x} 0x{ENV_SECTORS:x}',
        f'env import -d -c {ENV_ADDR} 0x{flash.ENV_SIZE:x}',
        'setenv cpt_boot',
        f'setenv bootcmd "{flash.BOOTCMD_STOCK}"',
        f'env export -c -s 0x{flash.ENV_SIZE:x} {ENV_ADDR}',
        f'mmc write {ENV_ADDR} 0x{ENV_LBA:x} 0x{ENV_SECTORS:x}',
    ]
    for cmd in env_commands:
        if len(cmd) > flash.BULKCMD_MAX or '$' in cmd:
            raise ValueError(f'U-Boot bulkcmd exceeds {flash.BULKCMD_MAX} bytes or contains $: {cmd}')

    steps = [
        {
            'type': 'log',
            'value': f'Restoring stock U-Boot boot command (removing {name} boot entry)...',
        },
    ]
    for cmd in env_commands:
        steps.append({'type': 'bulkcmd', 'value': cmd})
    steps.append({
        'type': 'log',
        'value': 'Done! The Car Thing will boot the stock software in slot A again.',
    })

    return {
        'name': f'{name} restore stock',
        'version': '1.0.0',
        'description': f'Restores the stock Spotify Car Thing U-Boot bootcmd (removes {name} from boot).',
        'metadataVersion': 2,
        'steps': steps,
    }


def write_terbium_zip(out_zip, system_raw, boot_area, version, name=flash.PRODUCT):
    """Write a Terbium-compatible zip archive (meta.json + system.raw + boot-area.img)."""
    out_zip = Path(out_zip)
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    meta = install_meta(version, name=name)
    tmp_zip = out_zip.with_suffix(out_zip.suffix + '.part')
    try:
        with zipfile.ZipFile(tmp_zip, 'w', compression=zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            zf.writestr('meta.json', json.dumps(meta, indent=2) + '\n')
            zf.write(system_raw, arcname='system.raw')
            zf.write(boot_area, arcname='boot-area.img')
        tmp_zip.replace(out_zip)
    except Exception:
        tmp_zip.unlink(missing_ok=True)
        raise
    return out_zip


def write_restore_zip(out_zip, name=flash.PRODUCT):
    """Write a Terbium-compatible restore-to-stock zip archive (meta.json only)."""
    out_zip = Path(out_zip)
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    meta = restore_meta(name=name)
    with zipfile.ZipFile(out_zip, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('meta.json', json.dumps(meta, indent=2) + '\n')
    return out_zip


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--version', help='version string (required when building from --build)')
    parser.add_argument('--build', type=Path, default=REPO / 'out/aosp',
                        help='AOSP build output folder with system.raw, boot-area.img, blobs.json')
    parser.add_argument('--release', type=Path,
                        help='release folder with manifest.json, system.raw.xz, boot-area.img')
    parser.add_argument('--out', type=Path,
                        help='output zip path (default: out/release/<name>-<version>-terbium.zip)')
    parser.add_argument('--cache', type=Path, default=REPO / 'out/release/.cache',
                        help='cache folder for downloaded blobs')
    parser.add_argument('--restore-only', action='store_true',
                        help='only write the restore-to-stock Terbium zip')
    args = parser.parse_args()

    if args.restore_only:
        out_zip = args.out or (REPO / 'out/release' / f'{flash.PRODUCT.lower()}-restore-stock-terbium.zip')
        write_restore_zip(out_zip)
        print(f'terbium restore zip: {out_zip}')
        return

    if args.release:
        rel = args.release.resolve()
        flash.HERE_IMAGES = rel
        flash.WORK = rel / 'work'
        flash.CACHE = rel / '.cache'
        system_raw, manifest = flash.prepare(rel)
        version = args.version or manifest.get('version', 'dev')
        name = manifest.get('name', flash.PRODUCT)
        out_zip = args.out or (rel / f'{name.lower()}-{version}-terbium.zip')
        write_terbium_zip(out_zip, system_raw, rel / 'boot-area.img', version, name=name)
        print(f'terbium zip: {out_zip}')
        return

    if not args.version:
        sys.exit('pass --version <version> (with --build) or --release <folder>')

    system_raw = args.build / 'system.raw'
    boot_area = args.build / 'boot-area.img'
    blobs_json = json.loads((args.build / 'blobs.json').read_text())
    if flash.sha256_file(system_raw) != blobs_json['image_sha256']:
        sys.exit('system.raw is not the image of blobs.json: run scripts/build-image.sh again')
    if boot_area.stat().st_size != flash.BOOT_AREA_SIZE:
        sys.exit('boot-area.img has the wrong size')

    out_zip = args.out or (REPO / 'out/release' / f'{flash.PRODUCT.lower()}-{args.version}-terbium.zip')
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_zip.parent) as tmp:
        work = Path(tmp) / 'system.raw'
        shutil.copyfile(system_raw, work)
        flash.add_files(work, blobs_json['files'], args.cache)
        write_terbium_zip(out_zip, work, boot_area, args.version)
    print(f'terbium zip: {out_zip}')


if __name__ == '__main__':
    main()
