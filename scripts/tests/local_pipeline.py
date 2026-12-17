#!/usr/bin/env python3
"""A local dry run of build-maps.yml for hourly builds: the workflow's steps in order, with the
data repo's releases and files in a directory (scripts/tests/fake_gh.py as `gh`), real downloads
from the sources (gently: an extract only for an anchor without OSM state, each minute diff once).

  local_pipeline.py --work W --bin-dir B --region luxembourg [--at-sequence N] [--force]

One call = one workflow run (check -> prepare -> build per region -> publish). The fake GitHub
lives in W/gh; `fake_gh.py serve PORT` (FAKE_GH_ROOT=W/gh) serves it to `rust-maps update
--base-url http://127.0.0.1:PORT`. The run starts one itself for the scripts' public release
downloads (RELEASES_DOWNLOAD_BASE, publish.release_url). The config is pipeline/regions.json with patches.hourly on
and the region enabled (written to W/regions.json).
"""

import argparse
import atexit
import json
import os
import shutil
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.dirname(HERE)
REPO = "local/rust-maps-data"


def run(cmd, env, check=True, **kw):
    print("$ " + " ".join(cmd), flush=True)
    p = subprocess.run(cmd, env=env, **kw)
    if check and p.returncode != 0:
        sys.exit(f"failed ({p.returncode}): {' '.join(cmd[:3])}")
    return p


