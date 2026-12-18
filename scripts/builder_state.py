#!/usr/bin/env python3
"""Builder state between runs, for patches (docs: rust-maps docs/patchable-hxb.md, "Pipeline").

GitHub runners keep nothing between runs. A region's next build needs:
  * the previous published release's files: its .hxb is the epoch source, its .route carries the
    overlay partition over and its .search is the index the new one continues (`rust-maps
    builder` takes the last two from next to the first --patch-from), and the hxb / route /
    areas / search of the recent releases are the bases patches are built from. They are public
    release assets: downloaded again.
  * its identity state (<id>.<tol>.idents, builder side, never published; ~50 % of the .hxb):
    kept as an asset of the release `builder-state` (not a data release: `check`, `prune` and
    latest.json ignore it), replaced after every build. Without it (first run, a failed save,
    a mismatch) the build still works; the hxb patch is ~36 % larger that once.

  builder_state.py fetch --region ID --pipeline-version PV --dest DIR [--config C] [--repo R]
      Picks the bases: the newest `patches.bases` published releases of the region that have
      the same pipeline_version and the same HXB epoch as the newest one, unless patches are
      off, there is no such release, or the epoch is older than `patches.epoch_max_days` (then
      the build starts a fresh epoch: a full download for every client, once). Downloads them
      to DIR/prev/<tag>/ and the matching idents to DIR/state/<id>.idents (with
      DIR/state/<id>.hxb = the newest base, the epoch source). Writes DIR/bases.json:
        {"epoch": hex16|null, "epoch_started": "...Z"|null, "bases": [{"tag", "hxb"}], "idents": bool,
         "why": "..."}
      Never fails the build for a missing or damaged base: it falls back to a fresh epoch
      (bases: []). A transient failure (API rate limit, 5xx, timeout, connection error:
      publish.TransientError) fails it instead (exit 1; the next run retries): a fresh epoch
      costs every client a full download. Only the identity state is skipped then (one larger
      patch). Manifests are read newest first and only until the bases are found.

  builder_state.py save --region ID --state DIR --manifest OUT/<id>.manifest.json [--config C] [--dry-run]
      Uploads DIR/<id>.<tol>.idents and <id>.idents.json ({hxb_sha256, size}) to the release
      `patches.state_release` (default `builder-state`; created if missing, a prerelease),
      replacing the region's previous ones. Nothing else goes there: no .epoch, no map data.

Hourly builds (patches.hourly; rust-maps docs/patchable-hxb.md "Hourly builds", scripts/patch_graph.py):

  builder_state.py fetch ... --mode anchor|hourly --timestamp T --root . --bin RUST_MAPS
      When latest.json (read from --root, the checkout) has the region's `head` of this
      pipeline_version and epoch, the bases come from the patch graph instead: the previous build
      (the head), the last 6-hour (lowest-level) anchor, for an anchor the last anchor of the next
      level, and for a daily anchor the epoch's first build (patches.epoch_edge). Each base's files are rebuilt from a full file and patches (`rust-maps
      patch chain`) and checked against the graph; the head's .hxb / .route / .search become the
      state's epoch source, partition source and search base. The OSM state is restored from the
      state release: DIR/state/<id>.osm.pbf (rolled forward to the last daily anchor) and the
      minute diffs since (DIR/diffs/, osmosis layout). bases.json also gets
      {"mode", "build", "level", "head", "pbf": {sequence, timestamp, base_url, extract_*} | null}.

  builder_state.py save ... --diffs DIR/diffs [--pbf]
      Also saves the minute diffs after the saved PBF (<id>.diffs.tar, replaced every build) and,
      with --pbf (daily anchors, a new extract), the rolled-forward PBF (<id>.osm.pbf +
      <id>.osm.pbf.json; ~1.2 GB for Sweden, once a day). The diffs are only a cache: missing
      ones are downloaded again (osc-fetch skips the ones present).

Uses `gh` (GH_TOKEN; contents: write for save). API budget (publish.py): release assets are
downloaded from their public URLs (all releases read here are published), the state release's
assets come with the release object (one request).
"""

import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import publish  # noqa: E402  (gh / API helpers)
import patch_graph  # noqa: E402
import split  # noqa: E402  (files over GitHub's asset limit)

STATE_TAG = "builder-state"
DEFAULTS = {"enabled": True, "bases": 2, "epoch_max_days": 28, "state_release": STATE_TAG,
            "hourly": False, "levels": [24], "epoch_edge": False, "keep_patch_days": 28, "resync_days": 28, "pbf_save_days": 7,
            "replication": None}


def patch_cfg(cfg):
    return DEFAULTS | (cfg.get("patches") or {})


def state_save_days(pc, region):
    """Days between saves of a region's rolled-forward PBF with planet diffs (its
    `state_save_days`, else patches.state_save_days, default 1)."""
    v = region.get("state_save_days") or pc.get("state_save_days") or 1
    return max(1, int(v))


