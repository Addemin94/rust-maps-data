#!/usr/bin/env python3
"""Build, verify and smoke-test one region (the `build` job of build-maps.yml).

Steps: download the PBF from the first working source (scripts/sources.py; Geofabrik checked
against its .md5, sources without .md5 by Content-Length plus an ETag / Last-Modified check that
the file was not replaced mid-download; sha256 recorded) -> `rust-maps convert <pbf> --out <out>/<id>
--scratch <work> --tolerance T --variant greedy --route --areas --search --verify`: one process that
builds the `.osmc` arrays in a temporary scratch directory (no `.osmc` file; removed at the end), the
HXB file, the routing graph (mode a: weights from the exact arrays, references the HXB), the admin
areas sidecar (admin / postal boundaries for reverse geocoding), the search index (forward
geocoding) and verifies the HXB against the arrays (must print VERIFY OK) -> downloaded PBF deleted
-> smoke route with `route_build bench` on the region's test route -> areas and search header
checks -> smoke search (`rust-maps search`, the region's optional `test_search`) -> manifest +
checksums.

Coverage: right after the download, the extract polygon of the source that delivered the PBF
(its `poly` URL, scripts/sources.py) is fetched (3 tries) and written as <id>.coverage.geojson
(scripts/coverage.py: holes dropped, simplified only if large, always covering the extract). If the
source has a polygon URL and it cannot be fetched or parsed, the build fails; a source without
one (`"poly": null`) and a local --pbf build produce no coverage file.

The binaries come from a `bin-*` release of this repo (`binaries.py fetch`); `rust-maps version
--json` is recorded in the manifest (`binaries`, `code_sha`) and checked against --binaries.

Outputs in --out:  <id>.<tol>.hxb  <id>.route  <id>.areas  <id>.search  [<id>.coverage.geojson]
                   <id>.manifest.json  <id>.sha256
Builder-side files convert writes next to the HXB (v5: <id>.<tol>.epoch, <id>.<tol>.idents) are
never published: they are moved to <work>/builder-state/ (the workflow saves the idents with
scripts/builder_state.py save).

Patches (--builder-dir, from `scripts/builder_state.py fetch`): when it names bases (earlier
releases of the same HXB epoch), the conversion runs as `rust-maps builder --pbf <pbf>
--no-pbf-state --patch-from <base>/<id>.<tol>.hxb ...` (the same convert options): the new files
are encoded against the newest base's epoch (unchanged blocks keep their bytes) and patches are
built from every base: an .hxb block patch (<id>.<tol>.from-<sha12>.patch), a route patch
(<id>.route.from-<sha12>.patch; the builder carries the newest base's overlay partition over), a
search patch (.search v2; the index continues the newest base's) and a zstd delta of the areas.
Each is self-checked by the builder; the manifest
lists them under files[].patches ({name, size, sha256, base_sha256[, epoch]}) and they are
uploaded with the release. Without bases: a plain convert (a fresh epoch).
The data version recorded is the PBF header's replication sequence number / timestamp (what
was actually built), with the source's state.txt (fetched before and after the download) as a
fallback for headers without them. Sequence numbers are source-specific (Geofabrik daily,
openstreetmap.fr minutely); the manifest's `source.name` says which one.

Hourly builds (--mode anchor|hourly, patches.hourly; rust-maps docs/patchable-hxb.md "Hourly
builds"): the OSM data is the builder's state (builder_state.py fetch restores DIR/state/<id>.osm.pbf,
rolled forward to the last daily anchor, and the minute diffs since): `rust-maps osc-fetch
<--replication> --dir DIR/diffs --from <seq + 1> --to <--to-seq>` downloads only the diffs not
there yet, and `rust-maps builder --state DIR/state --diffs DIR/diffs --base-url ... --from ...
--to ...` rolls the PBF forward, converts against the head's epoch and builds the patches. An
extract is downloaded only by a daily anchor: when there is no OSM state, or the state's last
extract is older than patches.resync_days and the source has a newer one (`--pbf` replaces the
state, then the diffs after it are applied). Hourly mode never downloads an extract (no state:
exit 3, the next anchor starts one; no element changed since the head's sequence: exit 4, nothing
built, the diffs are still kept). The manifest gets `build`, `level`, `mode` and per patch
`from` (the base build); `publish: "patches"` in hourly mode (only the patches are released).

--sources a,b (from the check job's matrix) is the order to try; each source gets one full
download attempt (re-downloaded, up to 3 times, only when the file was replaced mid-download),
then the next source is tried.

Run locally (no download; data commands under a memory cap):
  python3 -I scripts/build_region.py --region luxembourg --pbf ~/data/luxembourg-latest.osm.pbf \\
      --bin-dir ~/rust-maps-0.1.0-x86_64-unknown-linux-gnu --pipeline-version local \\
      --out ~/ci/out --work ~/ci/work --wrap 'systemd-run --user --scope -q -p MemoryMax=2G -p MemorySwapMax=0'
"""

import argparse
import datetime as dt
import hashlib
import importlib.util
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

