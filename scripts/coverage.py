#!/usr/bin/env python3
"""Coverage polygon of a region build: the source's extract polygon (Osmosis .poly) as GeoJSON.

  coverage.py --poly URL|FILE --out <region>.coverage.geojson [--region ID] [--source NAME]
              [--max-vertices 2000]

Writes a FeatureCollection with exactly one Feature (Polygon, or MultiPolygon for several outer
rings), [lon, lat] in WGS84, rings closed and counter-clockwise, no holes:

  {"type": "FeatureCollection", "bbox": [w, s, e, n],
   "features": [{"type": "Feature", "bbox": [w, s, e, n],
     "properties": {"region", "source", "polygon_url", "vertices_original", "vertices",
                    "simplified", "holes_dropped", "covering": true},
     "geometry": {...}}]}

The written polygon always COVERS the extract polygon (never smaller):
- holes (`!` sections) are dropped;
- coordinates are the input's own vertices, read as exact decimals and written unchanged (no
  rounding, no new points);
- if the outer rings have more than --max-vertices vertices in all, they are simplified by
  pocket filling: repeatedly remove the reflex (or straight) vertex whose removal adds the
  smallest area, but only when no other vertex (of any ring) lies in the closed triangle that
  is added. Removing a reflex vertex b between a and c replaces the edges a-b-c by the chord
  a-c and adds the triangle (a, b, c), which lies outside the polygon; with no vertex in it
  the ring stays simple, so the result is the old polygon plus that triangle. All predicates
  use exact integer arithmetic (coordinates scaled by 10^decimals). Convex vertices are never
  removed, so a ring cannot shrink; the floor of the simplification is (roughly) a ring's
  convex hull;
- every removed vertex is checked afterwards to be inside-or-on its simplified ring; a ring
  failing that (only possible for a self-intersecting input ring) is replaced by its convex
  hull.

Osmosis .poly: a name line, then sections (a name line, `lon lat` lines, `END`); a section name
starting with `!` is a hole; a final `END`.

Standard library only (`python3 -I`). build_region.py loads this file by path (importlib).
"""

import argparse
import heapq
import json
import math
import os
import sys
import time
import urllib.request
from decimal import Decimal, InvalidOperation

UA = "rust-maps-data-pipeline/1 (+https://github.com/Addemin94/rust-maps-data)"
MAX_VERTICES = 2000
MAX_POLY_BYTES = 50 << 20
RETRY_SLEEP = [10, 30]  # between fetch attempts (tests set this to zeros)


# ---- .poly parsing ----

def parse_poly(text):
    """Osmosis .poly -> {"name", "rings": [{"name", "hole", "points": [(Decimal lon, Decimal lat)]}]}.
    Raises ValueError for anything that is not a well-formed .poly file."""
    lines = [l.strip() for l in text.splitlines()]
    lines = [l for l in lines if l]
    if not lines:
        raise ValueError("empty .poly")
    name, i, rings = lines[0], 1, []
    while True:
        if i >= len(lines):
            raise ValueError("unexpected end of .poly (missing final END)")
        sect = lines[i]
        i += 1
        if sect.upper() == "END":
            break
        pts = []
        while True:
            if i >= len(lines):
                raise ValueError(f"section {sect!r}: missing END")
            l = lines[i]
            i += 1
            if l.upper() == "END":
                break
            f = l.split()
            if len(f) != 2:
                raise ValueError(f"section {sect!r}: bad coordinate line {l!r}")
            try:
                lon, lat = Decimal(f[0]), Decimal(f[1])
                # More than 15 decimals (osm.fr's venezuela.poly has 16): rounded, far below a millimetre.
                lon, lat = (d.quantize(Decimal(1).scaleb(-15)) if d.as_tuple().exponent < -15 else d for d in (lon, lat))
            except InvalidOperation:
                raise ValueError(f"section {sect!r}: bad coordinate line {l!r}")
            if not (lon.is_finite() and lat.is_finite() and -180 <= lon <= 180 and -90 <= lat <= 90):
                raise ValueError(f"section {sect!r}: coordinate out of range {l!r}")
            pts.append((lon, lat))
        rings.append({"name": sect, "hole": sect.startswith("!"), "points": pts})
    if i != len(lines):
        raise ValueError(f"trailing content after the final END: {lines[i][:40]!r}")
    if not any(not r["hole"] for r in rings):
        raise ValueError("no outer ring in .poly")
    return {"name": name, "rings": rings}


