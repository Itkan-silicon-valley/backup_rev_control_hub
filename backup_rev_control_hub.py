#!/usr/bin/env python3
import argparse
import datetime as dt
import json
import os
import posixpath
import shlex
import stat as stat_mod
import sys
import tempfile
import zipfile
from pathlib import Path

from adb_shell.adb_device import AdbDeviceTcp, AdbDeviceUsb
from adb_shell.auth.sign_pythonrsa import PythonRSASigner


FIRST_ROOT = "/sdcard/FIRST"
BACKUP_SETS = [
    ("blocks", ["blk", "js"], True),
    ("java", ["java"], True),
    ("", ["xml"], False),
    ("webcamcalibrations", ["xml"], True),
    ("tflitemodels", [], True),
    ("ExternalLibraries", [], True),
    ("sounds", [], True),
    ("settings", [], True),
    ("data", [], True),
]


def text(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).decode("utf-8", errors="replace")
    return str(value)


def load_signers(key_paths):
    signers = []
    for key_path in key_paths:
        private_path = Path(key_path).expanduser()
        if not private_path.exists():
            continue
        public_path = private_path.with_name(private_path.name + ".pub")
        public = public_path.read_text(encoding="utf-8") if public_path.exists() else ""
        private = private_path.read_text(encoding="utf-8")
        signers.append(PythonRSASigner(public, private))
    return signers


def connect_device(args):
    if args.transport == "tcp":
        device = AdbDeviceTcp(args.host, args.port, default_transport_timeout_s=args.transport_timeout)
    else:
        device = AdbDeviceUsb(serial=args.serial, default_transport_timeout_s=args.transport_timeout)

    signers = load_signers(args.adb_key)
    if not device.connect(
        rsa_keys=signers or None,
        auth_timeout_s=args.auth_timeout,
        read_timeout_s=args.read_timeout,
    ):
        raise RuntimeError("Could not connect to the Control Hub with adb_shell.")
    return device


def shell(device, command, *, read_timeout=10.0):
    output = device.shell(command, read_timeout_s=read_timeout)
    return text(output)


def quote_remote(path):
    return shlex.quote(path)


def get_device_name(device, read_timeout):
    for prop in ("persist.ftcandroid.device_name", "net.hostname", "ro.product.model"):
        value = shell(device, f"getprop {prop}", read_timeout=read_timeout).strip()
        if value:
            return value
    return "Control Hub"


def rev_timestamp():
    now = dt.datetime.now()
    return (
        f"{now.month}-{now.day}-{now.year}-"
        f"{now.hour}.{now.minute}.{now.second}.{now.microsecond // 1000}"
    )


def remote_stat(device, path, read_timeout):
    try:
        return device.stat(path, read_timeout_s=read_timeout)
    except Exception:
        return None


def file_mode(info):
    if hasattr(info, "mode"):
        return info.mode
    return info[0]


def remote_is_dir(device, path, read_timeout):
    info = remote_stat(device, path, read_timeout)
    return bool(info and stat_mod.S_ISDIR(file_mode(info)))


def list_remote_files(device, remote_dir, extensions, recursive, read_timeout):
    if not remote_is_dir(device, remote_dir, read_timeout):
        return []

    filter_by_extension = bool(extensions)
    result = []
    for entry in device.list(remote_dir, read_timeout_s=read_timeout):
        name = text(entry.filename)
        if name in (".", ".."):
            continue

        remote_path = posixpath.join(remote_dir, name)
        if stat_mod.S_ISREG(file_mode(entry)):
            if filter_by_extension and name.rsplit(".", 1)[-1] not in extensions:
                continue
            result.append((remote_path, entry.mtime))
        elif recursive and stat_mod.S_ISDIR(file_mode(entry)):
            result.extend(list_remote_files(device, remote_path, extensions, recursive, read_timeout))
    return result


def remote_mtime_text(device, remote_path, read_timeout):
    return shell(device, f"date -r {quote_remote(remote_path)}", read_timeout=read_timeout).strip()


