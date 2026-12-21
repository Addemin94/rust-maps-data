#!/usr/bin/env python3
"""Publishing hourly builds (patches.hourly; rust-maps docs/patchable-hxb.md "Hourly builds").

  hourly.py upload --region ID --dir OUT [--repo R] [--dry-run]
      An hourly build (OUT/<id>.manifest.json with `publish: "patches"`): uploads its patches to
      the day's release `patches-YYYY-MM-DD` (UTC day of the build; created as a published
      prerelease when missing; `-2`, `-3`, ... when one would pass MAX_ASSETS assets), named
      `<id>.<build>.<rest>` (scripts/patch_graph.py patch_asset), each retried and checked
      against its size and sha256. Writes OUT/<id>.node.json (the build's graph node) and
      deletes the local data files (not published).

  hourly.py publish --region ID --node OUT/<id>.node.json [--repo R] [--dry-run]
      Adds the node to the region's graph day file (graph/<id>/<epoch>/<day>.json) and sets
      latest.json's regions.<id>.head to it, through the contents API (graph first, so a client
      reading the new head finds it; each re-read and retried on a conflict). The legacy fields
      of the region entry (the daily anchor) are left alone.

update_latest.py uses node_from_manifest / head_of / put_graph for daily anchors (full: true).

Uses `gh` (GH_TOKEN with contents: write).
"""

import argparse
import base64
import datetime as dt
import json
import os
import shutil
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import publish  # noqa: E402
import patch_graph  # noqa: E402

MAX_ASSETS = 900  # GitHub allows 1000 assets per release
RETRY_SLEEP = [10, 30, 60]


def node_from_manifest(m, tag, full, asset_name=lambda n: n):
    """The graph node of a build from its manifest (build_region.py)."""
    files, patches = {}, {}
    for fe in m["files"]:
        files[fe["kind"]] = {"name": fe["name"], "size": fe["size"], "sha256": fe["sha256"]} | ({"parts": fe["parts"]} if fe.get("parts") else {}) \
            | ({"logical_sha256": fe["logical_sha256"]} if fe.get("logical_sha256") else {})
        ps = [{"from": p.get("from"), "name": asset_name(p["name"]), "size": p["size"], "sha256": p["sha256"], "base_sha256": p["base_sha256"]}
              for p in fe.get("patches") or []]
        if ps:
            patches[fe["kind"]] = ps
    return {
        "region": m["region"], "build": m["build"], "release": tag, "full": full, "level": m.get("level") or 0,
        "timestamp": m.get("timestamp"), "sequenceNumber": m.get("sequenceNumber"), "built": m.get("built"),
        "stream": m.get("stream"), "epoch": m.get("hxb_epoch"), "epoch_started": m.get("hxb_epoch_started"),
        "files": files, "patches": patches,
        # A full build's files are in its bundle (newer builds; scripts/split.py).
        **({"bundle": {k: m["bundle"][k] for k in ("name", "size", "sha256", "parts", "members") if k in m["bundle"]}}
           if full and m.get("bundle") else {}),
    }


def head_of(node, old_head):
    """latest.json `head` for a node: its files with their patches inline, and the graph's days."""
    epoch = node["epoch"]
    days = list((old_head or {}).get("graph", {}).get("days") or []) if (old_head or {}).get("epoch") == epoch else []
    d = patch_graph.day_of(node["build"])
    if d not in days:
        days.append(d)
    files = {}
    for k, fe in node["files"].items():
        files[k] = dict(fe) | {"patches": [{x: p[x] for x in ("name", "size", "sha256", "base_sha256")} for p in node["patches"].get(k) or []]}
    return {
        "build": node["build"], "release": node["release"], "full": node["full"], "level": node["level"],
        "timestamp": node["timestamp"], "sequenceNumber": node["sequenceNumber"], "built": node["built"],
        "stream": node.get("stream"), "epoch": epoch, "epoch_started": node.get("epoch_started"),
        "files": files, "graph": {"path": patch_graph.graph_dir(node["region"], epoch), "days": sorted(days)},
        **({"bundle": node["bundle"]} if node.get("bundle") else {}),
    }


def contents_get(repo, path, branch="main"):
    """(text, blob sha) of a file in the repo, or (None, None)."""
    j = publish.api_get(f"repos/{repo}/contents/{path}?ref={branch}")
    if j is None:
        return None, None
    return base64.b64decode(j["content"]).decode(), j["sha"]


def contents_put(repo, path, text, sha, message, branch="main"):
    body = {"message": message, "content": base64.b64encode(text.encode()).decode(), "branch": branch}
    if sha:
        body["sha"] = sha
    p = publish.gh(["api", "-X", "PUT", f"repos/{repo}/contents/{path}", "--input", "-"], input_=json.dumps(body), check=False)
    return p


