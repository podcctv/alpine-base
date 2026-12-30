"""Exercise the actual generator, archive, immutable file and metadata switch paths offline."""
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
s = runpy.run_path(str(HERE / "sync_streams.py"))


class IncusSync(unittest.TestCase):
    def generate(self, path, version, serial):
        args = [sys.executable, "-I", str(HERE / "generate-streams.py"),
                "--output-dir", str(path), "--build-id", "20261230_" + serial]
        for osname, release in (("debian", "13"), ("alpine", version)):
            for arch in s["ARCHES"]:
                base = self.root / osname / arch
                base.mkdir(parents=True, exist_ok=True)
                for name in ("incus.tar.xz", "rootfs.squashfs"):
                    (base / name).write_text(name + osname + release + arch + serial)
                args += ["--image", f"{osname}:{release}:{arch}:{base}"]
        subprocess.run(args, check=True, stdout=subprocess.DEVNULL)

    def pack(self, extra=None):
        with tarfile.open(self.archive, "w:gz") as bundle:
            bundle.add(self.new, ".")
            if extra:
                bundle.addfile(extra)
        self.meta.update(streams_size=self.archive.stat().st_size,
                         streams_sha256=s["sha"](self.archive))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.www, self.new = self.root / "www", self.root / "new"
        self.generate(self.www, "3.24", "9_9")
        self.generate(self.new, "3.25", "10_1")
        for root in (self.new, self.www):
            (root / "runman").mkdir()
            (root / "runman/images.json").write_text(root.name)
        self.archive = self.root / "incus-streams.tar.gz"
        self.meta = {"serial": "10_1"}
        self.pack()
        self.prior = self.metadata()
        self.urls = []

        def verify(url, size, sha, work):
            self.urls.append(url)
            s["feed"]["verify_file"](self.www / url.split("/", 3)[3], size, sha)

        mocks = patch.dict(s["feed"], {
            "fetch_release": lambda: self.meta,
            "download": lambda url, dest, limit: shutil.copyfile(self.archive, dest),
            "verify_url": verify,
        })
        mocks.start()
        self.addCleanup(mocks.stop)

    def metadata(self):
        return [(self.www / name).read_bytes() for name in s["META"]]

    def test_upgrade_and_noop(self):
        old_files = list((self.www / "images").rglob("rootfs.squashfs"))
        s["sync"](self.www)
        self.assertEqual(s["inspect_tree"](self.www)[0], "10_1")
        self.assertEqual(len(set(self.urls)), 20)
        self.assertTrue(all(p.is_file() for p in old_files))
        self.assertEqual((self.www / "runman/images.json").read_text(), "www")
        with patch.dict(s["feed"], download=lambda *_: self.fail("duplicate download")):
            s["sync"](self.www)
        self.meta["streams_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "same serial"):
            s["sync"](self.www)

    def test_bootstrap_only_into_fresh_mirror(self):
        with self.assertRaisesRegex(ValueError, "bootstrap"):
            s["sync"](self.www, True)
        target = self.root / "fresh"
        target.mkdir()
        s["sync"](target, True)
        self.assertFalse(self.urls)
        self.assertFalse((target / "runman").exists())
        self.assertEqual(s["inspect_tree"](target)[0], "10_1")
        self.www = target
        s["sync"](target)
        self.assertEqual(len(set(self.urls)), 20)

    def test_rollback_and_retry(self):
        real = s["feed"]["verify_url"]

        def fail(url, *args):
            if url.startswith("https:") and url.endswith("images.json"):
                raise ValueError("public URL unavailable")
            real(url, *args)

        with patch.dict(s["feed"], verify_url=fail):
            with self.assertRaisesRegex(ValueError, "public URL"):
                s["sync"](self.www)
        self.assertEqual(self.prior, self.metadata())
        s["sync"](self.www)
        self.assertNotEqual(self.prior, self.metadata())

    def test_unsafe_archive(self):
        link = tarfile.TarInfo("images/other")
        link.type, link.linkname = tarfile.SYMTYPE, "/tmp"
        for entry in (link, tarfile.TarInfo("../test")):
            self.pack(entry)
            with self.assertRaises(ValueError):
                s["sync"](self.www)
        self.assertEqual(self.prior, self.metadata())

    def test_reject_old_changed_and_corrupt(self):
        with patch.dict(s["feed"], fetch_release=lambda: dict(self.meta, serial="9_8")):
            with self.assertRaisesRegex(ValueError, "older Incus"):
                s["sync"](self.www)
        with patch.dict(s["feed"], fetch_release=lambda: dict(self.meta, streams_sha256="0"*64)):
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                s["sync"](self.www)
        next((self.new / "images").rglob("rootfs.squashfs")).write_bytes(b"bad")
        self.pack()
        with self.assertRaisesRegex(ValueError, "mismatch"):
            s["sync"](self.www)
        self.assertEqual(self.prior, self.metadata())

    def test_interrupt_at_swap(self):
        original = s["swap"]
        count = 0

        def interrupt(*args):
            nonlocal count
            original(*args)
            count += 1
            if count == 1:
                raise KeyboardInterrupt

        with patch.dict(s["promote"].__globals__, swap=interrupt):
            with self.assertRaises(KeyboardInterrupt):
                s["sync"](self.www)
        self.assertEqual(self.prior, self.metadata())

    def test_concurrent_publish_and_wrong_product(self):
        responses = iter([self.meta, dict(self.meta, serial="10_2")])
        with patch.dict(s["feed"], fetch_release=lambda: next(responses)):
            with self.assertRaisesRegex(ValueError, "changed while staging"):
                s["sync"](self.www)
        catalog = self.new / s["META"][1]
        doc = json.loads(catalog.read_bytes())
        doc["products"].pop("alpine:3.25:arm64:default")
        catalog.write_text(json.dumps(doc))
        self.pack()
        with self.assertRaisesRegex(ValueError, "product set"):
            s["sync"](self.www)
        self.assertEqual(self.prior, self.metadata())


if __name__ == "__main__":
    unittest.main()
