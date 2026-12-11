#!/usr/bin/env python3
"""A country's extract polygon from its OSM admin_level=2 boundary relation, for regions that
openstreetmap.fr has no extract of (their base is clipped from osm.fr's europe extract,
scripts/../.github/workflows/bases.yml).

  admin_poly.py --relation ID --name NAME --out <id>.poly [--cache DIR]
  then: coverage.py (covering simplification) -> pipeline/polys/<id>.geojson (what is committed)

One request to the OSM API (`/relation/<id>/full`, an identifying User-Agent), cached; the
relation's member ways are joined into rings (outer and inner, even-odd) and written as an
Osmosis .poly (holes as `!` sections). The relation's tags are printed so a wrong id is noticed.
"""

import argparse
import os
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET

UA = "rust-maps-pipeline (+https://github.com/Addemin94/rust-maps-data)"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--relation", type=int, required=True)
    ap.add_argument("--name", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--cache", default=".")
    a = ap.parse_args()
    cp = os.path.join(a.cache, f"relation-{a.relation}.xml")
    if not os.path.isfile(cp):
        req = urllib.request.Request(f"https://api.openstreetmap.org/api/0.6/relation/{a.relation}/full", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=300) as r:
            data = r.read()
        with open(cp, "wb") as f:
            f.write(data)
        time.sleep(2)
    root = ET.parse(cp).getroot()
    nodes = {n.get("id"): (float(n.get("lon")), float(n.get("lat"))) for n in root.iter("node")}
    ways = {w.get("id"): [nd.get("ref") for nd in w.iter("nd")] for w in root.iter("way")}
    rel = next(r for r in root.iter("relation") if r.get("id") == str(a.relation))
    tags = {t.get("k"): t.get("v") for t in rel.iter("tag")}
    print(f"relation {a.relation}: {tags.get('name:en') or tags.get('name')} ISO3166-1={tags.get('ISO3166-1')} admin_level={tags.get('admin_level')}")
    segs = {"outer": [], "inner": []}
    for m in rel.iter("member"):
        if m.get("type") == "way" and m.get("ref") in ways and m.get("role") in ("outer", "inner", ""):
            segs["inner" if m.get("role") == "inner" else "outer"].append(ways[m.get("ref")])
    out = [a.name]
    n = 0
    for role in ("outer", "inner"):
        for ring in join(segs[role]):
            n += 1
            out.append(("!" if role == "inner" else "") + str(n))
            out += [f"   {nodes[i][0]:.7f}   {nodes[i][1]:.7f}" for i in ring if i in nodes]
            out.append("END")
    out.append("END")
    if n == 0:
        sys.exit("no closed rings")
    with open(a.out, "w") as f:
        f.write("\n".join(out) + "\n")
    print(f"wrote {a.out}: {n} rings")


def join(ways):
    ends = {}
    for i, w in enumerate(ways):
        ends.setdefault(w[0], []).append(i)
        ends.setdefault(w[-1], []).append(i)
    used = [False] * len(ways)
    rings = []
    for i, w in enumerate(ways):
        if used[i] or len(w) < 2:
            continue
        used[i] = True
        ring = list(w)
        while ring[0] != ring[-1]:
            nxt = next((k for k in ends.get(ring[-1], []) if not used[k]), None)
            if nxt is None:
                break
            used[nxt] = True
            t = ways[nxt]
            ring += (t if t[0] == ring[-1] else t[::-1])[1:]
        if ring[0] == ring[-1] and len(ring) >= 4:
            rings.append(ring)
        else:
            print(f"warning: an unclosed ring of {len(ring)} nodes dropped")
    return rings


if __name__ == "__main__":
    main()
