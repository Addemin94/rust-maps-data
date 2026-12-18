#!/usr/bin/env python3
"""The map builds' schedule (.github/workflows/schedule.yml): a cheap gate run every 30 minutes
that dispatches build-maps.yml once per UTC slot: 6 hours by default (00, 06, 12, 18), or
--slot-hours (a divisor of 24; a data repo of a hub: 24, daily) starting --offset-hours after
midnight (so the repos of a hub do not all build at once).

Why not a 6-hourly cron on build-maps itself: GitHub's scheduled events are best effort, and
from 2026-12-12 to 12-14 the cron `17 0,6,12,18 * * *` fired about once a day (03:45, 07:32,
14:44 UTC: ticks dropped, the rest late; no run was cancelled or skipped by the concurrency
group). With a tick every 30 minutes a dropped one only means the next tick dispatches.

  schedule.py [--repo R] [--workflow build-maps.yml] [--slot-hours 6] [--offset-hours 0]
              [--binaries-repo R] [--bases-days N] [--dry-run]

Dispatches (`gh workflow run`, inputs at their defaults: a normal run, not forced) when all hold:
  * no build-maps or bases run is queued, waiting or in progress (they share the concurrency
    group `build-maps`; a dispatch then would only wait, and could replace a pending run);
  * the current slot has no build yet: the newest data of any region in latest.json (read
    through the API, not the cached raw file: `head.timestamp`, else `timestamp`, the planet
    diffs' time the build rolled to) is older than the slot's start (a run dispatched late in a
    slot, with data from before the next slot, does not use up the next slot);
  * this gate has not dispatched a run in this slot already (a run that failed or published
    nothing is retried in the next slot, not every 30 minutes).
Otherwise, with --binaries-repo (where the bin-* releases are: a hub), a newer published bin-*
release than any region of latest.json was built with is announced once: a run with
`pipeline_only` (only the regions whose pipeline_version changes are rebuilt) and
`binaries_seen` set to its tag, which names the run (`Build maps for <tag>`), so the gate sees
it was dispatched. (A single repo gets the `binaries-released` repository_dispatch instead.)
With --bases-days N (a data repo whose regions are cut from a continent extract), first of all:
when the newest successful bases.yml run is more than N days old, bases.yml is dispatched with
`if_newer` (it re-cuts the regions only when osm.fr's continent extract is newer than their
bases, else downloads nothing). A repo whose bases never ran gets none automatically (the first
is run by hand).
Prints the decision and why; with --dry-run it only prints.
"""

import argparse
import datetime as dt
import json
import os
import subprocess
import sys

SLOT_HOURS = 6
RUN_FOR = "Build maps for "
ACTIVE = {"queued", "in_progress", "waiting", "pending", "requested"}
GATE_ACTOR = "github-actions[bot]"


def parse_time(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")) if s else None


def slot_start(now, hours=SLOT_HOURS, offset=0):
    """The start of the slot `now` is in: slots of `hours` from `offset` hours after midnight UTC."""
    t = now - dt.timedelta(hours=offset)
    t = t.replace(hour=t.hour - t.hour % hours, minute=0, second=0, microsecond=0)
    return t + dt.timedelta(hours=offset)


def last_data(latest):
    """The newest data time (replication timestamp) of any region in latest.json, or None."""
    times = []
    for e in (latest.get("regions") or {}).values():
        t = parse_time(((e.get("head") or {}).get("timestamp")) or e.get("timestamp"))
        if t:
            times.append(t)
    return max(times) if times else None


def decide(now, latest, runs, hours=SLOT_HOURS, offset=0):
    """(dispatch: bool, why). `runs`: recent runs of build-maps and bases
    [{workflow, status, event, actor, created_at, title}]."""
    start = slot_start(now, hours, offset)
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


def bases_due(now, runs, days):
    """(due: bool, why) for the periodic re-cut: the newest successful bases run is older than
    `days`. None ran successfully: not due (the first is run by hand)."""
    if days <= 0:
        return False, "no periodic bases"
    ok = [parse_time(r["created_at"]) for r in runs if r["workflow"] == "bases" and r.get("conclusion") == "success"]
    if not ok:
        return False, "no successful bases run yet (the first is run by hand)"
    last = max(ok)
    if now - last < dt.timedelta(days=days):
        return False, f"bases from {last:%Y-%m-%d} (every {days} days)"
    return True, f"bases due: the last ran {last:%Y-%m-%d}, more than {days} days ago"


def used_binaries(latest):
    """The bin-* tags the regions of latest.json were built with."""
    return {((e.get("binaries") or {}).get("tag")) for e in (latest.get("regions") or {}).values()} - {None}


def new_binaries(newest, latest, runs):
    """The tag to announce (newest published bin-* release, not used by any region of latest.json
    and not announced by a run yet), or None."""
    if not newest or not (latest.get("regions") or {}) or newest in used_binaries(latest):
        return None
    if any(r.get("title") == RUN_FOR + newest for r in runs):
        return None
    return newest


def newest_binaries(repo):
    """The newest published (not draft, not prerelease) bin-* release of `repo`, or None."""
    for r in gh_json(["api", f"repos/{repo}/releases?per_page=30"]):
        if r["tag_name"].startswith("bin-") and not r.get("draft") and not r.get("prerelease"):
            return r["tag_name"]
    return None


def gh_json(args):
    p = subprocess.run(["gh", *args], capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])}: {p.stderr.strip()}")
    return json.loads(p.stdout)