def diffs_keep_hours(cfg):
    """Hours of planet diffs the planet-diffs release keeps: the longest replay any region can
    need (its state_save_days) plus two days of slack (late anchors, missed runs), at least 8
    days (a region whose anchors failed for days catches up from it; older files come from the
    planet). Two assets per hour: 8 days are ~390 of the release's 1,000."""
    pc = patch_cfg(cfg)
    days = max([state_save_days(pc, r) for r in cfg.get("regions") or [] if r.get("enabled")] or [1])
    return max(8 * 24, (days + 2) * 24)


def sha256_file(p):
    return publish.sha256_file(p)


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def released(r):
    return r.get("published_at") or r.get("created_at") or ""


def region_manifests(repo, rid, rels=None, get=None):
    """(release, manifest) of the published data releases holding the region, newest first: a
    generator, each manifest downloaded (public URL; `get(repo, release, name)` -> bytes) only
    when the next one is asked for. A missing (404) or unparseable manifest skips its release; a
    transient failure raises publish.TransientError (never "no manifest": that would start a
    fresh epoch)."""
    get = get or publish.download_release_asset
    rels = rels if rels is not None else publish.list_releases(repo)
    name = f"{rid}.manifest.json"
    for r in sorted(rels, key=released, reverse=True):
        if r.get("draft") or not r["tag_name"].startswith("data-"):
            continue
        if not any(x["name"] == name for x in r.get("assets") or []):
            continue
        try:
            m = json.loads(get(repo, r, name))
        except (publish.MissingAsset, ValueError) as e:  # gone (pruned meanwhile) or corrupt: skip that release
            print(f"::warning::{r['tag_name']}: {name} unreadable ({e})")
            continue
        if not isinstance(m, dict):
            print(f"::warning::{r['tag_name']}: {name} is not a JSON object")
            continue
        yield r, m


