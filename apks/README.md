# Extra APKs (`apks/`)

Drop any Android 9 (32-bit ARM / `armeabi-v7a` or architecture-independent) `.apk` files into this
folder. Git ignores `*.apk` files placed here.

## Updating APKs automatically

List F-Droid package IDs or direct APK URLs in `apks/sources.json`, then run:

```sh
python3 apks/update-apks.py                  # download/update all APKs in sources.json
python3 apks/update-apks.py --bake           # update APKs and bake into work/system.raw
python3 apks/update-apks.py --bake --terbium # update, bake, and repack the Terbium zip
```

## Ways to install APKs

1. **Bundled into the image (before building):**
   Drop `.apk` files into `apks/` and build the image (`scripts/aosp.sh /src/scripts/build-image.sh`).
   The build copies them into `/vendor/preinstall/`, and the **App manager** automatically installs
   them on first boot (without prompts; you can still uninstall or update them normally later).

2. **On the device after flashing (no computer needed):**
   Copy `.apk` files onto a USB flash drive (either in the root or in an `apks/` folder) and plug it
   into your Car Thing's USB-C hub — or place them in `/sdcard/apks/` or `/sdcard/Download/`.
   Open **App manager** on the Car Thing, select **Install APK**, and pick any APK to install it
   silently with the knob or touch.

3. **From a computer after flashing (over ADB):**
   Drop `.apk` files into `apks/` and run:
   ```sh
   python3 scripts/install-apks.py --host <car-thing-ip>
   ```
   (Or `python3 flash.py install-apks --host <car-thing-ip>` inside a release folder.)