def local_relative_path(remote_path):
    rel = posixpath.relpath(remote_path, FIRST_ROOT)
    return Path(*rel.split("/"))


def validate_remote_path(remote_path):
    normalized = posixpath.normpath(remote_path)
    if not normalized.startswith(FIRST_ROOT + "/"):
        raise RuntimeError(f"Refusing to restore path outside {FIRST_ROOT}: {remote_path}")
    return normalized


def pull_file(device, remote_path, mtime, backup_dir, read_timeout):
    local_path = backup_dir / local_relative_path(remote_path)
    local_path.parent.mkdir(parents=True, exist_ok=True)
    device.pull(remote_path, str(local_path), read_timeout_s=read_timeout)
    if mtime:
        os.utime(local_path, (mtime, mtime))
    return local_path


def write_manifest(backup_dir, device_type, device_name, backed_up_files, modified_times):
    manifest = {
        "backedUpFiles": backed_up_files,
        "deviceName": device_name,
        "modifiedTimes": modified_times,
    }
    manifest_path = backup_dir / f"{device_type}Manifest.json"
    manifest_path.write_text(json.dumps(manifest, separators=(",", ":")), encoding="utf-8")


def zip_backup(backup_dir, zip_path):
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(backup_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(backup_dir).as_posix())


def create_backup(device, output_dir, device_name, device_type, read_timeout):
    output_dir.mkdir(parents=True, exist_ok=True)
    base_name = f"{device_name}_{rev_timestamp()}.revbkp"
    zip_path = output_dir / f"{base_name}.zip"

    with tempfile.TemporaryDirectory(prefix="revbkp-") as temp:
        backup_dir = Path(temp) / base_name
        backup_dir.mkdir()

        backed_up_files = []
        modified_times = []
        for subdir, extensions, recursive in BACKUP_SETS:
            remote_dir = posixpath.join(FIRST_ROOT, subdir) if subdir else FIRST_ROOT
            for remote_path, mtime in list_remote_files(device, remote_dir, extensions, recursive, read_timeout):
                print(f"pull {remote_path}")
                pull_file(device, remote_path, mtime, backup_dir, read_timeout)
                backed_up_files.append(remote_path)
                modified_times.append({
                    "fileName": remote_path,
                    "time": remote_mtime_text(device, remote_path, read_timeout),
                })

        if not backed_up_files:
            raise RuntimeError("No files were found under /sdcard/FIRST to back up.")

        write_manifest(backup_dir, device_type, device_name, backed_up_files, modified_times)
        zip_backup(backup_dir, zip_path)

    return zip_path


def read_manifest(extracted_dir, device_type):
    manifest_path = extracted_dir / f"{device_type}Manifest.json"
    if not manifest_path.exists():
        raise RuntimeError(f"Backup manifest not found: {manifest_path.name}")

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    backed_up_files = manifest.get("backedUpFiles")
    if not isinstance(backed_up_files, list):
        raise RuntimeError("Backup manifest is missing backedUpFiles.")
    return manifest


def safe_extract_zip(zip_path, destination):
    with zipfile.ZipFile(zip_path) as archive:
        destination = destination.resolve()
        for member in archive.infolist():
            target = (destination / member.filename).resolve()
            if destination != target and destination not in target.parents:
                raise RuntimeError(f"Refusing unsafe zip member: {member.filename}")
        archive.extractall(destination)


def mkdir_remote_parent(device, remote_path, read_timeout):
    remote_dir = posixpath.dirname(remote_path)
    shell(device, f"mkdir -p {quote_remote(remote_dir)}", read_timeout=read_timeout)


