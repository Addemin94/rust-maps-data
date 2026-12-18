#!/usr/bin/env python3
"""The OSM planet's hourly replication diffs for the region jobs (build-maps.yml), each clipped
per region (`rust-maps builder --poly`). They are kept as assets of the release `planet-diffs`
(a prerelease, not map data: `check`, `prune` and latest.json ignore it), one asset per file:
`<sequence:09d>.osc.gz` and `<sequence:09d>.state.txt`. Each diff is downloaded from the planet
once, whatever the number of regions and runs, and each region job fetches only the files of its
own range from the release's public download URLs (no API calls).

  planet_diffs.py sync --url https://planet.openstreetmap.org/replication/hour [--from N --to M]
                       [--repo R] [--keep-hours H] [--dir DIR]
      (the `diffs` job; GH_TOKEN with contents: write) Uploads the diffs N..M (and their state
      files, plus the state of N-1) that the release lacks, downloading them from the planet one
      request per file with a pause, IPv4 first (runners may resolve IPv6 addresses they cannot
      reach), each retried; then deletes the assets more than H hours (sequences) older than M.
      Without --from / --to (the hub's planet-diffs.yml, for every data repo of the hub): the
      whole kept window, the last H hours up to the planet's newest diff, with the state file of
      every hour (a region may start anywhere in it).

  planet_diffs.py fetch --from N --to M --dir DIR [--repo R] [--url PLANET_URL]
      (a region job) Writes DIR/AAA/BBB/CCC.osc.gz for N..M and the state files of N-1 and M
      (osmosis layout, as `rust-maps osc-fetch` does) from the release, a few in parallel; a
      file the release lacks (a race with `sync`, a pruned one) comes from the planet instead.

  planet_diffs.py --url URL --from N --to M --dir DIR
      (the old form) Downloads N..M from the planet into DIR (osmosis layout), skipping files
      present.
"""

import argparse
import concurrent.futures
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

UA = "rust-maps-data-pipeline/1 (+https://github.com/Addemin94/rust-maps-data)"
TAG = "planet-diffs"
MAX_RANGE = 24 * 31
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_first(*a, **k):
    res = _orig_getaddrinfo(*a, **k)
    return sorted(res, key=lambda r: r[0] != socket.AF_INET)


socket.getaddrinfo = _ipv4_first


def get(url, tries=4, sleep=time.sleep):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 404:
                break
            sleep(5 * (i + 1))
        except Exception as e:
            last = e
            sleep(5 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def path(seq):
    s = f"{seq:09d}"
    return f"{s[:3]}/{s[3:6]}/{s[6:]}"


def asset_name(seq, kind):
    """kind: 'osc.gz' | 'state.txt'."""
    return f"{seq:09d}.{kind}"


def parse_asset(name):
    m = re.fullmatch(r"(\d{9})\.(osc\.gz|state\.txt)", name)
    return (int(m.group(1)), m.group(2)) if m else None


def wanted(first, last):
    """[(seq, kind)] a region building first..last needs."""
    out = [(s, "osc.gz") for s in range(first, last + 1)]
    out += [(s, "state.txt") for s in sorted({first - 1, last}) if s >= 0]
    return out


def check_range(first, last):
    if last < first - 1:
        sys.exit(f"bad range {first}..{last}")
    if last - first > MAX_RANGE:
        sys.exit(f"{last - first + 1} diffs: more than a month; refusing (start regions from fresher extracts)")


def valid(kind, b):
    return b.startswith(b"\x1f\x8b") if kind == "osc.gz" else b"sequenceNumber" in b


def planet_get(url, seq, kind):
    b = get(f"{url.rstrip('/')}/{path(seq)}.{kind}")
    if not valid(kind, b):
        raise RuntimeError(f"planet {path(seq)}.{kind}: not a valid {kind}")
    return b


def expired(names, last, keep_hours):
    """Asset names older than keep_hours sequences before `last` (hourly stream)."""
    out = []
    for n in names:
        p = parse_asset(n)
        if p and p[0] < last - keep_hours:
            out.append(n)
    return out


# ---- sync (the diffs job) ----

def gh(args, check=True):
    p = subprocess.run(["gh", *args], capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:4])}: exit {p.returncode}: {p.stderr.strip()}")
    return p.stdout


