#!/usr/bin/env python3
"""Install verified GSP images from extracted nvdriver-firmware release archives."""

import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tempfile


GSP_IMAGES = {"gsp_tu10x.bin", "gsp_ga10x.bin"}
INCOMPLETE_MARKER = ".install-incomplete"


def check_root_controlled(path, info):
    sticky_directory = stat.S_ISDIR(info.st_mode) and info.st_mode & stat.S_ISVTX
    if (info.st_uid != 0 or stat.S_ISLNK(info.st_mode) or
            (info.st_mode & 0o022 and not sticky_directory)):
        raise ValueError(f"privileged firmware path is not root-controlled: {path}")


def check_privileged_source(path):
    if os.geteuid() != 0:
        return
    path = path.absolute()
    for entry in reversed((path, *path.parents)):
        try:
            info = entry.lstat()
        except FileNotFoundError as error:
            raise ValueError(f"missing archive file: {path}") from error
        check_root_controlled(entry, info)


def prepare_destination_directory(path):
    path = path.absolute()
    if os.geteuid() != 0:
        path.mkdir(parents=True, exist_ok=True)
        return path
    for entry in reversed((path, *path.parents)):
        try:
            info = entry.lstat()
        except FileNotFoundError:
            entry.mkdir(mode=0o755, exist_ok=True)
            info = entry.lstat()
        check_root_controlled(entry, info)
        if not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"firmware destination is not a directory: {entry}")
        if entry == path and info.st_mode & 0o022:
            raise ValueError(f"privileged firmware destination is not root-controlled: {entry}")
    return path