def restore_backup(device, zip_path, device_type, read_timeout, dry_run=False):
    if not zip_path.exists():
        raise RuntimeError(f"Backup file does not exist: {zip_path}")
    if zip_path.suffix != ".zip":
        raise RuntimeError("Invalid file type. Only .zip/.revbkp.zip backups can be restored.")

    with tempfile.TemporaryDirectory(prefix="revrestore-") as temp:
        extracted_dir = Path(temp) / "backup"
        extracted_dir.mkdir()
        safe_extract_zip(zip_path, extracted_dir)
        manifest = read_manifest(extracted_dir, device_type)

        restored = 0
        for remote_path in manifest["backedUpFiles"]:
            remote_path = validate_remote_path(remote_path)
            local_path = extracted_dir / local_relative_path(remote_path)
            if not local_path.is_file():
                raise RuntimeError(f"Manifest lists a file missing from the zip: {remote_path}")

            print(f"push {remote_path}")
            if not dry_run:
                mkdir_remote_parent(device, remote_path, read_timeout)
                device.push(str(local_path), remote_path, read_timeout_s=read_timeout)
            restored += 1

    return restored


def add_connection_args(parser):
    parser.add_argument("--transport", choices=("usb", "tcp"), default="tcp", help="Connect over USB or TCP.")
    parser.add_argument("-s", "--serial", help="USB serial, if more than one device is connected.")
    parser.add_argument("--host", default="192.168.43.1", help="Control Hub TCP host.")
    parser.add_argument("--port", type=int, default=5555, help="Control Hub TCP ADB port.")
    parser.add_argument(
        "--adb-key",
        action="append",
        default=[str(Path.home() / ".android/adbkey")],
        help="ADB private key path. Can be repeated.",
    )
    parser.add_argument("--auth-timeout", type=float, default=10.0, help="ADB auth timeout in seconds.")
    parser.add_argument("--read-timeout", type=float, default=10.0, help="ADB command read timeout in seconds.")
    parser.add_argument("--transport-timeout", type=float, default=10.0, help="ADB transport timeout in seconds.")


def parse_args():
    parser = argparse.ArgumentParser(
        description="Create or restore REV Hardware Client-style .revbkp.zip backups using adb-shell."
    )
    subparsers = parser.add_subparsers(dest="command")

    backup_parser = subparsers.add_parser("backup", help="Create a .revbkp.zip backup.")
    add_connection_args(backup_parser)
    backup_parser.add_argument("--device-name", help="Device name to store in the manifest and filename.")
    backup_parser.add_argument("--device-type", default="Control Hub", help="Manifest prefix, usually 'Control Hub'.")
    backup_parser.add_argument("-o", "--output-dir", default=".", help="Directory for the .revbkp.zip.")

    restore_parser = subparsers.add_parser("restore", help="Restore a .revbkp.zip backup.")
    add_connection_args(restore_parser)
    restore_parser.add_argument("zip_path", type=Path, help="Backup .revbkp.zip to restore.")
    restore_parser.add_argument("--device-type", default="Control Hub", help="Manifest prefix, usually 'Control Hub'.")
    restore_parser.add_argument("--dry-run", action="store_true", help="Validate and print restore actions without pushing.")
    restore_parser.add_argument("--yes", action="store_true", help="Confirm that files may be overwritten on the robot.")

    add_connection_args(parser)
    parser.add_argument("--device-name", help=argparse.SUPPRESS)
    parser.add_argument("--device-type", default="Control Hub", help=argparse.SUPPRESS)
    parser.add_argument("-o", "--output-dir", default=".", help=argparse.SUPPRESS)
    return parser.parse_args()


def main():
    args = parse_args()
    if args.command is None:
        args.command = "backup"

    if args.command == "restore" and args.dry_run:
        restored = restore_backup(None, args.zip_path, args.device_type, args.read_timeout, dry_run=True)
        print(f"would restore {restored} files")
        return

    if args.command == "restore" and not args.yes:
        raise RuntimeError("Restore overwrites files on the robot. Re-run with --yes to confirm.")

    device = connect_device(args)
    try:
        if args.command == "restore":
            restored = restore_backup(device, args.zip_path, args.device_type, args.read_timeout)
            print(f"restored {restored} files")
        else:
            device_name = args.device_name or get_device_name(device, args.read_timeout)
            zip_path = create_backup(device, Path(args.output_dir), device_name, args.device_type, args.read_timeout)
            print(zip_path)
    finally:
        device.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        sys.exit(1)
