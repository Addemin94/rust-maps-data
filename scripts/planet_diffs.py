#!/usr/bin/env python3
"""Downloads the OSM planet's replication diffs once per pipeline run (the `diffs` job of
build-maps.yml), for every region job to clip to its own polygon (`rust-maps builder --poly`).

  planet_diffs.py --url https://planet.openstreetmap.org/replication/hour --from N --to M --dir DIR

Writes DIR/AAA/BBB/CCC.osc.gz for N..M and the state files of N-1 and M (osmosis layout, as
`rust-maps osc-fetch` does), one request per file with a pause, IPv4 first (runners may resolve
IPv6 addresses they cannot reach), each retried. 6 hourly files per 6-hour run, whatever the number
of regions.
"""

import argparse
import os
import socket
import sys
import time
import urllib.request

UA = "rust-maps-data-pipeline/1 (+https://github.com/Addemin94/rust-maps-data)"
_orig_getaddrinfo = socket.getaddrinfo


def _ipv4_first(*a, **k):
    res = _orig_getaddrinfo(*a, **k)
    return sorted(res, key=lambda r: r[0] != socket.AF_INET)


socket.getaddrinfo = _ipv4_first


def get(url, tries=4):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.read()
        except Exception as e:
            last = e
            time.sleep(5 * (i + 1))
    raise RuntimeError(f"{url}: {last}")


def path(seq):
    s = f"{seq:09d}"
    return f"{s[:3]}/{s[3:6]}/{s[6:]}"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--url", required=True)
    ap.add_argument("--from", dest="first", type=int, required=True)
    ap.add_argument("--to", dest="last", type=int, required=True)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--delay", type=float, default=1.0)
    a = ap.parse_args()
    url = a.url.rstrip("/")
    if a.last - a.first > 24 * 31:
        sys.exit(f"{a.last - a.first + 1} diffs: more than a month; refusing (start regions from fresher extracts)")
    n, size = 0, 0
    for seq in range(a.first, a.last + 1):
        p = os.path.join(a.dir, path(seq) + ".osc.gz")
        if os.path.isfile(p):
            continue
        b = get(f"{url}/{path(seq)}.osc.gz")
        if not b.startswith(b"\x1f\x8b"):
            sys.exit(f"diff {seq} is not gzip")
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p + ".part", "wb") as f:
            f.write(b)
        os.replace(p + ".part", p)
        n, size = n + 1, size + len(b)
        time.sleep(a.delay)
    for seq in (a.first - 1, a.last):
        p = os.path.join(a.dir, path(seq) + ".state.txt")
        if seq >= 0 and not os.path.isfile(p):
            os.makedirs(os.path.dirname(p), exist_ok=True)
            with open(p, "wb") as f:
                f.write(get(f"{url}/{path(seq)}.state.txt"))
    print(f"planet diffs {a.first}..{a.last}: {n} downloaded ({size / 1e6:.1f} MB) into {a.dir}")


if __name__ == "__main__":
    main()
