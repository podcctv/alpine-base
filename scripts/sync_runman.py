#!/usr/bin/env python3
"""Install a verified Alpine Runman feed. Never execute GitHub release contents."""

import argparse
from contextlib import contextmanager
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import resource
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile


API = "https://api.github.com/repos/podcctv/alpine-base/"
DOWNLOAD = "https://github.com/podcctv/alpine-base/releases/download/continuous/"
ORIGINS = ("http://127.0.0.1:8080/runman", "https://alpine-incus-base.428048.xyz/runman")
METADATA = "runman-release.json"
FEED = "runman-feed.tar.gz"
STREAMS = "incus-streams.tar.gz"
INDEX = "images.json"
ALPINE = "3.25"
OPENSSH = "10.6_p2-r0"
MIB = 1024 * 1024
MAX_IMAGE = 128 * MIB
MAX_FEED = 2 * MAX_IMAGE + MIB
MAX_JSON = 65536


def require(condition, message):
    if not condition:
        raise ValueError(message)


def syncdir(path):
    fd = os.open(path, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def locked(directory):
    directory.mkdir(exist_ok=True, mode=0o700)
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077,
                "Backup directory must be private and owned by the service user")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def download(url, destination, limit):
    """Only allow loopback HTTP or HTTPS. Bound even chunked transfers on old curl."""
    local = url.startswith("http://127.0.0.1:8080/")
    require(local or url.startswith("https://"), "Unsafe download protocol")
    require(type(limit) is int and limit > 0, "Invalid download limit")
    destination = Path(destination)
    require(not destination.is_symlink(), "Refusing symlink output")
    timeout = 240 if limit > MAX_FEED else 90
    cmd = ["curl", "-q", "--silent", "--show-error", "--fail", "--noproxy", "*",
           "--proto", "=http" if local else "=https", "--proto-redir", "=https",
           "--connect-timeout", "10", "--max-time", str(timeout),
           "--max-filesize", str(limit), "--output", str(destination),
           "--write-out", "%{http_code}"]
    if not local:
        cmd.extend(["--location", "--max-redirs", "5"])
    # Single-threaded CLI. A file-size limit also protects hosts using curl < 8.4.
    def bound_file_size():
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, limit))

    status = subprocess.check_output(cmd + ["--", url], timeout=timeout + 10,
                                     preexec_fn=bound_file_size)
    require(status == b"200" and 0 < destination.stat().st_size <= limit,
            "Unexpected HTTP status or size for " + url)


