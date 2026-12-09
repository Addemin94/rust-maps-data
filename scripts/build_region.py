#!/usr/bin/env python3
"""Build, verify and smoke-test one region (the `build` job of build-maps.yml).

Steps: download the Geofabrik PBF (md5-checked) -> `rust-maps convert <pbf> --out <out>/<id>
--scratch <work> --tolerance T --variant greedy --route --areas --search --verify`: one process that
builds the `.osmc` arrays in a temporary scratch directory (no `.osmc` file; removed at the end), the
HXB file, the routing graph (mode a: weights from the exact arrays, references the HXB), the admin
areas sidecar (admin / postal boundaries for reverse geocoding), the search index (forward
geocoding) and verifies the HXB against the arrays (must print VERIFY OK) -> downloaded PBF deleted
-> smoke route with `route_build bench` on the region's test route -> areas and search header
checks -> smoke search (`rust-maps search`, the region's optional `test_search`) -> manifest +
checksums.

The binaries come from a `bin-*` release of this repo (`binaries.py fetch`); `rust-maps version
--json` is recorded in the manifest (`binaries`, `code_sha`) and checked against --binaries.

Outputs in --out:  <id>.<tol>.hxb  <id>.route  <id>.areas  <id>.search  <id>.manifest.json  <id>.sha256
The data version recorded is the PBF header's replication sequence number / timestamp (what
was actually built), with Geofabrik's state.txt (fetched before and after the download) as a
fallback for headers without them.

Run locally (no download; data commands under a memory cap):
  python3 -I scripts/build_region.py --region luxembourg --pbf ~/data/luxembourg-latest.osm.pbf \\
      --bin-dir ~/rust-maps-0.1.0-x86_64-unknown-linux-gnu --pipeline-version local \\
      --out ~/ci/out --work ~/ci/work --wrap 'systemd-run --user --scope -q -p MemoryMax=2G -p MemorySwapMax=0'
"""

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import resource
import shlex
import shutil
import struct
import subprocess
import sys
import time
import urllib.request
import zlib

UA = "rust-maps-data-pipeline/1 (+https://github.com/Addemin94/rust-maps-data)"


def log(msg):
    print(f"[{dt.datetime.now(dt.timezone.utc):%H:%M:%S}] {msg}", flush=True)


def group(title):
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::group::{title}", flush=True)
    log(f"== {title}")


def endgroup():
    if os.environ.get("GITHUB_ACTIONS"):
        print("::endgroup::", flush=True)