def same_content(new, old):
    """True when writing `new` over `old` changes nothing but the top-level "updated" time (JSON):
    a retry after a write GitHub carried out but answered with an error (a 5xx) must not commit
    again only for a new "updated"."""
    if new == old:
        return True
    if old is None or new is None:
        return False
    try:
        a, b = json.loads(new), json.loads(old)
    except ValueError:
        return False
    if not (isinstance(a, dict) and isinstance(b, dict)):
        return False
    a.pop("updated", None)
    b.pop("updated", None)
    return a == b


def put_with_retry(repo, path, update, message, dry_run=False):
    """Reads `path`, applies `update(old_text_or_None) -> new_text`, writes it; retried on conflicts."""
    for attempt in range(1, 6):
        old, sha = contents_get(repo, path)
        new = update(old)
        if dry_run:
            print(f"[dry-run] would write {path} ({len(new)} bytes)")
            return new
        if same_content(new, old):
            if attempt > 1:
                print(f"{path}: the failed write had been done (only its reply failed)")
            return new
        p = contents_put(repo, path, new, sha, message)
        if p.returncode == 0:
            print(f"wrote {path} (commit {json.loads(p.stdout)['commit']['sha'][:12]})")
            return new
        conflict = any(c in p.stderr for c in ("HTTP 409", "HTTP 422"))
        print(f"attempt {attempt}: PUT {path} failed ({p.stderr.strip()[-300:]})", file=sys.stderr)
        if not conflict and attempt >= 3:
            break
        time.sleep(3 * attempt)
    sys.exit(f"could not write {path}")


def put_graph(repo, rid, node, dry_run=False):
    """Adds `node` to its day file in the repo."""
    path = f"{patch_graph.graph_dir(rid, node['epoch'])}/{patch_graph.day_of(node['build'])}.json"

    def upd(old):
        doc = json.loads(old) if old else {"schema": patch_graph.SCHEMA, "region": rid, "epoch": node["epoch"],
                                           "day": patch_graph.day_of(node["build"]), "builds": []}
        doc["builds"] = sorted([b for b in doc["builds"] if b["build"] != node["build"]] + [node], key=lambda b: b["build"])
        return json.dumps(doc, indent=1, sort_keys=True) + "\n"
    put_with_retry(repo, path, upd, f"graph: {rid} {node['build']}", dry_run)
    return path


def mark_thin(repo, rid, epoch, build):
    """A thinned anchor (its full files deleted, publish.py prune): `full: false` in its node."""
    path = f"{patch_graph.graph_dir(rid, epoch)}/{patch_graph.day_of(build)}.json"

    def upd(old):
        if not old:
            return old
        doc = json.loads(old)
        for b in doc["builds"]:
            if b["build"] == build:
                b["full"] = False
        return json.dumps(doc, indent=1, sort_keys=True) + "\n"
    if contents_get(repo, path)[0] is not None:
        put_with_retry(repo, path, upd, f"graph: {rid} {build} full files pruned")


