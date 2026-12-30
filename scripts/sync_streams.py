#!/usr/bin/env python3
"""Promote only the Incus part of a verified continuous release on Linux."""
import argparse
import ctypes
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import tarfile
import tempfile

HERE = Path(__file__).resolve().parent
feed = runpy.run_path(str(HERE / "sync_runman.py"))
streams = runpy.run_path(str(HERE / "validate-streams.py"))
require = feed["require"]
sha = streams["sha256_files"]
META = ("streams/v1/index.json", "streams/v1/images.json")
ARCHES = ("amd64", "arm64")
ORIGINS = tuple(origin.removesuffix("/runman") for origin in feed["ORIGINS"])
MIB = 1024 * 1024


def unpack(archive, stage, serial):
    """Never extract tar links, permissions, runman/, or arbitrary member names."""
    pattern = re.compile(
        rf"images/(alpine|debian)/(amd64|arm64)/default/[0-9]{{8}}_{re.escape(serial)}_"
        r"\1_\2/(incus\.tar\.xz|rootfs\.squashfs)"
    )
    total = 0
    with tarfile.open(archive, "r|gz") as source:
        for count, member in enumerate(source, 1):
            name = member.name.removeprefix("./")
            total += member.size
            require(count <= 100 and total <= 1024 * MIB, "excessive archive")
            require(not name.startswith("/") and ".." not in name.split("/"), "unsafe path")
            if member.isdir():
                continue
            require(member.isreg() and not member.sparse, "unsupported tar member")
            if name.startswith("runman/") or name == ".gitkeep":
                continue
            require(name in META or pattern.fullmatch(name), f"unexpected member {name}")
            require(0 < member.size <= (MIB if name in META else 256 * MIB), "invalid size")
            dest = stage / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            with source.extractfile(member) as src, dest.open("xb") as out:
                shutil.copyfileobj(src, out)
                os.fsync(out.fileno())
            dest.chmod(0o644)


def inspect_tree(root, alpine="3.25"):
    """Return a single numeric release serial and its eight immutable URLs."""
    index, catalog = (json.loads((root / name).read_bytes()) for name in META)
    products = catalog["products"]
    expected = {f"{osname}:{version}:{arch}:default"
                for osname, version in (("alpine", alpine), ("debian", "13")) for arch in ARCHES}
    entry = index["index"]["images"]
    require(set(products) == expected and entry["products"] == sorted(expected)
            and entry["path"] == META[1] and set(index["index"]) == {"images"},
            "unsupported Incus product set")
    builds, files = set(), {}
    for key, product in products.items():
        distro, version, arch, _ = key.split(":")
        require(product["release"] == version and product["arch"] == arch
                and product["os"].lower() == distro and product["variant"] == "default"
                and f"{distro}/{version}" in product["aliases"].split(","), "product mismatch")
        ((build, data),) = product["versions"].items()
        match = re.fullmatch(rf"([0-9]{{8}})_([1-9][0-9]*_[1-9][0-9]*)_{distro}_{arch}", build)
        require(match, "invalid Incus build")
        builds.add(match.groups())
        items = data["items"]
        require(set(items) == {"incus.tar.xz", "lxd.tar.xz", "root.squashfs"}, "unexpected items")
        for kind, item in items.items():
            filename = "rootfs.squashfs" if kind == "root.squashfs" else "incus.tar.xz"
            path = f"images/{distro}/{arch}/default/{build}/{filename}"
            require(item["path"] == path and item["ftype"] == kind.removeprefix("root."),
                    "item path or type mismatch")
            files[path] = item["size"], item["sha256"]
    ((_, serial),) = builds
    require(streams["validate"](root) == 4, "incomplete Incus tree")
    return serial, files


