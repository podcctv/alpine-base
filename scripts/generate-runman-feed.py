#!/usr/bin/env python3
"""Build a Runman Agent image feed from the Alpine rootfs build artifacts."""

import argparse
import hashlib
import json
import os
import pathlib
import re
import shutil
import tempfile
import subprocess
import sys


def sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input-dir", required=True, type=pathlib.Path)
    parser.add_argument("--output-dir", required=True, type=pathlib.Path)
    parser.add_argument("--version", required=True, help="Alpine release, e.g. 3.25")
    parser.add_argument("--serial", required=True, help="Unique serial for this exact image build")
    args = parser.parse_args()

    if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}", args.serial):
        parser.error("serial may contain only letters, digits, '.', '_' and '-'")
    validator = [sys.executable, "-I", str(pathlib.Path(__file__).with_name("validate-runman-feed.py"))]
    branch, _ = subprocess.check_output([*validator, "--policy"], text=True).split()
    if args.version != branch:
        parser.error(f"version must match the locked Alpine release {branch}")
    if not args.input_dir.is_dir():
        parser.error(f"input directory does not exist: {args.input_dir}")

    args.output_dir.mkdir(parents=True, exist_ok=True)

    pointer = args.output_dir / "images.json"
    if pointer.is_symlink():
        parser.error("refusing to replace a symlink")
    if pointer.exists():
        previous = json.loads(pointer.read_bytes())
        if any(re.fullmatch(r"[0-9]+_[0-9]+", row["serial"]) for row in previous["images"]):
            parser.error("use the verified synchronizer to update an existing production feed")
    entries = []
    for arch in ("amd64", "arm64"):
        name = f"rootfs-alpine-{arch}-{args.serial}.tar.zst"
        source = args.input_dir / name
        if not source.is_file() or source.is_symlink() or source.stat().st_size == 0:
            parser.error(f"missing or invalid {arch} archive: {source}")

        # Validate actual release, architecture and OpenSSH before publishing.
        subprocess.run([*validator, "--archive", str(source), arch], check=True)

        target = args.output_dir / name
        if target.is_symlink():
            parser.error(f"refusing to replace or reuse symlink: {target}")
        if source.resolve() != target.resolve():
            if target.exists():
                if sha256(source) != sha256(target):
                    parser.error(
                        f"serial {args.serial} already exists with different {arch} bytes"
                    )
            else:
                with tempfile.TemporaryDirectory(dir=args.output_dir) as staging:
                    temp = pathlib.Path(staging) / name
                    shutil.copyfile(source, temp)
                    temp.chmod(0o644)
                    os.link(temp, target)
        entries.append(
            {
                "id": "alpine",
                "name": f"Alpine Linux {args.version}",
                "serial": args.serial,
                "stop_signal": "SIGUSR2",
                "arch": arch,
                "file": name,
                "sha256": sha256(target),
                "size": target.stat().st_size,
            }
        )

    manifest = {"format": "runman-images:1", "images": entries}
    manifest_path = args.output_dir / "images.json"
    with tempfile.TemporaryDirectory(dir=args.output_dir) as staging:
        temp_manifest = pathlib.Path(staging) / "images.json"
        temp_manifest.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        temp_manifest.chmod(0o644)
        os.replace(temp_manifest, manifest_path)
    print(f"Runman feed ready: {manifest_path}")
    for entry in entries:
        print(
            f"  {entry['id']} {entry['arch']} serial={entry['serial']} "
            f"size={entry['size']} sha256={entry['sha256']}"
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except subprocess.CalledProcessError as exc:
        print(f"archive validation failed: {exc}", file=sys.stderr)
        raise SystemExit(exc.returncode)