def release(repo):
    p = subprocess.run(["gh", "api", f"repos/{repo}/releases/tags/{TAG}"], capture_output=True, text=True)
    if p.returncode == 0:
        return json.loads(p.stdout)
    body = json.dumps({"tag_name": TAG, "name": "Planet diffs cache (not map data)", "prerelease": True, "make_latest": "false",
                       "body": "The planet's hourly replication diffs the region builds clip (build-maps.yml, scripts/planet_diffs.py). "
                               "A cache, not map data: replaced continuously."})
    p = subprocess.run(["gh", "api", "-X", "POST", f"repos/{repo}/releases", "--input", "-"], input=body, capture_output=True, text=True)
    if p.returncode == 0:
        return json.loads(p.stdout)
    time.sleep(5)  # created meanwhile by another run
    return json.loads(gh(["api", f"repos/{repo}/releases/tags/{TAG}"]))


def list_assets(repo, rel_id):
    out = gh(["api", "--paginate", f"repos/{repo}/releases/{rel_id}/assets?per_page=100", "--jq", ".[] | [.id, .name, .size] | @tsv"])
    res = {}
    for line in out.splitlines():
        i, n, s = line.split("\t")
        res[n] = {"id": int(i), "name": n, "size": int(s)}
    return res


def planet_sequence(url):
    """The planet's newest sequence (its replication state.txt)."""
    m = re.search(rb"sequenceNumber=(\d+)", get(f"{url.rstrip('/')}/state.txt"))
    if not m:
        raise RuntimeError(f"{url}/state.txt: no sequenceNumber")
    return int(m.group(1))


def window(first, last):
    """[(seq, kind)] of the whole window first..last: every diff and every state file."""
    return [(s, k) for s in range(first, last + 1) for k in ("osc.gz", "state.txt")] + ([(first - 1, "state.txt")] if first > 0 else [])


def cmd_sync(a):
    if a.keep_hours is None:
        a.keep_hours = 24 * 8
        if a.config:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import builder_state
            with open(a.config) as f:
                cfg = json.load(f)
            # The hub's own window (its data repos' regions start from continent extracts up to
            # about two weeks old), else the regions' need.
            a.keep_hours = cfg["planet_diffs_keep_days"] * 24 if cfg.get("planet_diffs_keep_days") else builder_state.diffs_keep_hours(cfg)
    whole = a.first is None and a.last is None
    if whole:
        a.last = planet_sequence(a.url)
        a.first = a.last - a.keep_hours + 1
    elif a.first is None or a.last is None:
        sys.exit("--from and --to go together")
    check_range(a.first, a.last)
    rel = release(a.repo)
    have = list_assets(a.repo, rel["id"])
    todo = [(s, k) for s, k in (window(a.first, a.last) if whole else wanted(a.first, a.last))
            if asset_name(s, k) not in have or have[asset_name(s, k)]["size"] == 0]
    d = a.dir or tempfile.mkdtemp(prefix="planet-diffs-")
    os.makedirs(d, exist_ok=True)
    size, files = 0, []
    for i, (s, k) in enumerate(todo):
        b = planet_get(a.url, s, k)
        p = os.path.join(d, asset_name(s, k))
        with open(p, "wb") as f:
            f.write(b)
        files.append(p)
        size += len(b)
        if len(files) == 20 or i == len(todo) - 1:  # gh uploads the files of one call concurrently
            gh(["release", "upload", TAG, *files, "--repo", a.repo, "--clobber"])
            for x in files:
                os.remove(x)
            files = []
        time.sleep(a.delay)
    # Never one this run's regions need (a region catching up from further back).
    old = expired(have, min(a.last, a.first - 1 + a.keep_hours), a.keep_hours)
    for n in old:
        gh(["api", "-X", "DELETE", f"repos/{a.repo}/releases/assets/{have[n]['id']}"], check=False)
    print(f"planet diffs {a.first}..{a.last}: {len(todo)} files downloaded from the planet ({size / 1e6:.1f} MB) and uploaded to "
          f"{TAG}; {len(have) - len(old) + len(todo)} assets kept, {len(old)} older than {a.keep_hours} h deleted")


# ---- fetch (a region job) ----