def swap(first, second):
    # Exchange the pair of JSON files as one directory. Never move the Docker
    # bind mount or leave a window in which either metadata URL is absent.
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renameat2(-100, os.fsencode(first), -100, os.fsencode(second), 2):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def promote(www, state, work, meta, bootstrap):
    serial = meta["serial"]
    live = www / "streams/v1"
    require(not live.parent.is_symlink() and not live.is_symlink(), "unsafe live directory")
    old = live.exists()
    record = state / "current.json"
    receipt = json.loads(record.read_bytes()) if record.exists() else None
    require(not bootstrap or (not old and not receipt), "bootstrap requires a new mirror")
    if old:
        require({p.name for p in live.iterdir()} == {"index.json", "images.json"}
                and not any(p.is_symlink() for p in live.iterdir()), "unexpected live metadata")
        products = json.loads((www / META[1]).read_bytes())["products"]
        version = "3.24" if "alpine:3.24:amd64:default" in products else "3.25"
        previous, _ = inspect_tree(www, version)
        if receipt:
            require(receipt["serial"] == previous
                    and receipt["metadata"] == [sha(www / name) for name in META],
                    "incus metadata changed outside the synchronizer")
        if previous == serial:
            require(version == "3.25" and receipt and receipt["sha256"] == meta["streams_sha256"],
                    "unrecognized or changed release at the same serial")
            print(f"Incus {serial} already current")
            return
        require(tuple(map(int, previous.split("_"))) < tuple(map(int, serial.split("_"))),
                "refusing older Incus release")
    else:
        require(not receipt, "missing live metadata")

    size = meta["streams_size"]
    require(0 < size <= 768 * MIB and shutil.disk_usage(work).free >= size + 1280 * MIB,
            "unsupported archive size or insufficient space")
    archive = work / "incus-streams.tar.gz"
    feed["download"](feed["DOWNLOAD"] + archive.name, archive, size)
    feed["verify_file"](archive, size, meta["streams_sha256"])
    stage = work / "tree"
    unpack(archive, stage, serial)
    found, files = inspect_tree(stage)
    require(found == serial, "Incus serial mismatch")
    for name, (length, digest) in files.items():
        target = www / name
        require(target.resolve() == target and not target.is_symlink(), "unsafe image path")
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            feed["verify_file"](target, length, digest)
        else:
            os.link(stage / name, target)
            feed["syncdir"](target.parent)
        if not bootstrap:
            for origin in ORIGINS:
                feed["verify_url"](f"{origin}/{name}", length, digest, work)
    require(feed["fetch_release"]() == meta, "continuous changed while staging")
    proof = {"serial": serial, "sha256": meta["streams_sha256"],
             "metadata": [sha(stage / name) for name in META]}
    pending = work / "current.json"
    pending.write_text(json.dumps(proof))
    live.parent.mkdir(exist_ok=True)
    # The exchanged directory is the rollback copy outside the web root.
    saved = Path(tempfile.mkdtemp(dir=state, prefix=f"before-{serial}-")) / "v1"
    (stage / "streams/v1").rename(saved)
    if old:
        swap(saved, live)
    else:
        saved.rename(live)
    try:
        feed["syncdir"](live.parent)
        if not bootstrap:
            for name, digest in zip(META, proof["metadata"]):
                for origin in ORIGINS:
                    feed["verify_url"](f"{origin}/{name}", (www / name).stat().st_size, digest, work)
        pending.replace(record)
    except BaseException:
        if old:
            swap(saved, live)
        else:
            live.rename(saved)
        raise
    print(f"Incus {serial} promoted")


def sync(www, bootstrap=False):
    require(www.is_dir() and not www.is_symlink(), "invalid web root")
    www = www.resolve()
    state = www.parent / ".streams-backups"
    with feed["locked"](state), tempfile.TemporaryDirectory(dir=state) as directory:
        require(state.stat().st_dev == www.stat().st_dev, "backup must share the web filesystem")
        promote(www, state, Path(directory), feed["fetch_release"](), bootstrap)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--www", required=True, type=Path)
    parser.add_argument("--bootstrap", action="store_true", help="initialize before nginx starts")
    args = parser.parse_args()
    os.umask(0o022)
    sync(args.www, args.bootstrap)