def verify_file(path, size, sha256):
    path = Path(path)
    require(not path.is_symlink() and path.is_file() and path.stat().st_size == size,
            f"Missing or incorrectly sized file: {path.name}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(MIB), b""):
            digest.update(block)
    require(digest.hexdigest() == sha256, f"SHA-256 mismatch: {path.name}")


def verify_url(url, size, sha256, workdir):
    with tempfile.NamedTemporaryFile(dir=workdir) as scratch:
        path = Path(scratch.name)
        download(url, path, size)
        verify_file(path, size, sha256)


def unique_keys(items):
    result = {}
    for key, value in items:
        require(key not in result, "Duplicate JSON field")
        result[key] = value
    return result


def read_json(path, limit=MAX_JSON):
    require(not path.is_symlink() and path.is_file() and 0 < path.stat().st_size <= limit,
            "Invalid JSON file: " + path.name)
    obj = json.loads(path.read_bytes(), object_pairs_hook=unique_keys)
    require(isinstance(obj, dict), "Expected JSON object")
    return obj


def get_json(url, limit=MAX_JSON):
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / "response.json"
        download(url, path, limit)
        return read_json(path, limit)


def serial_key(value):
    require(isinstance(value, str) and re.fullmatch(r"[1-9][0-9]{0,19}_[1-9][0-9]{0,9}", value),
            "Expected numeric run ID and attempt")
    return tuple(map(int, value.split("_")))


def fetch_release():
    """Bind the two release assets to the same fully published main commit."""
    release = get_json(API + "releases/tags/continuous", MIB)
    require(release["tag_name"] == "continuous" and release["draft"] is False,
            "Expected published continuous release")
    assets = {}
    for item in release["assets"]:
        name = item["name"]
        if name not in (FEED, STREAMS, METADATA):
            continue
        require(name not in assets and item["state"] == "uploaded"
                and item["browser_download_url"] == DOWNLOAD + name
                and type(item["size"]) is int and item["size"] > 0
                and re.fullmatch("sha256:[0-9a-f]{64}", item["digest"] or ""),
                "Missing or invalid release asset information: " + name)
        assets[name] = item
    require(len(assets) == 3 and assets[METADATA]["size"] <= MAX_JSON
            and assets[FEED]["size"] <= MAX_FEED, "Incomplete or oversized release")
    with tempfile.TemporaryDirectory() as scratch:
        path = Path(scratch) / METADATA
        asset = assets[METADATA]
        download(DOWNLOAD + METADATA, path, asset["size"])
        verify_file(path, asset["size"], asset["digest"][7:])
        meta = read_json(path)
    require(type(meta["format"]) is int and meta["format"] == 1
            and meta["alpine"] == ALPINE and meta["openssh"] == OPENSSH
            and re.fullmatch("[0-9a-f]{40}", meta["commit"]), "Unsupported release policy")
    for name, prefix in ((FEED, ""), (STREAMS, "streams_")):
        require(type(meta[prefix + "size"]) is int and meta[prefix + "size"] == assets[name]["size"]
                and meta[prefix + "sha256"] == assets[name]["digest"][7:],
                "Release metadata mismatch: " + name)
    for ref in ("tags/continuous", "heads/main"):
        data = get_json(API + "git/ref/" + ref)
        require(data["ref"] == "refs/" + ref and data["object"]["type"] == "commit"
                and data["object"]["sha"] == meta["commit"], "Stale release: " + ref)
    run_id, attempt = serial_key(meta["serial"])
    run = get_json(API + "actions/runs/" + str(run_id), MIB)
    require(run["id"] == run_id and run["run_attempt"] == attempt
            and run["status"] == "completed" and run["conclusion"] == "success"
            and run["head_branch"] == "main" and run["head_sha"] == meta["commit"]
            and run["path"] == ".github/workflows/build.yml"
            and run["event"] in ("push", "schedule", "workflow_dispatch"),
            "Release does not match a successful main build")
    return meta


def validate_manifest(manifest, expected=None):
    entries = manifest["images"]
    require(manifest["format"] == "runman-images:1" and isinstance(entries, list)
            and len(entries) == 2 and {v["arch"] for v in entries} == {"amd64", "arm64"},
            "Expected exactly two Alpine architectures")
    serial = entries[0]["serial"]
    serial_key(serial)
    if expected is not None:
        require(serial == expected, "Release and feed serials differ")
    for item in entries:
        name = f"rootfs-alpine-{item['arch']}-{serial}.tar.zst"
        require(item["serial"] == serial and item["id"] == "alpine" and item["file"] == name
                and item["stop_signal"] == "SIGUSR2" and type(item["size"]) is int
                and 0 < item["size"] <= MAX_IMAGE and re.fullmatch("[0-9a-f]{64}", item["sha256"])
                and (expected is None or item["name"] == "Alpine Linux " + ALPINE),
                "Invalid Alpine feed entry: " + name)
    return serial


def verify_local(directory, manifest):
    require(not directory.is_symlink() and read_json(directory / INDEX) == manifest,
            "On-disk feed differs from expected manifest")
    for item in manifest["images"]:
        verify_file(directory / item["file"], item["size"], item["sha256"])


def verify_assets(manifest, stage):
    for origin in ORIGINS:
        for item in manifest["images"]:
            verify_url(origin + "/" + item["file"], item["size"], item["sha256"], stage)


def verify_live(manifest, stage, full=True):
    for origin in ORIGINS:
        require(get_json(origin + "/" + INDEX) == manifest, "Live manifest mismatch: " + origin)
    if full:
        verify_assets(manifest, stage)


def save_file(path, stream, size, mode=0o644):
    with path.open("xb") as out:
        while size:
            block = stream.read(min(size, MIB))
            require(block, "Truncated input: " + path.name)
            out.write(block)
            size -= len(block)
        os.fchmod(out.fileno(), mode)
        out.flush()
        os.fsync(out.fileno())


def unpack(archive, directory, serial):
    """Read only three plain GNU tar members. Reject PAX, sparse data and links."""
    serial_key(serial)
    expected = {f"rootfs-alpine-{arch}-{serial}.tar.zst": MAX_IMAGE for arch in ("amd64", "arm64")}
    expected[INDEX] = MAX_JSON
    empty = bytes(512)
    root_seen = False
    with gzip.open(archive, "rb") as stream:
        while True:
            header = stream.read(512)
            if header == empty:
                # Require the second end marker and bounded zero-only tar padding.
                tail = stream.read(MAX_JSON)
                require(512 <= len(tail) < MAX_JSON and not any(tail) and len(tail) % 512 == 0,
                        "Invalid tar trailer")
                break
            entry = tarfile.TarInfo.frombuf(header, "utf-8", "strict")
            if entry.isdir() and entry.name in (".", "./") and entry.size == 0 and not root_seen:
                root_seen = True
                continue
            name = entry.name[2:] if entry.name.startswith("./") else entry.name
            require(entry.type in (tarfile.REGTYPE, tarfile.AREGTYPE) and not entry.linkname
                    and name in expected and 0 < entry.size <= expected.pop(name),
                    "Unexpected archive member")
            save_file(directory / name, stream, entry.size)
            padding = (-entry.size) % 512
            require(stream.read(padding) == bytes(padding), "Invalid tar padding")
    require(not expected, "Missing archive member")
    manifest = read_json(directory / INDEX)
    validate_manifest(manifest, serial)
    verify_local(directory, manifest)
    return manifest


def backup_feed(root, backup, stage, old):
    if not backup.exists():
        snapshot = stage / "snapshot"
        snapshot.mkdir(mode=0o700)
        for name in [INDEX] + [v["file"] for v in old["images"]]:
            source = root / name
            with source.open("rb") as stream:
                save_file(snapshot / name, stream, source.stat().st_size, 0o600)
        verify_local(snapshot, old)
        syncdir(snapshot)
        os.rename(snapshot, backup)
        syncdir(backup.parent)
    verify_local(backup, old)
    with (backup / INDEX).open("rb") as stream:
        save_file(stage / "restore.json", stream, (backup / INDEX).stat().st_size)


def install(root, stage, backups, old, new, meta, bootstrap):
    candidate = stage / "candidate"
    if old is not None:
        prior = old["images"][0]["serial"]
        backup_feed(root, backups / (prior + "-before-" + meta["serial"]), stage, old)

    created = not root.exists()
    if created:
        root.mkdir(mode=0o755)
        root.chmod(0o755)
        syncdir(root.parent)
    pointer = root / INDEX
    try:
        # Preserve all previously advertised filenames, even for stale clients.
        for item in new["images"]:
            dest = root / item["file"]
            if not dest.exists():
                os.link(candidate / item["file"], dest)
            verify_file(dest, item["size"], item["sha256"])
        syncdir(root)
        # Clients must be able to fetch both immutable URLs before the index changes.
        if not bootstrap:
            verify_assets(new, stage)
        if old is not None:
            verify_local(root, old)
            verify_live(old, stage, full=False)
        else:
            require(not pointer.exists() and not pointer.is_symlink(), "Concurrent initialization")
        require(fetch_release() == meta, "Release changed during sync")
        os.replace(candidate / INDEX, pointer)
        syncdir(root)
        verify_local(root, new)
        if not bootstrap:
            verify_live(new, stage)
    except BaseException:
        # A signal can arrive between rename(2) and the next Python instruction.
        # A consumed source means the public pointer was actually switched.
        if not (candidate / INDEX).exists():
            if old is not None:
                os.replace(stage / "restore.json", pointer)
            else:
                pointer.unlink()
            syncdir(root)
        if old is None:
            for item in new["images"]:
                dest = root / item["file"]
                if dest.exists() and dest.samefile(candidate / item["file"]):
                    dest.unlink()
            if created:
                root.rmdir()
                syncdir(root.parent)
        else:
            verify_local(root, old)
            verify_live(old, stage)
        raise


def sync(www, bootstrap=False):
    www = Path(www).absolute()
    root, backups = www / "runman", www.parent / ".runman-backups"
    require(www.is_dir() and not www.is_symlink() and not root.is_symlink()
            and (not root.exists() or root.is_dir()), "Unsafe or missing web root")
    with locked(backups), tempfile.TemporaryDirectory(dir=backups, prefix="stage-") as tmp:
        stage = Path(tmp)
        target = root if root.exists() else www
        require(backups.stat().st_dev == target.stat().st_dev, "Stage and web root must share a filesystem")
        old = None
        pointer = root / INDEX
        if pointer.exists():
            require(not bootstrap, "Bootstrap requires an empty feed")
            old = read_json(pointer)
            prior = validate_manifest(old)
            verify_local(root, old)
        else:
            require(not root.exists() or not any(root.iterdir()), "Refusing to overwrite untracked files")

        meta = fetch_release()
        serial = meta["serial"]
        stamp = backups / "last-verified.json"
        if old is not None:
            require(serial_key(serial) >= serial_key(prior), "Refusing serial downgrade")
        if stamp.exists():
            receipt = read_json(stamp)
            verified = receipt["release"]["serial"]
            require(old is not None and serial_key(prior) >= serial_key(verified),
                    "Live feed is missing or older than the last verified receipt")
            if prior == verified:
                require(receipt["manifest"] == old, "Live feed changed at the same serial")
            if serial == verified:
                require(receipt["release"] == meta, "Reused serial with changed content")
                # Hash local files on every poll. Remote bytes were verified before
                # writing this receipt, so an unchanged release only needs its index.
                verify_live(old, stage, full=False)
                return "Already verified " + serial

        old_size = sum(v["size"] for v in old["images"]) if old else 0
        required = meta["size"] + 3 * MAX_IMAGE + old_size + 64 * MIB
        require(shutil.disk_usage(backups).free >= required, "Insufficient space for deployment and rollback")
        archive, candidate = stage / FEED, stage / "candidate"
        candidate.mkdir()
        download(DOWNLOAD + FEED, archive, meta["size"])
        verify_file(archive, meta["size"], meta["sha256"])
        new = unpack(archive, candidate, serial)
        if old is not None and serial == prior:
            require(new == old, "Refusing a different manifest with the same serial")
            verify_live(new, stage)
        else:
            install(root, stage, backups, old, new, meta, bootstrap)
        if bootstrap:
            return "Bootstrapped locally, online verification pending: " + serial

        receipt_path = stage / stamp.name
        with receipt_path.open("x", encoding="utf-8") as out:
            json.dump({"release": meta, "manifest": new}, out)
            out.flush()
            os.fsync(out.fileno())
        os.replace(receipt_path, stamp)
        syncdir(backups)
        return "Verified both architectures locally and publicly: " + serial


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--www", type=Path, required=True)
    parser.add_argument("--bootstrap", action="store_true",
                        help="Empty feed only, before first web server start. Follow with a normal sync.")
    args = parser.parse_args()
    os.umask(0o077)

    def interrupted(signum, frame):
        raise SystemExit(128 + signum)

    for sig in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
        signal.signal(sig, interrupted)
    try:
        print(sync(args.www, args.bootstrap))
    except (ValueError, KeyError, TypeError, OSError, EOFError, tarfile.TarError,
            subprocess.SubprocessError) as exc:
        print(f"Runman sync failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