def cmd_fetch(a):
    if a.bases and os.path.isfile(a.bases):
        # The restored OSM state's own sequence (same stream): exactly where the builder starts.
        with open(a.bases) as f:
            pbf = (json.load(f) or {}).get("pbf") or {}
        same = a.url and (pbf.get("base_url") or "").rstrip("/") == a.url.rstrip("/")
        if same and isinstance(pbf.get("sequence"), int):
            a.first = pbf["sequence"] + 1 if a.first is None else min(a.first, pbf["sequence"] + 1)
    if a.first is None:
        sys.exit("no start: neither --from nor an OSM state of this stream in --bases")
    check_range(a.first, a.last)
    base = f"https://github.com/{a.repo}/releases/download/{TAG}"
    todo = []
    for s, k in wanted(a.first, a.last):
        p = os.path.join(a.dir, f"{path(s)}.{k}")
        if not os.path.isfile(p):
            todo.append((s, k, p))
    missing = []

    def one(item):
        s, k, p = item
        try:
            b = get(f"{base}/{asset_name(s, k)}", tries=3)
            if not valid(k, b):
                raise RuntimeError("invalid")
        except Exception:
            return item, None
        return item, b

    t, size = time.time(), 0
    with concurrent.futures.ThreadPoolExecutor(8) as ex:
        for (s, k, p), b in ex.map(one, todo):
            if b is None:
                missing.append((s, k, p))
                continue
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p + ".part", "wb") as f:
                f.write(b)
            os.replace(p + ".part", p)
            size += len(b)
    for s, k, p in missing:  # rare: from the planet itself, gently
        if not a.url:
            sys.exit(f"{asset_name(s, k)} is not in the {TAG} release and no --url to fetch it from")
        b = planet_get(a.url, s, k)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(b)
        size += len(b)
        time.sleep(1.0)
    print(f"planet diffs {a.first}..{a.last}: {len(todo)} files ({size / 1e6:.1f} MB) in {time.time() - t:.1f} s from {TAG}"
          + (f", {len(missing)} from the planet" if missing else ""))


def cmd_legacy(a):
    check_range(a.first, a.last)
    n, size = 0, 0
    for s, k in wanted(a.first, a.last):
        p = os.path.join(a.dir, f"{path(s)}.{k}")
        if os.path.isfile(p):
            continue
        b = planet_get(a.url, s, k)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".part", "wb") as f:
            f.write(b)
        os.replace(p + ".part", p)
        n, size = n + 1, size + len(b)
        time.sleep(a.delay)
    print(f"planet diffs {a.first}..{a.last}: {n} downloaded ({size / 1e6:.1f} MB) into {a.dir}")


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    repo = os.environ.get("DATA_REPO", "Addemin94/rust-maps-data")
    if argv and argv[0] in ("sync", "fetch"):
        ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
        sub = ap.add_subparsers(dest="cmd", required=True)
        s = sub.add_parser("sync")
        s.add_argument("--url", required=True)
        s.add_argument("--from", dest="first", type=int, default=None, help="default (with --to): the kept window")
        s.add_argument("--to", dest="last", type=int, default=None, help="default: the planet's newest diff")
        s.add_argument("--repo", default=repo)
        s.add_argument("--keep-hours", type=int, default=None, help="default: from --config (builder_state.diffs_keep_hours), else 192")
        s.add_argument("--config", default=None)
        s.add_argument("--dir", default=None)
        s.add_argument("--delay", type=float, default=1.0)
        f = sub.add_parser("fetch")
        f.add_argument("--from", dest="first", type=lambda v: int(v) if v else None, default=None)
        f.add_argument("--to", dest="last", type=int, required=True)
        f.add_argument("--dir", required=True)
        f.add_argument("--bases", default=None, help="builder_state fetch's bases.json: start at its OSM state's sequence + 1 when earlier")
        f.add_argument("--repo", default=repo)
        f.add_argument("--url", default=None, help="the planet replication URL, for files the release lacks")
        a = ap.parse_args(argv)
        {"sync": cmd_sync, "fetch": cmd_fetch}[a.cmd](a)
        return
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True)
    ap.add_argument("--from", dest="first", type=int, required=True)
    ap.add_argument("--to", dest="last", type=int, required=True)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--delay", type=float, default=1.0)
    cmd_legacy(ap.parse_args(argv))


if __name__ == "__main__":
    main()
