"""Stage a rolling release, then switch its verified assets and tag in place."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess as sp
import tempfile

REPO = "podcctv/alpine-base"
TAG = "continuous"
META = "runman-release.json"
DEST = Path("dist")


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def api(path, method="GET", **fields):
    cmd = ["gh", "api", f"repos/{REPO}/{path}", "-X", method]
    if fields:
        cmd.extend(["--input", "-"])
    data = sp.check_output(cmd, input=json.dumps(fields).encode() if fields else None, timeout=60)
    return json.loads(data) if data else None


def digest(path):
    with path.open("rb") as f:
        return "sha256:" + hashlib.file_digest(f, "sha256").hexdigest()


def serial(value):
    require(re.fullmatch(r"[1-9][0-9]*_[1-9][0-9]*", value), "invalid serial")
    return tuple(map(int, value.split("_")))


def assets():
    r = api("releases/tags/" + TAG)
    require(not r["draft"] and not r.get("immutable") and r["prerelease"], "not the rolling release")
    return r, {a["name"]: (a["id"], a["digest"]) for a in r["assets"]}


def tag():
    ref = api("git/ref/tags/" + TAG)["object"]
    require(ref["type"] == "commit", "expected lightweight tag")
    return ref["sha"]


def rename(record, name):
    result = api(f"releases/assets/{record[0]}", "PATCH", name=name)
    require((result["name"], result["digest"]) == (name, record[1]), "asset rename mismatch")


def move(commit, rollback=False):
    result = api("git/refs/tags/" + TAG, "PATCH", sha=commit, force=rollback)
    require(result["object"]["sha"] == commit, "tag mismatch")


def download(directory, names):
    sp.run(["gh", "release", "download", TAG, "-R", REPO, "-D", directory,
            *[arg for name in names for arg in ("-p", name)]], check=True, timeout=600)


def main(work):
    target = os.environ["GITHUB_SHA"]
    require(os.environ["GITHUB_REPOSITORY"] == REPO and os.environ["GITHUB_REF"] == "refs/heads/main",
            "only the upstream main branch may publish")
    meta = json.loads((DEST / META).read_bytes())
    require(meta["commit"] == target and meta["serial"] == os.environ["SERIAL"], "wrong build")
    require([meta["alpine"], meta["openssh"]] == Path("alpine.lock").read_text().split(), "lock mismatch")
    names = sorted(p.name for p in DEST.iterdir() if p.name != META) + [META]
    require(len(names) == 13, "incomplete release")
    old_tag = tag()
    release, old = assets()
    route = f'releases/{release["id"]}'

    def current():
        require(api("branches/main")["commit"]["sha"] == target, "superseded build")
        require(tag() == old_tag, "tag changed")

    current()
    if META in old:
        download(work, [META])
        require(digest(work / META) == old[META][1], "prior metadata mismatch")
        previous = json.loads((work / META).read_bytes())
        require(previous["commit"] == old_tag, "prior commit mismatch")
        require(serial(meta["serial"]) > serial(previous["serial"]), "stale build or rerun")
        require(tuple(map(int, meta["alpine"].split("."))) >= tuple(map(int, previous["alpine"].split("."))),
                "branch downgrade")
        require(set(old) == set(names), "unexpected assets, inspect before changing the release")
    else:
        # Only the known pre-migration release may lack a serial ledger.
        require(release["id"] == 436091764 and old_tag == "4d58c12cc3128375a6a579c38bc95275868fcdb4"
                and set(old) == {n.replace("3.25", "3.24") for n in names if n != META},
                "unrecognized legacy release")

    expected = {n: digest(DEST / n) for n in names}
    for n in names:
        shutil.copyfile(DEST / n, work / ("next-" + n))
    try:
        sp.run(["gh", "release", "upload", TAG, "-R", REPO, *sorted(work.glob("next-*"))],
               check=True, timeout=600)
        staged = assets()[1]
        new = {n: staged["next-" + n] for n in names}
        require(staged == {**old, **{"next-" + n: new[n] for n in names}}
                and all(new[n][1] == expected[n] for n in names), "staging digest mismatch")
        current()
        # The metadata is the last public asset switched. Mirrors additionally
        # require the exact successful Actions run, tag and main HEAD.
        for name in names:
            if name in old:
                rename(old[name], "prior-" + name)
            rename(new[name], name)
        current()
        if old_tag != target:
            move(target)
        api(route, "PATCH", target_commitish=target, make_latest="false",
            name="Continuous build", body=f"Alpine {meta['alpine']} + Debian 13, OpenSSH {meta['openssh']}\n"
                                         f"Build {meta['serial']} from {target}.")
        require(tag() == target and all(assets_record == new.get(n) for n, assets_record in
                ((k, v) for k, v in assets()[1].items() if k in names)), "release mismatch")
        download(work / "live", names)
        require(all(digest(work / "live" / n) == expected[n] for n in names), "download mismatch")
    except BaseException:
        print("Restoring previous continuous release", flush=True)
        seen = assets()[1]
        for n in reversed(names):
            if seen.get(n) and seen[n] != old.get(n) and seen[n][1] == expected[n]:
                rename(seen[n], "next-" + n)
            if "prior-" + n in seen and seen["prior-" + n] == old.get(n):
                rename(old[n], n)
        if old_tag != target and tag() == target:
            move(old_tag, rollback=True)
        api(route, "PATCH", target_commitish=release["target_commitish"], name=release["name"],
            body=release["body"] or "", make_latest="false")
        for n, record in assets()[1].items():
            if n.startswith("next-") and expected.get(n[5:]) == record[1]:
                api(f"releases/assets/{record[0]}", "DELETE")
        require(assets()[1] == old, "manual recovery needed")
        raise
    # Only discard known prior asset IDs once a complete readback succeeds.
    seen = assets()[1]
    for n, record in old.items():
        require(seen["prior-" + n if n in new else n] == record, "prior asset changed")
        api(f"releases/assets/{record[0]}", "DELETE")
    require(assets()[1] == new, "unexpected assets after publish")
    print("Verified rolling release", meta, flush=True)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as temp:
        main(Path(temp))
