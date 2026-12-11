#!/usr/bin/env python3
# Copyright (C) 2026 The PlayThing Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Bake .apk files from apks/ directly into a prepared system.raw ext4 image (no AOSP rebuild).

Each compatible APK (Android 9 / API <= 28, 32-bit ARM or pure Java) is placed at
/app/<AppDir>/<AppDir>.apk with uid/gid 0, standard modes (0755/0644), and the exact SELinux
security.selinux xattr (u:object_r:system_file:s0) used by /app/Droidify.

If an APK needs native library extraction (extractNativeLibs != false, or uncompressed .so libs
are not 4096-byte page aligned), its 32-bit ARM (.so) libraries are extracted to
/app/<AppDir>/lib/arm/.

With --release:
  - Preserves a clean work/system.base.raw (and base_final_sha256 in manifest.json) so every bake
    starts from a spotless base image: deleted/upgraded APKs never leave orphans or dirty blocks,
    Terbium zips stay small, and `flash.py prepare` stays repeatable.
  - Updates manifest.json's final_sha256 so `flash.py install` and `flash.py terbium` accept the
    baked work/system.raw.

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
        return subprocess.run(argv, capture_output=True, text=True)
    finally:
        os.unlink(cmd_file)


def path_exists_in_ext4(debugfs, image, ext4_path):
    r = subprocess.run([debugfs, '-R', f'stat {ext4_path}', str(image)],
                       capture_output=True, text=True)
    return 'Inode:' in r.stdout


def apk_arm_libs_aligned_stored(apk_path):
    """True if all 32-bit ARM .so files in the APK are uncompressed and 4096-byte page aligned."""
    with open(apk_path, 'rb') as f:
        with zipfile.ZipFile(f) as zf:
            found = False
            for info in zf.infolist():
                if not info.filename.endswith('.so'):
                    continue
                if not (info.filename.startswith('lib/armeabi-v7a/') or
                        info.filename.startswith('lib/armeabi/')):
                    continue
                found = True
                if info.compress_type != zipfile.ZIP_STORED:
                    return False
                f.seek(info.header_offset)
                hdr = f.read(30)
                if len(hdr) < 30:
                    return False
                fnlen, exlen = struct.unpack_from('<HH', hdr, 26)
                data_off = info.header_offset + 30 + fnlen + exlen
                if data_off % 4096 != 0:
                    return False
            return found


def inspect_apk(apk_path):
    """Return dict(package, min_sdk, abis, extract_native_libs, arm_libs_direct) for an APK."""
    pkg = None
    min_sdk = None
    extract_native_libs = True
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
                elif tag == 'application' and aname == 'extractNativeLibs':
                    extract_native_libs = (vdata != 0)
        off += csize
    arm_direct = (not extract_native_libs) and apk_arm_libs_aligned_stored(apk_path)
    return {
        'package': pkg,
        'min_sdk': min_sdk,
        'abis': abis,
        'extract_native_libs': extract_native_libs,
        'arm_libs_direct': arm_direct,
    }


def check_apk_compatible(apk_path):
    """Return (ok, reason, info_dict) for Android 9 (API 28) 32-bit ARM compatibility."""
    try:
        info = inspect_apk(apk_path)
    except (zipfile.BadZipFile, KeyError, struct.error) as e:
        return False, f'invalid APK ({e})', {}
    min_sdk = info['min_sdk']
    abis = info['abis']
    if min_sdk is not None and min_sdk > ANDROID_SDK_LEVEL:
        return False, (f'requires API {min_sdk}, but superbird-android is '
                       f'Android 9 (API {ANDROID_SDK_LEVEL})'), info
    if abis and not (abis & {'armeabi-v7a', 'armeabi'}):
        return False, f'only has ABIs {sorted(abis)}, needs armeabi-v7a/armeabi (32-bit ARM)', info
    return True, None, info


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
        print(f'== No .apk files in {apk_dir}; keeping base image as-is')
        return 0

    # Validate Android 9 (API 28) + 32-bit ARM compatibility before modifying the image.
    compatible = []
    for apk in apks:
        ok, reason, info = check_apk_compatible(apk)
        if not ok:
            print(f'WARNING: skipping {apk.name} ({info.get("package") or "unknown"}): {reason}')
            continue
        compatible.append((apk, info))
    if not compatible:
        sys.exit('no compatible Android 9 (API <= 28, 32-bit ARM) .apk files to bake')

    if not path_exists_in_ext4(debugfs, image, '/app'):
        sys.exit(f'{image} does not look like a superbird-android system.raw (/app not found)')

    # Verify the image is clean before modifying.
    r = subprocess.run([e2fsck, '-fn', str(image)], capture_output=True, text=True)
    if r.returncode != 0:
        sys.exit(f'e2fsck failed before baking:\n{r.stdout}\n{r.stderr}')

    # Pre-extract any native libs that need extraction so we know exact total space needed.
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        plan = []
        extra_lib_bytes = 0
        for apk, info in compatible:
            name = safe_app_name(apk)
            libs = []
            if info['abis'] and not info['arm_libs_direct']:
                lib_dir = tmp / name
                lib_dir.mkdir()
                libs = extract_arm_libs(apk, lib_dir)
                extra_lib_bytes += sum(so.stat().st_size for so in libs)
            plan.append((apk, info, name, libs))

        # Pre-remove existing target APKs first so their blocks are freed before writing updates.
        rm_cmds = []
        for _apk, _info, name, _libs in plan:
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
            need_bytes = sum(a.stat().st_size for a, _, _, _ in plan) + extra_lib_bytes + 2 * 1024 * 1024
            if need_bytes > free_bytes:
                sys.exit(f'not enough free space in {image.name}: APKs + libs need '
                         f'~{need_bytes / 1048576:.1f} MiB (including metadata), '
                         f'but only {free_bytes / 1048576:.1f} MiB is free.')

        verify_paths = []
        for apk, info, name, libs in plan:
            app_dir = f'/app/{name}'
            apk_dst = f'{app_dir}/{name}.apk'
            note = ' (extractNativeLibs=false, using in-APK libs)' if info['arm_libs_direct'] else ''
            print(f'== Baking {apk.name} -> {apk_dst}{note}')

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
            if res.returncode != 0 or 'EXT2_ET_' in res.stderr or 'No space' in res.stderr:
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
    return len(plan)


