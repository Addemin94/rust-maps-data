#!/usr/bin/env python3
"""Merge the regions of a published release into the data repo's latest.json.

  update_latest.py --dir DIST --tag TAG [--repo OWNER/NAME] [--dry-run]

DIST is what `publish.py finalize` wrote: the <id>.manifest.json of every region it published.

Only the regions with a <id>.manifest.json in DIST are replaced; every other region in
latest.json is kept as it is. Written with the contents API (`gh api -X PUT`, passing the
blob sha read just before), re-read and re-merged on a conflict (up to 5 attempts).
With --dry-run, prints the merged file and the changed regions without writing.

latest.json (documented in pipeline/README.md, "latest.json schema"):
  {"schema": 1, "updated": "...", "attribution": "...",
   "regions": {"<id>": {"release", "timestamp", "sequenceNumber", "pipeline_version",
                        "tolerance_m", "code_sha", "built",
                        "formats": {"hxb", "route", "route_mode", "areas", "search", "overlay"},
                        "files": {"hxb" | "route" | "areas" | "search": {name, url, size, sha256}},
                                  (files.<kind>.patches: [{name, url, size, sha256, base_sha256[, epoch]}]; hxb: [] when none)
                        "manifest_url",
                        "binaries": {"tag", "version", "commit"},
                        "source": {"name", "url", "sha256", "size", "timestamp"},
                        "coverage": {name, url, size, sha256, bbox, source},
                        "cut": {set, hash, name, size, sha256}}},
   "borders": {"<set>": {release, name, url, size, sha256, cut_hash, regions: {<id>: <route sha256>},
                         report: {name, size, sha256}, unmatched}}}
  (binaries, source, coverage, cut, formats.overlay, borders: optional). Regions built hourly
  (manifest `mode`) also get `head` (scripts/hourly.py: the newest build, here the anchor itself,
  with the graph's days) and their graph day file (graph/<id>/<epoch>/<day>.json) is written first. borders comes from
  DIR/<set>.borders.entry.json (scripts/borders.py) and is merged by set. sequenceNumber is specific to source.name.
  coverage (the extract polygon, <id>.coverage.geojson) is not in `files`, which always holds
  exactly the four data kinds.
"""

import argparse
import base64
import datetime as dt
import glob
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import hourly  # noqa: E402  (graph nodes and heads of daily anchors)

PATH = "latest.json"


def gh(args, input_=None, check=True):
    p = subprocess.run(["gh", *args], input=input_, capture_output=True, text=True)
    if check and p.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])}: exit {p.returncode}: {p.stderr.strip()}")
    return p


def get_latest(repo, branch):
    """(parsed latest.json, blob sha) read through the contents API (not the cached raw URL)."""
    path = f"repos/{repo}/contents/{PATH}?ref={branch}"
    try:
        p = gh(["api", "-H", "Accept: application/vnd.github+json", path], check=False)
        if p.returncode == 0:
            j = json.loads(p.stdout)
            return json.loads(base64.b64decode(j["content"])), j["sha"]
        if "HTTP 404" in p.stderr:
            return {"schema": 1, "regions": {}}, None
        err = p.stderr.strip()
    except FileNotFoundError:
        err = "gh not installed"
    try:  # read-only fallback for dry runs without gh auth
        req = urllib.request.Request(f"https://api.github.com/{path}", headers={"User-Agent": "rust-maps-pipeline"})
        with urllib.request.urlopen(req, timeout=30) as r:
            j = json.loads(r.read())
        return json.loads(base64.b64decode(j["content"])), j["sha"]
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return {"schema": 1, "regions": {}}, None
        raise RuntimeError(f"read {PATH}: gh failed ({err}); public API HTTP {e.code}")


def anchor_nodes(d, tag):
    """Graph nodes of the daily anchors in DIST (manifests of hourly-built regions, `mode`)."""
    out = {}
    for p in sorted(glob.glob(os.path.join(d, "*.manifest.json"))):
        with open(p) as f:
            m = json.load(f)
        if m.get("mode") and m.get("build"):
            out[m["region"]] = hourly.node_from_manifest(m, tag, True)
    return out


