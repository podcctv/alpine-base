"""Verify the two independently committed mirror receipts refer to the same build."""
import hashlib
import json
from pathlib import Path
import sys

server = Path(sys.argv[1])
www = server / "www"
runman = json.loads((server / ".runman-backups/last-verified.json").read_bytes())
incus = json.loads((server / ".streams-backups/current.json").read_bytes())
if incus["bootstrap"] or incus["release"] != runman["release"]:
    raise SystemExit("mirror receipts differ, retry after inspecting the service log")
manifest = json.loads((www / "runman/images.json").read_bytes())
if manifest != runman["manifest"] or any(i["serial"] != incus["release"]["serial"] for i in manifest["images"]):
    raise SystemExit("Runman changed after sync")
hashes = [hashlib.sha256((www / "streams/v1" / filename).read_bytes()).hexdigest()
          for filename in ("index.json", "images.json")]
if hashes != incus["metadata"]:
    raise SystemExit("Incus changed after sync")
print("Both mirrors verified", incus["release"]["serial"], incus["release"]["commit"])
