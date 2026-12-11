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
      Never fails the build for a missing base: it falls back to a fresh epoch (bases: []).

  builder_state.py save --region ID --state DIR --manifest OUT/<id>.manifest.json [--config C] [--dry-run]
      Uploads DIR/<id>.<tol>.idents and <id>.idents.json ({hxb_sha256, size}) to the release
      `patches.state_release` (default `builder-state`; created if missing, a prerelease),
      replacing the region's previous ones. Nothing else goes there: no .epoch, no map data.

Uses `gh` (GH_TOKEN; contents: write for save).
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

STATE_TAG = "builder-state"
DEFAULTS = {"enabled": True, "bases": 2, "epoch_max_days": 28, "state_release": STATE_TAG}


def patch_cfg(cfg):
    return DEFAULTS | (cfg.get("patches") or {})


def sha256_file(p):
    return publish.sha256_file(p)


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def region_manifests(repo, rid, rels=None):
    """[(release, manifest)] of the published data releases holding the region, newest first."""
    out = []
    rels = rels if rels is not None else publish.list_releases(repo)
    for r in sorted(rels, key=lambda r: r.get("published_at") or r.get("created_at") or "", reverse=True):
        if r.get("draft") or not r["tag_name"].startswith("data-"):
            continue
        a = next((x for x in r.get("assets") or [] if x["name"] == f"{rid}.manifest.json"), None)
        if a is None:
            continue
        try:
            out.append((r, json.loads(publish.download_asset(repo, a["id"]))))
        except Exception as e:  # an unreadable manifest: skip that release
            print(f"::warning::{r['tag_name']}: {rid}.manifest.json unreadable ({e})")
    return out


def pick_bases(manifests, pv, pc, now=None):
    """(bases [(release, manifest)], epoch, epoch_started, why) from region_manifests()."""
    now = now or now_utc()
    if not pc["enabled"]:
        return [], None, None, "patches disabled (pipeline/regions.json patches.enabled)"
    if not manifests:
        return [], None, None, "no published release of the region: fresh epoch"
    r0, m0 = manifests[0]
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
    bases = [(r, m) for r, m in manifests if m.get("pipeline_version") == pv and m.get("hxb_epoch") == epoch][: max(1, pc["bases"])]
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


def gh_download(repo, tag, names, dest):
    os.makedirs(dest, exist_ok=True)
    args = ["release", "download", tag, "--repo", repo, "--dir", dest, "--clobber"]
    for n in names:
        args += ["--pattern", n]
    publish.gh(args)


def cmd_fetch(a):
    with open(a.config) as f:
        cfg = json.load(f)
    pc = patch_cfg(cfg)
    rid = a.region
    os.makedirs(a.dest, exist_ok=True)
    out = {"epoch": None, "epoch_started": None, "bases": [], "idents": False, "why": ""}
    try:
        bases, epoch, started, why = pick_bases(region_manifests(a.repo, rid), a.pipeline_version, pc)
        out["why"] = why
        for r, m in bases:
            d = os.path.join(a.dest, "prev", r["tag_name"])
            names = [fe["name"] for fe in m["files"]]
            gh_download(a.repo, r["tag_name"], names, d)
            for fe in m["files"]:
                p = os.path.join(d, fe["name"])
                if os.path.getsize(p) != fe["size"] or sha256_file(p) != fe["sha256"]:
                    raise RuntimeError(f"{r['tag_name']}/{fe['name']}: size / sha256 differ from its manifest")
            hxb = next(fe["name"] for fe in m["files"] if fe["kind"] == "hxb")
            out["bases"].append({"tag": r["tag_name"], "hxb": os.path.join(d, hxb), "hxb_sha256": next(fe["sha256"] for fe in m["files"] if fe["kind"] == "hxb")})
        if out["bases"]:
            out["epoch"], out["epoch_started"] = epoch, started
            state = os.path.join(a.dest, "state")
            os.makedirs(state, exist_ok=True)
            shutil.copyfile(out["bases"][0]["hxb"], os.path.join(state, f"{rid}.hxb"))
            # Identity state of the newest base, if the state release has the one built with it.
            rel = state_release(a.repo, pc["state_release"]) if pc["state_release"] else None
            names = {x["name"]: x for x in (publish.list_assets(a.repo, rel["id"]) if rel else [])}
            meta = names.get(f"{rid}.idents.json")
            ident = next((x for n, x in names.items() if n.startswith(f"{rid}.") and n.endswith(".idents")), None)
            if meta and ident:
                info = json.loads(publish.download_asset(a.repo, meta["id"]))
                if info.get("hxb_sha256") == out["bases"][0]["hxb_sha256"]:
                    gh_download(a.repo, pc["state_release"], [ident["name"]], state)
                    os.replace(os.path.join(state, ident["name"]), os.path.join(state, f"{rid}.idents"))
                    if os.path.getsize(os.path.join(state, f"{rid}.idents")) == info.get("size"):
                        out["idents"] = True
                    else:
                        os.remove(os.path.join(state, f"{rid}.idents"))
                        print("::warning::identity state has the wrong size; building without it")
                else:
                    print(f"::warning::identity state belongs to another build ({info.get('hxb_sha256', '')[:12]}); building without it (larger hxb patch once)")
            else:
                print("::notice::no identity state saved; building without it (larger hxb patch once)")
    except Exception as e:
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
    idents = glob.glob(os.path.join(a.state, f"{rid}.*.idents"))
    if len(idents) != 1:
        sys.exit(f"expected one {rid}.<tol>.idents in {a.state}, found {idents}")
    p = idents[0]
    with open(a.manifest) as f:
        m = json.load(f)
    hxb_sha = next(fe["sha256"] for fe in m["files"] if fe["kind"] == "hxb")
    info = {"hxb_sha256": hxb_sha, "size": os.path.getsize(p), "saved": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ")}
    meta = os.path.join(a.state, f"{rid}.idents.json")
    with open(meta, "w") as f:
        json.dump(info, f)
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
    for x in publish.list_assets(a.repo, rel["id"]):
        if x["name"] == f"{rid}.idents.json":
            publish.delete_asset(a.repo, x)
    publish.gh(["release", "upload", tag, p, "--repo", a.repo, "--clobber"])
    publish.gh(["release", "upload", tag, meta, "--repo", a.repo, "--clobber"])
    print("saved")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch")
    f.add_argument("--config", default="pipeline/regions.json")
    f.add_argument("--repo", default=os.environ.get("DATA_REPO", "Addemin94/rust-maps-data"))
    f.add_argument("--region", required=True)
    f.add_argument("--pipeline-version", required=True)
    f.add_argument("--dest", required=True)
    s = sub.add_parser("save")
    s.add_argument("--config", default="pipeline/regions.json")
    s.add_argument("--repo", default=os.environ.get("DATA_REPO", "Addemin94/rust-maps-data"))
    s.add_argument("--region", required=True)
    s.add_argument("--state", required=True, help="the build's builder-state directory (<work>/builder-state)")
    s.add_argument("--manifest", required=True, help="the build's <id>.manifest.json (the .hxb the identity state belongs to)")
    s.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    {"fetch": cmd_fetch, "save": cmd_save}[a.cmd](a)


if __name__ == "__main__":
    main()
