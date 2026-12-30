#!/usr/bin/env python3
"""Validate Runman feeds and the installed packages in Alpine build outputs."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile


ROOT = Path(__file__).resolve().parents[1]
CPU = {"amd64": "x86_64", "arm64": "aarch64"}
DB = "lib/apk/db/installed"
RELEASE = "etc/alpine-release"
SHADOW = "etc/shadow"
CONFIG = "etc/ssh/sshd_config"
EXECUTABLES = {"sbin/openrc", "etc/init.d/sshd", "usr/sbin/sshd"}
REQUIRED = EXECUTABLES | {DB, RELEASE, SHADOW, CONFIG, "etc/runlevels/default/sshd"}


def policy():
    lock = (ROOT / "alpine.lock").read_text(encoding="ascii")
    match = re.fullmatch(r"([0-9]+\.[0-9]+) ([0-9]+\.[0-9]+_p[0-9]+-r[0-9]+)\n?", lock)
    if not match or (ROOT / "VERSION").read_text(encoding="ascii").splitlines() != [match[1]]:
        raise ValueError("invalid alpine.lock or VERSION mismatch")
    return match.groups()


def check_db(data, arch, expected):
    machine = CPU.get(arch, arch)
    if machine not in CPU.values():
        raise ValueError(f"unsupported architecture {arch!r}")
    # Read complete records so a missing field cannot borrow a neighbour's version.
    found = 0
    for record in data.split(b"\n\n"):
        lines = record.split(b"\n")
        if b"P:openssh-server" not in lines:
            continue
        found += 1
        for prefix, value in ((b"P:", "openssh-server"), (b"A:", machine), (b"V:", expected)):
            actual = [line[2:] for line in lines if line.startswith(prefix)]
            if actual != [value.encode("ascii")]:
                raise ValueError(f"openssh-server {prefix!r} expected {value}, found {actual!r}")
    if found != 1:
        raise ValueError(f"expected one openssh-server record, found {found}")
    print(f"Verified openssh-server {expected} ({machine})")


def check_packages(files, arch, version, expected):
    if not re.fullmatch(re.escape(version.encode()) + rb"\.[0-9]+\n?", files[RELEASE]):
        raise ValueError(f"wrong Alpine release for {arch}, expected {version}.x")
    check_db(files[DB], arch, expected)
    if SHADOW in files:
        roots = [line.split(b":")[1] for line in files[SHADOW].splitlines() if line.startswith(b"root:")]
        if len(roots) != 1 or not roots[0].startswith((b"!", b"*")):
            raise ValueError("root account must be locked in the template")


def check_root(root, arch, version, expected, packages_only):
    files = {}
    for name in (DB, RELEASE) if packages_only else (DB, RELEASE, SHADOW):
        path = root / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"missing or invalid {name}")
        files[name] = path.read_bytes()
    check_packages(files, arch, version, expected)
    if packages_only:
        return
    for name in EXECUTABLES:
        if not (root / name).is_file() or not os.access(root / name, os.X_OK):
            raise ValueError(f"missing executable {name}")
    if not (root / CONFIG).is_file() or not (root / CONFIG).stat().st_size:
        raise ValueError("missing or empty sshd_config")
    if not (root / "etc/runlevels/default/sshd").is_symlink():
        raise ValueError("sshd is not enabled in OpenRC")
    if any((root / "etc/ssh").glob("ssh_host_*")):
        raise ValueError("refusing to package SSH host keys")


def check_archive(path, arch, version, expected):
    # Stream the archive without extracting or running the candidate system.
    files = {}
    missing = REQUIRED.copy()
    with subprocess.Popen(["zstd", "-qdc", "--", str(path)], stdout=subprocess.PIPE) as proc:
        with tarfile.open(fileobj=proc.stdout, mode="r|", ignore_zeros=True) as archive:
            for member in archive:
                rel = PurePosixPath(member.name)
                name = str(rel)
                if rel.is_absolute() or ".." in rel.parts or name.startswith("etc/ssh/ssh_host_"):
                    raise ValueError(f"forbidden archive path {name!r}")
                if name not in REQUIRED:
                    continue
                if name not in missing:
                    raise ValueError(f"duplicate archive path {name!r}")
                missing.remove(name)
                if name in (DB, RELEASE, SHADOW):
                    if not member.isfile() or not 0 < member.size <= 32 * 1024 * 1024:
                        raise ValueError(f"invalid {name}")
                    files[name] = archive.extractfile(member).read()
                elif name == CONFIG and (not member.isfile() or not member.size):
                    raise ValueError("missing or empty sshd_config")
                elif name in EXECUTABLES and not (member.isfile() and member.mode & 0o111):
                    raise ValueError(f"{name} is not executable")
                elif name == "etc/runlevels/default/sshd" and not member.issym():
                    raise ValueError("sshd is not enabled in OpenRC")
        if proc.wait() != 0:
            raise ValueError(f"zstd decompression failed for {arch}")
    if missing:
        raise ValueError(f"{arch} missing required paths {sorted(missing)}")
    check_packages(files, arch, version, expected)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate manifest key {key!r}")
        result[key] = value
    return result


def check_feed(root, version, expected):
    manifest_path = root / "images.json"
    if manifest_path.is_symlink() or not manifest_path.is_file() or manifest_path.stat().st_size > 65536:
        raise ValueError("invalid images.json")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"), object_pairs_hook=unique_object)
    if not isinstance(manifest, dict) or manifest.get("format") != "runman-images:1":
        raise ValueError("images.json must declare format runman-images:1")
    entries = manifest.get("images")
    if not isinstance(entries, list) or len(entries) != 2:
        raise ValueError("Runman feed must contain exactly the Alpine amd64 and arm64 images")
    by_arch = {}
    for item in entries:
        if not isinstance(item, dict) or item.get("id") != "alpine" or item.get("name") != f"Alpine Linux {version}":
            raise ValueError(f"only Alpine {version} images are allowed in this production feed")
        arch = item.get("arch")
        if not isinstance(arch, str) or arch not in CPU or arch in by_arch:
            raise ValueError(f"invalid or duplicate architecture: {arch!r}")
        serial = item.get("serial")
        if not isinstance(serial, str) or not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}", serial):
            raise ValueError(f"invalid serial for {arch}")
        by_arch[arch] = serial
        if item.get("stop_signal") != "SIGUSR2":
            raise ValueError(f"Alpine {arch} stop_signal must be SIGUSR2")
        filename = f"rootfs-alpine-{arch}-{serial}.tar.zst"
        if item.get("file") != filename:
            raise ValueError(f"invalid {arch} archive name")
        archive = root / filename
        if not archive.is_file() or archive.is_symlink():
            raise ValueError(f"archive is missing or is a symlink: {archive}")
        size = item.get("size")
        if type(size) is not int or size <= 0 or archive.stat().st_size != size:
            raise ValueError(f"invalid size for {filename}")
        digest = hashlib.sha256()
        with archive.open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != item.get("sha256"):
            raise ValueError(f"SHA-256 mismatch for {filename}")
        check_archive(archive, arch, version, expected)
    if by_arch["amd64"] != by_arch["arm64"]:
        raise ValueError("amd64 and arm64 serials must identify the same release")
    print(f"Runman feed valid: amd64 and arm64 {by_arch['amd64']}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--policy", action="store_true")
    mode.add_argument("--archive", nargs=2, metavar=("TAR_ZST", "ARCH"))
    mode.add_argument("--db", nargs=2, metavar=("APK_DB", "ARCH"))
    mode.add_argument("--packages", nargs=2, metavar=("ROOT", "ARCH"))
    mode.add_argument("--rootfs", nargs=2, metavar=("ROOT", "ARCH"))
    mode.add_argument("feed", nargs="?", type=Path)
    args = parser.parse_args()
    version, expected = policy()
    if args.policy:
        print(version, expected)
    elif args.archive:
        archive, arch = args.archive
        check_archive(Path(archive), arch, version, expected)
    elif args.db:
        db, arch = args.db
        check_db(Path(db).read_bytes(), arch, expected)
    elif args.packages or args.rootfs:
        root, arch = args.packages or args.rootfs
        check_root(Path(root), arch, version, expected, bool(args.packages))
    else:
        check_feed(args.feed, version, expected)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, tarfile.TarError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1)