def ring_len(pts):
    """Vertices of a ring without its closing repeat."""
    return len(pts) - 1 if len(pts) > 1 and pts[0] == pts[-1] else len(pts)


# ---- exact integer geometry ----

def orient(a, b, c):
    """> 0: c is left of a->b (counter-clockwise turn); 0: collinear."""
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def area2(ring):
    """Twice the signed area (> 0: counter-clockwise)."""
    s = 0
    n = len(ring)
    for i in range(n):
        x1, y1 = ring[i]
        x2, y2 = ring[(i + 1) % n]
        s += x1 * y2 - x2 * y1
    return s


def on_segment(p, a, b):
    return orient(a, b, p) == 0 and min(a[0], b[0]) <= p[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= p[1] <= max(a[1], b[1])


def inside_or_on(p, ring):
    """Point in the closed polygon of a (simple) ring, exact; ring without closing repeat."""
    wn = 0
    n = len(ring)
    for i in range(n):
        a, b = ring[i], ring[(i + 1) % n]
        if on_segment(p, a, b):
            return True
        if a[1] <= p[1]:
            if b[1] > p[1] and orient(a, b, p) > 0:
                wn += 1
        elif b[1] <= p[1] and orient(a, b, p) < 0:
            wn -= 1
    return wn != 0


def all_inside_or_on(points, ring):
    """inside_or_on for many points, with the ring's edges bucketed into horizontal bands (a point
    only meets the edges whose y-range contains its y, and those are all in its band)."""
    n = len(ring)
    miny, maxy = min(y for _, y in ring), max(y for _, y in ring)
    bands = max(1, min(4096, n))
    h = (maxy - miny) // bands + 1
    bucket = [[] for _ in range(bands)]
    for i in range(n):
        a, b = ring[i], ring[(i + 1) % n]
        for k in range((min(a[1], b[1]) - miny) // h, (max(a[1], b[1]) - miny) // h + 1):
            bucket[k].append((a, b))
    for p in points:
        if not miny <= p[1] <= maxy:
            return False
        wn = 0
        for a, b in bucket[(p[1] - miny) // h]:
            if on_segment(p, a, b):
                break
            if a[1] <= p[1]:
                if b[1] > p[1] and orient(a, b, p) > 0:
                    wn += 1
            elif b[1] <= p[1] and orient(a, b, p) < 0:
                wn -= 1
        else:
            if wn == 0:
                return False
    return True


def in_closed_triangle(p, a, b, c):
    o1, o2, o3 = orient(a, b, p), orient(b, c, p), orient(c, a, p)
    if o1 == 0 and o2 == 0 and o3 == 0:  # degenerate (straight) triangle, p on its line
        return on_segment(p, a, b) or on_segment(p, b, c) or on_segment(p, c, a)
    return not ((o1 < 0 or o2 < 0 or o3 < 0) and (o1 > 0 or o2 > 0 or o3 > 0))


def convex_hull(pts):
    """Counter-clockwise convex hull (Andrew's monotone chain), no closing repeat."""
    pts = sorted(set(pts))
    if len(pts) < 3:
        return pts
    lower, upper = [], []
    for p in pts:
        while len(lower) >= 2 and orient(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    for p in reversed(pts):
        while len(upper) >= 2 and orient(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    return lower[:-1] + upper[:-1]


def fill_pockets(rings, target):
    """Covering simplification of simple, counter-clockwise integer rings (no closing repeats)
    down to at most `target` vertices in all, if possible. Returns the new rings (subsets of the
    input vertices, in order)."""
    xs, ys, prv, nxt, ring_of = [], [], [], [], []
    starts, size = [], []
    for ri, r in enumerate(rings):
        base = len(xs)
        n = len(r)
        starts.append(base)
        size.append(n)
        for k, (x, y) in enumerate(r):
            xs.append(x)
            ys.append(y)
            prv.append(base + (k - 1) % n)
            nxt.append(base + (k + 1) % n)
            ring_of.append(ri)
    total = len(xs)
    alive = [True] * total
    stamp = [0] * total
    # Uniform grid of vertex ids, for the "no vertex in the added triangle" test.
    minx, miny, maxx, maxy = min(xs), min(ys), max(xs), max(ys)
    cs = max(1, math.isqrt(max(1, (maxx - minx) * (maxy - miny) // max(1, total))) + 1)
    grid = {}
    for v in range(total):
        grid.setdefault(((xs[v] - minx) // cs, (ys[v] - miny) // cs), []).append(v)

    def P(v):
        return xs[v], ys[v]

    def cost(b):
        """Twice the area removing b adds, or None if removing b could shrink the ring."""
        if size[ring_of[b]] <= 3:
            return None
        a, c = prv[b], nxt[b]
        o = orient(P(a), P(b), P(c))
        if o > 0:
            return None  # convex: removal would cut the triangle off
        if o == 0:  # straight: only when b lies strictly between a and c (not a spike)
            ab = (xs[b] - xs[a]) * (xs[c] - xs[a]) + (ys[b] - ys[a]) * (ys[c] - ys[a])
            cb = (xs[b] - xs[c]) * (xs[a] - xs[c]) + (ys[b] - ys[c]) * (ys[a] - ys[c])
            if ab <= 0 or cb <= 0:
                return None
        return -o

    def free(b):
        """No other live vertex in the closed triangle (a, b, c)."""
        a, c = prv[b], nxt[b]
        pa, pb, pc = P(a), P(b), P(c)
        lx, hx = min(pa[0], pb[0], pc[0]), max(pa[0], pb[0], pc[0])
        ly, hy = min(pa[1], pb[1], pc[1]), max(pa[1], pb[1], pc[1])
        for gx in range((lx - minx) // cs, (hx - minx) // cs + 1):
            for gy in range((ly - miny) // cs, (hy - miny) // cs + 1):
                for w in grid.get((gx, gy), ()):
                    if alive[w] and lx <= xs[w] <= hx and ly <= ys[w] <= hy and w != a and w != b and w != c \
                            and in_closed_triangle(P(w), pa, pb, pc):
                        return False
        return True

    left = total
    for _ in range(100):  # passes: a pass ends when its heap is empty; removals may unblock others
        if left <= target:
            break
        heap = []
        for v in range(total):
            if alive[v]:
                c = cost(v)
                if c is not None:
                    heap.append((c, v, stamp[v]))
        heapq.heapify(heap)
        removed = 0
        while heap and left > target:
            c, b, st = heapq.heappop(heap)
            if not alive[b] or st != stamp[b] or not free(b):
                continue
            a, cc = prv[b], nxt[b]
            nxt[a], prv[cc] = cc, a
            alive[b] = False
            size[ring_of[b]] -= 1
            left -= 1
            removed += 1
            for v in (a, cc):
                stamp[v] += 1
                cv = cost(v)
                if cv is not None:
                    heapq.heappush(heap, (cv, v, stamp[v]))
        if removed == 0:
            break  # nothing removable any more (vertices blocked by others, or all convex)
    out = []
    for ri, st in enumerate(starts):
        v = st
        while not alive[v]:
            v += 1
        ring, w = [], v
        while True:
            ring.append(P(w))
            w = nxt[w]
            if w == v:
                break
        out.append(ring)
    return out


# ---- coverage GeoJSON ----

def scale_of(rings):
    k = 0
    for r in rings:
        for lon, lat in r["points"]:
            for d in (lon, lat):
                e = d.as_tuple().exponent
                if e < 0:
                    k = max(k, -e)
    if k > 15:
        raise ValueError(f"coordinates with {k} decimals; at most 15 supported")
    return k


def clean_ring(pts):
    """Integer ring without consecutive / closing duplicates, counter-clockwise."""
    out = []
    for p in pts:
        if not out or out[-1] != p:
            out.append(p)
    while len(out) > 1 and out[0] == out[-1]:
        out.pop()
    if len(out) < 3:
        raise ValueError(f"ring with {len(out)} distinct vertices")
    a = area2(out)
    if a == 0:
        raise ValueError("ring with zero area")
    return out if a > 0 else out[::-1]


def coverage_geojson(text, region=None, source=None, polygon_url=None, max_vertices=MAX_VERTICES):
    """(.poly text) -> (GeoJSON FeatureCollection dict, info dict)."""
    poly = parse_poly(text)
    k = scale_of(poly["rings"])
    s = 10 ** k
    holes = [r for r in poly["rings"] if r["hole"]]
    outers = [clean_ring([(int(lon.scaleb(k)), int(lat.scaleb(k))) for lon, lat in r["points"]])
              for r in poly["rings"] if not r["hole"]]
    n_orig = sum(ring_len(r["points"]) for r in poly["rings"])
    n_outer = sum(len(r) for r in outers)
    hull_rings = 0
    if n_outer > max_vertices:
        simple = fill_pockets(outers, max_vertices)
        for i, (orig, new) in enumerate(zip(outers, simple)):
            kept = set(new)
            if not all_inside_or_on([p for p in orig if p not in kept], new):
                simple[i] = convex_hull(orig)  # self-intersecting input: the hull covers it anyway
                hull_rings += 1
        rings = simple
    else:
        rings = outers
    n_out = sum(len(r) for r in rings)

    def num(v):
        return float(Decimal(v).scaleb(-k)) if k else float(v)

    coords = [[[num(x), num(y)] for x, y in r + r[:1]] for r in rings]
    bbox = [num(min(x for r in rings for x, _ in r)), num(min(y for r in rings for _, y in r)),
            num(max(x for r in rings for x, _ in r)), num(max(y for r in rings for _, y in r))]
    geom = {"type": "Polygon", "coordinates": [coords[0]]} if len(coords) == 1 else \
        {"type": "MultiPolygon", "coordinates": [[c] for c in coords]}
    props = {"region": region, "source": source, "polygon_url": polygon_url, "vertices_original": n_orig,
             "vertices": n_out, "simplified": n_out < n_outer or hull_rings > 0, "holes_dropped": len(holes), "covering": True}
    fc = {"type": "FeatureCollection", "bbox": bbox,
          "features": [{"type": "Feature", "bbox": bbox, "properties": props, "geometry": geom}]}
    info = dict(props, bbox=bbox, rings=len(rings), hull_rings=hull_rings, scale_decimals=k)
    return fc, info


def dumps(fc):
    return json.dumps(fc, separators=(",", ":"), ensure_ascii=False) + "\n"


def open_url(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
    return urllib.request.urlopen(req, timeout=timeout)


def fetch_poly(url, tries=3, timeout=60):
    """GET a .poly (redirects followed), retried; raises RuntimeError after the last attempt."""
    last = None
    for i in range(tries):
        try:
            with open_url(url, timeout) as r:
                data = r.read(MAX_POLY_BYTES + 1)
            if len(data) > MAX_POLY_BYTES:
                raise RuntimeError(f"larger than {MAX_POLY_BYTES} bytes")
            return data.decode("utf-8", "replace")
        except Exception as e:
            last = e
            if i + 1 < tries:
                wait = RETRY_SLEEP[min(i, len(RETRY_SLEEP) - 1)]
                print(f"  fetch {url} failed ({e}); retry {i + 1} in {wait} s", flush=True)
                time.sleep(wait)
    raise RuntimeError(f"fetch {url}: {last}")


def build(poly_url, out_path, region=None, source=None, max_vertices=MAX_VERTICES, text=None):
    """Fetch (unless `text` is given), convert and write; returns info (+ size)."""
    if text is None:
        text = fetch_poly(poly_url)
    fc, info = coverage_geojson(text, region=region, source=source, polygon_url=poly_url, max_vertices=max_vertices)
    data = dumps(fc).encode()
    with open(out_path, "wb") as f:
        f.write(data)
    info["size"] = len(data)
    return info


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--poly", required=True, help="https:// URL or local path of the .poly file")
    ap.add_argument("--out", required=True)
    ap.add_argument("--region")
    ap.add_argument("--source", help="source name recorded in the properties (e.g. geofabrik, openstreetmap.fr)")
    ap.add_argument("--max-vertices", type=int, default=MAX_VERTICES)
    a = ap.parse_args()
    if a.poly.startswith("https://"):
        url, text = a.poly, None
    else:
        url = None
        with open(a.poly, encoding="utf-8", errors="replace") as f:
            text = f.read()
    info = build(url, a.out, region=a.region, source=a.source, max_vertices=a.max_vertices, text=text)
    print(f"wrote {a.out}: {info['size']} bytes, {info['rings']} ring(s), {info['vertices']} of {info['vertices_original']} vertices"
          f"{' (simplified, covering)' if info['simplified'] else ''}, {info['holes_dropped']} hole(s) dropped, bbox {info['bbox']}")


if __name__ == "__main__":
    sys.exit(main())