def set_head(latest, rid, node):
    """latest.json with regions.<rid>.head = the node (the rest of the entry kept)."""
    j = dict(latest)
    regions = dict(j.get("regions") or {})
    e = dict(regions.get(rid) or {})
    node = dict(node) | {"region": rid}
    e["head"] = head_of(node, e.get("head"))
    regions[rid] = e
    j["regions"] = dict(sorted(regions.items()))
    j["updated"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return j


def release_for(repo, day, need, dry_run):
    """The day's patches release with room for `need` more assets (created when missing)."""
    for n in range(1, 50):
        tag = f"patches-{day[:4]}-{day[4:6]}-{day[6:8]}" + ("" if n == 1 else f"-{n}")
        rel = publish.api_get(f"repos/{repo}/releases/tags/{tag}")
        if rel and rel.get("id"):
            # The release object holds its assets (no listing: one request per 100 assets).
            have = rel["assets"] if rel.get("assets") is not None else publish.list_assets(repo, rel["id"])
            if len(have) + need <= MAX_ASSETS:
                return tag, rel
            continue
        if dry_run:
            return tag, None
        made = publish.api_write("POST", f"repos/{repo}/releases", {
            "tag_name": tag, "name": f"Hourly patches {day[:4]}-{day[4:6]}-{day[6:8]}" + ("" if n == 1 else f" ({n})"), "prerelease": True,
            "body": "Patches of the hourly builds of this UTC day (rust-maps update applies them; latest.json `head` and graph/ "
                    "describe the patch graph). Map data © OpenStreetMap contributors, ODbL 1.0."}, check=False)
        rel = made if made and made.get("id") else publish.api_get(f"repos/{repo}/releases/tags/{tag}")
        if rel and rel.get("id"):
            return tag, rel
    sys.exit(f"no patches release for {day}")


def cmd_upload(a):
    with open(os.path.join(a.dir, f"{a.region}.manifest.json")) as f:
        m = json.load(f)
    if m.get("publish") != "patches":
        sys.exit(f"{a.region}: not an hourly build (manifest publish={m.get('publish')!r})")
    rid, bid = a.region, m["build"]
    plan = [(p["name"], patch_graph.patch_asset(rid, bid, p["name"]), p["size"], p["sha256"]) for fe in m["files"] for p in fe.get("patches") or []]
    if not plan:
        sys.exit(f"{rid} {bid}: no patches (a new epoch needs a daily anchor)")
    tag, rel = release_for(a.repo, patch_graph.day_of(bid), len(plan), a.dry_run)
    print(f"{'[dry-run] would upload' if a.dry_run else 'uploading'} {len(plan)} patches of {rid} {bid} "
          f"({publish.human_mb(sum(x[2] for x in plan))}) to {tag}")
    for name, asset, size, digest in plan:
        src, dst = os.path.join(a.dir, name), os.path.join(a.dir, asset)
        if os.path.getsize(src) != size or publish.sha256_file(src) != digest:
            sys.exit(f"{name}: size / sha256 differ from the manifest")
        shutil.copyfile(src, dst)
        print(f"  {asset:60} {size:>10} bytes")
    if not a.dry_run:
        # One upload request per patch (by release id: no tag lookup, no listing afterwards; the
        # uploaded asset object is checked). Only the ones that did not arrive intact are retried
        # (the GITHUB_TOKEN's hourly request budget is shared by every region job of a run).
        have = rel["assets"] if rel.get("assets") is not None else publish.list_assets(a.repo, rel["id"])
        todo = list(plan)
        for attempt in range(1, len(RETRY_SLEEP) + 2):
            bad = []
            for x in todo:
                name, asset, size, digest = x
                try:
                    got = publish.upload_asset(a.repo, rel, os.path.join(a.dir, asset), name=asset, have=have)
                    why = publish.asset_ok(got, size, digest)
                    if got is not None:
                        have[:] = [h for h in have if h["name"] != asset] + [got]
                except publish.TransientError:
                    raise
                except Exception as e:
                    why = str(e)
                if why is not None:
                    bad.append((x, why))
            if not bad:
                break
            why = "; ".join(f"{x[1]}: {w}" for x, w in bad)
            if attempt > len(RETRY_SLEEP):
                sys.exit(f"upload failed: {why}")
            print(f"  attempt {attempt} failed ({why}); retrying", flush=True)
            time.sleep(RETRY_SLEEP[attempt - 1])
            todo = [x for x, _ in bad]
    node = node_from_manifest(m, tag, False, lambda n: patch_graph.patch_asset(rid, bid, n))
    with open(os.path.join(a.dir, f"{rid}.node.json"), "w") as f:
        json.dump(node, f, indent=1)
        f.write("\n")
    for fe in m["files"]:
        p = os.path.join(a.dir, fe["name"])
        if os.path.exists(p):
            os.remove(p)
    publish.step_summary(f"### {rid}: hourly build {bid} -> `{tag}`\n\n| patch | bytes |\n|---|---|\n"
                         + "".join(f"| {x[1]} | {x[2]} |\n" for x in plan) + "\n")


def publish_node(repo, rid, node, dry_run=False):
    path = put_graph(repo, rid, node, dry_run)

    def upd(old):
        cur = json.loads(old) if old else {"schema": 1, "regions": {}}
        return json.dumps(set_head(cur, rid, node), indent=2, ensure_ascii=False) + "\n"
    put_with_retry(repo, "latest.json", upd, f"latest.json: {rid} head {node['build']}", dry_run)
    return path


def cmd_publish(a):
    with open(a.node) as f:
        node = json.load(f)
    publish_node(a.repo, a.region, node, a.dry_run)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    u = sub.add_parser("upload")
    u.add_argument("--region", required=True)
    u.add_argument("--dir", required=True)
    p = sub.add_parser("publish")
    p.add_argument("--region", required=True)
    p.add_argument("--node", required=True)
    for x in (u, p):
        x.add_argument("--repo", default=os.environ.get("DATA_REPO", "Addemin94/rust-maps-data"))
        x.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    {"upload": cmd_upload, "publish": cmd_publish}[a.cmd](a)


if __name__ == "__main__":
    main()