def entries(d, repo, tag):
    out = {}
    for p in sorted(glob.glob(os.path.join(d, "*.manifest.json"))):
        with open(p) as f:
            m = json.load(f)
        dl = f"https://github.com/{repo}/releases/download/{tag}"
        out[m["region"]] = {
            "release": tag,
            "timestamp": m["timestamp"],
            "sequenceNumber": m["sequenceNumber"],
            "pipeline_version": m["pipeline_version"],
            "tolerance_m": m["tolerance_m"],
            "code_sha": m["code_sha"],
            "built": m["built"],
            "formats": m["formats"],
            "files": {fe["kind"]: file_entry(fe, dl, bool(m.get("bundle"))) for fe in m["files"]},
            "manifest_url": f"{dl}/{m['region']}.manifest.json",
        }
        if m.get("bundle"):  # the full files as one asset (newer builds; no raw full files then)
            out[m["region"]]["bundle"] = bundle_entry(m["bundle"], dl)
        b = m.get("binaries")
        if b:  # optional (added with the prebuilt-binaries pipeline)
            out[m["region"]]["binaries"] = {"tag": b.get("tag"), "version": b.get("version"), "commit": b.get("commit")}
        s = source_entry(m)
        if s:  # optional (added with the fallback download sources)
            out[m["region"]]["source"] = s
        c = m.get("coverage")
        if c:  # optional (added with the coverage polygons)
            out[m["region"]]["coverage"] = {"name": c["name"], "url": f"{dl}/{c['name']}", "size": c["size"], "sha256": c["sha256"],
                                            "bbox": c.get("bbox"), "source": c.get("source")}
        k = m.get("cut")
        if k:  # optional: a region of a cut set (cross-border routing)
            out[m["region"]]["cut"] = {"set": k["set"], "hash": k["hash"], "name": k["name"], "url": f"{dl}/{k['name']}",
                                       "size": k["size"], "sha256": k["sha256"]}
    return out


def bundle_entry(b, dl):
    """`bundle`: {name, url, size, sha256[, parts], members: [{name, size, sha256}]} (the full
    files in one `<region>.tar.zst`; scripts/split.py)."""
    e = {"name": b["name"], "url": f"{dl}/{b['name']}", "size": b["size"], "sha256": b["sha256"]}
    if b.get("parts"):
        e["parts"] = [{"name": p["name"], "url": f"{dl}/{p['name']}", "size": p["size"], "sha256": p["sha256"]} for p in b["parts"]]
        del e["url"]
    e["members"] = [{"name": x["name"], "size": x["size"], "sha256": x["sha256"]} for x in b["members"]]
    return e


def file_entry(fe, dl, bundled=False):
    """`files.<kind>`: {name, url, size, sha256, patches}. `patches`: from earlier releases
    (`rust-maps builder`): for hxb HXB v5 block patches (any earlier release of the same epoch),
    for route / search structured patches and for areas zstd deltas (exactly the base file;
    structured patches fall back to zstd deltas); each {name, url, size,
    sha256, base_sha256[, epoch]}. hxb always has the list ([] when none); the sidecars only
    when the build made patches."""
    e = {"name": fe["name"], "url": f"{dl}/{fe['name']}", "size": fe["size"], "sha256": fe["sha256"]}
    if fe.get("logical_sha256"):  # hxb, newer binaries: lets devices verify append-in-place updates
        e["logical_sha256"] = fe["logical_sha256"]
    if bundled:  # in the region's bundle: not an asset of its own
        del e["url"]
    if fe.get("parts"):  # over GitHub's asset limit: download the parts and concatenate them
        e["parts"] = [{"name": p["name"], "url": f"{dl}/{p['name']}", "size": p["size"], "sha256": p["sha256"]} for p in fe["parts"]]
        del e["url"]
    if fe["kind"] == "hxb" or fe.get("patches"):
        e["patches"] = [{"name": p["name"], "url": f"{dl}/{p['name']}", "size": p["size"], "sha256": p["sha256"],
                         "base_sha256": p["base_sha256"], **({"epoch": p["epoch"]} if p.get("epoch") else {})}
                        for p in fe.get("patches") or []]
    return e