def pick_bases(manifests, pv, pc, now=None):
    """(bases [(release, manifest)], epoch, epoch_started, why) from region_manifests() (any
    iterable, newest first). Consumes it lazily: the newest, then only until `bases` releases of
    its pipeline_version and epoch are found, and not past releases published before the epoch
    started (they cannot hold it)."""
    now = now or now_utc()
    if not pc["enabled"]:
        return [], None, None, "patches disabled (pipeline/regions.json patches.enabled)"
    it = iter(manifests)
    first = next(it, None)
    if first is None:
        return [], None, None, "no published release of the region: fresh epoch"
    r0, m0 = first
    if m0.get("pipeline_version") != pv:
        return [], None, None, f"pipeline_version {m0.get('pipeline_version')} -> {pv}: fresh epoch"
    epoch = m0.get("hxb_epoch")
    if not epoch:
        return [], None, None, f"{r0['tag_name']} has no hxb_epoch (not HXB v5): fresh epoch"
    started = m0.get("hxb_epoch_started") or m0.get("built")
    try:
        age = (now - publish.parse_time(started)).days
    except Exception:
        age = None
    if age is None or age >= pc["epoch_max_days"]:
        return [], None, None, f"epoch {epoch} started {started} ({age} days, limit {pc['epoch_max_days']}): fresh epoch"
    want = max(1, pc["bases"])
    bases = [first]
    # Only with the epoch's real start (not `built`, the newest build's time): 1 h of clock slack.
    floor = (publish.parse_time(m0["hxb_epoch_started"]) - dt.timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ") \
        if m0.get("hxb_epoch_started") else ""
    while len(bases) < want:
        nxt = next(it, None)
        if nxt is None:
            break
        r, m = nxt
        if floor and released(r) and released(r) < floor:
            break
        if m.get("pipeline_version") == pv and m.get("hxb_epoch") == epoch:
            bases.append(nxt)
    return bases, epoch, started, f"epoch {epoch} (started {started}); bases {', '.join(r['tag_name'] for r, _ in bases)}"


def state_release(repo, tag, tries=1):
    """The (published) state release by its tag, or None. By tag, not from the release list: a
    release just created can be missing from the list for a while (the first real run's save
    found its new release missing there)."""
    for i in range(tries):
        r = publish.api_get(f"repos/{repo}/releases/tags/{tag}")
        if r and r.get("id"):
            return r
        if i + 1 < tries:
            time.sleep(5 * (i + 1))
    return None


def fetch_assets(repo, tag, names, dest):
    """Assets of the published release `tag` by name into dest, from their public URLs (no API
    request; `gh release download` would take one per asset plus one for the release)."""
    os.makedirs(dest, exist_ok=True)
    for n in names:
        publish.download_release_asset(repo, tag, n, os.path.join(dest, n))


def release_asset_list(repo, rel):
    """The release's assets list (from the release object when it carries them: API responses do),
    kept in place on `rel` as we delete and upload so later steps need no new listing."""
    if rel.get("assets") is None:
        rel["assets"] = publish.list_assets(repo, rel["id"])
    return rel["assets"]


def release_asset_map(repo, rel):
    """{name: asset} of the release."""
    return {x["name"]: x for x in release_asset_list(repo, rel)}


def delete_state_assets(repo, rel, pred):
    """Deletes the release's assets whose name matches pred, keeping rel's asset list in sync."""
    have = release_asset_list(repo, rel)
    for x in list(have):
        if pred(x["name"]):
            publish.delete_asset(repo, x)
            have.remove(x)


def upload_state_asset(repo, rel, path, name=None):
    """Uploads `path` to the release by its id (one request; no tag lookup), keeping rel's list."""
    name = name or os.path.basename(path)
    have = release_asset_list(repo, rel)
    existing = [x for x in have if x["name"] == name]
    a = publish.upload_asset(repo, rel, path, name=name, have=existing)
    have[:] = [x for x in have if x["name"] != name] + [a]
    return a


def state_assets(a, pc):
    """{name: asset} of the state release (one API request, kept on `a`), {} without one."""
    if getattr(a, "_state_assets", None) is None:
        rel = state_release(a.repo, pc["state_release"]) if pc["state_release"] else None
        a._state_assets = release_asset_map(a.repo, rel) if rel else {}
    return a._state_assets


def state_json(a, pc, name):
    """A small JSON asset of the state release (public URL)."""
    return json.loads(publish.download_release_asset(a.repo, pc["state_release"], name))


def read_latest(root, repo):
    p = os.path.join(root, "latest.json") if root else None
    if p and os.path.isfile(p):
        with open(p) as f:
            return json.load(f)
    return publish.latest_json(repo) or {"regions": {}}


def restore_idents(a, pc, state, rid, hxb_sha):
    """The identity state saved for the .hxb with this sha256 -> state/<id>.idents. (True if
    restored, the state release's assets). Without it the build only makes a larger hxb patch
    once, so any failure here, a transient one too, just skips it (the state release lookup
    itself raises: restore_osm needs it)."""
    names = state_assets(a, pc)
    meta = names.get(f"{rid}.idents.json")
    ident = next((x for n, x in names.items() if n.startswith(f"{rid}.") and n.endswith(".idents")), None)
    try:
        info = state_json(a, pc, meta["name"]) if meta else None
    except Exception as e:
        print(f"::warning::identity state metadata unreadable ({e}); building without it (larger hxb patch once)")
        return False, names
    if not isinstance(info, dict) or not (ident or info.get("parts")):
        print("::notice::no identity state saved; building without it (larger hxb patch once)")
        return False, names
    if info.get("hxb_sha256") != hxb_sha:
        print(f"::warning::identity state belongs to another build ({info.get('hxb_sha256', '')[:12]}); building without it (larger hxb patch once)")
        return False, names
    fe = {"name": info.get("name") or ident["name"], "size": info.get("size"), "sha256": info.get("sha256"), "parts": info.get("parts")}
    try:
        if fe["sha256"]:
            p = get_state_file(a.repo, pc["state_release"], fe, state)
        else:  # older metadata without sha256
            fetch_assets(a.repo, pc["state_release"], [fe["name"]], state)
            p = os.path.join(state, fe["name"])
            if os.path.getsize(p) != fe["size"]:
                raise RuntimeError("wrong size")
    except Exception as e:
        print(f"::warning::identity state unusable ({e}); building without it")
        return False, names
    os.replace(p, os.path.join(state, f"{rid}.idents"))
    return True, names


def restore_osm(a, pc, names, dest, rid):
    """The OSM state: the rolled-forward PBF and the minute diffs after it. Returns the PBF's
    info ({sequence, timestamp, base_url, sha256, size, extract_*}) or None."""
    meta = names.get(f"{rid}.osm.pbf.json")
    info = None
    if meta:
        # A damaged state is ignored (the anchor downloads an extract); a transient failure fails
        # the job: losing the state for it costs an extract download, or a skipped build for a
        # region cut from a larger extract.
        try:
            info = state_json(a, pc, meta["name"])
            get_state_file(a.repo, pc["state_release"], {"name": f"{rid}.osm.pbf", "size": info.get("size"), "sha256": info.get("sha256"),
                                                         "parts": info.get("parts")}, os.path.join(dest, "state"))
        except publish.TransientError:
            raise
        except Exception as e:
            print(f"::warning::the saved OSM state is unusable ({e}); ignoring it")
            info = None
    cov = names.get(f"{rid}.coverage.geojson")
    if info and cov:
        fetch_assets(a.repo, pc["state_release"], [cov["name"]], os.path.join(dest, "state"))
    if info and info.get("pending_nodes") and getattr(a, "mode", "") == "anchor":
        # Nodes the saved PBF still lacks at its edge (API budget): the anchor asks again.
        with open(os.path.join(dest, "state", f"{rid}.pending-nodes"), "w") as f:
            f.write("".join(f"{i}\n" for i in info["pending_nodes"]))
    dmeta, tar = names.get(f"{rid}.diffs.json"), names.get(f"{rid}.diffs.tar")
    if dmeta or tar:
        # (Also without a PBF: diffs seeded for a first build from an extract.) Only a cache: a
        # damaged one is skipped (the build downloads the diffs again).
        import tarfile
        d = os.path.join(dest, "diffs")
        os.makedirs(d, exist_ok=True)
        try:
            if dmeta:
                tp = get_state_file(a.repo, pc["state_release"], state_json(a, pc, dmeta["name"]), dest)
            else:
                fetch_assets(a.repo, pc["state_release"], [tar["name"]], dest)
                tp = os.path.join(dest, tar["name"])
            with tarfile.open(tp) as t:
                members = [m for m in t.getmembers() if m.isfile() and all(c.isdigit() or c in "/." or c.isalpha() for c in m.name)
                           and not m.name.startswith("/") and ".." not in m.name and (m.name.endswith(".osc.gz") or m.name.endswith(".state.txt"))]
                t.extractall(d, members=members, filter="data")
            os.remove(tp)
            print(f"restored {len(members)} diff / state files" + (f" after sequence {info.get('sequence')}" if info else ""))
        except publish.TransientError:
            raise
        except Exception as e:
            print(f"::warning::the saved minute diffs are unusable ({e}); the build fetches them again")
    return info


def rebuild(a, builds, bid, dest, cache):
    """The files of build `bid` in DIR/prev/<bid>/: its full files, or a full file plus patches
    (patch_graph.best_path), checked against the graph."""
    by = {b["build"]: b for b in builds}
    node = by[bid]
    d = os.path.join(dest, "prev", bid)
    os.makedirs(d, exist_ok=True)
    for kind, fe in node["files"].items():
        out = os.path.join(d, fe["name"])
        if os.path.isfile(out) and sha256_file(out) == fe["sha256"]:
            continue
        path = patch_graph.best_path(builds, kind, [], bid)
        if path is None:
            raise RuntimeError(f"build {bid}: no full file and patches lead to its {kind}")
        start, _, steps = path
        sf = by[start]["files"][kind]
        sp = os.path.join(dest, "full", by[start]["release"], sf["name"])
        if sp not in cache:
            get_release_file(a.repo, by[start]["release"], sf, os.path.dirname(sp), by[start].get("bundle"))
            cache.add(sp)
        if not steps:
            shutil.copyfile(sp, out)
        else:
            pd = os.path.join(dest, "patches")
            ps = []
            for tb, p in steps:
                pp = os.path.join(pd, p["name"])
                if not os.path.isfile(pp):
                    fetch_assets(a.repo, by[tb]["release"], [p["name"]], pd)
                ps.append(pp)
            subprocess.run([a.bin, "patch", "chain", kind, sp, *ps, "-o", out], check=True, stdout=subprocess.DEVNULL)
        if sha256_file(out) != fe["sha256"]:
            raise RuntimeError(f"rebuilt {out}: sha256 differs from the graph")
    return d


def fetch_graph(a, pc, entry, rid):
    """Bases and state from the patch graph (hourly builds). None when it does not apply."""
    head = entry.get("head")
    if not (pc["hourly"] and head and a.mode in ("anchor", "hourly") and a.timestamp):
        return None
    def fresh(why):
        # A fresh epoch (no bases), but the OSM state carries over: the region keeps rolling
        # forward (a cut region has no extract to download; others resync only by resync_days).
        names = state_assets(a, pc)
        return {"epoch": None, "epoch_started": None, "bases": [], "idents": False, "why": why,
                "mode": "anchor", "build": patch_graph.build_id(a.timestamp), "level": len(pc["levels"]), "head": None,
                "pbf": restore_osm(a, pc, names, a.dest, rid)}
    if entry.get("pipeline_version") != a.pipeline_version:
        print(f"pipeline_version {entry.get('pipeline_version')} -> {a.pipeline_version}: fresh epoch")
        return fresh("pipeline_version changed: fresh epoch")
    epoch, started = head.get("epoch"), head.get("epoch_started")
    try:
        age = (now_utc() - publish.parse_time(started)).days
    except Exception:
        age = None
    if not epoch or age is None or age >= pc["epoch_max_days"]:
        return fresh(f"epoch {epoch} started {started} ({age} days, limit {pc['epoch_max_days']}): fresh epoch")
    builds = patch_graph.load_days(a.root, rid, epoch, (head.get("graph") or {}).get("days") or [])
    if not builds or builds[-1]["build"] != head["build"]:
        print(f"::warning::the patch graph does not end at the head {head['build']}; using the release bases")
        return None
    bid = patch_graph.build_id(a.timestamp)
    levels = pc["levels"]
    level = len(levels) if a.mode == "anchor" else patch_graph.level_of(bid, head["build"], levels)
    level = min(level, len(levels) - 1) if a.mode == "hourly" else level
    base_ids = patch_graph.bases_for(builds, levels, level, pc["epoch_edge"])
    by = {b["build"]: b for b in builds}
    out = {"epoch": epoch, "epoch_started": started, "bases": [], "idents": False, "mode": a.mode, "build": bid, "level": level,
           "head": head["build"], "head_sequence": head.get("sequenceNumber") if (head.get("stream") or "").rstrip("/") else None,
           "pbf": None, "why": f"epoch {epoch} (started {started}); bases {', '.join(base_ids)}"}
    cache = set()
    for b in base_ids:
        d = rebuild(a, builds, b, a.dest, cache)
        hxb = next(fe["name"] for k, fe in by[b]["files"].items() if k == "hxb")
        out["bases"].append({"tag": by[b]["release"], "build": b, "hxb": os.path.join(d, hxb), "hxb_sha256": by[b]["files"]["hxb"]["sha256"],
                             "files": {k: fe["sha256"] for k, fe in by[b]["files"].items()}})
    shutil.rmtree(os.path.join(a.dest, "full"), ignore_errors=True)
    shutil.rmtree(os.path.join(a.dest, "patches"), ignore_errors=True)
    # The state: the head is the epoch source, partition source and search base.
    state = os.path.join(a.dest, "state")
    os.makedirs(state, exist_ok=True)
    hd = os.path.join(a.dest, "prev", head["build"])
    for kind, ext in (("hxb", "hxb"), ("route", "route"), ("search", "search")):
        if kind in by[head["build"]]["files"]:
            shutil.copyfile(os.path.join(hd, by[head["build"]]["files"][kind]["name"]), os.path.join(state, f"{rid}.{ext}"))
    out["idents"], names = restore_idents(a, pc, state, rid, by[head["build"]]["files"]["hxb"]["sha256"])
    out["pbf"] = restore_osm(a, pc, names, a.dest, rid)
    return out


def put_state_file(repo, tag, rel, path):
    """Uploads `path` to the state release (as parts when over GitHub's asset limit), replacing
    the previous file of that name and its parts. Returns its entry {name, size, sha256[, parts]}."""
    name = os.path.basename(path)
    delete_state_assets(repo, rel, lambda n: n == name or n.startswith(name + ".part"))
    fe = {"name": name, "size": os.path.getsize(path), "sha256": sha256_file(path)}
    parts = split.split(path)
    if parts:
        fe["parts"] = parts
    if parts:
        # One call for all parts: gh uploads the files of one call concurrently (Germany's PBF: 3 parts).
        publish.gh(["release", "upload", tag, *[os.path.join(os.path.dirname(path), x["name"]) for x in split.assets(fe)], "--repo", repo, "--clobber"])
        # The re-read (if any later step needs it) picks up the new part assets.
        rel["assets"] = None
        for x in parts:
            os.remove(os.path.join(os.path.dirname(path), x["name"]))
    else:
        upload_state_asset(repo, rel, path, name=name)
    return fe


def get_state_file(repo, tag, fe, d):
    """Downloads a state file (its parts, joined) into d; checks size and sha256."""
    os.makedirs(d, exist_ok=True)
    fetch_assets(repo, tag, [x["name"] for x in split.assets(fe)], d)
    return split.join(d, fe)


def get_release_file(repo, tag, fe, d, bundle=None):
    """A release's file (a manifest / graph entry, maybe in parts) into d, checked. With
    `bundle` (the release's `<id>.tar.zst` entry holding it; newer releases publish no raw full
    files): unpacked from the bundle, which is downloaded once into d and kept there for the
    other files (release_files_done removes it)."""
    if bundle and any(m["name"] == fe["name"] and m["sha256"] == fe["sha256"] for m in bundle["members"]):
        bp = os.path.join(d, bundle["name"])
        if not os.path.isfile(bp):
            get_state_file(repo, tag, {k: bundle[k] for k in ("name", "size", "sha256", "parts") if k in bundle}, d)
        return split.unbundle(bp, bundle, d, [fe["name"]])[fe["name"]]
    return get_state_file(repo, tag, fe, d)


def release_files_done(d, bundle):
    """Removes a bundle get_release_file kept in d."""
    if bundle and os.path.isfile(os.path.join(d, bundle["name"])):
        os.remove(os.path.join(d, bundle["name"]))


def cmd_fetch(a):
    with open(a.config) as f:
        cfg = json.load(f)
    pc = patch_cfg(cfg)
    rid = a.region
    os.makedirs(a.dest, exist_ok=True)
    out = {"epoch": None, "epoch_started": None, "bases": [], "idents": False, "why": ""}
    try:
        entry = (read_latest(a.root, a.repo).get("regions") or {}).get(rid) or {}
        g = fetch_graph(a, pc, entry, rid)
        if g is not None:
            out = g
            with open(os.path.join(a.dest, "bases.json"), "w") as f:
                json.dump(out, f, indent=2)
                f.write("\n")
            print(f"{rid}: {out['why']}; identity state: {'yes' if out['idents'] else 'no'}; OSM state: "
                  f"{('sequence ' + str(out['pbf'].get('sequence'))) if out.get('pbf') else 'none'}")
            return
    except publish.TransientError:
        raise
    except Exception as e:
        print(f"::warning::{rid}: patch graph bases failed ({e}); trying the release bases")
        for x in ("prev", "state", "diffs", "full", "patches"):
            shutil.rmtree(os.path.join(a.dest, x), ignore_errors=True)
    try:
        bases, epoch, started, why = pick_bases(region_manifests(a.repo, rid), a.pipeline_version, pc)
        out["why"] = why
        for r, m in bases:
            d = os.path.join(a.dest, "prev", r["tag_name"])
            if m.get("bundle"):
                os.makedirs(d, exist_ok=True)
                get_state_file(a.repo, r["tag_name"], {k: m["bundle"][k] for k in ("name", "size", "sha256", "parts") if k in m["bundle"]}, d)
                split.unbundle(os.path.join(d, m["bundle"]["name"]), m["bundle"], d, [fe["name"] for fe in m["files"]])
                release_files_done(d, m["bundle"])
            else:
                for fe in m["files"]:
                    get_release_file(a.repo, r["tag_name"], fe, d)
            hxb = next(fe["name"] for fe in m["files"] if fe["kind"] == "hxb")
            out["bases"].append({"tag": r["tag_name"], "hxb": os.path.join(d, hxb), "hxb_sha256": next(fe["sha256"] for fe in m["files"] if fe["kind"] == "hxb"),
                                 "build": m.get("build") or (patch_graph.build_id(m["timestamp"]) if m.get("timestamp") else None),
                                 "files": {fe["kind"]: fe["sha256"] for fe in m["files"]}})
        if out["bases"]:
            out["epoch"], out["epoch_started"] = epoch, started
            state = os.path.join(a.dest, "state")
            os.makedirs(state, exist_ok=True)
            shutil.copyfile(out["bases"][0]["hxb"], os.path.join(state, f"{rid}.hxb"))
            # Identity state of the newest base, if the state release has the one built with it.
            out["idents"], _ = restore_idents(a, pc, state, rid, out["bases"][0]["hxb_sha256"])
        if a.mode in ("anchor", "hourly") and pc["hourly"] and pc["state_release"]:
            out["pbf"] = restore_osm(a, pc, state_assets(a, pc), a.dest, rid)
            out["mode"] = "anchor"
            out["build"] = patch_graph.build_id(a.timestamp) if a.timestamp else None
            out["level"] = len(pc["levels"])
            out["head"] = None
    except publish.TransientError:
        raise
    except Exception as e:  # a damaged or vanished base: a fresh epoch (not for transient failures, above)
        print(f"::warning::{rid}: no patch bases ({e}); building a fresh epoch")
        shutil.rmtree(os.path.join(a.dest, "prev"), ignore_errors=True)
        shutil.rmtree(os.path.join(a.dest, "state"), ignore_errors=True)
        out = {"epoch": None, "epoch_started": None, "bases": [], "idents": False, "why": f"fetch failed: {e}"}
    with open(os.path.join(a.dest, "bases.json"), "w") as f:
        json.dump(out, f, indent=2)
        f.write("\n")
    print(f"{rid}: {out['why']}; identity state: {'yes' if out['idents'] else 'no'}")


def cmd_save(a):
    rid = a.region
    with open(a.config) as f:
        tag = patch_cfg(json.load(f))["state_release"]
    if not tag:
        print("patches.state_release is empty: no identity state is kept (stateless builds)")
        return
    if not os.path.isfile(a.manifest):
        # Nothing built (no changes): only the minute diffs, for the next build.
        if a.dry_run or not a.diffs:
            return
        rel = state_release(a.repo, tag)
        if rel is not None:
            save_osm(a, rel, tag, rid)
        return
    idents = glob.glob(os.path.join(a.state, f"{rid}.*.idents"))
    if len(idents) != 1:
        sys.exit(f"expected one {rid}.<tol>.idents in {a.state}, found {idents}")
    p = idents[0]
    with open(a.manifest) as f:
        m = json.load(f)
    hxb_sha = next(fe["sha256"] for fe in m["files"] if fe["kind"] == "hxb")
    info = {"hxb_sha256": hxb_sha, "size": os.path.getsize(p), "saved": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")}
    meta = os.path.join(a.state, f"{rid}.idents.json")
    print(f"{'[dry-run] would save' if a.dry_run else 'saving'} {os.path.basename(p)} ({publish.human_mb(info['size'])}) "
          f"for hxb {info['hxb_sha256'][:12]} to release {tag}")
    if a.dry_run:
        return
    rel = state_release(a.repo, tag)
    if rel is None:
        # check=False: another region's job may create it at the same moment.
        made = publish.api_write("POST", f"repos/{a.repo}/releases", {
            "tag_name": tag, "name": "Builder state (not map data)", "prerelease": True,
            "body": "Identity state of the last build per region (rust-maps patches). Not map data; replaced by every build."},
            check=False)
        rel = made if made and made.get("id") else state_release(a.repo, tag, tries=6)
        if rel is None:
            sys.exit(f"could not create the release {tag}")
    # The metadata first (removing it invalidates the old idents), then the idents, then it again.
    # (The release object just read holds its assets: no listing.)
    delete_state_assets(a.repo, rel, lambda n: n == f"{rid}.idents.json")
    info |= put_state_file(a.repo, tag, rel, p)
    with open(meta, "w") as f:
        json.dump(info, f)
    upload_state_asset(a.repo, rel, meta)
    print("saved")
    save_osm(a, rel, tag, rid)


def save_osm(a, rel, tag, rid):
    """The OSM state of an hourly-built region: the PBF (--pbf: daily anchors and new extracts)
    and the minute diffs after the saved PBF."""
    pbf = os.path.join(a.osm_state or a.state, f"{rid}.osm.pbf")
    if not os.path.isfile(pbf):
        return
    m = {}
    if os.path.isfile(a.manifest):
        with open(a.manifest) as f:
            m = json.load(f)
    if m.get("source_extract") and not a.extract:
        a.extract = m["source_extract"]
    assets = release_asset_map(a.repo, rel)
    old = None
    if f"{rid}.osm.pbf.json" in assets:
        old = json.loads(publish.download_release_asset(a.repo, tag, f"{rid}.osm.pbf.json"))
    # A daily anchor saves the rolled-forward PBF when there is none, after a new extract, or
    # when the saved one is older than pbf_save_days (until then the next builds roll the saved
    # PBF forward with the diffs since: one big upload a week instead of one a day).
    with open(a.config) as f:
        cfg = json.load(f)
    pc = patch_cfg(cfg)
    age = None
    try:
        age = (now_utc() - publish.parse_time(old.get("saved"))).days if old else None
    except Exception:
        pass
    if m.get("mode") == "anchor" and (old is None or m.get("source_extract") or age is None or age >= pc["pbf_save_days"]):
        a.pbf = True
    planet = bool(pc.get("replication"))
    if planet:
        # World-wide diffs (planet): the PBF is saved by a daily anchor (and after a new extract)
        # when the saved one is state_save_days old (the region's, else patches.state_save_days;
        # default 1: every daily anchor); the builds in between restore it and re-apply the cached
        # planet diffs since (the planet-diffs release keeps them), so no diffs are kept here.
        rcfg = next((r for r in cfg.get("regions") or [] if r.get("id") == rid), {})
        days = state_save_days(pc, rcfg)
        hours = None
        try:
            hours = (now_utc() - publish.parse_time(old.get("saved"))).total_seconds() / 3600 if old else None
        except Exception:
            pass
        # 12 h of slack: anchors are about a day apart, not exactly.
        due = days <= 1 or hours is None or hours >= days * 24 - 12
        a.pbf = (m.get("mode") == "anchor" and due) or bool(m.get("source_extract")) or old is None
        if m.get("mode") == "anchor" and not a.pbf:
            print(f"OSM state: the saved PBF is {hours:.0f} h old, saved every {days} days (state_save_days): not saved this time")
    hdr = pbf_header(pbf)
    if a.pbf or old is None:
        carry = {k: v for k, v in (old or {}).items() if k.startswith("extract_")}
        info = {"sequence": hdr.get("sequence"), "timestamp": hdr.get("timestamp"), "base_url": hdr.get("base_url"),
                "sha256": sha256_file(pbf), "size": os.path.getsize(pbf), "saved": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
                **(a.extract or carry)}
        os.makedirs(a.state, exist_ok=True)
        meta = os.path.join(a.state, f"{rid}.osm.pbf.json")
        print(f"saving the OSM state {os.path.basename(pbf)} ({publish.human_mb(info['size'])}, sequence {info['sequence']})")
        delete_state_assets(a.repo, rel, lambda n: n == f"{rid}.osm.pbf.json")
        fe = put_state_file(a.repo, tag, rel, pbf)
        info["parts"] = fe.get("parts")
        # Nodes still missing at the edge (the builder's list): asked for by the next anchors.
        pn = os.path.join(os.path.dirname(pbf), f"{rid}.pending-nodes")
        info["pending_nodes"] = [int(x) for x in open(pn).read().split()] if os.path.isfile(pn) else []
        # The clip polygon (the region's coverage polygon) goes with the PBF.
        cov = os.path.join(os.path.dirname(pbf), f"{rid}.coverage.geojson")
        if os.path.isfile(cov):
            put_state_file(a.repo, tag, rel, cov)
        with open(meta, "w") as f:
            json.dump(info, f)
        upload_state_asset(a.repo, rel, meta)
        base_seq = info["sequence"]
    else:
        base_seq = old.get("sequence")
    # The diffs after the saved PBF (a cache for the next builds; not for planet diffs).
    if a.diffs and os.path.isdir(a.diffs) and base_seq is not None and not planet:
        import tarfile
        os.makedirs(a.state, exist_ok=True)
        tp = os.path.join(a.state, f"{rid}.diffs.tar")
        n = 0
        with tarfile.open(tp, "w") as t:
            for root, _, files in os.walk(a.diffs):
                for fn in sorted(files):
                    stem = fn.split(".")[0]
                    rel_dir = os.path.relpath(root, a.diffs)
                    seq = int((rel_dir.replace("/", "") if rel_dir != "." else "") + stem) if stem.isdigit() else None
                    if seq is not None and seq > base_seq and (fn.endswith(".osc.gz") or fn.endswith(".state.txt")):
                        t.add(os.path.join(root, fn), arcname=os.path.normpath(os.path.join(rel_dir, fn)))
                        n += 1
        print(f"saving {n} diff / state files after sequence {base_seq} ({publish.human_mb(os.path.getsize(tp))})")
        if n == 0:
            delete_state_assets(a.repo, rel, lambda x: x in (f"{rid}.diffs.json", f"{rid}.diffs.tar"))
            return
        delete_state_assets(a.repo, rel, lambda x: x == f"{rid}.diffs.json")
        fe = put_state_file(a.repo, tag, rel, tp)
        dm = os.path.join(a.state, f"{rid}.diffs.json")
        with open(dm, "w") as f:
            json.dump(fe | {"after": base_seq}, f)
        upload_state_asset(a.repo, rel, dm)


def pbf_header(pbf):
    """{sequence, timestamp, base_url} of a PBF (its OSMHeader, build_region.pbf_header)."""
    import build_region
    h = build_region.pbf_header(pbf)
    return {"sequence": h.get("replication_sequence"), "timestamp": h.get("replication_timestamp"), "base_url": h.get("replication_url")}


def cmd_seed(a):
    """A region's base cut from a larger extract (bases.yml): its OSM state (PBF, clip polygon)."""
    rid = a.region
    with open(a.config) as f:
        cfg = json.load(f)
    tag = patch_cfg(cfg)["state_release"]
    if not a.source:
        # The region's configured source (the parent extract's), e.g. openstreetmap.fr-parent.
        r = next((r for r in cfg.get("regions") or [] if r.get("id") == rid), {})
        a.source = (r.get("sources") or ["openstreetmap.fr-parent"])[0]
    rel = state_release(a.repo, tag)
    if rel is None:
        made = publish.api_write("POST", f"repos/{a.repo}/releases", {
            "tag_name": tag, "name": "Builder state (not map data)", "prerelease": True,
            "body": "Identity state of the last build per region (rust-maps patches). Not map data; replaced by every build."}, check=False)
        rel = made if made and made.get("id") else state_release(a.repo, tag, tries=6)
    hdr = pbf_header(a.pbf)
    info = {"sequence": hdr.get("sequence"), "timestamp": hdr.get("timestamp"), "base_url": hdr.get("base_url"),
            "sha256": sha256_file(a.pbf), "size": os.path.getsize(a.pbf), "saved": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
            "extract_source": a.source, "extract_sequence": hdr.get("sequence"), "extract_timestamp": hdr.get("timestamp"),
            "pending_nodes": []}  # cut with complete ways: nothing missing at the edge
    delete_state_assets(a.repo, rel, lambda n: n == f"{rid}.osm.pbf.json")
    d = os.path.dirname(os.path.abspath(a.pbf))
    target = os.path.join(d, f"{rid}.osm.pbf")
    if os.path.abspath(a.pbf) != target:
        os.replace(a.pbf, target)
    info["parts"] = put_state_file(a.repo, tag, rel, target).get("parts")
    cov = os.path.join(d, f"{rid}.coverage.geojson")
    if os.path.abspath(a.coverage) != cov:
        shutil.copyfile(a.coverage, cov)
    put_state_file(a.repo, tag, rel, cov)
    meta = os.path.join(d, f"{rid}.osm.pbf.json")
    with open(meta, "w") as f:
        json.dump(info, f)
    upload_state_asset(a.repo, rel, meta)
    print(f"{rid}: base seeded ({publish.human_mb(info['size'])}, {info['timestamp']}, from {a.source})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--config", default="pipeline/regions.json")
    f.add_argument("--repo", default=os.environ.get("DATA_REPO", "Addemin94/rust-maps-data"))
    f.add_argument("--region", required=True)
    f.add_argument("--pipeline-version", required=True)
    f.add_argument("--dest", required=True)
    f.add_argument("--mode", default="", help="anchor | hourly (patch graph bases); empty: the release bases")
    f.add_argument("--timestamp", default="", help="replication timestamp of the data to build (its build id)")
    f.add_argument("--root", default=".", help="the data repo checkout (latest.json, graph/)")
    f.add_argument("--bin", default="rust-maps", help="rust-maps (patch chain)")
    s = sub.add_parser("save")
    s.add_argument("--config", default="pipeline/regions.json")
    s.add_argument("--repo", default=os.environ.get("DATA_REPO", "Addemin94/rust-maps-data"))
    s.add_argument("--region", required=True)
    s.add_argument("--state", required=True, help="the build's builder-state directory (<work>/builder-state)")
    s.add_argument("--manifest", required=True, help="the build's <id>.manifest.json (the .hxb the identity state belongs to)")
    s.add_argument("--diffs", help="the minute diffs (osmosis layout) to keep for the next builds")
    s.add_argument("--osm-state", help="the directory holding <id>.osm.pbf (builder_state fetch --dest DIR: DIR/state)")
    s.add_argument("--pbf", action="store_true", help="also save the rolled-forward PBF (daily anchors)")
    s.add_argument("--extract", type=json.loads, default=None, help="JSON {extract_sequence, extract_timestamp, ...} of a new extract")
    s.add_argument("--dry-run", action="store_true")
    sd = sub.add_parser("seed")
    sd.add_argument("--config", default="pipeline/regions.json")
    sd.add_argument("--repo", default=os.environ.get("DATA_REPO", "Addemin94/rust-maps-data"))
    sd.add_argument("--region", required=True)
    sd.add_argument("--pbf", required=True)
    sd.add_argument("--coverage", required=True)
    sd.add_argument("--source", default=None, help="default: the region's first configured source")
    a = ap.parse_args()
    try:
        {"fetch": cmd_fetch, "save": cmd_save, "seed": cmd_seed}[a.cmd](a)
    except publish.TransientError as e:
        # Failing is the safe answer to a rate limit / outage: the next run retries. (fetch: a
        # fallback to a fresh epoch would cost every client a full download.)
        print(f"::error::{a.region}: transient GitHub / network failure: {e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
