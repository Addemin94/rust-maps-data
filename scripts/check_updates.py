#!/usr/bin/env python3
"""Decide which regions need a rebuild (the `check` job of .github/workflows/build-maps.yml).

A region is selected when
  (a) Geofabrik's replication sequenceNumber is newer than the one in the data repo's
      latest.json (or the region has never been published),
  (b) --pipeline-version (derived from the binaries' format versions by `binaries.py resolve`)
      differs from the published one, or
  (c) the region's tolerance in the config differs from the published one, or
  (d) --force is given (for all enabled regions, or only those named with --regions).

--mode pipeline (new binaries released, repository_dispatch) selects only (b): regions whose
pipeline_version changed. --regions limits the run to the named regions (disabled regions may
be named explicitly).

Only Geofabrik's small state.txt files and latest.json are fetched. Writes `matrix` (JSON
for strategy.matrix) and `any` (true/false) to $GITHUB_OUTPUT when set, and a summary table
to $GITHUB_STEP_SUMMARY. Exit code 0 even when nothing is selected.

Run locally:  python3 -I scripts/check_updates.py --pipeline-version PV [--latest FILE|URL] [--force true] [--regions a,b]
"""

import argparse
import json
import os
import sys
import time
import urllib.request

UA = "rust-maps-data-pipeline/1 (+https://github.com/Addemin94/rust-maps-data)"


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


def parse_state(text):
    """Osmosis state.txt: key=value lines, ':' escaped as '\\:'."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().replace("\\:", ":").replace("\\=", "=")
    if "sequenceNumber" not in out:
        raise ValueError("state.txt has no sequenceNumber")
    return {"sequenceNumber": int(out["sequenceNumber"]), "timestamp": out.get("timestamp", "")}


def state_url(base, path):
    return f"{base}/{path}-updates/state.txt"  # Geofabrik redirects to <path>/updates/state.txt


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
    args = ap.parse_args()

    with open(args.config) as f:
        cfg = json.load(f)
    pv = args.pipeline_version
    base = cfg.get("geofabrik_base", "https://download.geofabrik.de").rstrip("/")
    latest_src = args.latest or f"https://raw.githubusercontent.com/{cfg['data_repo']}/main/latest.json"
    force = truthy(args.force)
    wanted = [r.strip() for r in args.regions.split(",") if r.strip()]
    by_id = {r["id"]: r for r in cfg["regions"]}
    unknown = [w for w in wanted if w not in by_id]
    if unknown:
        sys.exit(f"unknown region(s): {', '.join(unknown)} (known: {', '.join(by_id)})")
    regions = [by_id[w] for w in wanted] if wanted else [r for r in cfg["regions"] if r.get("enabled")]

    latest = load_latest(latest_src)
    published = latest["regions"]

    include, rows, warnings = [], [], []
    for r in regions:
        rid = r["id"]
        pub = published.get(rid) or {}
        try:
            st = parse_state(fetch(state_url(base, r["geofabrik"])).decode("utf-8", "replace"))
        except Exception as e:
            warnings.append(f"{rid}: cannot read Geofabrik state ({e}); skipped")
            rows.append((rid, "?", pub.get("sequenceNumber", "-"), "skipped: state.txt unavailable"))
            continue
        reasons = []
        pub_seq = pub.get("sequenceNumber")
        if pub_seq is None:
            reasons.append("not published yet")
        elif st["sequenceNumber"] > int(pub_seq):
            reasons.append(f"new data ({pub_seq} -> {st['sequenceNumber']})")
        if pub and pub.get("pipeline_version") != pv:
            reasons.append(f"pipeline_version {pub.get('pipeline_version')!r} -> {pv!r}")
        if pub and pub.get("tolerance_m") is not None and float(pub["tolerance_m"]) != float(r["tolerance"]):
            reasons.append(f"tolerance {pub['tolerance_m']} -> {r['tolerance']} m")
        if force:
            reasons.append("forced")
        if args.mode == "pipeline":
            reasons = [x for x in reasons if x.startswith("pipeline_version")]
        rows.append((rid, st["sequenceNumber"], pub_seq if pub_seq is not None else "-", "; ".join(reasons) or "up to date"))
        if reasons:
            include.append({
                "id": rid,
                "geofabrik": r["geofabrik"],
                "tolerance": r["tolerance"],
                "sequence": st["sequenceNumber"],
                "timestamp": st["timestamp"],
                "reason": "; ".join(reasons),
            })

    matrix = {"include": include}
    any_ = "true" if include else "false"
    for w in warnings:
        print(f"::warning::{w}")
    print(f"pipeline_version {pv} (binaries {args.binaries or '?'}, mode {args.mode}); latest.json from {latest_src}")
    for row in rows:
        print("  %-14s geofabrik %-8s published %-8s %s" % row)
    print(f"selected: {', '.join(i['id'] for i in include) or 'nothing'}")
    print(f"matrix={json.dumps(matrix)}")

    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            f.write(f"matrix={json.dumps(matrix, separators=(',', ':'))}\n")
            f.write(f"any={any_}\n")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"### Map data check (pipeline_version `{pv}`, binaries `{args.binaries or '?'}`, mode {args.mode})\n\n")
            f.write("| region | Geofabrik seq | published seq | decision |\n|---|---|---|---|\n")
            for row in rows:
                f.write("| %s | %s | %s | %s |\n" % row)
            f.write(f"\n**Selected:** {', '.join(i['id'] for i in include) or 'nothing — no build this week'}\n")


if __name__ == "__main__":
    main()