def source_entry(m):
    """Where the region's PBF came from: {name, url, sha256, size, timestamp}, or None (local build).
    Manifests from before the source was recorded came from Geofabrik."""
    s = m.get("source") or {}
    if not isinstance(s, dict) or not s.get("url"):
        return None
    name = s.get("name") or ("geofabrik" if "geofabrik.de/" in s["url"] else None)
    if not name:
        return None
    return {"name": name, "url": s["url"], "sha256": s.get("sha256"), "size": s.get("size"), "timestamp": m.get("timestamp")}


def merge(cur, new, borders=None):
    j = dict(cur)
    j["schema"] = 1
    j["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    j["attribution"] = "© OpenStreetMap contributors, ODbL 1.0"
    regions = dict(cur.get("regions") or {})
    regions.update(new)
    j["regions"] = dict(sorted(regions.items()))
    if borders or cur.get("borders"):
        b = dict(cur.get("borders") or {})
        b.update(borders or {})
        j["borders"] = dict(sorted(b.items()))
    return j


def border_entries(d, repo):
    """The border graphs scripts/borders.py built for this release (<set>.borders.entry.json in DIR)."""
    out = {}
    for p in sorted(glob.glob(os.path.join(d, "*.borders.entry.json"))):
        with open(p) as f:
            e = json.load(f)
        e["url"] = f"https://github.com/{repo}/releases/download/{e['release']}/{e['name']}"
        out[os.path.basename(p)[: -len(".borders.entry.json")]] = e
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dir", required=True)
    ap.add_argument("--tag", required=True)
    ap.add_argument("--repo", default="Addemin94/rust-maps-data")
    ap.add_argument("--branch", default="main")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    new = entries(a.dir, a.repo, a.tag)
    if not new:
        sys.exit(f"no *.manifest.json in {a.dir}")
    # Hourly-built regions: the anchor is also the newest node of the patch graph and the head.
    nodes = anchor_nodes(a.dir, a.tag)
    for rid, node in nodes.items():
        hourly.put_graph(a.repo, rid, node, a.dry_run)
    for attempt in range(1, 6):
        cur, sha = get_latest(a.repo, a.branch)
        merged = merge(cur, new, border_entries(a.dir, a.repo))
        for rid, node in nodes.items():
            # The previous head's graph days carry over within the epoch.
            old_head = (cur.get("regions", {}).get(rid) or {}).get("head")
            merged["regions"][rid]["head"] = hourly.head_of(node, old_head)
        text = json.dumps(merged, indent=2, ensure_ascii=False) + "\n"
        if attempt > 1 and hourly.same_content(text, json.dumps(cur)):
            # A write GitHub carried out but answered with an error (a 5xx): nothing left to do.
            print("latest.json: the failed write had been done (only its reply failed)")
            return
        kept = sorted(set(cur.get("regions", {})) - set(new))
        print(f"latest.json (blob {sha}): updating {sorted(new)}, keeping {kept}")
        for rid, e in new.items():
            old = cur.get("regions", {}).get(rid, {})
            print(f"  {rid}: {old.get('release', '-')} seq {old.get('sequenceNumber', '-')} -> {e['release']} seq {e['sequenceNumber']} "
                  f"({e['timestamp']}, {(e.get('source') or {}).get('name', '?')})")
        if a.dry_run:
            print("[dry-run] would write:\n" + text, end="")
            return
        body = {
            "message": f"latest.json: {', '.join(sorted(new))} -> {a.tag}",
            "content": base64.b64encode(text.encode()).decode(),
            "branch": a.branch,
        }
        if sha:
            body["sha"] = sha
        p = gh(["api", "-X", "PUT", f"repos/{a.repo}/contents/{PATH}", "--input", "-"], input_=json.dumps(body), check=False)
        if p.returncode == 0:
            print(f"wrote latest.json (commit {json.loads(p.stdout)['commit']['sha'][:12]})")
            return
        conflict = any(c in p.stderr for c in ("HTTP 409", "HTTP 422"))
        print(f"attempt {attempt}: PUT failed ({p.stderr.strip()}){'; re-reading and retrying' if conflict else ''}", file=sys.stderr)
        if not conflict and attempt >= 3:
            break
        time.sleep(3 * attempt)
    sys.exit("could not update latest.json")


if __name__ == "__main__":
    main()