def verified_file(source, record):
    relative = PurePosixPath(record["path"])
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError(f"invalid archive path: {relative}")
    path = source / relative
    check_privileged_source(path)
    if not path.resolve().is_relative_to(source.resolve()) or not path.is_file():
        raise ValueError(f"missing archive file: {relative}")
    expected = record["sha256"]
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError(f"invalid SHA-256 for {relative}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if path.stat().st_size != record["size"] or digest.hexdigest() != expected:
        raise ValueError(f"firmware archive verification failed: {relative}")
    return path


def plan_archive(source):
    manifest_path = source / "manifest.json"
    check_privileged_source(source)
    check_privileged_source(manifest_path)
    manifest_bytes = manifest_path.read_bytes()
    manifest = json.loads(manifest_bytes)
    if not isinstance(manifest, dict):
        raise ValueError(f"{manifest_path}: firmware manifest must be a JSON object")
    version = manifest.get("version", "")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", version):
        raise ValueError("manifest has an invalid full driver version")
    if manifest.get("schema") != 1 or manifest.get("status") != "ready":
        raise ValueError(f"{version}: archive is not a ready firmware release")
    records = manifest.get("files", [])
    if not isinstance(records, list):
        raise ValueError(f"{version}: invalid firmware inventory")
    images, licenses, seen, license_sources = [], [], set(), set()
    for index, record in enumerate(records, start=1):
        if not isinstance(record, dict):
            raise ValueError(f"{manifest_path}: firmware inventory entry {index} must be a JSON object")
        relative = PurePosixPath(record["path"])
        if not relative.parts:
            raise ValueError("empty archive path")
        if relative.as_posix() in seen:
            raise ValueError(f"duplicate archive record: {relative}")
        seen.add(relative.as_posix())
        if record.get("type") == "standalone" and relative.name in GSP_IMAGES:
            if relative.parts[0] != "files":
                raise ValueError(f"invalid standalone firmware path: {relative}")
            images.append((verified_file(source, record),
                           Path("usr/lib/firmware/nvdriver") / version / relative.name,
                           record["size"], record["sha256"]))
        elif record.get("type") == "license":
            if relative.parts[0] != "licenses" or len(relative.parts) < 2:
                raise ValueError(f"invalid license path: {relative}")
            license_sources.add(record.get("source_path"))
            licenses.append((verified_file(source, record),
                             Path("usr/share/licenses/nvdriver-firmware") / version /
                             Path(*relative.parts[1:]), record["size"], record["sha256"]))
    image_names = {destination.name for _, destination, _, _ in images}
    if image_names != GSP_IMAGES:
        missing = ", ".join(sorted(GSP_IMAGES - image_names))
        raise ValueError(f"{version}: incomplete GSP archive; missing {missing}")
    notices = manifest.get("redistribution_notices")
    if (not licenses or not isinstance(notices, list) or not notices or
            any(not isinstance(notice, str) or notice not in license_sources for notice in notices)):
        raise ValueError(f"{version}: archive has no redistribution notices")
    return version, images + licenses + [
        (manifest_path, Path("usr/share/nvdriver/firmware") / version / "manifest.json",
         len(manifest_bytes), hashlib.sha256(manifest_bytes).hexdigest()),
    ]


def install_archives(sources, destdir):
    plans, versions, destinations = [], [], set()
    for source in sources:
        version, files = plan_archive(Path(source))
        if version in versions:
            raise ValueError(f"duplicate firmware release: {version}")
        versions.append(version)
        for source_file, relative, size, digest in files:
            if relative in destinations:
                raise ValueError(f"duplicate install path: {relative}")
            destinations.add(relative)
            plans.append((source_file, Path(destdir) / relative, size, digest))

    store = prepare_destination_directory(Path(destdir) / "usr/lib/firmware/nvdriver")
    lock_path = store / ".install.lock"
    lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(lock_fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or
                info.st_mode & 0o077):
            raise ValueError(f"unsafe firmware store lock: {lock_path}")
        # Keep this private file in place so all installers lock the same inode.
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        # Stage and verify every archive before replacing any installed file.
        staged_files = []
        try:
            for source_file, destination, expected_size, expected_digest in plans:
                prepare_destination_directory(destination.parent)
                with tempfile.NamedTemporaryFile(dir=destination.parent, delete=False) as staged:
                    temporary = Path(staged.name)
                    staged_files.append((temporary, destination))
                    size, digest = 0, hashlib.sha256()
                    check_privileged_source(source_file)
                    with source_file.open("rb") as stream:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            staged.write(chunk)
                            size += len(chunk)
                            digest.update(chunk)
                    if size != expected_size or digest.hexdigest() != expected_digest:
                        raise ValueError(f"firmware archive verification failed: {source_file}")
                    staged.flush()
                    os.fchmod(staged.fileno(), 0o644)
            # Check every final target after all destination directories exist.
            # Replacing a directory is a predictable failure; reject it before
            # marking or publishing any release. lstat preserves safe replacement
            # of symlinks and other non-directory entries without following them.
            for _, destination in staged_files:
                try:
                    info = destination.lstat()
                except FileNotFoundError:
                    continue
                if stat.S_ISDIR(info.st_mode):
                    raise ValueError(f"firmware destination is a directory: {destination}")
            # Initramfs builds must refuse an interrupted publication, even after the
            # process exits and releases the lock. Mark only this batch's
            # releases; reinstalling another release cannot certify them.
            incomplete = [store / version / INCOMPLETE_MARKER for version in versions]
            created_markers = []
            publication_started = False
            marker_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                for marker in incomplete:
                    try:
                        marker_fd = os.open(marker, marker_flags | os.O_CREAT | os.O_EXCL, 0o600)
                    except FileExistsError:
                        marker_fd = os.open(marker, marker_flags)
                    else:
                        created_markers.append(marker)
                    try:
                        info = os.fstat(marker_fd)
                        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or
                                info.st_mode & 0o077):
                            raise ValueError(f"unsafe firmware publication marker: {marker}")
                    finally:
                        os.close(marker_fd)
                for temporary, destination in staged_files:
                    publication_started = True
                    os.replace(temporary, destination)
            finally:
                if not publication_started:
                    # Preparation did not change installed files. Withdraw only
                    # markers created by this attempt; preserve earlier failures.
                    for marker in created_markers:
                        marker.unlink(missing_ok=True)
            # Images, licenses and manifests have all been published. Deliberately
            # leave markers in place when any replacement above fails.
            for marker in incomplete:
                marker.unlink()
        finally:
            for temporary, _ in staged_files:
                temporary.unlink(missing_ok=True)
    finally:
        os.close(lock_fd)
    return versions


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path, nargs="+",
                        help="extracted release directories containing manifest.json")
    parser.add_argument("--destdir", type=Path, required=True,
                        help="package root; use / explicitly to install on the host")
    args = parser.parse_args()
    try:
        versions = install_archives(args.archives, args.destdir)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print("Installed GSP firmware: " + ", ".join(versions))


if __name__ == "__main__":
    main()
