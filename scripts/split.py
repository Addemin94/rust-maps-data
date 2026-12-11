#!/usr/bin/env python3
"""Files larger than GitHub's per-asset limit (2 GiB): published as parts.

A file over SPLIT_BYTES (1.9 GB; env RUST_MAPS_SPLIT_BYTES for tests) is uploaded as
`<name>.part000`, `<name>.part001`, ... (each at most SPLIT_BYTES). Wherever a file entry is
listed (manifests, latest.json `files.<kind>`, graph nodes, builder-state metadata) it then has
`parts: [{name, size, sha256}]` next to its own `name`, `size` and `sha256` (of the whole file):
clients download the parts, concatenate them in order and check the whole file's sha256
(`rust-maps fetch` / `update` do). No `parts`: the file is one asset, as before.

A release's full files are published as one bundle, `<region>.tar.zst` ([`bundle`]): a tar of
the data files and the coverage polygon, `zstd -19 --long=27` (multithreaded). The manifest's
`bundle` is {name, size, sha256[, parts], members: [{name, size, sha256}]}; the raw full files
are not published (the `files` entries still describe them: they are what is installed, and
patches refer to them). A bundle over SPLIT_BYTES is published as parts like any other file.
`rust-maps fetch` / `update` download the bundle (resumably), unpack the members they need
straight from the compressed stream and check each against `members`.

Imported by the other scripts (no CLI of its own).
"""

import hashlib
import os
import subprocess
import tarfile

SPLIT_BYTES = int(os.environ.get("RUST_MAPS_SPLIT_BYTES") or 1_900_000_000)
# zstd level of the bundles (env RUST_MAPS_BUNDLE_LEVEL for quick tests); the window (--long=27,
# 128 MiB) is what the device's decoder allows (it takes up to 2^30).
BUNDLE_LEVEL = int(os.environ.get("RUST_MAPS_BUNDLE_LEVEL") or 19)
BUNDLE_LONG = 27


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def split(path):
    """Writes the parts of `path` next to it when it is larger than SPLIT_BYTES; returns
    [{name, size, sha256}] (None when it fits in one asset)."""
    size = os.path.getsize(path)
    if size <= SPLIT_BYTES:
        return None
    parts = []
    with open(path, "rb") as f:
        i = 0
        while True:
            p = f"{path}.part{i:03d}"
            h, n = hashlib.sha256(), 0
            with open(p, "wb") as o:
                while n < SPLIT_BYTES:
                    b = f.read(min(1 << 20, SPLIT_BYTES - n))
                    if not b:
                        break
                    o.write(b)
                    h.update(b)
                    n += len(b)
            if n == 0:
                os.remove(p)
                break
            parts.append({"name": os.path.basename(p), "size": n, "sha256": h.hexdigest()})
            i += 1
    return parts


class _Frames:
    """A file-like sink for tarfile that compresses into one zstd frame per segment: level()
    starts a new frame (a zstd process appending to the same file); a concatenation of frames
    is one zstd stream to every decoder."""

    def __init__(self, path):
        self.f = open(path, "wb")
        self.p = None
        self.n = 0

    def level(self, lvl):
        self._end()
        self.p = subprocess.Popen(["zstd", "-q", "-c", f"-{lvl}", *(["--ultra"] if lvl > 19 else []), f"--long={BUNDLE_LONG}", "-T0"],
                                  stdin=subprocess.PIPE, stdout=self.f)

    def write(self, b):
        self.p.stdin.write(b)
        self.n += len(b)
        return len(b)

    def tell(self):
        return self.n

    def _end(self):
        if self.p:
            self.p.stdin.close()
            if self.p.wait() != 0:
                raise RuntimeError(f"zstd failed ({self.p.returncode})")
            self.p = None

    def close(self):
        self._end()
        self.f.close()


