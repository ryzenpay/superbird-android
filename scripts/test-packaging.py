#!/usr/bin/env python3
# Copyright (C) 2026 The PlayThing Authors
# SPDX-License-Identifier: GPL-3.0-or-later
"""Quick self-test for Terbium packaging, APK inspection, and XML manifests."""

import importlib.util
import json
import py_compile
import sys
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent


def load_mod(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def main():
    # 1. Python syntax check on all custom scripts.
    for p in (
        'scripts/flash.py',
        'scripts/make-release.py',
        'scripts/make-terbium.py',
        'scripts/bake-apks.py',
        'scripts/install-apks.py',
        'scripts/setup.py',
        'apks/update-apks.py',
    ):
        py_compile.compile(str(REPO / p), doraise=True)
    print('py_compile: OK')

    # 2. XML well-formedness for CptManager and permissions.
    for p in (
        'device/spotify/superbird/apps/CptManager/AndroidManifest.xml',
        'device/spotify/superbird/apps/CptManager/res/values/strings.xml',
        'device/spotify/superbird/permissions/default-permissions-manager.xml',
    ):
        ET.parse(REPO / p)
    print('XML manifests: OK')

    # 3. Terbium meta.json parity + LBA math + zip round-trip.
    sys.path.insert(0, str(REPO / 'scripts'))
    import flash  # noqa: E402
    mt = load_mod('make_terbium', REPO / 'scripts/make-terbium.py')

    assert mt.ENV_LBA * 512 == 116 * 1024 * 1024
    assert mt.ENV_SECTORS * 512 == 0x10000
    assert mt.SYSTEM_B_LBA * 512 == 0x3120b000
    assert mt.BOOT_AREA_LBA * 512 == 0x3120b000 + 0x1e40b000

    m1 = mt.install_meta('0.2.0-beta')
    m2 = flash.terbium_meta('0.2.0-beta')
    assert m1 == m2, 'install meta mismatch between make-terbium.py and flash.py'
    r1 = mt.restore_meta()
    r2 = flash.terbium_meta('1.0.0', restore=True)
    assert r1 == r2, 'restore meta mismatch between make-terbium.py and flash.py'

    allowed = {'log', 'wait', 'writeUserArea', 'writeBootPartition', 'restorePartition', 'writeEnv', 'bulkcmd'}
    for meta in (m1, r1):
        assert meta['metadataVersion'] in (1, 2)
        for s in meta['steps']:
            assert s['type'] in allowed
            if s['type'] == 'bulkcmd':
                assert len(s['value']) <= 127
                assert '$' not in s['value']

    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'system.raw').write_bytes(b'\x00' * 4096)
        (tmp / 'boot-area.img').write_bytes(b'\x55' * 4096)
        izip = mt.write_terbium_zip(tmp / 'install.zip', tmp / 'system.raw', tmp / 'boot-area.img', '0.2.0-beta')
        rzip = mt.write_restore_zip(tmp / 'restore.zip')
        with zipfile.ZipFile(izip) as zf:
            assert set(zf.namelist()) == {'meta.json', 'system.raw', 'boot-area.img'}
            for info in zf.infolist():
                assert info.compress_type in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            parsed = json.loads(zf.read('meta.json'))
            assert parsed == m1
        with zipfile.ZipFile(rzip) as zf:
            assert set(zf.namelist()) == {'meta.json'}
    print('Terbium meta & zip: OK')

    # 4. Check apks/sources.json is valid JSON.
    cfg = json.loads((REPO / 'apks/sources.json').read_text())
    assert isinstance(cfg.get('fdroid', []), list)
    assert isinstance(cfg.get('urls', {}), dict)
    assert isinstance(cfg.get('local', {}), dict)
    print('apks/sources.json: OK')

    print('ALL PACKAGING TESTS PASSED')


if __name__ == '__main__':
    main()
