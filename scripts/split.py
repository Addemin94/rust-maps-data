#!/usr/bin/env python3
"""Files larger than GitHub's per-asset limit (2 GiB): published as parts.

A file over SPLIT_BYTES (1.9 GB; env RUST_MAPS_SPLIT_BYTES for tests) is uploaded as
`<name>.part000`, `<name>.part001`, ... (each at most SPLIT_BYTES). Wherever a file entry is
listed (manifests, latest.json `files.<kind>`, graph nodes, builder-state metadata) it then has
`parts: [{name, size, sha256}]` next to its own `name`, `size` and `sha256` (of the whole file):
clients download the parts, concatenate them in order and check the whole file's sha256
(`rust-maps fetch` / `update` do). No `parts`: the file is one asset, as before.

Imported by the other scripts (no CLI of its own).
"""

import hashlib
import os

SPLIT_BYTES = int(os.environ.get("RUST_MAPS_SPLIT_BYTES") or 1_900_000_000)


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