def bundle(d, rid, names):
    """Writes d/<rid>.tar.zst: a tar (members in this order, plain names, no metadata) of the
    files `names` in d, compressed with zstd (--long=27, all cores): level BUNDLE_LEVEL, except
    the entropy-coded .hxb, which gets its own frame at level 3 (level 19 would spend minutes on
    it for < 0.2 %). Splits it into parts when over SPLIT_BYTES. Returns the manifest's
    `bundle` entry."""
    out = os.path.join(d, f"{rid}.tar.zst")
    members = [{"name": n, "size": os.path.getsize(os.path.join(d, n)), "sha256": sha256_file(os.path.join(d, n))} for n in names]
    z = _Frames(out)
    try:
        t = tarfile.open(fileobj=z, mode="w", format=tarfile.PAX_FORMAT)
        cur = None
        for m in members:
            lvl = 3 if m["name"].endswith(".hxb") else BUNDLE_LEVEL
            if lvl != cur:
                z.level(lvl)
                cur = lvl
            ti = tarfile.TarInfo(m["name"])
            ti.size, ti.mode, ti.mtime = m["size"], 0o644, 0
            with open(os.path.join(d, m["name"]), "rb") as f:
                t.addfile(ti, f)
        if cur is None:
            z.level(BUNDLE_LEVEL)
        t.close()
    finally:
        z.close()
    e = {"name": os.path.basename(out), "size": os.path.getsize(out), "sha256": sha256_file(out)}
    parts = split(out)
    if parts:
        e["parts"] = parts
    e["members"] = members
    return e


def unbundle(path, be, d, names=None):
    """Unpacks the members `names` (default: all) of the bundle file `path` (entry `be`) into d,
    streaming (no tar on disk), and checks each against `be["members"]`. Returns their paths."""
    want = {m["name"]: m for m in be["members"] if names is None or m["name"] in names}
    missing = set(names or []) - set(want)
    if missing:
        raise RuntimeError(f"{be['name']}: not in its member list: {sorted(missing)}")
    got = {}
    z = subprocess.Popen(["zstd", "-q", "-dc", f"--long={BUNDLE_LONG}", path], stdout=subprocess.PIPE)
    try:
        with tarfile.open(fileobj=z.stdout, mode="r|") as t:
            for ti in t:
                m = want.get(ti.name)
                if m is None or not ti.isfile():
                    continue
                out = os.path.join(d, m["name"])
                h, n = hashlib.sha256(), 0
                src = t.extractfile(ti)
                with open(out + ".tmp", "wb") as o:
                    for b in iter(lambda: src.read(1 << 20), b""):
                        o.write(b)
                        h.update(b)
                        n += len(b)
                if n != m["size"] or h.hexdigest() != m["sha256"]:
                    os.remove(out + ".tmp")
                    raise RuntimeError(f"{m['name']} in {be['name']}: size / sha256 differ from its member entry")
                os.replace(out + ".tmp", out)
                got[m["name"]] = out
                if len(got) == len(want):
                    break
    finally:
        z.stdout.close()
        z.kill()
        z.wait()
    if len(got) != len(want):
        raise RuntimeError(f"{be['name']}: members missing: {sorted(set(want) - set(got))}")
    return got


def full_assets(m):
    """The release assets of a manifest's (or graph node's) full files: its bundle's (or the
    bundle's parts), else (older builds) each file's asset or parts."""
    if m.get("bundle"):
        return assets(m["bundle"])
    files = m["files"].values() if isinstance(m["files"], dict) else m["files"]
    return [x for fe in files for x in assets(fe)]


def assets(fe):
    """The release assets of a file entry: its parts, or the file itself ({name, size, sha256})."""
    if fe.get("parts"):
        return [{k: p[k] for k in ("name", "size", "sha256")} for p in fe["parts"]]
    return [{k: fe[k] for k in ("name", "size", "sha256")}]


def join(d, fe):
    """Concatenates the downloaded parts of `fe` in directory d into d/<name> (removing them) and
    checks size and sha256. A single-asset entry is only checked."""
    out = os.path.join(d, fe["name"])
    if fe.get("parts"):
        with open(out + ".tmp", "wb") as o:
            for p in fe["parts"]:
                pp = os.path.join(d, p["name"])
                with open(pp, "rb") as f:
                    for b in iter(lambda: f.read(1 << 20), b""):
                        o.write(b)
                os.remove(pp)
        os.replace(out + ".tmp", out)
    if os.path.getsize(out) != fe["size"] or sha256_file(out) != fe["sha256"]:
        raise RuntimeError(f"{fe['name']}: size / sha256 differ from its entry")
    return out