def outputs(path):
    kv = {}
    if os.path.isfile(path):
        for line in open(path).read().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                kv[k] = v
    return kv


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--work", required=True)
    ap.add_argument("--bin-dir", required=True)
    ap.add_argument("--region", default="luxembourg")
    ap.add_argument("--at-sequence", type=int)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--run-id", type=int, default=None)
    ap.add_argument("--wrap", default="")
    ap.add_argument("--as-parent-cut", metavar="POLYGON", help="treat the region as cut from a parent extract (osmfr_parent; its base seeded "
                    "with builder_state.py seed) with this polygon")
    a = ap.parse_args()
    w = os.path.abspath(a.work)
    gh = os.path.join(w, "gh")
    os.makedirs(os.path.join(gh, "repo"), exist_ok=True)
    shim = os.path.join(w, "bin")
    os.makedirs(shim, exist_ok=True)
    with open(os.path.join(shim, "gh"), "w") as f:
        f.write(f"#!/bin/sh\nexec python3 -I {os.path.join(HERE, 'fake_gh.py')} \"$@\"\n")
    os.chmod(os.path.join(shim, "gh"), 0o755)
    env = dict(os.environ, PATH=shim + os.pathsep + os.environ["PATH"], FAKE_GH_ROOT=gh, GH_TOKEN="local")
    env.pop("GITHUB_ACTIONS", None)
    # The release download URLs (published assets are fetched from them, not through `gh`).
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0))
        port = so.getsockname()[1]
    srv = subprocess.Popen([sys.executable, "-I", os.path.join(HERE, "fake_gh.py"), "serve", str(port)], env=env)
    atexit.register(srv.terminate)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            time.sleep(0.1)
    env["RELEASES_DOWNLOAD_BASE"] = f"http://127.0.0.1:{port}/releases/download"
    with open(os.path.join(SCRIPTS, "..", "pipeline", "regions.json")) as f:
        cfg = json.load(f)
    cfg["data_repo"] = REPO
    cfg["patches"] = dict(cfg.get("patches") or {}) | {"hourly": True}
    for r in cfg["regions"]:
        r["enabled"] = r["id"] == a.region
        if a.as_parent_cut and r["id"] == a.region:
            r.pop("osmfr", None)
            r |= {"osmfr_parent": "europe", "poly": os.path.abspath(a.as_parent_cut), "sources": ["openstreetmap.fr-europe"]}
    cp = os.path.join(w, "regions.json")
    json.dump(cfg, open(cp, "w"), indent=1)
    bins = os.path.abspath(a.bin_dir)
    vj = json.loads(subprocess.run([os.path.join(bins, "rust-maps"), "version", "--json"], capture_output=True, text=True, check=True).stdout)
    sys.path.insert(0, SCRIPTS)
    import binaries
    pv = binaries.pipeline_version(vj["formats"], cfg.get("pipeline_suffix", ""))
    st_path = os.path.join(w, "run-id")
    run_id = a.run_id or (int(open(st_path).read()) + 1 if os.path.exists(st_path) else 1)
    open(st_path, "w").write(str(run_id))
    rd = os.path.join(w, f"run{run_id}")
    shutil.rmtree(rd, ignore_errors=True)
    os.makedirs(rd)
    py = [sys.executable, "-I"]
    s = lambda n: os.path.join(SCRIPTS, n)
    lj = os.path.join(gh, "repo", "latest.json")
    if not os.path.exists(lj):
        json.dump({"schema": 1, "regions": {}}, open(lj, "w"))
    # check
    out = os.path.join(rd, "check.out")
    cmd = py + [s("check_updates.py"), "--config", cp, "--latest", lj, "--pipeline-version", pv, "--force", str(a.force).lower(),
                "--regions", a.region]
    if a.at_sequence:
        cmd += ["--at-sequence", str(a.at_sequence)]
    run(cmd, env | {"GITHUB_OUTPUT": out})
    kv = outputs(out)
    matrix = json.loads(kv["matrix"])["include"]
    if not matrix:
        print("nothing to build")
        return
    # The run's shared planet diffs (the `diffs` job).
    planet = None
    if kv.get("diffs_from"):
        planet = os.path.join(w, "planet-diffs")
        run(py + [s("planet_diffs.py"), "--url", kv["diffs_url"], "--from", kv["diffs_from"], "--to", kv["diffs_to"], "--dir", planet], env)
    tag = None
    if kv.get("anchors") == "true":
        po = os.path.join(rd, "prepare.out")
        run(py + [s("publish.py"), "prepare", "--repo", REPO, "--run-id", str(run_id)], env | {"GITHUB_OUTPUT": po})
        tag = outputs(po)["tag"]
    for m in matrix:
        rid, mode = m["id"], m.get("mode", "")
        checkout = os.path.join(rd, "checkout")
        shutil.copytree(os.path.join(gh, "repo"), checkout, dirs_exist_ok=True)
        bdir, work, odir = (os.path.join(rd, x) for x in ("builder", "work", "out"))
        run(py + [s("builder_state.py"), "fetch", "--config", cp, "--repo", REPO, "--region", rid, "--pipeline-version", pv,
                  "--dest", bdir, "--mode", mode, "--timestamp", m.get("timestamp", ""), "--root", checkout,
                  "--bin", os.path.join(bins, "rust-maps")], env)
        if planet:
            shutil.copytree(planet, os.path.join(bdir, "diffs"), dirs_exist_ok=True)
        cmd = py + [s("build_region.py"), "--config", cp, "--region", rid, "--sources", ",".join(m["sources"]), "--bin-dir", bins,
                    "--pipeline-version", pv, "--work", work, "--out", odir, "--builder-dir", bdir, "--wrap", a.wrap]
        if mode:
            cmd += ["--mode", mode, "--replication", m["replication"], "--to-seq", str(m["sequence"]), "--api-budget", kv.get("api_budget", "20"),
                    "--api-pending-budget", str(m.get("api_pending", 0))]
            if planet:
                cmd += ["--diffs-provided"]
        p = run(cmd, env, check=False)
        if p.returncode == 3:
            print(f"{rid}: skipped (no OSM state for an hourly build)")
            continue
        if p.returncode == 4:
            print(f"{rid}: no changes since the head: nothing published (diffs kept)")
            run(py + [s("builder_state.py"), "save", "--config", cp, "--repo", REPO, "--region", rid, "--state", os.path.join(work, "builder-state"),
                      "--osm-state", os.path.join(bdir, "state"), "--diffs", os.path.join(bdir, "diffs"),
                      "--manifest", os.path.join(odir, f"{rid}.manifest.json")], env)
            continue
        if p.returncode:
            sys.exit(f"{rid}: build failed")
        if mode == "hourly":
            run(py + [s("hourly.py"), "upload", "--repo", REPO, "--region", rid, "--dir", odir], env)
        else:
            run(py + [s("publish.py"), "upload", "--repo", REPO, "--tag", tag, "--region", rid, "--dir", odir], env)
        run(py + [s("builder_state.py"), "save", "--config", cp, "--repo", REPO, "--region", rid, "--state", os.path.join(work, "builder-state"),
                  "--osm-state", os.path.join(bdir, "state"), "--diffs", os.path.join(bdir, "diffs"),
                  "--manifest", os.path.join(odir, f"{rid}.manifest.json")], env)
        if mode == "hourly":
            run(py + [s("hourly.py"), "publish", "--repo", REPO, "--region", rid, "--node", os.path.join(odir, f"{rid}.node.json")], env)
    if tag:
        dist = os.path.join(rd, "dist")
        am = kv.get("anchor_matrix") or kv["matrix"]
        fo = os.path.join(rd, "finalize.out")
        run(py + [s("publish.py"), "finalize", "--repo", REPO, "--tag", tag, "--matrix", am, "--out", dist], env | {"GITHUB_OUTPUT": fo})
        if outputs(fo).get("published") == "true":
            run(py + [s("update_latest.py"), "--dir", dist, "--repo", REPO, "--tag", tag], env)
            run(py + [s("publish.py"), "prune", "--repo", REPO, "--config", cp, "--current-tag", tag], env)
    print(f"run {run_id} done")


if __name__ == "__main__":
    main()