def recent_runs(repo, workflow, name):
    r = gh_json(["api", f"repos/{repo}/actions/workflows/{workflow}/runs?per_page=30"])
    return [{"workflow": name, "status": x["status"], "conclusion": x.get("conclusion"), "event": x["event"], "created_at": x["created_at"],
             "title": x.get("display_title") or "",
             "actor": (x.get("triggering_actor") or x.get("actor") or {}).get("login", "")} for x in r.get("workflow_runs") or []]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default=os.environ.get("DATA_REPO", "Addemin94/rust-maps-data"))
    ap.add_argument("--workflow", default="build-maps.yml")
    ap.add_argument("--slot-hours", type=int, default=SLOT_HOURS, help="a divisor of 24")
    ap.add_argument("--offset-hours", type=int, default=0)
    ap.add_argument("--binaries-repo", default="", help="announce new bin-* releases of this repo (a hub)")
    ap.add_argument("--bases-days", type=int, default=0, help="re-cut the regions' bases (bases.yml, if_newer) every N days; 0: never")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.slot_hours < 1 or 24 % a.slot_hours or not 0 <= a.offset_hours < 24:
        sys.exit("--slot-hours must divide 24, --offset-hours be 0..23")
    now = dt.datetime.now(dt.timezone.utc)
    runs = recent_runs(a.repo, a.workflow, "build-maps") + recent_runs(a.repo, "bases.yml", "bases")
    # Through the API (the raw media type: also over 1 MB), not raw.githubusercontent.com's cache.
    latest = gh_json(["api", "-H", "Accept: application/vnd.github.raw", f"repos/{a.repo}/contents/latest.json"])
    workflow, fields = a.workflow, []
    due, why_bases = bases_due(now, runs, a.bases_days)
    if due and not any(r["status"] in ACTIVE for r in runs):
        go, why, workflow, fields = True, why_bases, "bases.yml", ["-f", "if_newer=true"]
    else:
        go, why = decide(now, latest, runs, a.slot_hours, a.offset_hours)
    if not go and a.binaries_repo and not any(r["status"] in ACTIVE for r in runs):
        tag = new_binaries(newest_binaries(a.binaries_repo), latest, runs)
        if tag:
            go, why, fields = True, f"new binaries {tag} (no region built with them yet)", ["-f", "pipeline_only=true", "-f", f"binaries_seen={tag}"]
    print(f"{now:%Y-%m-%dT%H:%M}Z: {'dispatch' if go else 'nothing to do'}: {why}")
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(f"**{'Dispatched ' + workflow if go else 'No dispatch'}**: {why}\n")
    if go and not a.dry_run:
        p = subprocess.run(["gh", "workflow", "run", workflow, "--repo", a.repo, *fields], capture_output=True, text=True)
        if p.returncode != 0:
            sys.exit(f"dispatch failed: {p.stderr.strip()}")
        print("dispatched")


if __name__ == "__main__":
    main()
