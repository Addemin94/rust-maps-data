#!/usr/bin/env python3
"""The map builds' schedule (.github/workflows/schedule.yml): a cheap gate run every 30 minutes
that dispatches build-maps.yml once per 6-hour UTC slot (00, 06, 12, 18).

Why not a 6-hourly cron on build-maps itself: GitHub's scheduled events are best effort, and
from 2026-12-12 to 12-14 the cron `17 0,6,12,18 * * *` fired about once a day (03:45, 07:32,
14:44 UTC: ticks dropped, the rest late; no run was cancelled or skipped by the concurrency
group). With a tick every 30 minutes a dropped one only means the next tick dispatches.

  schedule.py [--repo R] [--workflow build-maps.yml] [--dry-run]

Dispatches (`gh workflow run`, inputs at their defaults: a normal run, not forced) when all hold:
  * no build-maps or bases run is queued, waiting or in progress (they share the concurrency
    group `build-maps`; a dispatch then would only wait, and could replace a pending run);
  * the current slot has no build yet: the newest data of any region in latest.json (read
    through the API, not the cached raw file: `head.timestamp`, else `timestamp`, the planet
    diffs' time the build rolled to) is older than the slot's start (a run dispatched late in a
    slot, with data from before the next slot, does not use up the next slot);
  * this gate has not dispatched a run in this slot already (a run that failed or published
    nothing is retried in the next slot, not every 30 minutes).
Prints the decision and why; with --dry-run it only prints.
"""

import argparse
import datetime as dt
import json
import os
import subprocess
import sys

SLOT_HOURS = 6
ACTIVE = {"queued", "in_progress", "waiting", "pending", "requested"}
GATE_ACTOR = "github-actions[bot]"


def parse_time(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def slot_start(now):
    return now.replace(hour=now.hour - now.hour % SLOT_HOURS, minute=0, second=0, microsecond=0)


def last_data(latest):
    """The newest data time (replication timestamp) of any region in latest.json, or None."""
    times = []
    for e in (latest.get("regions") or {}).values():
        t = parse_time(((e.get("head") or {}).get("timestamp")) or e.get("timestamp"))
        if t:
            times.append(t)
    return max(times) if times else None


def decide(now, latest, runs):
    """(dispatch: bool, why). `runs`: recent runs of build-maps and bases
    [{workflow, status, event, actor, created_at}]."""
    start = slot_start(now)
    active = [r for r in runs if r["status"] in ACTIVE]
    if active:
        return False, f"a {active[0]['workflow']} run is {active[0]['status']} (created {active[0]['created_at']})"
    last = last_data(latest)
    if last is not None and last >= start:
        return False, f"slot {start:%Y-%m-%dT%H}Z already built (newest region data {last:%Y-%m-%dT%H:%M}Z)"
    mine = [r for r in runs if r["workflow"] == "build-maps" and r["event"] == "workflow_dispatch" and r["actor"] == GATE_ACTOR
            and parse_time(r["created_at"]) >= start]
    if mine:
        return False, f"slot {start:%Y-%m-%dT%H}Z: already dispatched a run at {mine[0]['created_at']} (it built nothing new); next slot"
    return True, f"slot {start:%Y-%m-%dT%H}Z has no build yet (newest region data {last:%Y-%m-%dT%H:%M}Z)" if last else \
        f"slot {start:%Y-%m-%dT%H}Z: no region build in latest.json"


def gh_json(args):
    p = subprocess.run(["gh", *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])}: {p.stderr.strip()}")
    return json.loads(p.stdout)


def recent_runs(repo, workflow, name):
    r = gh_json(["api", f"repos/{repo}/actions/workflows/{workflow}/runs?per_page=30"])
    return [{"workflow": name, "status": x["status"], "event": x["event"], "created_at": x["created_at"],
             "actor": (x.get("triggering_actor") or x.get("actor") or {}).get("login", "")} for x in r.get("workflow_runs") or []]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=os.environ.get("DATA_REPO", "Addemin94/rust-maps-data"))
    ap.add_argument("--workflow", default="build-maps.yml")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    now = dt.datetime.now(dt.timezone.utc)
    runs = recent_runs(a.repo, a.workflow, "build-maps") + recent_runs(a.repo, "bases.yml", "bases")
    # Through the API (the raw media type: also over 1 MB), not raw.githubusercontent.com's cache.
    latest = gh_json(["api", "-H", "Accept: application/vnd.github.raw", f"repos/{a.repo}/contents/latest.json"])
    go, why = decide(now, latest, runs)
    print(f"{now:%Y-%m-%dT%H:%M}Z: {'dispatch' if go else 'nothing to do'}: {why}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"**{'Dispatched build-maps' if go else 'No dispatch'}**: {why}\n")
    if go and not a.dry_run:
        p = subprocess.run(["gh", "workflow", "run", a.workflow, "--repo", a.repo], capture_output=True, text=True)
        if p.returncode != 0:
            sys.exit(f"dispatch failed: {p.stderr.strip()}")
        print("dispatched")


if __name__ == "__main__":
    main()
