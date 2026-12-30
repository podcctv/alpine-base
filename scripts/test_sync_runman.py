#!/usr/bin/env python3
"""Offline tests: mock the HTTP boundary, exercise real files, locks, gzip, tar and rename."""
from copy import deepcopy
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import tarfile
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("sync_runman", Path(__file__).with_name("sync_runman.py"))
sync = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sync)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def manifest(serial):
    items = []
    files = {}
    for arch in ("amd64", "arm64"):
        name = f"rootfs-alpine-{arch}-{serial}.tar.zst"
        files[name] = data = (arch + serial).encode()
        items.append(dict(arch=arch, serial=serial, name="Alpine Linux 3.25", id="alpine",
                          stop_signal="SIGUSR2", file=name, size=len(data), sha256=digest(data)))
    files[sync.INDEX] = json.dumps({"format": "runman-images:1", "images": items}).encode()
    return files


def bundle(files, extra=None):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz", format=tarfile.GNU_FORMAT) as tar:
        directory = tarfile.TarInfo("./")
        directory.type = tarfile.DIRTYPE
        tar.addfile(directory)
        for name, data in files.items():
            entry = tarfile.TarInfo("./" + name)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
        if extra:
            tar.addfile(extra, io.BytesIO(b"x" * extra.size))
    return stream.getvalue()


class SyncTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.www = self.base / "www"
        self.live = self.www / "runman"
        self.live.mkdir(parents=True)
        self.old = manifest("9_12")
        self.new = manifest("10_1")
        self.backups = self.base / ".runman-backups"
        self.put(self.old)
        self.release = dict(draft=False, tag_name="continuous", assets=[])
        self.refs = {ref: {"object": dict(type="commit", sha="a" * 40), "ref": "refs/" + ref}
                     for ref in ("tags/continuous", "heads/main")}
        self.run = dict(id=10, run_attempt=1, status="completed", conclusion="success", head_branch="main",
                        head_sha="a" * 40, path=".github/workflows/build.yml", event="schedule")
        self.responses = {sync.API + "releases/tags/continuous": self.release,
                          sync.API + "actions/runs/10": self.run}
        self.responses.update({sync.API + "git/ref/" + ref: data for ref, data in self.refs.items()})
        self.prepare()
        self.requests = []
        self.fail_on = ""
        network = patch.object(sync, "download", self.emulate)
        network.start()
        self.addCleanup(network.stop)

    def prepare(self, archive=None, **fields):
        feed = archive or bundle(self.new)
        streams = b"incus"
        self.meta = dict(format=1, serial="10_1", alpine="3.25", openssh="10.6_p2-r0",
                         commit="a" * 40, size=len(feed), sha256=digest(feed), streams_size=len(streams),
                         streams_sha256=digest(streams))
        self.meta.update(fields)
        self.release["assets"] = []
        for name, data in ((sync.METADATA, json.dumps(self.meta).encode()),
                           (sync.STREAMS, streams), (sync.FEED, feed)):
            url = sync.DOWNLOAD + name
            self.release["assets"].append(dict(name=name, digest="sha256:" + digest(data),
                                               size=len(data), state="uploaded", browser_download_url=url))
            self.responses[url] = data

    def put(self, files):
        for name, body in files.items():
            (self.live / name).write_bytes(body)

    def emulate(self, url, destination, limit):
        self.requests.append(url)
        if url in self.responses:
            data = self.responses[url]
            if isinstance(data, dict):
                data = json.dumps(data).encode()
        else:
            origin, name = url.rsplit("/", 1)
            self.assertIn(origin, sync.ORIGINS)
            data = (self.live / name).read_bytes()
            if (url == self.fail_on and (self.live / sync.INDEX).exists()
                    and (self.live / sync.INDEX).read_bytes() == self.new[sync.INDEX]):
                data = b"!" + data[1:]
        self.assertLessEqual(len(data), limit)
        Path(destination).write_bytes(data)

    def check_files(self, files, directory=None):
        for name, data in files.items():
            self.assertEqual(((directory or self.live) / name).read_bytes(), data)

    def test_upgrade_keeps_old_urls_and_private_backup(self):
        sync.sync(self.www)
        self.check_files(self.new)
        self.check_files(self.old, self.backups / "9_12-before-10_1")
        for name in self.old.keys() - {sync.INDEX}:
            self.assertEqual((self.live / name).read_bytes(), self.old[name])
        for origin in sync.ORIGINS:
            for name in self.new:
                self.assertIn(origin + "/" + name, self.requests)
        self.assertNotIn(sync.DOWNLOAD + sync.STREAMS, self.requests)
        self.assertEqual((self.live / sync.INDEX).stat().st_mode & 0o777, 0o644)

    def test_idempotent_then_detect_corruption(self):
        sync.sync(self.www)
        self.requests.clear()
        inode = (self.live / sync.INDEX).stat().st_ino
        sync.sync(self.www)
        self.assertNotIn(sync.DOWNLOAD + sync.FEED, self.requests)
        self.assertEqual(inode, (self.live / sync.INDEX).stat().st_ino)
        self.prepare(archive=b"different")
        with self.assertRaises(ValueError):
            sync.sync(self.www)
        self.prepare()
        (self.live / next(iter(self.new))).write_bytes(b"broken")
        with self.assertRaises(ValueError):
            sync.sync(self.www)

    def test_initial_setup_and_offline_bootstrap(self):
        with self.assertRaises(ValueError):
            sync.sync(self.www, bootstrap=True)
        shutil.rmtree(self.live)
        sync.sync(self.www, bootstrap=True)
        self.check_files(self.new)
        self.assertFalse(any(url.startswith(sync.ORIGINS) for url in self.requests))
        self.assertFalse((self.backups / "last-verified.json").exists())
        sync.sync(self.www)
        self.assertTrue((self.backups / "last-verified.json").exists())

    def test_rollback_when_full_download_fails(self):
        for origin in sync.ORIGINS:
            self.fail_on = origin + "/" + next(iter(self.new))
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                sync.sync(self.www)
            self.check_files(self.old)
            self.assertFalse((self.backups / "last-verified.json").exists())
        self.fail_on = ""
        sync.sync(self.www)
        self.check_files(self.new)

    def test_first_sync_rollback(self):
        shutil.rmtree(self.live)
        self.fail_on = sync.ORIGINS[1] + "/" + next(iter(self.new))
        with self.assertRaises(ValueError):
            sync.sync(self.www)
        self.assertFalse(self.live.exists())

    def test_new_archives_are_verified_before_swap(self):
        previous = (self.live / sync.INDEX).stat().st_ino
        with patch.object(sync, "verify_assets", side_effect=[ValueError("CDN mismatch"), None]):
            with self.assertRaisesRegex(ValueError, "CDN mismatch"):
                sync.sync(self.www)
        self.assertEqual((self.live / sync.INDEX).stat().st_ino, previous)
        self.check_files(self.old)

    def test_receipt_detects_out_of_band_downgrade(self):
        sync.sync(self.www)
        self.put(self.old)
        with self.assertRaisesRegex(ValueError, "older than"):
            sync.sync(self.www)

    def test_signal_after_replace_rolls_back(self):
        replace = os.replace

        def interrupt(src, dest):
            replace(src, dest)
            if Path(src).name == sync.INDEX:
                raise SystemExit(143)

        with patch.object(os, "replace", interrupt), self.assertRaises(SystemExit):
            sync.sync(self.www)
        self.check_files(self.old)

    def test_release_changes_during_update(self):
        with patch.object(sync, "fetch_release", side_effect=[self.meta, {}]), self.assertRaises(ValueError):
            sync.sync(self.www)
        self.check_files(self.old)

    def test_serial_monotonic_by_integer_pair(self):
        self.assertGreater(sync.serial_key("10_10"), sync.serial_key("10_9"))
        for bad in ("0_1", "1_0", "1_2_3", "1", "01_001", "1_2/../x", "-1_1"):
            with self.assertRaises(ValueError):
                sync.serial_key(bad)
        self.put(manifest("11_1"))
        with self.assertRaisesRegex(ValueError, "downgrade"):
            sync.sync(self.www)

    def test_lock_and_disk(self):
        with sync.locked(self.backups), self.assertRaises(BlockingIOError):
            sync.sync(self.www)
        with patch.object(shutil, "disk_usage") as space:
            space.return_value.free = 0
            with self.assertRaisesRegex(ValueError, "space"):
                sync.sync(self.www)
        self.check_files(self.old)

    def test_symlinks_rejected(self):
        (self.live / next(iter(self.new))).symlink_to(self.live / sync.INDEX)
        with self.assertRaises(ValueError):
            sync.sync(self.www)
        self.check_files(self.old)
        shutil.rmtree(self.live)
        self.live.symlink_to(self.base)
        with self.assertRaises(ValueError):
            sync.sync(self.www)

    def test_bad_github_evidence(self):
        for obj, key, bad in (
            (self.release, "draft", True), (self.release, "tag_name", "other"),
            (self.refs["tags/continuous"]["object"], "sha", "b" * 40),
            (self.refs["heads/main"]["object"], "type", "tag"),
            (self.run, "run_attempt", 2), (self.run, "status", "running"),
            (self.run, "event", "pull_request"), (self.run, "head_branch", "other"),
            (self.run, "head_sha", "c" * 40), (self.run, "path", "other.yml"),
            (self.run, "conclusion", "failure"),
        ):
            with self.subTest(key=key), patch.dict(obj, {key: bad}), self.assertRaises(ValueError):
                sync.fetch_release()
        for item in self.release["assets"]:
            for key, bad in (("digest", "sha256:" + "0"*64), ("size", item["size"] + 1),
                             ("state", "pending"), ("browser_download_url", "https://example.com/")):
                with self.subTest(key=key), patch.dict(item, {key: bad}), self.assertRaises(ValueError):
                    sync.fetch_release()
        self.assertEqual(sync.fetch_release(), self.meta)

    def test_bad_release_policy_and_bytes(self):
        for field, value in (("alpine", "3.24"), ("openssh", "10.3_p1-r2"), ("format", True)):
            self.prepare(**{field: value})
            with self.assertRaises(ValueError):
                sync.sync(self.www)
        self.prepare()
        self.responses[sync.DOWNLOAD + sync.FEED] = b"corrupt"
        with self.assertRaises(ValueError):
            sync.sync(self.www)
        self.check_files(self.old)

    def test_bad_manifest(self):
        original = json.loads(self.new[sync.INDEX])
        for key, value in (("name", "Alpine Linux 3.24"), ("serial", "9_1"), ("id", "debian"),
                           ("file", "../rootfs"), ("arch", "arm64"), ("size", True),
                           ("stop_signal", "SIGTERM"), ("sha256", "z"*64)):
            bad = deepcopy(original)
            bad["images"][0][key] = value
            with self.subTest(key=key), self.assertRaises(ValueError):
                sync.validate_manifest(bad, "10_1")
        self.new[next(iter(self.new))] = b"modified"
        self.prepare()
        with self.assertRaises(ValueError):
            sync.sync(self.www)
        self.check_files(self.old)

    def test_tar_paths_links_duplicates_and_missing_members(self):
        for name, kind in (("../escape", tarfile.REGTYPE), ("/absolute", tarfile.REGTYPE),
                           ("./images.json", tarfile.REGTYPE), ("./extra", tarfile.SYMTYPE),
                           ("./hard", tarfile.LNKTYPE), ("./fifo", tarfile.FIFOTYPE)):
            extra = tarfile.TarInfo(name)
            extra.type = kind
            extra.size = 1
            self.prepare(archive=bundle(self.new, extra))
            with self.subTest(name=name), self.assertRaises(ValueError):
                sync.sync(self.www)
        self.new.pop(sync.INDEX)
        self.prepare()
        with self.assertRaises(ValueError):
            sync.sync(self.www)
        self.check_files(self.old)


if __name__ == "__main__":
    unittest.main()
