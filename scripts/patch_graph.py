#!/usr/bin/env python3
"""The patch graph of hourly builds (rust-maps docs/patchable-hxb.md, "Hourly builds").

Every build of a region within an HXB epoch is a node: an hourly build ships patches only (into
the release `patches-YYYY-MM-DD`), a daily anchor also its full files (a `data-...` release, as
before). Per day and region a graph file lists that day's builds:

  graph/<id>/<epoch>/<YYYYMMDD>.json
  {"schema": 1, "region": id, "epoch": hex16, "day": "YYYYMMDD",
   "builds": [{"build": "YYYYMMDDTHHMMZ", "release": tag, "full": bool, "level": n,
               "timestamp", "sequenceNumber", "built", "source",
               "files": {kind: {name, size, sha256}},
               "patches": {kind: [{from: build, name, size, sha256, base_sha256}]}}]}

and latest.json's region entry gets `head` (the newest build, with its own patches inline and
`graph: {path, days}`). The legacy fields of the entry keep describing the newest daily anchor,
so older clients keep updating daily.

Levels (pipeline/regions.json patches.levels, hours, e.g. [6, 24]): a build is an anchor of a
level when it is the first build in its UTC window of that many hours; the top level is the daily
anchor (full files). Each build gets patches from the previous build and from the last anchor of
the lowest level; an anchor of level L also from the last anchor of level L + 1 (bases_for); a
daily anchor also from the epoch's start when patches.epoch_edge is on.

This module is imported by builder_state.py and hourly.py (no CLI of its own).
"""

import datetime as dt
import heapq
import json
import os

KINDS = ("hxb", "route", "areas", "search")
SCHEMA = 1


def build_id(timestamp):
    """`2026-12-11T14:00:36Z` -> `20261211T1400Z` (the build's data time, minute resolution)."""
    d = "".join(c for c in timestamp if c.isdigit())
    if len(d) < 12:
        raise ValueError(f"bad timestamp {timestamp!r}")
    return f"{d[:8]}T{d[8:12]}Z"


def build_time(bid):
    return dt.datetime.strptime(bid, "%Y%m%dT%H%MZ").replace(tzinfo=dt.timezone.utc)


def day_of(bid):
    return bid[:8]


def window(bid, hours):
    """Index of the UTC window of `hours` hours holding the build (since the Unix epoch)."""
    return int(build_time(bid).timestamp()) // (hours * 3600)


def graph_dir(rid, epoch):
    return f"graph/{rid}/{epoch}"


def day_path(root, rid, epoch, day):
    return os.path.join(root, graph_dir(rid, epoch), f"{day}.json")


def load_days(root, rid, epoch, days):
    """[build nodes] of the given days, oldest first (missing files are skipped)."""
    out = []
    for d in sorted(days):
        p = day_path(root, rid, epoch, d)
        if os.path.isfile(p):
            with open(p) as f:
                out.extend(json.load(f).get("builds") or [])
    out.sort(key=lambda b: b["build"])
    return out


def add_build(root, rid, epoch, node):
    """Adds (or replaces) a build node in its day file. Returns the file's repo path."""
    day = day_of(node["build"])
    p = day_path(root, rid, epoch, day)
    doc = {"schema": SCHEMA, "region": rid, "epoch": epoch, "day": day, "builds": []}
    if os.path.isfile(p):
        with open(p) as f:
            doc = json.load(f)
    doc["builds"] = sorted([b for b in doc.get("builds") or [] if b["build"] != node["build"]] + [node], key=lambda b: b["build"])
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w") as f:
        json.dump(doc, f, indent=1, sort_keys=True)
        f.write("\n")
    return os.path.relpath(p, root)


def level_of(bid, prev_bid, levels):
    """The highest level (1-based index into `levels`) whose window `bid` is the first build of
    (0: an hourly build). No previous build: the top level (a fresh start is an anchor)."""
    if prev_bid is None:
        return len(levels)
    lv = 0
    for i, h in enumerate(levels):
        if window(bid, h) != window(prev_bid, h):
            lv = i + 1
    return lv


def bases_for(builds, levels, level, epoch_edge):
    """The builds a new build of `level` gets patches from (scheme "S2", docs/patchable-hxb.md
    "Hourly builds"): the previous one; the last anchor of the lowest level (a 6-hour anchor, or a
    daily one, which is one too); and for an anchor of level L also the last anchor of level L + 1
    (the top level: the previous top-level anchor), so a 6-hour anchor gets a patch from the last
    daily anchor and a daily anchor from the previous daily anchor. With `epoch_edge`, a daily
    anchor also from the epoch's first build. `builds`: the epoch's nodes so far, oldest first
    (each with `level`)."""
    if not builds:
        return []
    top = len(levels)

    def last(lv):
        return next((b["build"] for b in reversed(builds) if b.get("level", 0) >= lv), None)
    out = [builds[-1]["build"]]
    want = [last(1)]
    if level >= 1:
        want.append(last(min(level + 1, top)))
    if level == top and epoch_edge:
        want.append(builds[0]["build"])
    for w in want:
        if w and w not in out:
            out.append(w)
    return out


def best_path(builds, kind, start_builds, target):
    """Cheapest (bytes, hops) way to `target`'s `kind` file: from a build in `start_builds`
    (installed, cost 0) or a full build (its file size), then patches. Returns (start build,
    full: bool, [(build, patch entry)]) or None."""
    by = {b["build"]: b for b in builds}
    if target not in by:
        return None
    sha = {b["build"]: b["files"][kind]["sha256"] for b in builds if kind in b.get("files", {})}
    node_of = {}
    for b, s in sha.items():
        node_of.setdefault(s, []).append(b)
    # Edges by base sha.
    edges = {}
    for b in builds:
        for p in (b.get("patches") or {}).get(kind) or []:
            base = p.get("base_sha256") or sha.get(p.get("from"))
            if base:
                edges.setdefault(base, []).append((b["build"], p))
    pq, best = [], {}
    for s in start_builds:
        if s in sha:
            heapq.heappush(pq, (0, 0, sha[s], (s, False, [])))
    for b in builds:
        if b.get("full") and kind in b.get("files", {}):
            heapq.heappush(pq, (b["files"][kind]["size"], 0, sha[b["build"]], (b["build"], True, [])))
    goal = sha[target]
    while pq:
        c, h, node, (start, full, steps) = heapq.heappop(pq)
        if node in best:
            continue
        best[node] = (c, h)
        if node == goal:
            return start, full, steps
        for tb, p in edges.get(node, []):
            t = sha[tb]
            if t not in best:
                heapq.heappush(pq, (c + p["size"], h + 1, t, (start, full, steps + [(tb, p)])))
    return None


def patch_asset(rid, bid, name):
    """The published name of a build's patch: unique within a day's patches release
    (`<id>.<build>.<rest of the builder's name>`)."""
    rest = name[len(rid) + 1:] if name.startswith(rid + ".") else name
    return f"{rid}.{bid}.{rest}"


def now_utc():
    return dt.datetime.now(dt.timezone.utc)