def ensure_clean_base(rel, manifest):
    """Ensure work/system.base.raw holds the clean unbaked release image, and return its path."""
    work_dir = rel / 'work'
    work_dir.mkdir(exist_ok=True)
    base_img = work_dir / 'system.base.raw'
    cur_img = work_dir / 'system.raw'
    base_sha = manifest.get('base_final_sha256') or manifest.get('final_sha256')

    if base_img.is_file() and sha256_file(base_img) == base_sha:
        return base_img, base_sha

    if cur_img.is_file() and sha256_file(cur_img) == base_sha:
        print('== Saving clean base image -> work/system.base.raw')
        shutil.copyfile(cur_img, base_img)
        return base_img, base_sha

    # Re-create clean base from system.raw.xz + blobs using scripts/flash.py prepare.
    print('== Rebuilding clean base image (work/system.base.raw) from system.raw.xz')
    sys.path.insert(0, str(REPO / 'scripts'))
    sys.dont_write_bytecode = True
    import flash  # noqa: E402
    flash.HERE_IMAGES = rel
    flash.WORK = work_dir
    flash.CACHE = rel / '.cache'
    # Temporarily restore original base_sha if manifest already had it.
    if 'base_final_sha256' in manifest:
        manifest['final_sha256'] = manifest['base_final_sha256']
        (rel / 'manifest.json').write_text(json.dumps(manifest, indent=1) + '\n')
    if cur_img.is_file():
        cur_img.unlink()
    prepared, fresh_manifest = flash.prepare(rel)
    base_sha = fresh_manifest['final_sha256']
    shutil.copyfile(prepared, base_img)
    return base_img, base_sha


def main():
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    parser.add_argument('--release', type=Path,
                        help='release folder (bakes from work/system.base.raw -> work/system.raw and updates manifest.json)')
    parser.add_argument('--image', type=Path, help='path to system.raw (when not using --release)')
    parser.add_argument('--apks', type=Path, default=REPO / 'apks',
                        help='folder with .apk files to bake (default: apks/)')
    args = parser.parse_args()

    apk_dir = args.apks.resolve()
    if not apk_dir.is_dir():
        sys.exit(f'APK folder not found: {apk_dir}')

    if args.release:
        rel = args.release.resolve()
        manifest_path = rel / 'manifest.json'
        if not manifest_path.is_file():
            sys.exit(f'{manifest_path} not found')
        manifest = json.loads(manifest_path.read_text())
        if 'base_final_sha256' not in manifest:
            manifest['base_final_sha256'] = manifest['final_sha256']
        base_img, base_sha = ensure_clean_base(rel, manifest)
        manifest['base_final_sha256'] = base_sha

        image = rel / 'work' / 'system.raw'
        print('== Starting from clean work/system.base.raw')
        shutil.copyfile(base_img, image)
        count = bake_apks(image, apk_dir)
        new_sha = sha256_file(image) if count else base_sha
        manifest['final_sha256'] = new_sha
        manifest_path.write_text(json.dumps(manifest, indent=1) + '\n')
        print(f'== Updated {manifest_path.name} final_sha256 -> {new_sha}')
        print(f'DONE: baked {count} APK(s) into {image}')
        return

    if not args.image:
        sys.exit('pass --release <folder> or --image <system.raw>')
    bake_apks(args.image.resolve(), apk_dir)
    print(f'DONE: baked APKs into {args.image.resolve()}')


if __name__ == '__main__':
    main()
