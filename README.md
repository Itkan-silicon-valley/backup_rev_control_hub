# REV Control Hub Backup

Creates REV Hardware Client-style `.revbkp.zip` backups from a Control Hub.

The backup path uses ADB (the native Python `adb-shell` package) to pull files from `/sdcard/FIRST`, write
`Control HubManifest.json`, and zip the folder with a `.revbkp.zip` extension.

## Setup

If you don't have `pixi`, install it.

```bash
curl -fsSL https://pixi.sh/install.sh | bash
# open a new shell for settings to loads
```
then clone this repo.
```bash
git clone THIS_REPO
cd backup_rev_control_hub
```

## Backup Later When Connected

Wireless ADB is the default. Connect to the Control Hub Wi-Fi, then run:

```bash
pixi run backup
```

That uses `192.168.43.1:5555`.

If you get timeouts, disconnect wifi and reconnect again or use a USB connection.

USB backup:

```bash
pixi run backupusb
```

If USB backup fails with `LIBUSB_ERROR_ACCESS [-3]`, the Android SDK ADB
server may already be using the Control Hub USB interface. Stop it, then retry:

```bash
~/Library/Android/sdk/platform-tools/adb kill-server
pixi run backupusb
```

You can still pass options directly:

```bash
pixi run python backup_rev_control_hub.py backup --device-name "Control Hub 30618-RC"
```

## Restore

Validate a backup without connecting to the robot:

```bash
pixi run restore path/to/backup.revbkp.zip --dry-run
```

Restore wirelessly:

```bash
pixi run restore path/to/backup.revbkp.zip --yes
```

Restore over USB:

```bash
pixi run restoreusb path/to/backup.revbkp.zip --yes
```

Restore reads `Control HubManifest.json` from the zip and pushes only files
listed in `backedUpFiles`. Existing files with those paths on the robot may be
overwritten.