def open_url(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    return urllib.request.urlopen(req, timeout=timeout)


def addresses(url):
    """The addresses a URL's host resolves to (for network error messages)."""
    import socket
    import urllib.parse
    try:
        host = urllib.parse.urlsplit(url).hostname
        return sorted({ai[4][0] for ai in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
    except Exception as e:
        return [f"unresolvable: {e}"]


def fetch_text(url, tries=6):
    last = None
    for i in range(tries):
        try:
            with open_url(url, 30) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            if i + 1 < tries:
                log(f"  fetch {url} failed ({e}); retry {i + 1} in {10 * (i + 1)} s")
                time.sleep(10 * (i + 1))
    raise RuntimeError(f"fetch {url}: {last} (host resolves to {addresses(url)})")


def parse_state(text):
    out = {}
    for line in text.splitlines():
        if "=" in line and not line.lstrip().startswith("#"):
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip().replace("\\:", ":")
    return {"sequenceNumber": int(out["sequenceNumber"]), "timestamp": out.get("timestamp", "")}


def download(url, dest):
    """Streams url to dest; returns (md5 hex, size, final url)."""
    md5, size = hashlib.md5(), 0
    with open_url(url, 120) as r, open(dest, "wb") as f:
        final = r.geturl()
        total = int(r.headers.get("Content-Length") or 0)
        next_report = time.time() + 30
        while True:
            chunk = r.read(4 << 20)
            if not chunk:
                break
            f.write(chunk)
            md5.update(chunk)
            size += len(chunk)
            if time.time() > next_report:
                log(f"  downloaded {size >> 20} / {total >> 20} MB")
                next_report = time.time() + 30
    if total and size != total:
        raise RuntimeError(f"short download: {size} of {total} bytes")
    return md5.hexdigest(), size, final


def file_hash(path, algo):
    h = hashlib.new(algo)
    with open(path, "rb") as f:
        while chunk := f.read(8 << 20):
            h.update(chunk)
    return h.hexdigest()


# ---- PBF header (OSMHeader blob): replication timestamp (32), sequence (33), base url (34) ----

def _varint(b, i):
    v = s = 0
    while True:
        c = b[i]
        i += 1
        v |= (c & 0x7F) << s
        s += 7
        if c < 0x80:
            return v, i


def _fields(b):
    i = 0
    while i < len(b):
        key, i = _varint(b, i)
        fn, wt = key >> 3, key & 7
        if wt == 0:
            v, i = _varint(b, i)
        elif wt == 2:
            n, i = _varint(b, i)
            v, i = b[i:i + n], i + n
        elif wt == 1:
            v, i = b[i:i + 8], i + 8
        elif wt == 5:
            v, i = b[i:i + 4], i + 4
        else:
            raise ValueError(f"protobuf wire type {wt}")
        yield fn, v


def pbf_header(path):
    with open(path, "rb") as f:
        (n,) = struct.unpack(">I", f.read(4))
        bh = dict(_fields(f.read(n)))
        if bh.get(1) != b"OSMHeader":
            raise ValueError("first blob is not OSMHeader")
        blob = dict(_fields(f.read(bh[3])))
    if 1 in blob:
        hb = blob[1]
    elif 3 in blob:
        hb = zlib.decompress(blob[3])
    else:
        raise ValueError("OSMHeader blob not raw/zlib")
    out = {"writingprogram": None, "replication_timestamp": None, "replication_sequence": None, "replication_url": None}
    for fn, v in _fields(hb):
        if fn == 16:
            out["writingprogram"] = v.decode("utf-8", "replace")
        elif fn == 32:
            out["replication_timestamp"] = dt.datetime.fromtimestamp(v, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        elif fn == 33:
            out["replication_sequence"] = v
        elif fn == 34:
            out["replication_url"] = v.decode("utf-8", "replace")
    return out


# ---- running the tools ----

class Runner:
    def __init__(self, wrap, logdir):
        self.wrap = shlex.split(wrap) if wrap else []
        self.logdir = logdir
        self.durations = {}

    def run(self, name, cmd, capture=False):
        full = self.wrap + [str(c) for c in cmd]
        group(f"{name}: {' '.join(shlex.quote(c) for c in full)}")
        t = time.time()
        out_path = os.path.join(self.logdir, f"{name}.log")
        with open(out_path, "w") as lf:
            p = subprocess.Popen(full, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
            for line in p.stdout:
                sys.stdout.write("  " + line)
                lf.write(line)
            rc = p.wait()
        secs = round(time.time() - t, 1)
        self.durations[name] = secs
        peak = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024
        log(f"{name}: exit {rc} in {secs} s (largest child RSS so far {peak} MB)")
        endgroup()
        if rc != 0:
            raise SystemExit(f"{name} failed with exit code {rc} (log {out_path})")
        if capture:
            with open(out_path) as f:
                return f.read()
        return None


def haversine_km(a, b):
    la1, lo1, la2, lo2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 2 * 6371.0088 * math.asin(math.sqrt(h))


def file_magic(path):
    """(magic, version): both formats start with 8 magic bytes and a little-endian u32 version."""
    with open(path, "rb") as f:
        magic, ver = struct.unpack("<8sI", f.read(12))
    return magic.replace(b"\0", b" ").decode("ascii", "replace"), ver


def tol_name(t):
    t = float(t)
    if t >= 1 and t == int(t):
        return f"{int(t)}m"
    return f"{round(t * 100)}cm"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="pipeline/regions.json")
    ap.add_argument("--region", required=True)
    ap.add_argument("--out", required=True, help="output directory (artifacts)")
    ap.add_argument("--work", required=True, help="scratch directory (PBF, convert's temporary map arrays)")
    ap.add_argument("--bin-dir", required=True, help="directory with rust-maps and route_build (an extracted bin-* tarball)")
    ap.add_argument("--pbf", help="use this local PBF instead of downloading (never deleted)")
    ap.add_argument("--wrap", default="", help="command prefix for every data command, e.g. a systemd-run memory cap")
    ap.add_argument("--pipeline-version", required=True, help="from `binaries.py resolve` (recorded in the manifest)")
    ap.add_argument("--binaries", help="the JSON `binaries.py resolve` wrote (tag, commit, formats); checked against the binary")
    args = ap.parse_args()

    with open(args.config) as f:
        cfg = json.load(f)
    region = next((r for r in cfg["regions"] if r["id"] == args.region), None)
    if region is None:
        sys.exit(f"region {args.region!r} not in {args.config}")
    rid, gpath, tol = region["id"], region["geofabrik"], region["tolerance"]
    base = cfg.get("geofabrik_base", "https://download.geofabrik.de").rstrip("/")
    bins = {b: os.path.join(args.bin_dir, b) for b in ("rust-maps", "route_build")}
    for b, p in bins.items():
        if not os.access(p, os.X_OK):
            sys.exit(f"missing binary {p}")
    vj = json.loads(subprocess.run([bins["rust-maps"], "version", "--json"], capture_output=True, text=True, check=True).stdout)
    binaries = {"tag": None, "version": vj.get("version"), "commit": vj.get("git_sha"), "target": vj.get("target"), "formats": vj.get("formats")}
    if args.binaries:
        with open(args.binaries) as f:
            res = json.load(f)
        if res["commit"] != vj.get("git_sha") or res["formats"] != vj.get("formats"):
            sys.exit(f"{bins['rust-maps']} reports {vj.get('git_sha')} {vj.get('formats')}, but {res['tag']} is {res['commit']} {res['formats']}")
        binaries["tag"], binaries["version"] = res["tag"], res.get("version") or binaries["version"]
        if res.get("pipeline_version") != args.pipeline_version:
            sys.exit(f"--pipeline-version {args.pipeline_version!r} differs from the resolved {res.get('pipeline_version')!r}")
    log(f"binaries: {binaries['tag'] or 'local'} ({vj.get('version')}, commit {vj.get('git_sha')}, {vj.get('target')}); "
        f"pipeline_version {args.pipeline_version}")
    os.makedirs(args.out, exist_ok=True)
    os.makedirs(args.work, exist_ok=True)
    logdir = os.path.join(args.work, "logs")
    os.makedirs(logdir, exist_ok=True)
    run = Runner(args.wrap, logdir)
    t_all = time.time()
    started = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # 1. Source PBF
    pbf_url = f"{base}/{gpath}-latest.osm.pbf"
    state_url = f"{base}/{gpath}-updates/state.txt"
    state_before = state_after = None
    if args.pbf:
        pbf, downloaded = args.pbf, False
        group(f"local PBF {pbf} (no download)")
        md5 = file_hash(pbf, "md5")
        size = os.path.getsize(pbf)
        md5_status, final_url = "local file, not checked against Geofabrik", None
        endgroup()
    else:
        pbf, downloaded = os.path.join(args.work, f"{rid}-latest.osm.pbf"), True
        group(f"download {pbf_url}")
        t = time.time()
        for attempt in range(1, 4):
            state_before = parse_state(fetch_text(state_url))
            for net_try in range(1, 4):
                try:
                    md5, size, final_url = download(pbf_url, pbf)
                    break
                except (OSError, RuntimeError) as e:  # network errors, short reads
                    if net_try == 3:
                        raise RuntimeError(f"download {pbf_url}: {e} (host resolves to {addresses(pbf_url)})")
                    log(f"  download failed ({e}); retry {net_try} in {30 * net_try} s")
                    time.sleep(30 * net_try)
            expected = fetch_text(pbf_url + ".md5").split()[0].lower()
            state_after = parse_state(fetch_text(state_url))
            log(f"  {size} bytes, md5 {md5}, expected {expected}; state.txt {state_before['sequenceNumber']} -> {state_after['sequenceNumber']}")
            if md5 == expected:
                md5_status = "matches Geofabrik .md5"
                break
            log(f"  md5 mismatch on attempt {attempt} (file replaced during download?)")
            if attempt < 3:
                time.sleep(60)
        else:
            sys.exit("PBF md5 does not match Geofabrik's .md5 after 3 attempts")
        run.durations["download"] = round(time.time() - t, 1)
        endgroup()

    hdr = pbf_header(pbf)
    log(f"PBF header: {hdr}")
    if hdr["replication_sequence"] is not None:
        seq, ts, seq_src = hdr["replication_sequence"], hdr["replication_timestamp"], "pbf header"
    elif state_before is not None:
        # Header without replication info: trust state.txt only if it did not move during the download.
        seq, ts = state_before["sequenceNumber"], state_before["timestamp"]
        seq_src = "state.txt (unchanged during download)" if state_before == state_after else "state.txt before download (changed during download; may be older than the data)"
    else:
        seq, ts, seq_src = None, None, "unknown (local PBF without replication header)"

    # 2. Convert + verify (one process; its temporary map arrays live in --work and are removed
    # when it exits, also on failure)
    hxb_name, route_name, areas_name, search_name = f"{rid}.{tol_name(tol)}.hxb", f"{rid}.route", f"{rid}.areas", f"{rid}.search"
    hxb, route, areas, search = (os.path.join(args.out, n) for n in (hxb_name, route_name, areas_name, search_name))
    cout = run.run("convert", [bins["rust-maps"], "convert", pbf, "--out", os.path.join(args.out, rid), "--scratch", args.work,
                               "--tolerance", str(tol), "--variant", "greedy", "--route", "--areas", "--search", "--verify"],
                   capture=True)
    if downloaded:
        os.remove(pbf)
        log("deleted downloaded PBF")
    if "VERIFY OK" not in cout:
        sys.exit("convert exited 0 but the verification did not print VERIFY OK")
    for p in (hxb, route, areas, search):
        if not os.path.isfile(p):
            sys.exit(f"convert did not write {p}")
    # Per-stage times from convert's summary ("stage <name> <secs> s ...").
    for line in cout.splitlines():
        f = line.split()
        if len(f) >= 4 and f[0] == "stage" and f[3] == "s":
            run.durations[f"convert_{f[1]}"] = float(f[2])
    leftovers = [n for n in os.listdir(args.work) if n.startswith("rust-maps-convert.")]
    if leftovers:
        sys.exit(f"convert left temporary directories in {args.work}: {leftovers}")
    info = run.run("hxb_info", [bins["rust-maps"], "hxb-info", hxb], capture=True)

    # 4. Smoke route (HXB + route only, as the server uses them)
    tr = region["test_route"]
    ll = lambda p: f"{p[0]},{p[1]}"
    out = run.run("smoke", [bins["route_build"], "bench", hxb, route, ll(tr["from"]), ll(tr["to"]), tr.get("profile", "car"), "1", "mld"], capture=True)
    line = next((l for l in out.splitlines() if l.lstrip().startswith("mld") and " km " in l), None)
    if line is None:
        sys.exit("smoke test: no route returned")
    parts = line.split(":", 1)[1].split()
    smoke = {"from": tr["from"], "to": tr["to"], "profile": tr.get("profile", "car"), "algo": "mld",
             "distance_km": float(parts[0]), "duration_min": float(parts[2]), "output": line.strip()}
    crow = haversine_km(tr["from"], tr["to"])
    if not smoke["distance_km"] >= 0.95 * crow or not smoke["distance_km"] > 0:
        sys.exit(f"smoke test: implausible route, {smoke['distance_km']} km for {crow:.1f} km straight-line ({line.strip()})")
    log(f"smoke route OK: {smoke['distance_km']} km, {smoke['duration_min']} min")

    # 5. Admin areas: the header has the version the binaries report and at least one area.
    areas_magic, areas_version = file_magic(areas)
    with open(areas, "rb") as f:
        n_areas = struct.unpack("<I", f.read(16)[12:16])[0]
    fmts = vj.get("formats") or {}
    if areas_magic != "HXBAREAS" or areas_version != fmts.get("areas") or n_areas == 0:
        sys.exit(f"unexpected areas file: {areas_magic!r} version {areas_version}, {n_areas} areas")
    log(f"areas OK: {n_areas} admin / postal areas, {os.path.getsize(areas) / 1e6:.2f} MB")

    # 6. Search index: magic, version, entries; then the region's smoke query (if configured).
    search_magic, search_version = file_magic(search)
    with open(search, "rb") as f:
        head = f.read(112)
    n_entries = struct.unpack_from("<Q", head, 72)[0]
    n_kind = dict(zip(("address", "street", "place", "poi"), struct.unpack_from("<4Q", head, 80)))
    if search_magic != "HXBSERCH" or search_version != fmts.get("search") or n_entries == 0:
        sys.exit(f"unexpected search file: {search_magic!r} version {search_version}, {n_entries} entries")
    log(f"search OK: {n_entries} entries {n_kind}, {os.path.getsize(search) / 1e6:.2f} MB")
    smoke_search = None
    tsq = region.get("test_search")  # not `ts`: that is the PBF timestamp
    if tsq:
        sout = run.run("smoke_search", [bins["rust-maps"], "search", search, tsq["q"], "--limit", "5", "--hxb", hxb, "--areas", areas],
                       capture=True)
        lines = sout.splitlines()
        try:
            a = lines.index("{")
            b = len(lines) - 1 - lines[::-1].index("}")
            res = json.loads("\n".join(lines[a:b + 1]))
        except ValueError as e:
            sys.exit(f"smoke search: no JSON in the output ({e})")
        top = res["results"][:3]
        want_kind, want_city = tsq.get("expect_kind"), tsq.get("expect_city")
        ok = [r for r in top if (not want_kind or r["kind"] == want_kind)
              and (not want_city or r.get("city") == want_city or want_city in r["label"])]
        if not ok:
            sys.exit(f"smoke search {tsq['q']!r}: no {want_kind or 'result'} in {want_city or 'any city'} among the top 3: "
                     + "; ".join(r["label"] for r in top))
        smoke_search = {"q": tsq["q"], "expect_kind": want_kind, "expect_city": want_city, "top": [r["label"] for r in top],
                        "query_ms": res.get("query_ms")}
        log(f"smoke search OK: {tsq['q']!r} -> {ok[0]['label']}")

    # 7. Manifest + checksums
    files = []
    for name, kind in ((hxb_name, "hxb"), (route_name, "route"), (areas_name, "areas"), (search_name, "search")):
        p = os.path.join(args.out, name)
        files.append({"kind": kind, "name": name, "size": os.path.getsize(p), "sha256": file_hash(p, "sha256")})
    hxb_magic, hxb_version = file_magic(hxb)
    route_magic, route_version = file_magic(route)
    if not hxb_magic.startswith("HXB") or not route_magic.startswith("RMROUTE"):
        sys.exit(f"unexpected file magic: {hxb_magic!r} / {route_magic!r}")
    if hxb_version != fmts.get("hxb") or route_version != fmts.get("route"):
        sys.exit(f"file versions hxb {hxb_version} / route {route_version} differ from what the binaries report ({fmts})")
    manifest = {
        "schema": 1,
        "region": rid,
        "geofabrik": gpath,
        "source": {
            "url": pbf_url if downloaded else None,
            "resolved_url": final_url,
            "local_file": None if downloaded else os.path.basename(pbf),
            "md5": md5,
            "md5_check": md5_status,
            "size": size,
            "header": hdr,
            "state_before_download": state_before,
            "state_after_download": state_after,
        },
        "sequenceNumber": seq,
        "timestamp": ts,
        "sequence_source": seq_src,
        "pipeline_version": args.pipeline_version,
        "code_sha": binaries["commit"],
        "binaries": binaries,
        "tolerance_m": tol,
        "formats": {"hxb": hxb_version, "route": route_version, "route_mode": "a (exact .osmc-array weights, HXB references)",
                    "areas": areas_version, "search": search_version, "overlay": (vj.get("formats") or {}).get("overlay")},
        "admin_areas": n_areas,
        "search_entries": n_entries,
        "search_kinds": n_kind,
        "hxb_info": info.splitlines()[0].split(": ", 1)[-1] if info else None,
        "files": files,
        "smoke_test": smoke,
        "smoke_search": smoke_search,
        "durations_s": run.durations | {"total": round(time.time() - t_all, 1)},
        "peak_child_rss_mb": resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss // 1024,
        "started": started,
        "built": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "runner": os.environ.get("RUNNER_NAME") or os.uname().nodename,
    }
    with open(os.path.join(args.out, f"{rid}.manifest.json"), "w") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
    with open(os.path.join(args.out, f"{rid}.sha256"), "w") as f:
        for fe in files:
            f.write(f"{fe['sha256']}  {fe['name']}\n")
    log(f"done: {rid} seq {seq} ({seq_src}), " + ", ".join(f"{fe['name']} {fe['size'] / 1e6:.1f} MB" for fe in files)
        + f", total {manifest['durations_s']['total']} s")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"### {rid}: built\n\nOSM data {ts} (sequence {seq}, {seq_src}); smoke route {smoke['distance_km']} km\n\n")
            f.write("| file | MB | sha256 |\n|---|---|---|\n")
            for fe in files:
                f.write(f"| {fe['name']} | {fe['size'] / 1e6:.1f} | `{fe['sha256'][:16]}…` |\n")
            f.write("\n| step | s |\n|---|---|\n" + "".join(f"| {k} | {v} |\n" for k, v in manifest["durations_s"].items()))
    log(f"logs in {logdir}")


if __name__ == "__main__":
    main()
