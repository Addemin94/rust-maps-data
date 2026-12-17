#!/usr/bin/env python3
"""Decide which regions need a rebuild and where to download them (the `check` job of build-maps.yml).

Source choice (per region; sources and their order come from pipeline/regions.json, see
scripts/sources.py): the source the published build came from is tried first (so the source does
not flip back and forth between runs), then the others in configured order. Each candidate is
probed by fetching its state.txt (a ~60-byte GET, 10 s timeout, 2 tries) - the probe *is* the
state read, so a reachable source costs one request. The first source that answers is chosen.
A source whose host is unreachable is not probed again for later regions in the same run.
--source NAME uses only that source.

A region is selected when
  (a) the chosen source has newer data than the published build: within the same source by
      replication sequenceNumber, across sources (sequence numbers are source-specific) by
      replication timestamp; or the region has never been published,
  (b) --pipeline-version (derived from the binaries' format versions by `binaries.py resolve`)
      differs from the published one, or
  (c) the region's tolerance in the config differs from the published one, or
  (d) --force is given (for all enabled regions, or only those named with --regions).

--mode pipeline (new binaries released, repository_dispatch) selects only (b): regions whose
pipeline_version changed. --regions limits the run to the named regions (disabled regions may
be named explicitly).

Hourly builds (pipeline/regions.json patches.hourly, a region source with `replication`): the
region's minute replication state.txt is read too. A region with newer minute data than its
published head (latest.json `head`; same stream: sequence, else timestamp) is built in `mode`
"anchor" when the new data's UTC day differs from the daily anchor's (the legacy entry) or for
any reason above (a full release), else "hourly" (patches only). The matrix entry then names the
`replication` URL and the `sequence` / `timestamp` to build up to, with that source first.

Only the sources' small state.txt files and latest.json are fetched. Writes `matrix` (JSON
for strategy.matrix; each entry names the chosen `source` and the ordered `sources` the build may
fall back to) and `any` (true/false) to $GITHUB_OUTPUT when set, and a summary table to
$GITHUB_STEP_SUMMARY. Exit code 0 even when nothing is selected; 1 when no source of any requested
region could be reached (then nothing is built and no draft is created).

Run locally:  python3 -I scripts/check_updates.py --pipeline-version PV [--latest FILE|URL] [--force true] [--regions a,b] [--source NAME]
"""

import argparse
import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.request

UA = "rust-maps-data-pipeline/1 (+https://github.com/Addemin94/rust-maps-data)"

# IPv4 first: runners may resolve IPv6 addresses they have no route to.
import socket  # noqa: E402

_getaddrinfo = socket.getaddrinfo
socket.getaddrinfo = lambda *a, **k: sorted(_getaddrinfo(*a, **k), key=lambda r: r[0] != socket.AF_INET)