# IPv4 first: runners may resolve IPv6 addresses they have no route to ("Network is unreachable").
import socket  # noqa: E402

_getaddrinfo = socket.getaddrinfo
socket.getaddrinfo = lambda *a, **k: sorted(_getaddrinfo(*a, **k), key=lambda r: r[0] != socket.AF_INET)


def log(msg):
    print(f"[{dt.datetime.now(dt.timezone.utc):%H:%M:%S}] {msg}", flush=True)


def group(title):
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::group::{title}", flush=True)
    log(f"== {title}")


def endgroup():
    if os.environ.get("GITHUB_ACTIONS"):
        print("::endgroup::", flush=True)


def _load_sources():
    spec = importlib.util.spec_from_file_location("rm_sources", os.path.join(os.path.dirname(os.path.abspath(__file__)), "sources.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


sources = _load_sources()
parse_state = sources.parse_state


def _load_coverage():
    spec = importlib.util.spec_from_file_location("rm_coverage", os.path.join(os.path.dirname(os.path.abspath(__file__)), "coverage.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


coverage = _load_coverage()


def _load_split():
    spec = importlib.util.spec_from_file_location("rm_split", os.path.join(os.path.dirname(os.path.abspath(__file__)), "split.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


split = _load_split()


def make_coverage(src, rid, out_dir, exact=False):
    """Writes <rid>.coverage.geojson from the source's extract polygon; returns the manifest's
    `coverage` object, or None when the source has no polygon URL. Raises on failure. `exact`:
    no simplification (the polygon the region's diffs are clipped with)."""
    url = (src or {}).get("poly")
    if not url:
        return None
    name = f"{rid}.coverage.geojson"
    path = os.path.join(out_dir, name)
    info = coverage.build(url, path, region=rid, source=src["name"], **({"max_vertices": 10 ** 9} if exact else {}))
    return {"name": name, "size": info["size"], "sha256": file_hash(path, "sha256"), "bbox": info["bbox"], "source": src["name"],
            "polygon_url": url, "vertices": info["vertices"], "vertices_original": info["vertices_original"],
            "simplified": info["simplified"], "holes_dropped": info["holes_dropped"]}


def open_url(url, timeout=60, method=None):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"}, method=method)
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


def fetch_text(url, tries=3):
    last = None
    for i in range(tries):
        try:
            with open_url(url, 30) as r:
                return r.read(1 << 20).decode("utf-8", "replace")
        except Exception as e:
            last = e
            if i + 1 < tries:
                log(f"  fetch {url} failed ({e}); retry {i + 1} in {10 * (i + 1)} s")
                time.sleep(10 * (i + 1))
    raise RuntimeError(f"fetch {url}: {last}")


def validators(headers):
    """(Content-Length or None, ETag, Last-Modified) of an HTTP response."""
    n = headers.get("Content-Length")
    return (int(n) if n and n.isdigit() else None), headers.get("ETag"), headers.get("Last-Modified")


def download(url, dest):
    """Streams url to dest. Returns {md5, sha256, size, final_url, content_length, etag, last_modified, secs}.
    Raises RuntimeError when fewer / more bytes than Content-Length arrived."""
    md5, sha, size = hashlib.md5(), hashlib.sha256(), 0
    t = time.time()
    with open_url(url, 120) as r, open(dest, "wb") as f:
        final = r.geturl()
        total, etag, lm = validators(r.headers)
        next_report = time.time() + 30
        while True:
            chunk = r.read(4 << 20)
            if not chunk:
                break
            f.write(chunk)
            md5.update(chunk)
            sha.update(chunk)
            size += len(chunk)
            if time.time() > next_report:
                log(f"  downloaded {size >> 20} / {(total or 0) >> 20} MB")
                next_report = time.time() + 30
    if total is not None and size != total:
        raise RuntimeError(f"short download: {size} of {total} bytes")
    return {"md5": md5.hexdigest(), "sha256": sha.hexdigest(), "size": size, "final_url": final, "content_length": total,
            "etag": etag, "last_modified": lm, "secs": round(time.time() - t, 1)}


def head(url):
    with open_url(url, 30, method="HEAD") as r:
        return validators(r.headers)


RETRY_PAUSE_S = int(os.environ.get("RUST_MAPS_RETRY_PAUSE_S") or 300)


class SourceFailed(RuntimeError):
    """This source could not deliver a verified PBF; the caller tries the next one."""


def fetch_from(src, dest, attempts=3, wait=60):
    """One full download from one source; re-downloads (up to `attempts` in all) only when the file was
    replaced during the download. Returns the download dict plus integrity / state info."""
    name = src["name"]
    for attempt in range(1, attempts + 1):
        try:
            state_before = parse_state(fetch_text(src["state"]))
            d = download(src["pbf"], dest)
            if src.get("md5"):
                expected = fetch_text(src["md5"]).split()[0].lower()
                state_after = parse_state(fetch_text(src["state"]))
                ok = d["md5"] == expected
                check = f"md5 matches {name} .md5" if ok else f"md5 {d['md5']} != {name} .md5 {expected}"
            else:
                if d["content_length"] is None:
                    raise SourceFailed(f"{name}: no Content-Length and no .md5; cannot verify the download")
                after = head(src["pbf"])
                state_after = parse_state(fetch_text(src["state"]))
                before = (d["content_length"], d["etag"], d["last_modified"])
                ok = after == before
                if not d["etag"] and not d["last_modified"]:
                    check = f"no .md5 at {name}; Content-Length {d['size']} matched (no ETag / Last-Modified to detect a replacement)"
                else:
                    check = (f"no .md5 at {name}; Content-Length {d['size']} matched, ETag {d['etag']} / Last-Modified "
                             f"{d['last_modified']} unchanged after the download") if ok else \
                        f"file changed during the download: {before} -> {after}"
        except SourceFailed:
            raise
        except (OSError, RuntimeError, ValueError, IndexError, KeyError) as e:  # network errors, short reads, bad state.txt
            raise SourceFailed(f"{name}: {e} (host resolves to {addresses(src['pbf'])})")
        mbps = d["size"] / 1e6 / max(d["secs"], 0.001)
        log(f"  {name}: {d['size']} bytes in {d['secs']} s ({mbps:.1f} MB/s), sha256 {d['sha256']}; "
            f"state.txt {state_before['sequenceNumber']} -> {state_after['sequenceNumber']}; {check}")
        if ok:
            return d | {"integrity": check, "state_before": state_before, "state_after": state_after, "attempts": attempt}
        log(f"  {name}: attempt {attempt}: file replaced during the download")
        if attempt < attempts:
            time.sleep(wait)
    raise SourceFailed(f"{name}: the file changed during each of {attempts} downloads")


def fetch_any(srcs, dest):
    """Tries the sources in order (one full attempt each). Returns (source, result, failures)."""
    failures = []
    for src in srcs:
        group(f"download {src['pbf']} ({src['name']})")
        try:
            res = fetch_from(src, dest)
            endgroup()
            return src, res, failures
        except SourceFailed as e:
            log(f"  source failed: {e}")
            failures.append({"source": src["name"], "error": str(e)})
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::warning::{e}", flush=True)
            if os.path.exists(dest):
                os.remove(dest)
        endgroup()
    raise SourceFailed("no source delivered the PBF: " + "; ".join(f"{f['source']}: {f['error']}" for f in failures))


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


def diff_records(d, a, b):
    """Elements (nodes, ways, relations) in the osmosis-layout minute diffs a..=b of directory d."""
    import gzip
    n = 0
    for q in range(a, b + 1):
        x = f"{q:09d}"
        p = os.path.join(d, x[:3], x[3:6], x[6:] + ".osc.gz")
        if not os.path.isfile(p):
            p = os.path.join(d, f"{q}.osc.gz")
        with gzip.open(p, "rb") as f:
            t = f.read()
        n += t.count(b"<node ") + t.count(b"<way ") + t.count(b"<relation ")
    return n


def norm_url(u):
    """A replication URL for comparing streams: no scheme, no `/./`, no trailing slash."""
    if not u:
        return None
    u = u.split("://", 1)[-1].replace("/./", "/").rstrip("/")
    # Geofabrik: <path>-updates redirects to <path>/updates.
    return u[: -len("-updates")] + "/updates" if u.endswith("-updates") else u


def tol_name(t):
    t = float(t)
    if t >= 1 and t == int(t):
        return f"{int(t)}m"
    return f"{round(t * 100)}cm"


def builder_supported(rm):
    """Do these binaries have `rust-maps builder` (patch builds)?"""
    p = subprocess.run([rm, "builder"], capture_output=True, text=True)
    return "usage: rust-maps builder" in (p.stdout + p.stderr)


def cut_of(cfg, rid):
    """The enabled cut set region `rid` belongs to (`cut_sets` in regions.json): {set, path, hash}, or
    None. The hash is the cut file's own (`rust-maps cuts`), checked when present."""
    for name, cs in (cfg.get("cut_sets") or {}).items():
        if cs.get("enabled") and rid in cs.get("regions", []):
            path = cs["cuts"]
            with open(path) as f:
                c = json.load(f)
            if c.get("format") != "rust-maps-cuts" or rid not in [r["id"] for r in c.get("regions", [])]:
                sys.exit(f"cut set {name}: {path} is not a cuts file with region {rid}")
            return {"set": name, "path": path, "hash": c.get("hash")}
    return None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="pipeline/regions.json")
    ap.add_argument("--region", required=True)
    ap.add_argument("--out", required=True, help="output directory (artifacts)")
    ap.add_argument("--work", required=True, help="scratch directory (PBF, convert's temporary map arrays)")
    ap.add_argument("--bin-dir", required=True, help="directory with rust-maps and route_build (an extracted bin-* tarball)")
    ap.add_argument("--pbf", help="use this local PBF instead of downloading (never deleted)")
    ap.add_argument("--sources", default="", help="comma list: the sources to try, in order (default: the region's, as configured)")
    ap.add_argument("--wrap", default="", help="command prefix for every data command, e.g. a systemd-run memory cap")
    ap.add_argument("--pipeline-version", required=True, help="from `binaries.py resolve` (recorded in the manifest)")
    ap.add_argument("--binaries", help="the JSON `binaries.py resolve` wrote (tag, commit, formats); checked against the binary")
    ap.add_argument("--builder-dir", help="patch bases and builder state (scripts/builder_state.py fetch --dest); absent = fresh epoch")
    ap.add_argument("--mode", default="", choices=("", "anchor", "hourly"), help="hourly builds: a daily anchor or an hourly build (OSM state + minute diffs)")
    ap.add_argument("--replication", default="", help="minute replication URL of the region (hourly builds)")
    ap.add_argument("--to-seq", type=int, default=None, help="apply the minute diffs up to this sequence (from the check job)")
    ap.add_argument("--diffs-provided", action="store_true", help="the diffs are in <builder-dir>/diffs already (the run's shared download): no osc-fetch")
    ap.add_argument("--api-budget", type=int, default=20, help="OSM API requests at most for completing ways at the polygon's edge")
    ap.add_argument("--api-pending-budget", type=int, default=0, help="OSM API requests at most for the nodes still missing at the edge "
                    "(pending from earlier builds, a fresh extract's edge)")
    args = ap.parse_args()

    with open(args.config) as f:
        cfg = json.load(f)
    region = next((r for r in cfg["regions"] if r["id"] == args.region), None)
    if region is None:
        sys.exit(f"region {args.region!r} not in {args.config}")
    rid, gpath, tol = region["id"], region.get("osmfr") or region.get("osmfr_parent") or region.get("geofabrik"), region["tolerance"]
    rsrcs = {s["name"]: s for s in sources.region_sources(cfg, region)}
    order = [n.strip() for n in args.sources.split(",") if n.strip()] or list(rsrcs)
    bad = [n for n in order if n not in rsrcs]
    if bad:
        sys.exit(f"--sources: unknown for {rid}: {bad} (known: {', '.join(rsrcs)})")
    srcs = [rsrcs[n] for n in dict.fromkeys(order)]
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
    state_before = state_after = None
    src, failures, dl = None, [], {}
    bases = {"bases": []}
    if args.builder_dir and os.path.isfile(os.path.join(args.builder_dir, "bases.json")):
        with open(os.path.join(args.builder_dir, "bases.json")) as f:
            bases = json.load(f)
    state_pbf = os.path.join(args.builder_dir, "state", f"{rid}.osm.pbf") if args.builder_dir else None
    pc = {"resync_days": 7} | (cfg.get("patches") or {})
    use_state = bool(args.mode and bases.get("pbf") and state_pbf and os.path.isfile(state_pbf))
    state_cov = os.path.join(args.builder_dir, "state", f"{rid}.coverage.geojson") if args.builder_dir else None
    clip = bool(args.mode and (cfg.get("patches") or {}).get("replication"))
    resync = False
    parent = region.get("osmfr_parent")
    # An incomplete edge (`resync` in older states) is completed from the OSM API by later builds
    # (pending nodes), never by downloading the extract again.
    if use_state and not parent and clip and not os.path.isfile(state_cov):
        log("OSM state without its clip polygon: starting from a fresh extract")
        use_state, resync = False, True
    extract = None  # a new extract replacing the OSM state: {extract_source, extract_sequence, extract_timestamp}
    if use_state and args.mode == "anchor" and not args.pbf and not parent and bases["pbf"].get("extract_source") \
            and bases["pbf"]["extract_source"] not in rsrcs:
        # Its extract came from a provider no longer configured (Geofabrik, before 2026-12-12): one
        # resync to the region's source, so the clip and coverage polygon are that source's.
        log(f"OSM state from {bases['pbf']['extract_source']}, no longer a source of {rid}: resyncing from {srcs[0]['name']}")
        use_state, resync = False, True
    elif use_state and args.mode == "anchor" and not args.pbf and not parent:
        # Resync with a newer extract of the same source, at most every resync_days.
        info = bases["pbf"]
        last = info.get("extract_timestamp") or info.get("timestamp")
        s0 = rsrcs.get(info.get("extract_source") or "openstreetmap.fr") or srcs[0]
        try:
            age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(last.replace("Z", "+00:00"))).days if last else 999
            if age >= pc["resync_days"]:
                st = parse_state(fetch_text(s0["state"]))
                if not last or st["timestamp"] > last:
                    log(f"OSM state's extract is {age} days old; {s0['name']} has {st['timestamp']}: resyncing")
                    use_state = False
                    srcs = [s0] + [x for x in srcs if x is not s0]
        except Exception as e:  # a resync is optional
            log(f"::warning::resync check failed ({e}); keeping the OSM state")
    if not use_state and args.mode and parent:
        sys.exit(f"{rid} has no extract of its own: its base is cut from the {parent} extract by the bases workflow "
                 f"(.github/workflows/bases.yml); run it for {rid} first")
    if args.mode == "hourly" and not use_state and not resync:
        log("::warning::hourly build without OSM state: nothing built (the next daily anchor downloads an extract)")
        sys.exit(3)
    if use_state:
        pbf, downloaded = state_pbf, False
        info = bases["pbf"]
        md5, sha256, size = None, info.get("sha256"), info.get("size")
        md5_status, final_url = "OSM state (rolled-forward PBF of the last daily anchor)", None
        src = rsrcs.get(info.get("extract_source") or "") if args.mode == "anchor" else None
        log(f"OSM state: {os.path.basename(pbf)} sequence {info.get('sequence')} ({info.get('timestamp')})")
    elif args.pbf:
        pbf, downloaded = args.pbf, False
        group(f"local PBF {pbf} (no download)")
        md5, sha256 = file_hash(pbf, "md5"), file_hash(pbf, "sha256")
        size = os.path.getsize(pbf)
        md5_status, final_url = "local file, not checked against a source", None
        endgroup()
    else:
        pbf, downloaded = os.path.join(args.work, f"{rid}-latest.osm.pbf"), True
        t = time.time()
        try:
            src, dl, failures = fetch_any(srcs, pbf)
        except SourceFailed as e:
            # One more try after a pause (a transient refusal; extracts are downloaded rarely:
            # the first build and a resync), then the region fails and the next run tries again.
            log(f"::warning::{e}; one more try in {RETRY_PAUSE_S // 60} minutes")
            time.sleep(RETRY_PAUSE_S)
            try:
                src, dl, failures = fetch_any(srcs, pbf)
            except SourceFailed as e2:
                sys.exit(f"{e2} (after one retry)")
        md5, sha256, size, final_url = dl["md5"], dl["sha256"], dl["size"], dl["final_url"]
        md5_status, state_before, state_after = dl["integrity"], dl["state_before"], dl["state_after"]
        run.durations["download"] = round(time.time() - t, 1)
        log(f"source {src['name']}: {src['pbf']}")
        if args.mode:
            h0 = pbf_header(pbf)
            extract = {"extract_source": src["name"], "extract_sequence": h0["replication_sequence"], "extract_timestamp": h0["replication_timestamp"]}

    # 1b. Coverage polygon of the source used (before the long conversion: fail early)
    cov = None
    if clip and use_state:
        # The clip polygon kept with the OSM state is the region's coverage polygon.
        shutil.copyfile(state_cov, os.path.join(args.out, f"{rid}.coverage.geojson"))
        p_ = os.path.join(args.out, f"{rid}.coverage.geojson")
        cj = json.load(open(p_))
        props = (cj.get("features") or [{}])[0].get("properties") or {}
        cov = {"name": f"{rid}.coverage.geojson", "size": os.path.getsize(p_), "sha256": file_hash(p_, "sha256"), "bbox": cj.get("bbox"),
               "source": props.get("source"), "polygon_url": props.get("polygon_url"), "vertices": props.get("vertices"),
               "vertices_original": props.get("vertices_original"), "simplified": props.get("simplified"), "holes_dropped": props.get("holes_dropped")}
        log(f"coverage: the OSM state's clip polygon ({cov['vertices']} vertices, {props.get('source')})")
    elif args.mode == "hourly" and not clip:
        log("hourly build: no coverage polygon (it belongs to the daily anchor)")
    elif src is None:
        log("local PBF: no coverage polygon")
    elif not src.get("poly"):
        log(f"source {src['name']} has no polygon URL configured: no coverage file")
    else:
        group(f"coverage polygon {src['poly']}")
        try:
            cov = make_coverage(src, rid, args.out, exact=clip)
            if clip:
                os.makedirs(os.path.dirname(state_cov), exist_ok=True)
                shutil.copyfile(os.path.join(args.out, cov["name"]), state_cov)
        except (OSError, RuntimeError, ValueError) as e:
            sys.exit(f"coverage polygon of {src['name']} ({src['poly']}): {e}")
        log(f"coverage OK: {cov['name']} {cov['size']} bytes, {cov['vertices']} vertices (of {cov['vertices_original']}"
            f"{', simplified, covering' if cov['simplified'] else ''}; {cov['holes_dropped']} holes dropped), bbox {cov['bbox']}")
        endgroup()

    hdr = pbf_header(pbf)
    log(f"PBF header: {hdr}")
    # Disk: the conversion's scratch arrays take ~4x the PBF, the outputs ~0.5x, the patch bases
    # and their self-checks more; fail clearly instead of filling the disk.
    need = int(os.path.getsize(pbf) * float(os.environ.get("RUST_MAPS_DISK_FACTOR") or 5))
    os.makedirs(args.out, exist_ok=True)
    for d, n in ((args.work, need), (args.out, int(os.path.getsize(pbf) * 1.5))):
        free = shutil.disk_usage(d).free
        if free < n:
            need = n
            sys.exit(f"not enough disk space for {rid}: {free / 1e9:.1f} GB free in {d}, the conversion of a "
                     f"{os.path.getsize(pbf) / 1e9:.2f} GB PBF needs about {need / 1e9:.1f} GB")
    log(f"disk: {shutil.disk_usage(args.work).free / 1e9:.1f} GB free in {args.work} (need ~{need / 1e9:.1f} GB)")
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
    # A region of an enabled cut set (cross-border routing) gets its own cell's routing graph:
    # convert --cuts <set file> --region <id>; the cut set file is published with the region.
    cut = cut_of(cfg, rid)
    cut_args = ["--cuts", cut["path"], "--region", rid] if cut else []
    conv_opts = ["--scratch", args.work, "--tolerance", str(tol), "--variant", "greedy", "--route", "--areas", "--search", "--verify"]
    if bases["bases"] and not builder_supported(bins["rust-maps"]):
        log("::warning::the binaries have no `rust-maps builder`: building a fresh epoch, no patches")
        bases["bases"] = []
    diffs_dir = os.path.join(args.builder_dir, "diffs") if args.builder_dir else None
    if args.mode:
        # Hourly builds: the builder keeps the OSM state and applies the minute diffs.
        log(f"patches: {bases.get('why') or 'fresh epoch'}; identity state {'restored' if bases.get('idents') else 'missing'}; mode {args.mode}")
        cut_args = ["--cuts", cut["path"]] if cut else []
        cmd = [bins["rust-maps"], "builder", "--state", os.path.join(args.builder_dir, "state"), "--region", rid, "--out", os.path.join(args.out, rid)]
        if not use_state:
            cmd += ["--pbf", pbf]
        if args.replication:
            h = pbf_header(pbf)
            same = h["replication_sequence"] is not None and norm_url(h["replication_url"]) == norm_url(args.replication)
            fetch = [bins["rust-maps"], "osc-fetch", args.replication, "--dir", diffs_dir, "--delay-ms", "100"]
            fetch += ["--from", str(h["replication_sequence"] + 1)] if same else ["--after", pbf]
            if args.to_seq is not None:
                fetch += ["--to", str(args.to_seq)]
            os.makedirs(diffs_dir, exist_ok=True)
            if not (same and args.to_seq is not None and args.to_seq <= h["replication_sequence"]):
                if not args.diffs_provided:
                    run.run("osc_fetch", fetch)
                head_seq = bases.get("head_sequence")
                if args.mode == "hourly" and same and head_seq is not None and args.to_seq is not None and not clip:
                    n = diff_records(diffs_dir, head_seq + 1, args.to_seq)
                    if n == 0:
                        log(f"no changes in the minute diffs {head_seq + 1}..{args.to_seq}: nothing to build")
                        sys.exit(4)
                    log(f"{n} changed elements in the minute diffs {head_seq + 1}..{args.to_seq}")
                cmd += ["--diffs", diffs_dir, "--base-url", args.replication]
                if clip:
                    cmd += ["--poly", state_cov, "--api-budget", str(args.api_budget), "--pending-budget", str(args.api_pending_budget)]
                    if use_state and args.mode == "anchor":
                        # The nodes earlier builds could not get (saved with the OSM state).
                        cmd += ["--pending"]
                        if bases["pbf"].get("resync") and "pending_nodes" not in bases["pbf"] and not parent:
                            # A state flagged before pending nodes were kept: find its edge gaps once.
                            cmd += ["--edge-scan"]
                if same:
                    cmd += ["--from", str(h["replication_sequence"] + 1)]
                if args.to_seq is not None:
                    cmd += ["--to", str(args.to_seq)]
        for b in bases["bases"]:
            cmd += ["--patch-from", b["hxb"]]
        cout = run.run("builder", cmd + conv_opts + cut_args, capture=True)
    elif bases["bases"]:
        log(f"patches: {bases.get('why')}; identity state {'restored' if bases.get('idents') else 'missing (larger hxb patch once)'}")
        # The builder's region id doubles as convert's --region for a cut set.
        cut_args = ["--cuts", cut["path"]] if cut else []
        cmd = [bins["rust-maps"], "builder", "--state", os.path.join(args.builder_dir, "state"), "--region", rid,
               "--out", os.path.join(args.out, rid), "--pbf", pbf, "--no-pbf-state"]
        for b in bases["bases"]:
            cmd += ["--patch-from", b["hxb"]]
        cout = run.run("builder", cmd + conv_opts + cut_args, capture=True)
    else:
        if args.builder_dir:
            log(f"no patch bases: {bases.get('why') or 'none'}")
        cout = run.run("convert", [bins["rust-maps"], "convert", pbf, "--out", os.path.join(args.out, rid)] + conv_opts + cut_args,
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
    # HXB v5: convert also writes builder-side state next to the HXB: <id>.<tol>.epoch (the frozen
    # epoch, for later builds of the same epoch) and <id>.<tol>.idents (identity state). Neither
    # is published (the upload sends only the manifest's files); they are moved to <work> so --out
    # holds only release files.
    state_dir = os.path.join(args.work, "builder-state")
    builder_side = []
    for ext in ("epoch", "idents"):
        p = os.path.join(args.out, f"{rid}.{tol_name(tol)}.{ext}")
        if os.path.isfile(p):
            os.makedirs(state_dir, exist_ok=True)
            builder_side.append({"name": os.path.basename(p), "size": os.path.getsize(p)})
            os.replace(p, os.path.join(state_dir, os.path.basename(p)))
    if builder_side:
        log("builder-side files (not published), moved to " + state_dir + ": "
            + ", ".join(f"{b['name']} {b['size'] / 1e6:.1f} MB" for b in builder_side))
    info = run.run("hxb_info", [bins["rust-maps"], "hxb-info", hxb], capture=True)
    hxb_epoch = next((l.split()[1] for l in (info or "").splitlines()
                      if len(l.split()) >= 2 and l.split()[0] == "epoch" and len(l.split()[1]) == 16), None)

    # 4. Smoke route (HXB + route only, as the server uses them)
    tr = region.get("test_route")
    smoke = None
    if not tr:
        log("no test_route configured: no smoke route")
    else:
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

    # 5. Admin areas: the header has the version the binaries report (no area at all: a warning).
    areas_magic, areas_version = file_magic(areas)
    with open(areas, "rb") as f:
        n_areas = struct.unpack("<I", f.read(16)[12:16])[0]
    fmts = vj.get("formats") or {}
    if areas_magic != "HXBAREAS" or areas_version != fmts.get("areas"):
        sys.exit(f"unexpected areas file: {areas_magic!r} version {areas_version}, {n_areas} areas")
    if n_areas == 0:
        # A few small islands (e.g. fiji-east) hold no whole admin boundary: reverse geocoding
        # there answers without municipality / county, the rest works.
        print(f"::warning::{args.region}: the areas file has no admin areas")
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
    built = None
    if bases["bases"] or args.mode:
        with open(os.path.join(args.out, f"{rid}.build.json")) as f:
            built = json.load(f)
        os.remove(os.path.join(args.out, f"{rid}.build.json"))
        if args.mode:
            # What was built: the builder's replication header (the minute diffs applied).
            rep = built.get("replication") or {}
            if rep.get("sequence") is not None:
                seq, ts, seq_src = rep["sequence"], rep["timestamp"], "builder (OSM state + minute diffs)"
    # Base build of each patch, by the base file's sha256.
    from_build = {}
    for b in bases["bases"]:
        for k, sh in (b.get("files") or {}).items():
            from_build[(k, sh)] = b.get("build")
    files = []
    for name, kind in ((hxb_name, "hxb"), (route_name, "route"), (areas_name, "areas"), (search_name, "search")):
        p = os.path.join(args.out, name)
        fe = {"kind": kind, "name": name, "size": os.path.getsize(p), "sha256": file_hash(p, "sha256")}
        if built:
            b = built["files"].get(kind) or {}
            if b.get("sha256") != fe["sha256"]:
                sys.exit(f"{name}: the builder's summary has another sha256")
            if b.get("logical_sha256"):  # hxb: digest devices verify append-in-place updates against (newer binaries)
                fe["logical_sha256"] = b["logical_sha256"]
            fe["patches"] = []
            for pe in b.get("patches") or []:
                pp = os.path.join(args.out, pe["name"])
                if os.path.getsize(pp) != pe["size"] or file_hash(pp, "sha256") != pe["sha256"]:
                    sys.exit(f"patch {pe['name']}: size / sha256 differ from the builder's summary")
                fe["patches"].append({k: pe[k] for k in ("name", "size", "sha256", "base_sha256", "epoch") if k in pe}
                                     | ({"from": from_build[(kind, pe["base_sha256"])]} if from_build.get((kind, pe["base_sha256"])) else {}))
            if fe["patches"]:
                log(f"patches for {name}: " + ", ".join(f"{pe['name']} {pe['size'] / 1e6:.1f} MB" for pe in fe["patches"]))
        files.append(fe)
    # Nothing changed in the region (planet diffs clipped to nothing here): nothing to publish.
    head_b = next((b for b in bases.get("bases") or [] if b.get("build") == bases.get("head")), None)
    if args.mode == "hourly" and head_b and all((head_b.get("files") or {}).get(fe["kind"]) == fe["sha256"] for fe in files):
        log(f"no change since the head {bases.get('head')}: nothing published")
        sys.exit(4)
    hxb_magic, hxb_version = file_magic(hxb)
    route_magic, route_version = file_magic(route)
    if not hxb_magic.startswith("HXB") or not route_magic.startswith("RMROUTE"):
        sys.exit(f"unexpected file magic: {hxb_magic!r} / {route_magic!r}")
    if hxb_version != fmts.get("hxb") or route_version != fmts.get("route"):
        sys.exit(f"file versions hxb {hxb_version} / route {route_version} differ from what the binaries report ({fmts})")
    # The full files (not hourly builds: patches only) are published as one bundle,
    # <id>.tar.zst (scripts/split.py), with the coverage polygon; no raw full files.
    bundle = None
    if args.mode != "hourly":
        t_b = time.time()
        bundle = split.bundle(args.out, rid, [fe["name"] for fe in files] + ([cov["name"]] if cov else []))
        run.durations["bundle"] = round(time.time() - t_b, 1)
        raw = sum(m["size"] for m in bundle["members"])
        log(f"{bundle['name']}: {bundle['size'] / 1e6:.1f} MB ({100 * bundle['size'] / max(raw, 1):.0f} % of {raw / 1e6:.1f} MB) in {run.durations['bundle']} s"
            + (f", published as {len(bundle['parts'])} parts" if bundle.get("parts") else ""))
    cut_entry = None
    if cut:
        name = f"{rid}.cuts.json"
        shutil.copyfile(cut["path"], os.path.join(args.out, name))
        cut_entry = {"set": cut["set"], "hash": cut["hash"], "name": name, "size": os.path.getsize(os.path.join(args.out, name)),
                     "sha256": file_hash(os.path.join(args.out, name), "sha256")}
    manifest = {
        "schema": 1,
        "region": rid,
        "path": gpath,
        "source": {
            "name": src["name"] if src else None,
            "url": src["pbf"] if src else None,
            "state_url": src["state"] if src else None,
            "resolved_url": final_url,
            "local_file": None if downloaded else os.path.basename(pbf),
            "md5": md5,
            "md5_check": md5_status,
            "sha256": sha256,
            "size": size,
            "etag": dl.get("etag"),
            "last_modified": dl.get("last_modified"),
            "download_s": dl.get("secs"),
            "download_attempts": dl.get("attempts"),
            "failed_sources": failures,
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
        "hxb_epoch": hxb_epoch,  # HXB v5 epoch id (16 hex); patches apply within one epoch
        # When the epoch was started (a fresh build): builder_state.py starts a new one after
        # patches.epoch_max_days.
        "hxb_epoch_started": (bases.get("epoch_started") if bases["bases"] else None) or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "patch_bases": [b["tag"] for b in bases["bases"]],
        # Hourly builds: the build id (its data time), its level (0 hourly; the top level is a
        # daily anchor), and what to publish ("patches": hourly, only the patches are released).
        **({"build": built.get("build") or bases.get("build"), "level": bases.get("level"), "mode": args.mode, "stream": args.replication or None,
            "head": bases.get("head"), "publish": "patches" if args.mode == "hourly" else "full",
            # Edge gaps are not a reason to download an extract again: the nodes not fetched
            # stay pending (state/<id>.pending-nodes) and later anchors ask for them.
            "resync": False,
            "clip": (built.get("diffs") or {}).get("clip"),
            # A new extract this build (its source and time; the OSM state's otherwise carries over).
            "source_extract": extract}
           if args.mode else {}),
        # What the builder did (patch builds only): identity state restored, the route partition
        # (fresh, carried or re-partitioned) and its step times.
        **({"builder": {"idents": bool(bases.get("idents")), "route_partition": built.get("route_partition"),
                        "secs": built.get("secs")}} if built else {}),
        "files": files,
        **({"bundle": bundle} if bundle else {}),
        **({"coverage": cov} if cov else {}),
        **({"cut": cut_entry} if cut_entry else {}),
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
        for fe in (split.assets(bundle) if bundle else []) + [pe for fe in files for pe in fe.get("patches") or []] \
                + ([cov] if cov else []) + ([cut_entry] if cut_entry else []):
            f.write(f"{fe['sha256']}  {fe['name']}\n")
    log(f"done: {rid} from {src['name'] if src else 'local file'} seq {seq} ({seq_src}), " + ", ".join(f"{fe['name']} {fe['size'] / 1e6:.1f} MB" for fe in files)
        + (f", {cov['name']} {cov['size']} bytes" if cov else "")
        + f", total {manifest['durations_s']['total']} s")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"### {rid}: built\n\nOSM data {ts} (sequence {seq}, {seq_src}) from {src['name'] if src else 'a local file'}"
                    + (f" ({size / 1e6:.0f} MB in {dl['secs']} s, {size / 1e6 / max(dl['secs'], 0.001):.1f} MB/s)" if dl else "")
                    + (f"; failed sources: {', '.join(x['source'] for x in failures)}" if failures else "")
                    + (f"; smoke route {smoke['distance_km']} km" if smoke else "") + "\n\n")
            f.write("| file | MB | sha256 |\n|---|---|---|\n")
            for fe in files + ([cov] if cov else []) + ([cut_entry] if cut_entry else []):
                f.write(f"| {fe['name']} | {fe['size'] / 1e6:.1f} | `{fe['sha256'][:16]}…` |\n")
            f.write("\n| step | s |\n|---|---|\n" + "".join(f"| {k} | {v} |\n" for k, v in manifest["durations_s"].items()))
    log(f"logs in {logdir}")


if __name__ == "__main__":
    main()
