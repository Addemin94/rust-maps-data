#!/usr/bin/env python3
"""Border graphs of the enabled cut sets: routing across regions (rust-maps docs/cross-border-routing.md).

  borders.py build --config pipeline/regions.json --dist DIST --tag TAG --bin rust-maps --out OUT
                   [--latest latest.json] [--repo OWNER/NAME] [--route id=path ...] [--dry-run]

For every enabled cut set in regions.json (`cut_sets.<set>`: `cuts` file, `regions`, `enabled`), the
newest `.route` of each region of the set: this run's (DIST/<id>.manifest.json, published in TAG)
or the one latest.json points at, downloaded from its release and sha256-checked (`--route id=path`
uses a local file instead, for dry runs). Every region must have been built with the set's cuts
(its manifest's `cut.hash`); at least two regions are needed. Then `rust-maps borders <routes> -o
OUT/<set>.borders` (writes OUT/<set>.borders.json, the per-border report) and
OUT/<set>.borders.entry.json, the latest.json entry `borders.<set>`:

  {"release", "name", "size", "sha256", "cut_hash", "regions": {"<id>": "<sha256 of its .route>"},
   "report": {"name", "size", "sha256"}, "unmatched"}

Unless --dry-run, the two files are uploaded to release TAG (`gh release upload --clobber`), and
DIST gets a copy of the entry for update_latest.py. A border graph is rebuilt with every release
of a region of its set (seconds); one built from regions of different dates reports their gap.
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import urllib.request


def sha256_file(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def load(p):
    with open(p) as f:
        return json.load(f)


def region_entries(a, latest):
    """id -> {release, route: {name, size, sha256}, cut_hash} from this run's manifests, else latest.json."""
    out = {}
    for rid, e in (latest.get("regions") or {}).items():
        r = (e.get("files") or {}).get("route")
        if r:
            out[rid] = {"release": e["release"], "route": r, "cut_hash": (e.get("cut") or {}).get("hash")}
    if a.dist and os.path.isdir(a.dist):
        for n in os.listdir(a.dist):
            if n.endswith(".manifest.json") and n != "manifest.json":
                m = load(os.path.join(a.dist, n))
                r = next((f for f in m.get("files", []) if f["name"].endswith(".route")), None)
                if r:
                    out[m["region"]] = {"release": a.tag, "route": r, "cut_hash": (m.get("cut") or {}).get("hash")}
    return out


def fetch_route(a, rid, e, work):
    local = dict(x.split("=", 1) for x in a.route).get(rid)
    if local:
        return local, sha256_file(local)
    dest = os.path.join(work, e["route"]["name"])
    url = f"https://github.com/{a.repo}/releases/download/{e['release']}/{e['route']['name']}"
    if not (os.path.isfile(dest) and sha256_file(dest) == e["route"]["sha256"]):
        print(f"{rid}: downloading {url}")
        with urllib.request.urlopen(url, timeout=600) as r, open(dest + ".part", "wb") as f:
            shutil.copyfileobj(r, f)
        os.replace(dest + ".part", dest)
    got = sha256_file(dest)
    if got != e["route"]["sha256"]:
        sys.exit(f"{rid}: {dest} sha256 {got} != {e['route']['sha256']}")
    return dest, got


def cmd_build(a):
    cfg = load(a.config)
    latest = load(a.latest) if a.latest and os.path.isfile(a.latest) else {}
    entries = region_entries(a, latest)
    os.makedirs(a.out, exist_ok=True)
    work = os.path.join(a.out, "routes")
    os.makedirs(work, exist_ok=True)
    built = 0
    for name, cs in (cfg.get("cut_sets") or {}).items():
        if not cs.get("enabled"):
            print(f"cut set {name}: disabled")
            continue
        cut_hash = load(cs["cuts"]).get("hash")
        routes, shas = [], {}
        local = dict(x.split("=", 1) for x in a.route)
        for rid in cs["regions"]:
            e = entries.get(rid)
            if e is None and rid in local:
                e = {"release": "local", "route": {"name": os.path.basename(local[rid])}, "cut_hash": cut_hash}
            if e is None:
                print(f"cut set {name}: {rid} is not published yet; left out")
                continue
            if e["cut_hash"] != cut_hash and rid not in local:
                print(f"cut set {name}: {rid} {e['release']} was not built with this cut set ({e['cut_hash']}); left out")
                continue
            p, sha = fetch_route(a, rid, e, work)
            routes.append(p)
            shas[rid] = sha
        if len(routes) < 2:
            print(f"cut set {name}: {len(routes)} region(s) available, a border graph needs two; skipped")
            continue
        out = os.path.join(a.out, f"{name}.borders")
        r = subprocess.run([a.bin, "borders", *routes, "-o", out], capture_output=True, text=True)
        sys.stderr.write(r.stderr)
        if r.returncode != 0:
            sys.exit(f"cut set {name}: rust-maps borders failed")
        rep = os.path.join(a.out, f"{name}.borders.json")
        report = load(rep)
        entry = {
            "release": a.tag,
            "name": f"{name}.borders",
            "size": os.path.getsize(out),
            "sha256": sha256_file(out),
            "cut_hash": cut_hash,
            "regions": shas,
            "report": {"name": f"{name}.borders.json", "size": os.path.getsize(rep), "sha256": sha256_file(rep)},
            "unmatched": sum(1 for _ in report.get("unmatched", [])),
        }
        ep = os.path.join(a.out, f"{name}.borders.entry.json")
        with open(ep, "w") as f:
            json.dump(entry, f, indent=2)
            f.write("\n")
        print(f"cut set {name}: {entry['name']} {entry['size']} bytes, regions {', '.join(shas)}, {entry['unmatched']} unmatched chains")
        if a.dry_run:
            print(f"[dry-run] would upload {out} and {rep} to {a.tag} and add borders.{name} to latest.json:\n" + json.dumps(entry, indent=2))
        else:
            subprocess.run(["gh", "release", "upload", a.tag, out, rep, "--clobber", "--repo", a.repo], check=True)
            if a.dist:
                shutil.copyfile(ep, os.path.join(a.dist, os.path.basename(ep)))
        built += 1
    print(f"{built} border graph(s)")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--config", default="pipeline/regions.json")
    b.add_argument("--dist", help="this run's published manifests (publish.py finalize --out)")
    b.add_argument("--latest", default="latest.json")
    b.add_argument("--tag", required=True)
    b.add_argument("--bin", required=True, help="the rust-maps binary")
    b.add_argument("--out", required=True)
    b.add_argument("--repo", default="Addemin94/rust-maps-data")
    b.add_argument("--route", action="append", default=[], help="id=path: a local .route for region id (dry runs)")
    b.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.cmd == "build":
        cmd_build(a)


if __name__ == "__main__":
    main()