def _load_sources():
    spec = importlib.util.spec_from_file_location("rm_sources", os.path.join(os.path.dirname(os.path.abspath(__file__)), "sources.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


sources = _load_sources()
parse_state = sources.parse_state


def fetch(url, timeout=30, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read()
        except Exception as e:  # network errors, HTTP errors
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"fetch {url}: {last}")


class HostDown(RuntimeError):
    """The source's host did not answer (connection refused / unreachable / timeout)."""


def probe(url, timeout=10, tries=2):
    """GET a source's state.txt (tiny). HTTPError (host answered, e.g. 404) is raised as is;
    connection failures become HostDown after `tries` attempts."""
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Cache-Control": "no-cache"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read(64 << 10)
        except urllib.error.HTTPError:
            raise
        except Exception as e:  # URLError, timeouts, resets
            last = e
            if i + 1 < tries:
                time.sleep(3)
    raise HostDown(f"{url}: {last}")


def choose_source(rsrcs, last_used, down, warnings, rid):
    """(source, state, notes): the first reachable source, the last-used one first. `down` (names of
    sources whose host is unreachable) is updated and shared across regions."""
    order = sorted(rsrcs, key=lambda s: s["name"] != last_used)  # stable: last-used first, then config order
    notes = []
    for s in order:
        if s["name"] in down:
            notes.append(f"{s['name']}: unreachable (earlier probe)")
            continue
        try:
            st = parse_state(probe(s["state"]).decode("utf-8", "replace"))
            return s, st, notes
        except HostDown as e:
            down.add(s["name"])
            notes.append(f"{s['name']}: unreachable")
            warnings.append(f"{rid}: source {s['name']} unreachable ({e})")
        except Exception as e:  # HTTP error, bad state.txt: the host is up, this region's file is not
            notes.append(f"{s['name']}: state.txt unusable")
            warnings.append(f"{rid}: source {s['name']}: cannot read {s['state']} ({e})")
    return None, None, notes


def norm_url(u):
    if not u:
        return None
    u = u.split("://", 1)[-1].replace("/./", "/").rstrip("/")
    return u[: -len("-updates")] + "/updates" if u.endswith("-updates") else u  # Geofabrik redirects


def day(ts):
    t = sources.parse_ts(ts)
    return t.strftime("%Y%m%d") if t else None


STATE_CACHE = {}
OSM_STATE = {}


def osm_state(cfg, rid):
    """The region's saved OSM state (builder-state `<id>.osm.pbf.json`: sequence, timestamp,
    base_url), or None. One API request per run (the state release); the files from their public
    download URLs."""
    if "assets" not in OSM_STATE:
        OSM_STATE["assets"] = {}
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import publish
            OSM_STATE["publish"] = publish
            tag = ((cfg.get("patches") or {}).get("state_release")) or "builder-state"
            OSM_STATE["tag"] = tag
            rel = publish.api_get(f"repos/{cfg['data_repo']}/releases/tags/{tag}")
            if rel and rel.get("id"):
                # The release object holds its assets: one request, no listing.
                have = rel["assets"] if rel.get("assets") is not None else publish.list_assets(cfg["data_repo"], rel["id"])
                OSM_STATE["assets"] = {x["name"]: x for x in have}
        except Exception as e:  # no state known: the extract's time is used
            pub = OSM_STATE.get("publish")
            if pub is not None and isinstance(e, pub.TransientError):
                raise  # a rate limit / outage: fail the check job (the next run retries)
            print(f"::warning::builder state unreadable ({e})")
    a = OSM_STATE["assets"].get(f"{rid}.osm.pbf.json")
    if not a:
        return None
    try:
        # The public download URL: no API request per region.
        return json.loads(OSM_STATE["publish"].download_release_asset(cfg["data_repo"], OSM_STATE["tag"], a["name"]))
    except Exception as e:
        pub = OSM_STATE.get("publish")
        if pub is not None and isinstance(e, pub.TransientError):
            raise  # a rate limit / outage: fail the check job (the next run retries)
        return None


def seq_at(st, ts, hours=1):
    """The replication sequence just before time `ts` on an hourly stream whose newest state is
    `st` (one hour of margin: the version rule makes overlaps harmless)."""
    t_new, t = sources.parse_ts(st["timestamp"]), sources.parse_ts(ts)
    if t is None or t_new is None:
        return None
    return st["sequenceNumber"] - int(max(0, (t_new - t).total_seconds()) // (3600 * hours)) - 1


def hourly_check(cfg, r, pub, rsrcs, args, pv, force, down, warnings, rows, include):
    """Hourly builds: decides anchor / hourly / nothing for a region whose source has minute
    replication. Returns False when the region is not built hourly (the daily logic applies)."""
    pc = cfg.get("patches") or {}
    if not pc.get("hourly") or not pc.get("enabled", True):
        return False
    only = "" if args.source in ("", "auto") else args.source
    if pc.get("replication"):
        # One stream for every region (the planet's hourly diffs, clipped per region).
        rep = {"name": "planet", "replication": pc["replication"].rstrip("/")}
    else:
        rep = next((s for s in rsrcs if s.get("replication") and (not only or s["name"] == only)), None)
    if rep is None:
        return False
    rid = r["id"]
    head = (pub or {}).get("head") or {}
    if r.get("osmfr_parent") and pc.get("replication") and osm_state(cfg, rid) is None:
        # Its base is cut from the parent extract by the bases workflow; nothing to build before.
        rows.append((rid, "-", "-", "-", f"waiting for its base (bases.yml: the {r['osmfr_parent']} extract clipped)"))
        return True
    try:
        key = (rep["replication"], args.at_sequence)
        if key not in STATE_CACHE:
            if args.at_sequence is not None:
                n = f"{args.at_sequence:09d}"
                STATE_CACHE[key] = parse_state(probe(f"{rep['replication']}/{n[:3]}/{n[3:6]}/{n[6:]}.state.txt").decode("utf-8", "replace"))
            else:
                STATE_CACHE[key] = parse_state(probe(rep["replication"] + "/state.txt").decode("utf-8", "replace"))
        st = STATE_CACHE[key]
    except Exception as e:  # no replication data: the daily logic (a fresh extract) applies
        warnings.append(f"{rid}: replication {rep['replication']} unreachable ({e}); daily build logic")
        return False
    reasons = []
    if not pub or pub.get("sequenceNumber") is None:
        reasons.append("not published yet")
    if pub and pub.get("pipeline_version") != pv:
        reasons.append(f"pipeline_version {pub.get('pipeline_version')!r} -> {pv!r}")
    if pub and pub.get("tolerance_m") is not None and float(pub["tolerance_m"]) != float(r["tolerance"]):
        reasons.append(f"tolerance {pub['tolerance_m']} -> {r['tolerance']} m")
    if force:
        reasons.append("forced")
    mode = None
    if args.mode == "pipeline":
        reasons = [x for x in reasons if x.startswith("pipeline_version")]
        mode = "anchor" if reasons else None
    elif reasons:
        mode = "anchor"
    else:
        cur_seq, cur_ts = (head.get("sequenceNumber"), head.get("timestamp")) if head else (None, (pub or {}).get("timestamp"))
        if head and cur_seq is not None and norm_url(head.get("stream")) == norm_url(rep["replication"]):
            newer = st["sequenceNumber"] > int(cur_seq)
        else:  # another stream (a daily build from an extract): by time
            t_new, t_cur = sources.parse_ts(st["timestamp"]), sources.parse_ts(cur_ts)
            newer = t_new is not None and (t_cur is None or t_new > t_cur)
        if newer:
            anchor_day = day((pub or {}).get("timestamp"))
            if day(st["timestamp"]) != anchor_day:
                reasons.append(f"new day ({anchor_day} -> {day(st['timestamp'])}): daily anchor")
                mode = "anchor"
            else:
                reasons.append(f"new minute data ({cur_seq if head else cur_ts} -> {st['sequenceNumber']})")
                mode = "hourly"
    # The first diff this region needs (for the run's shared diffs download).
    start = None
    info = osm_state(cfg, rid) if mode and pc.get("replication") else None
    if mode and info and info.get("timestamp"):
        # The saved OSM state: the diffs after it (the same stream: by sequence, else by time).
        if norm_url(info.get("base_url")) == norm_url(rep["replication"]) and info.get("sequence") is not None:
            start = int(info["sequence"]) + 1
        else:
            start = seq_at(st, info["timestamp"])
    elif mode:
        if head and pc.get("replication") and pub.get("timestamp"):
            # The OSM state is the daily anchor's PBF (the legacy entry): every build of the day
            # applies the diffs since its data time again.
            start = seq_at(st, pub["timestamp"])
        elif head and head.get("sequenceNumber") is not None and norm_url(head.get("stream")) == norm_url(rep["replication"]):
            start = int(head["sequenceNumber"]) + 1
        else:
            base_ts = (head or {}).get("timestamp") or (pub or {}).get("timestamp")
            if not base_ts or not pub:
                # Not published yet: from its first source's extract (the build downloads it).
                try:
                    base_ts = parse_state(probe(rsrcs[0]["state"]).decode("utf-8", "replace"))["timestamp"]
                except Exception as e:
                    warnings.append(f"{rid}: extract state of {rsrcs[0]['name']} unreadable ({e})")
                    base_ts = None
            start = seq_at(st, base_ts) if base_ts else None
    cell = f"{rep['name']} diffs {st['sequenceNumber']} ({st['timestamp']})"
    pub_cell = f"head {head.get('build')} seq {head.get('sequenceNumber')}" if head else (f"{sources.published_source(pub)} {pub.get('sequenceNumber')}" if pub else "-")
    rows.append((rid, rep["name"], cell, pub_cell, ("; ".join(reasons) + f" [{mode}]") if mode else "up to date"))
    if mode:
        # The extract sources in order (the diffs stream is not one of them with planet diffs).
        order = [x["name"] for x in rsrcs if x["name"] not in down] if pc.get("replication") else \
            [rep["name"]] + [x["name"] for x in rsrcs if x["name"] != rep["name"] and x["name"] not in down]
        include.append({
            "id": rid, "tolerance": r["tolerance"], "source": order[0] if order else rep["name"], "sources": order,
            "sequence": st["sequenceNumber"], "timestamp": st["timestamp"], "reason": "; ".join(reasons),
            "mode": mode, "replication": rep["replication"], "diffs_from": start,
            "api_pending": pending_want(info, mode, r),
            "pbf_size": pbf_size(info, pub),
        })
    return True


def pbf_size(info, pub):
    """The region's PBF size in bytes, for the build job's disk decision and the job order: its
    saved OSM state, else the published build's source extract; None when unknown."""
    for v in ((info or {}).get("size"), ((pub or {}).get("source") or {}).get("size")):
        if isinstance(v, int) and v > 0:
            return v
    return None


PENDING_BATCH = 600      # node ids per /nodes request (src/osc_clip.rs API_BATCH)
PENDING_MAX = 60         # requests per region and anchor for its pending edge nodes


def pending_want(info, mode, r):
    """API requests a region's anchor would like for the nodes still missing at its edge: its
    pending list (saved with the OSM state), else the most (a fresh extract, or a state saved
    before pending lists: an edge scan). Hourly builds ask for none."""
    if mode != "anchor":
        return 0
    if info and "pending_nodes" in info:
        return min(PENDING_MAX, -(-len(info["pending_nodes"]) // PENDING_BATCH))
    if r.get("osmfr_parent") and info is not None:
        return 0  # cut with complete ways (bases.yml)
    return PENDING_MAX


def api_budgets(cfg, include):
    """The run's OSM API budget: a small fixed share per region for completing the diffs' ways
    (`api_budget`), the rest of `patches.api_budget_per_run` for pending edge nodes, given to the
    anchors by need (`api_pending` per matrix item, scaled down when the rest does not cover it)."""
    pc = cfg.get("patches") or {}
    n = max(1, len(include))
    total = int(pc.get("api_budget_per_run", 300))
    per = int(pc.get("api_budget_per_region") or max(2, min(20, total // n)))
    rest = max(0, total - per * n)
    want = sum(i.get("api_pending", 0) for i in include)
    if want > rest:
        for i in include:
            i["api_pending"] = i.get("api_pending", 0) * rest // want
    return per


def load_latest(src):
    if src.startswith(("http://", "https://")):
        sep = "&" if "?" in src else "?"
        data = fetch(f"{src}{sep}nocache={int(time.time())}")
    else:
        with open(src, "rb") as f:
            data = f.read()
    j = json.loads(data)
    if not isinstance(j.get("regions"), dict):
        raise ValueError("latest.json: missing 'regions' object")
    return j


def truthy(s):
    return str(s).strip().lower() in ("1", "true", "yes", "on")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="pipeline/regions.json")
    ap.add_argument("--latest", help="latest.json file or URL (default: raw URL of the data repo)")
    ap.add_argument("--force", default="false", help="true/false (rebuild regardless of state)")
    ap.add_argument("--regions", default="", help="comma list limiting the run to these regions")
    ap.add_argument("--pipeline-version", required=True, help="from `binaries.py resolve`")
    ap.add_argument("--mode", choices=("all", "pipeline"), default="all",
                    help="pipeline: only regions whose pipeline_version changed (new binaries)")
    ap.add_argument("--binaries", default="", help="binary release tag (shown in the summary)")
    ap.add_argument("--source", default="", help="use only this source (empty or 'auto': choose automatically)")
    ap.add_argument("--at-sequence", type=int, default=None,
                    help="local dry runs: pretend the minute replication is at this sequence (its own state file is read)")
    args = ap.parse_args()

    with open(args.config) as f:
        cfg = json.load(f)
    pv = args.pipeline_version
    latest_src = args.latest or f"https://raw.githubusercontent.com/{cfg['data_repo']}/main/latest.json"
    force = truthy(args.force)
    only_source = "" if args.source in ("", "auto") else args.source
    known_sources = sources.config_sources(cfg)
    if only_source and only_source not in known_sources:
        sys.exit(f"unknown source {only_source!r} (known: {', '.join(known_sources)})")
    wanted = [r.strip() for r in args.regions.split(",") if r.strip()]
    by_id = {r["id"]: r for r in cfg["regions"]}
    unknown = [w for w in wanted if w not in by_id]
    if unknown:
        sys.exit(f"unknown region(s): {', '.join(unknown)} (known: {', '.join(by_id)})")
    regions = [by_id[w] for w in wanted] if wanted else [r for r in cfg["regions"] if r.get("enabled")]

    STATE_CACHE.clear()
    OSM_STATE.clear()
    latest = load_latest(latest_src)
    published = latest["regions"]

    include, rows, warnings, unreachable = [], [], [], []
    down = set()  # sources whose host did not answer: not probed again in this run
    for r in regions:
        rid = r["id"]
        pub = published.get(rid) or {}
        pub_src = sources.published_source(pub) if pub else None
        pub_seq, pub_ts = pub.get("sequenceNumber"), pub.get("timestamp")
        pub_cell = f"{pub_src} {pub_seq} ({pub_ts})" if pub else "-"
        rsrcs = sources.region_sources(cfg, r)
        if only_source:
            rsrcs = [s for s in rsrcs if s["name"] == only_source]
            if not rsrcs:
                warnings.append(f"{rid}: source {only_source} is not one of its sources; skipped")
                rows.append((rid, "-", "-", pub_cell, f"skipped: no source {only_source}"))
                continue
        hourly = hourly_check(cfg, r, pub, rsrcs, args, pv, force, down, warnings, rows, include)
        if hourly:
            continue
        src, st, notes = choose_source(rsrcs, pub_src, down, warnings, rid)
        if src is None:
            unreachable.append(rid)
            rows.append((rid, "none", "-", pub_cell, "skipped: no source reachable (" + "; ".join(notes) + ")"))
            continue
        reasons = []
        if not pub or pub_seq is None:
            reasons.append("not published yet")
        elif src["name"] == pub_src:
            if st["sequenceNumber"] > int(pub_seq):
                reasons.append(f"new data ({pub_seq} -> {st['sequenceNumber']})")
        else:  # sequence numbers are per source: compare replication timestamps
            new_t, old_t = sources.parse_ts(st["timestamp"]), sources.parse_ts(pub_ts)
            if new_t is None:
                warnings.append(f"{rid}: {src['name']} state.txt has no usable timestamp; cannot compare with {pub_src}")
            elif old_t is None or new_t > old_t:
                reasons.append(f"new data ({pub_src} {pub_ts} -> {src['name']} {st['timestamp']})")
        if pub and pub.get("pipeline_version") != pv:
            reasons.append(f"pipeline_version {pub.get('pipeline_version')!r} -> {pv!r}")
        if pub and pub.get("tolerance_m") is not None and float(pub["tolerance_m"]) != float(r["tolerance"]):
            reasons.append(f"tolerance {pub['tolerance_m']} -> {r['tolerance']} m")
        if force:
            reasons.append("forced")
        if args.mode == "pipeline":
            reasons = [x for x in reasons if x.startswith("pipeline_version")]
        age = sources.parse_ts(st["timestamp"])
        if age is not None and (time.time() - age.timestamp()) > 8 * 86400:
            warnings.append(f"{rid}: {src['name']} data is from {st['timestamp']} (more than 8 days old)")
        src_note = src["name"] + (f" ({'; '.join(notes)})" if notes else "")
        rows.append((rid, src_note, f"{st['sequenceNumber']} ({st['timestamp']})", pub_cell, "; ".join(reasons) or "up to date"))
        if reasons:
            # The build tries the chosen source, then the region's other sources not found unreachable.
            fallback = [src["name"]] + [s["name"] for s in rsrcs if s["name"] != src["name"] and s["name"] not in down]
            include.append({
                "id": rid,
                "tolerance": r["tolerance"],
                "source": src["name"],
                "sources": fallback,
                "sequence": st["sequenceNumber"],
                "timestamp": st["timestamp"],
                "reason": "; ".join(reasons),
                "pbf_size": pbf_size(None, pub),
            })

    # The largest regions first: the matrix starts its jobs in this order (max-parallel), so the
    # longest job is not queued behind small ones (the run's wall time is about the largest job's).
    include.sort(key=lambda i: -(i.get("pbf_size") or 0))
    api_per_region = api_budgets(cfg, include)
    matrix = {"include": include}
    any_ = "true" if include else "false"
    for w in warnings:
        print(f"::warning::{w}")
    all_down = bool(regions) and len(unreachable) == len(regions)
    print(f"pipeline_version {pv} (binaries {args.binaries or '?'}, mode {args.mode}); latest.json from {latest_src}")
    for row in rows:
        print("  %-12s source %-28s %-34s published %-40s %s" % row)
    print(f"selected: {', '.join(i['id'] for i in include) or 'nothing'}")
    print(f"matrix={json.dumps(matrix)}")

    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"matrix={json.dumps(matrix, separators=(',', ':'))}\n")
            f.write(f"any={any_}\n")
            anchors = [i for i in include if i.get("mode", "anchor") != "hourly"]
            # The shared diffs download: from the oldest start any region needs to the cut-off
            # every region rolls to (one snapshot for all).
            starts = [i["diffs_from"] for i in include if i.get("diffs_from") is not None]
            tos = [i["sequence"] for i in include if i.get("replication")]
            if starts and tos:
                f.write(f"diffs_url={include[0]['replication']}\n")
                f.write(f"diffs_from={min(starts)}\n")
                f.write(f"diffs_to={max(tos)}\n")
            f.write(f"api_budget={api_per_region}\n")
            f.write(f"anchors={'true' if anchors else 'false'}\n")
            f.write(f"anchor_matrix={json.dumps({'include': anchors}, separators=(',', ':'))}\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"### Map data check (pipeline_version `{pv}`, binaries `{args.binaries or '?'}`, mode {args.mode})\n\n")
            f.write("| region | source | source seq (time) | published (source seq time) | decision |\n|---|---|---|---|---|\n")
            for row in rows:
                f.write("| %s | %s | %s | %s | %s |\n" % row)
            f.write(f"\n**Selected:** {', '.join(i['id'] for i in include) or 'nothing'}\n")
            if unreachable:
                f.write(f"\n**No source reachable for:** {', '.join(unreachable)}\n")
    if all_down:
        print(f"::error::no download source reachable for {', '.join(unreachable)}; nothing built")
        sys.exit(1)


if __name__ == "__main__":
    main()
