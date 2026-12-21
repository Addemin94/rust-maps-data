#!/usr/bin/env python3
"""Publish built regions as a GitHub Release in this repo (build-maps.yml), prune old ones.

The build jobs upload straight into a draft release; nothing goes through Actions artifacts.
Drafts are invisible to the public, and a release is only un-drafted after every region in it
was verified, so a failed or cancelled run never leaves a published, incomplete release.

  publish.py prepare --run-id N [--attempt N] [--dry-run]
      Deletes stale drafts (older than a day), then creates the draft release
      `data-YYYY-MM-DD-r<run_id>` (`-<attempt>` appended for a re-run). Writes `tag=` to
      $GITHUB_OUTPUT. --dry-run creates nothing and outputs `dry-run-YYYY-MM-DD-r<run_id>`.

  publish.py upload --tag T --dir OUT --region ID [--dry-run]
      Uploads one region's build outputs (OUT/<id>.manifest.json lists them) to the draft T:
      the data files and the coverage polygon (<id>.coverage.geojson, when the manifest has
      `coverage`), then <id>.sha256, then <id>.manifest.json last (a region is complete only
      when its manifest is there). Every file is retried up to 4 times and checked against the
      local size and sha256 (asset digest). On failure the region's assets are deleted again.
      On success the local data files and coverage file are deleted (the manifest and .sha256 stay).
      --dry-run prints what would be uploaded.

  publish.py discard-region --tag T --region ID
      Deletes the region's assets from T if T is still a draft (failure / cancel cleanup).

  publish.py finalize --tag T --matrix JSON --out DIST [--dry-run --from DIR]
      For every region of the build matrix, checks the draft's assets: manifest present, its
      .sha256 lists exactly the manifest's files (plus its `coverage` file, if any) with the same
      hashes, every file present with the manifest's size (and sha256 digest). Incomplete regions' assets (and stray assets) are
      deleted. No complete region: the draft is deleted, a warning printed, `published=false`.
      Otherwise writes DIST/<id>.manifest.json (for update_latest.py), DIST/manifest.json,
      DIST/SHA256SUMS and DIST/release-notes.md, uploads manifest.json + SHA256SUMS, sets the
      title and notes and un-drafts the release (`published=true`).
      --dry-run reads the regions' manifests from --from DIR instead of the release and writes
      nothing to GitHub (preview).

  publish.py discard --tag T
      Failure / cancel cleanup of the publish job: deletes T if it is a draft, or if it was
      published but latest.json does not point any region at it (and then its tag too).
      A release that latest.json references is left alone.

  publish.py prune [--keep 4] [--dry-run]
      Keeps the newest N releases per region (a release's regions are its <id>.manifest.json
      assets). A release is deleted only when it is outside the newest N of every region it
      holds AND no region in the data repo's latest.json points at it. Drafts older than a day
      (left by killed runs) are deleted too.

  publish.py prune-binaries [--keep 5] [--in-use TAG] [--dry-run]
      Keeps the newest N published `bin-*` (prebuilt binaries) releases. Never deletes one that
      latest.json references (regions.<id>.binaries.tag), the one this run used (--in-use), or
      one pinned in pipeline/regions.json ("binaries"). Drafts are left alone.

Uses `gh` (GH_TOKEN = the workflow's GITHUB_TOKEN with contents: write). With --dry-run nothing
is written; reads fall back to the public, unauthenticated API when `gh` is not usable.

API budget: the GITHUB_TOKEN has ~1,000 REST requests per hour for the whole repository, shared by
every region job of a run. Published release assets are therefore downloaded from their public
URLs (https://github.com/<repo>/releases/download/<tag>/<name>: no token, not counted;
`download_release_asset`), only draft assets through the API; a release's assets come from the
release object itself (one request, `list_assets`). A transient failure (rate limit, 5xx,
timeout, connection error) raises `TransientError`: callers let it fail the job (the next run
retries) instead of treating it as "missing"; HTTP 404 raises `MissingAsset`.
"""

import argparse
import base64
import datetime as dt
import glob
import hashlib
import json
import os
import http.client
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import split  # noqa: E402  (bundles, files over GitHub's asset limit)

ATTRIBUTION = "© OpenStreetMap contributors, ODbL 1.0"
KINDS = ("hxb", "route", "areas", "search")
COMBINED = ("manifest.json", "SHA256SUMS")
STALE_DRAFT_S = 24 * 3600
RETRY_SLEEP = [10, 30, 60]  # between upload attempts (tests set this to zeros)
DL_RETRY_SLEEP = [5, 20, 60]  # between attempts of a public download (tests set this to zeros)
UA = "rust-maps-data-pipeline/1 (+https://github.com/Addemin94/rust-maps-data)"


# ---- errors ----

class TransientError(RuntimeError):
    """A failure a later run will likely not see: an API rate limit (HTTP 403 / 429), a server
    error (5xx), a timeout or a connection error. Never to be read as "missing": it fails the job
    and the next run retries (a fallback such as a fresh epoch would cost every client a full
    download)."""


class MissingAsset(RuntimeError):
    """A release asset (or release) that is not there: HTTP 404 / 410."""


# "unexpected end of JSON input": gh's whole message for an error status with an empty body (a
# GitHub 5xx seen 2026-12-17: `HTTP 500`, Content-Length 0; the write had often been done).
_TRANSIENT_GH = re.compile(r"rate limit|HTTP (?:408|429|5\d\d)|timed? ?out|connection (?:reset|refused|closed)|\bEOF\b|"
                           r"TLS handshake|no such host|temporary failure|server error|try again later|"
                           r"unexpected end of JSON input", re.I)


def transient_gh(stderr):
    """True when a failed `gh` call's stderr names a transient cause (rate limit, 429, 5xx, network)."""
    return bool(_TRANSIENT_GH.search(stderr or ""))


def is_transient(e):
    """True for errors worth retrying later: TransientError, HTTP 408 / 429 / 5xx, HTTP 403 for a
    rate limit, timeouts and connection errors. HTTP 404 and corrupt data are not."""
    if isinstance(e, TransientError):
        return True
    if isinstance(e, MissingAsset):
        return False
    if isinstance(e, urllib.error.HTTPError):
        if e.code in (408, 429) or e.code >= 500:
            return True
        if e.code == 403:
            hdrs = e.headers or {}
            return hdrs.get("X-RateLimit-Remaining") == "0" or bool(hdrs.get("Retry-After")) or "rate limit" in str(e.reason or "").lower()
        return False
    return isinstance(e, (urllib.error.URLError, TimeoutError, socket.timeout, ConnectionError, http.client.HTTPException))


# ---- GitHub API helpers (shared shape with update_latest.py; scripts stay standalone for python3 -I) ----

# ---- rate limits ----

RATE_WAIT_MAX = 150  # s: a rate limit is waited out only when it resets this soon; else fail fast
SECONDARY_WAIT = 60  # s: a secondary rate limit (requests left, too many at once) is waited out once


def rate_limit_status():
    """(remaining, reset as epoch seconds) of the token's core REST limit, from `gh api
    rate_limit` (that endpoint does not count against it), or None when unknown."""
    try:
        p = subprocess.run(["gh", "api", "rate_limit"], capture_output=True, text=True, timeout=30)
        if p.returncode == 0:
            c = json.loads(p.stdout)["resources"]["core"]
            return int(c["remaining"]), int(c["reset"])
    except Exception:
        pass
    return None


def rate_limit_pause(what, remaining=None, reset=None, retry_after=None):
    """Called after a request hit a rate limit. Sleeps when the limit lifts within RATE_WAIT_MAX
    seconds (the caller retries once); otherwise raises TransientError naming the reset time."""
    now = time.time()
    if retry_after is None and reset is None:
        st = rate_limit_status()
        if st:
            remaining, reset = st
    if retry_after is not None:
        wait = retry_after
    elif remaining == 0 and reset:
        wait = reset - now + 5
    else:  # a secondary limit (requests left) or nothing known
        wait = SECONDARY_WAIT
    if wait > RATE_WAIT_MAX:
        until = time.strftime("%H:%M UTC", time.gmtime(now + wait))
        raise TransientError(f"{what}: GitHub API rate limited until {until} (more than {RATE_WAIT_MAX} s away: not waiting; "
                             "the next run retries)")
    print(f"::warning::{what}: GitHub API rate limited; waiting {max(1, wait):.0f} s for the reset", flush=True)
    time.sleep(max(1, wait))


def _gh_rate_limited(stderr):
    """(rate limited?, remaining, reset). `gh release upload/download` report a rate-limited
    release lookup as "release not found": a 403 / not-found is checked against the limit."""
    if re.search(r"rate limit", stderr or "", re.I):
        return True, None, None
    if re.search(r"release not found|HTTP 403", stderr or "", re.I):
        st = rate_limit_status()
        if st and st[0] == 0:
            return True, st[0], st[1]
    return False, None, None


def _gh_run(args, input_=None, text=True):
    """Runs gh; a rate-limited call is retried once after a short wait for the reset, or raises
    TransientError ("rate limited until HH:MM UTC") when the reset is far."""
    what = f"gh {' '.join(args[:4])}"
    for attempt in (1, 2):
        p = subprocess.run(["gh", *args], input=input_, capture_output=True, text=text)
        if p.returncode == 0:
            return p
        err = p.stderr if text else p.stderr.decode("utf-8", "replace")
        limited, remaining, reset = _gh_rate_limited(err)
        if not limited:
            return p
        if attempt == 2:
            raise TransientError(f"{what}: GitHub API rate limited: {err.strip()[-300:]}")
        rate_limit_pause(what, remaining, reset)
    return p


def gh(args, input_=None, check=True):
    """Runs gh. A rate limit raises TransientError even with check=False (see _gh_run)."""
    p = _gh_run(args, input_)
    if check and p.returncode != 0:
        err = TransientError if transient_gh(p.stderr) else RuntimeError
        raise err(f"gh {' '.join(args[:4])}: exit {p.returncode}: {p.stderr.strip()}")
    return p


def gh_bytes(args):
    p = _gh_run(args, text=False)
    if p.returncode != 0:
        msg = p.stderr.decode("utf-8", "replace").strip()
        err = MissingAsset if "HTTP 404" in msg else TransientError if transient_gh(msg) else RuntimeError
        raise err(f"gh {' '.join(args[:4])}: exit {p.returncode}: {msg}")
    return p.stdout


def api_get(path):
    """GET https://api.github.com/<path> as JSON; None on 404. Raises TransientError for a rate
    limit / server / network failure."""
    try:
        p = gh(["api", "-H", "Accept: application/vnd.github+json", path], check=False)
        if p.returncode == 0:
            return json.loads(p.stdout)
        if "HTTP 404" in p.stderr:
            return None
        err = p.stderr.strip()
    except FileNotFoundError:
        err = "gh not installed"
    if transient_gh(err):
        raise TransientError(f"GET {path}: gh failed ({err})")
    # Fallback: public, unauthenticated API (read-only; fine for a public data repo).
    try:
        req = urllib.request.Request(f"https://api.github.com/{path}", headers={"Accept": "application/vnd.github+json", "User-Agent": UA})
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        cls = TransientError if transient_gh(err) or is_transient(e) else RuntimeError
        raise cls(f"GET {path}: gh failed ({err}); public API HTTP {e.code}")
    except Exception as e:
        if transient_gh(err) or is_transient(e):
            raise TransientError(f"GET {path}: gh failed ({err}); public API: {e}") from e
        raise


def api_write(method, path, body=None, check=True):
    args = ["api", "-X", method, "-H", "Accept: application/vnd.github+json", path]
    if body is not None:
        args += ["--input", "-"]
    p = gh(args, input_=json.dumps(body) if body is not None else None, check=check)
    return json.loads(p.stdout) if p.returncode == 0 and p.stdout.strip() else None


def paged(path):
    out, page = [], 1
    sep = "&" if "?" in path else "?"
    while True:
        batch = api_get(f"{path}{sep}per_page=100&page={page}") or []
        out += batch
        if len(batch) < 100:
            return out
        page += 1


def list_releases(repo):
    """All releases; drafts are included when the token can write the repo."""
    return paged(f"repos/{repo}/releases")


def find_release(repo, tag):
    """The release (draft or not) with this tag name, or None. Tags are unique per run."""
    hits = [r for r in list_releases(repo) if r["tag_name"] == tag]
    if len(hits) > 1:
        raise RuntimeError(f"{len(hits)} releases with tag {tag} in {repo}")
    return hits[0] if hits else None


def list_assets(repo, rel_id):
    """A release's assets, from the release object: one request (the asset listing endpoint takes
    one per 100 assets; the object holds them all: checked against the listing at 555 assets)."""
    r = api_get(f"repos/{repo}/releases/{rel_id}")
    return list((r or {}).get("assets") or [])


def download_asset(repo, asset_id):
    """An asset's bytes through the API (counts against the API budget; drafts need it)."""
    return gh_bytes(["api", "-H", "Accept: application/octet-stream", f"repos/{repo}/releases/assets/{asset_id}"])


def upload_asset(repo, rel, path, name=None, have=None):
    """Uploads `path` as asset `name` of the release `rel` (by its id: no tag lookup, unlike `gh
    release upload <tag>`) through the uploads endpoint: one request, answered with the new asset
    (state, size, digest). An asset of that name in `have` (the release's assets, when known) is
    deleted first; when GitHub still reports one (HTTP 422), the assets are listed and it is
    replaced. Rate limits: see _gh_run."""
    name = name or os.path.basename(path)
    url = f"https://uploads.github.com/repos/{repo}/releases/{rel['id']}/assets?name={urllib.parse.quote(name, safe='')}"
    for x in have or []:
        if x["name"] == name:
            delete_asset(repo, x)
    for attempt in (1, 2):
        p = gh(["api", "-X", "POST", "-H", "Content-Type: application/octet-stream", url, "--input", path], check=False)
        if p.returncode == 0:
            return json.loads(p.stdout)
        if attempt == 1 and ("HTTP 422" in p.stderr or "already_exists" in p.stderr):
            for x in list_assets(repo, rel["id"]):
                if x["name"] == name:
                    delete_asset(repo, x)
            continue
        break
    err = TransientError if transient_gh(p.stderr) else RuntimeError
    raise err(f"upload {name} to release {rel.get('tag_name', rel['id'])}: exit {p.returncode}: {p.stderr.strip()[-300:]}")


def release_url(repo, tag, name):
    """The public download URL of a published release's asset. RELEASES_DOWNLOAD_BASE replaces
    https://github.com/<repo>/releases/download (a local mirror: scripts/tests/fake_gh.py serve)."""
    base = (os.environ.get("RELEASES_DOWNLOAD_BASE") or f"https://github.com/{repo}/releases/download").rstrip("/")
    return f"{base}/{urllib.parse.quote(tag, safe='')}/{urllib.parse.quote(name, safe='')}"


def open_url(url, timeout):
    """urlopen with the pipeline's User-Agent (redirects followed); tests replace it."""
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=timeout)


def http_get(url, dest=None, timeout=300):
    """GET a public URL into `dest` (written via dest.part) or as bytes. Transient failures (5xx,
    429, a rate-limit 403, timeouts, connection errors, a short body) are retried with backoff
    (DL_RETRY_SLEEP), then raise TransientError (any 403: a published asset is public); HTTP
    404 / 410 raise MissingAsset; other HTTP errors RuntimeError."""
    last = None
    for attempt in range(len(DL_RETRY_SLEEP) + 1):
        try:
            with open_url(url, timeout) as r:
                want = r.headers.get("Content-Length") if r.headers else None
                if dest is None:
                    body = r.read()
                    got = len(body)
                else:
                    with open(dest + ".part", "wb") as f:
                        shutil.copyfileobj(r, f, 1 << 20)
                        got = f.tell()
                if want is not None and got != int(want):
                    raise TransientError(f"short body: {got} of {want} bytes")
            if dest is None:
                return body
            os.replace(dest + ".part", dest)
            return dest
        except urllib.error.HTTPError as e:
            e.close()
            if e.code in (404, 410):
                raise MissingAsset(f"{url}: HTTP {e.code}") from None
            if not (e.code == 403 or is_transient(e)):  # a published asset is never forbidden: a limit
                raise RuntimeError(f"{url}: HTTP {e.code}") from None
            last = f"HTTP {e.code}"
        except Exception as e:
            if not is_transient(e):
                raise
            last = str(e) or type(e).__name__
        if attempt < len(DL_RETRY_SLEEP):
            print(f"  {url}: {last}; retrying in {DL_RETRY_SLEEP[attempt]} s", flush=True)
            time.sleep(DL_RETRY_SLEEP[attempt])
    if dest is not None and os.path.exists(dest + ".part"):
        os.remove(dest + ".part")
    raise TransientError(f"{url}: {last} (after {len(DL_RETRY_SLEEP) + 1} attempts)")


def download_release_asset(repo, rel, name, dest=None):
    """An asset of `rel` (a release object, or a tag string for a published release) into dest,
    or its bytes: a published release's from its public URL (no API request), a draft's through
    the API. Raises MissingAsset when the release has no such asset."""
    tag = rel if isinstance(rel, str) else rel["tag_name"]
    if isinstance(rel, dict) and rel.get("draft"):
        a = next((x for x in rel.get("assets") or [] if x["name"] == name), None)
        if a is None:
            raise MissingAsset(f"draft {tag} has no asset {name}")
        b = download_asset(repo, a["id"])
        if dest is None:
            return b
        with open(dest, "wb") as f:
            f.write(b)
        return dest
    return http_get(release_url(repo, tag, name), dest)


def delete_asset(repo, asset):
    api_write("DELETE", f"repos/{repo}/releases/assets/{asset['id']}")
    print(f"  deleted asset {asset['name']}")


def delete_release(repo, rel, why):
    api_write("DELETE", f"repos/{repo}/releases/{rel['id']}")
    # A draft has no tag yet; a published release does. 404/422 when there is none: fine.
    p = gh(["api", "-X", "DELETE", f"repos/{repo}/git/refs/tags/{rel['tag_name']}"], check=False)
    print(f"deleted {'draft ' if rel.get('draft') else ''}release {rel['tag_name']} ({why})"
          + ("" if p.returncode else " and its tag"))


def latest_json(repo):
    j = api_get(f"repos/{repo}/contents/latest.json")
    return None if j is None else json.loads(base64.b64decode(j["content"]))


def gh_output(**kv):
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


def step_summary(text):
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a") as f:
            f.write(text)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(8 << 20):
            h.update(chunk)
    return h.hexdigest()


def human_mb(n):
    return f"{n / 1e6:.1f} MB"


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def parse_time(s):
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def region_asset_re(rid):
    """Every asset name a region's build job uploads: <id>.<tol>.hxb .route .areas .search .coverage.geojson
    .cuts.json (cut set regions) .sha256 .manifest.json, and patches from earlier releases
    (<id>.<tol>.from-<sha12>.patch, <id>.route.from-<sha12>.patch, ...)."""
    return re.compile(rf"^{re.escape(rid)}\.(?:(?:[0-9a-z]+\.hxb|route|areas|search|tar\.zst)(?:\.part[0-9]{{3}})?|coverage\.geojson|cuts\.json|sha256|manifest\.json"
                      rf"|(?:[0-9a-z]+|route|areas|search)\.from-[0-9a-f]{{12}}\.patch)$")


def region_set(m):
    """The files a region's .sha256 lists: the manifest's bundle of its data files (older builds:
    the four data files themselves), plus its coverage
    polygon when the manifest has `coverage` (newer builds; it is not in `files`, so older
    clients reading `files` as data kinds are unaffected). [{name, size, sha256}]."""
    # A file over GitHub's asset limit is published as its parts (scripts/split.py).
    out = split.full_assets(m)
    # Patches from earlier releases (files[].patches; rust-maps patch build / builder).
    out += [{"name": p["name"], "size": p["size"], "sha256": p["sha256"]} for fe in m["files"] for p in fe.get("patches") or []]
    c = m.get("coverage")
    if c:
        out.append({"name": c["name"], "size": c["size"], "sha256": c["sha256"]})
    k = m.get("cut")  # the cut set file of a region built for cross-border routing
    if k:
        out.append({"name": k["name"], "size": k["size"], "sha256": k["sha256"]})
    return out


def parse_sums(text):
    out = {}
    for line in text.splitlines():
        if line.strip():
            digest, name = line.split(None, 1)
            out[name.strip().lstrip("*")] = digest.lower()
    return out


# ---- prepare ----

def delete_stale_drafts(repo, rels=None, keep_tag=None, dry_run=False):
    rels = list_releases(repo) if rels is None else rels
    cutoff = now_utc() - dt.timedelta(seconds=STALE_DRAFT_S)
    n = 0
    for r in rels:
        if r.get("draft") and r["tag_name"].startswith("data-") and r["tag_name"] != keep_tag and parse_time(r["created_at"]) < cutoff:
            n += 1
            if dry_run:
                print(f"[dry-run] would delete stale draft {r['tag_name']} (created {r['created_at']})")
            else:
                delete_release(repo, r, f"stale draft from {r['created_at']}")
    return n


def make_tag(date, run_id, attempt):
    return f"data-{date}-r{run_id}" + (f"-{attempt}" if int(attempt) > 1 else "")


def cmd_prepare(a):
    date = now_utc().strftime("%Y-%m-%d")
    tag = make_tag(date, a.run_id, a.attempt)
    if a.dry_run:
        tag = "dry-run-" + tag[len("data-"):]
        print(f"[dry-run] would delete stale drafts and create the draft release {tag[len('dry-run-'):]} in {a.repo}; using {tag}")
    else:
        rels = list_releases(a.repo)
        delete_stale_drafts(a.repo, rels)
        if any(r["tag_name"] == tag for r in rels):
            sys.exit(f"a release with tag {tag} already exists in {a.repo}")
        rel = api_write("POST", f"repos/{a.repo}/releases", {
            "tag_name": tag, "target_commitish": "main", "draft": True,
            "name": f"Map data {date} (building)",
            "body": f"Draft: build run {a.run_id} attempt {a.attempt} is uploading into this release. "
                    "It is published only after every region in it was verified.",
        })
        print(f"created draft release {tag} (id {rel['id']}) in {a.repo}")
    gh_output(tag=tag)
    print(f"tag: {tag}")


# ---- upload (build job) ----

def region_files(d, rid):
    mpath = os.path.join(d, f"{rid}.manifest.json")
    with open(mpath) as f:
        m = json.load(f)
    if m["region"] != rid:
        sys.exit(f"{mpath}: region {m['region']!r} != {rid!r}")
    plan = []  # (name, size, sha256): data files and coverage, then .sha256, then the manifest last
    for fe in region_set(m):
        p = os.path.join(d, fe["name"])
        if os.path.getsize(p) != fe["size"]:
            sys.exit(f"{fe['name']}: size {os.path.getsize(p)} != manifest {fe['size']}")
        plan.append((fe["name"], fe["size"], fe["sha256"]))
    sums = parse_sums(open(os.path.join(d, f"{rid}.sha256")).read())
    if sums != {fe["name"]: fe["sha256"] for fe in region_set(m)}:
        sys.exit(f"{rid}.sha256 does not match the manifest's files")
    for name in (f"{rid}.sha256", f"{rid}.manifest.json"):
        p = os.path.join(d, name)
        plan.append((name, os.path.getsize(p), sha256_file(p)))
    return m, plan


def asset_ok(asset, size, digest):
    """None when the asset matches, else why not. The digest is checked when GitHub reports one."""
    if asset is None:
        return "missing"
    if asset.get("state") != "uploaded":
        return f"state {asset.get('state')}"
    if asset["size"] != size:
        return f"size {asset['size']} != {size}"
    if asset.get("digest") and digest and asset["digest"] != f"sha256:{digest}":
        return f"digest {asset['digest']} != sha256:{digest}"
    return None


def delete_region_assets(repo, rel, rid):
    pat = region_asset_re(rid)
    gone = 0
    for x in list_assets(repo, rel["id"]):
        if pat.match(x["name"]):
            delete_asset(repo, x)
            gone += 1
    return gone


def cmd_upload(a):
    m, plan = region_files(a.dir, a.region)
    total = sum(s for _, s, _ in plan)
    print(f"{'[dry-run] would upload' if a.dry_run else 'uploading'} {len(plan)} files ({human_mb(total)}) of {a.region} to {a.repo} release {a.tag}:")
    for name, size, digest in plan:
        print(f"  {name:32} {size:>12} bytes {human_mb(size):>10}  sha256 {digest[:16]}…")
    if not a.dry_run:
        rel = find_release(a.repo, a.tag)
        if rel is None:
            sys.exit(f"release {a.tag} not found in {a.repo}")
        if not rel.get("draft"):
            sys.exit(f"release {a.tag} is not a draft any more (published by an earlier attempt?); refusing to upload into it")
        try:
            # One `gh release upload` for all files, then one listing to verify them; only the
            # files that did not arrive intact are retried (few API calls: with ~50 regions per
            # run the GITHUB_TOKEN's hourly request budget matters).
            t0 = time.time()
            todo = list(plan)
            for attempt in range(1, len(RETRY_SLEEP) + 2):
                p = gh(["release", "upload", a.tag, *[os.path.join(a.dir, n) for n, _, _ in todo], "--repo", a.repo, "--clobber"], check=False)
                have = {x["name"]: x for x in list_assets(a.repo, rel["id"])}
                bad = [(n, s_, d, w) for n, s_, d in todo if (w := asset_ok(have.get(n), s_, d))]
                if not bad:
                    break
                why = "; ".join(f"{n}: {w}" for n, _, _, w in bad) + (f" (gh exit {p.returncode}: {p.stderr.strip()[-300:]})" if p.returncode else "")
                if attempt > len(RETRY_SLEEP):
                    raise RuntimeError(f"upload failed after {attempt} attempts: {why}")
                print(f"  attempt {attempt}: {why}; retrying in {RETRY_SLEEP[attempt - 1]} s", flush=True)
                time.sleep(RETRY_SLEEP[attempt - 1])
                todo = [(n, s_, d) for n, s_, d, _ in bad]
            secs = time.time() - t0
            print(f"  uploaded {len(plan)} files ({human_mb(total)} in {secs:.0f} s, {total / 1e6 / max(secs, 0.1):.0f} MB/s)", flush=True)
            # Final check of the whole set after retries (a clobbering retry must not have removed
            # anything); after a first attempt that delivered everything the listing above is it.
            if attempt > 1:
                have = {x["name"]: x for x in list_assets(a.repo, rel["id"])}
            bad = [f"{n}: {w}" for n, s_, d in plan if (w := asset_ok(have.get(n), s_, d))]
            if bad:
                raise RuntimeError("after upload: " + "; ".join(bad))
        except Exception as e:
            print(f"::error::{a.region}: {e}; deleting this region's assets from {a.tag}", flush=True)
            try:
                delete_region_assets(a.repo, rel, a.region)
            except Exception as e2:
                print(f"::warning::cleanup failed ({e2}); the publish job removes incomplete regions", flush=True)
            sys.exit(1)
        print(f"uploaded and verified {len(plan)} files ({human_mb(total)}) in {time.time() - t0:.0f} s")
    gone = [fe["name"] for fe in region_set(m)] + [fe["name"] for fe in m["files"]]
    for n in dict.fromkeys(gone):
        if os.path.exists(os.path.join(a.dir, n)):
            os.remove(os.path.join(a.dir, n))
    print(f"deleted the local data files ({', '.join(dict.fromkeys(gone))})")
    step_summary(f"### {a.region}: {'would upload (dry run)' if a.dry_run else 'uploaded to'} `{a.tag}`\n\n| file | bytes |\n|---|---|\n"
                 + "".join(f"| {n} | {s} |\n" for n, s, _ in plan) + "\n")


def cmd_discard_region(a):
    rel = find_release(a.repo, a.tag)
    if rel is None:
        print(f"release {a.tag} not found; nothing to clean up")
    elif not rel.get("draft"):
        print(f"release {a.tag} is published; not touching it")
    else:
        n = delete_region_assets(a.repo, rel, a.region)
        print(f"removed {n} asset(s) of {a.region} from draft {a.tag}")


# ---- finalize (publish job) ----

def check_region(rid, assets, fetch):
    """(manifest, sums text bytes, manifest bytes, problems) for one region in the release.

    assets: name -> asset dict (name, size, state, digest?); fetch(asset) -> bytes."""
    probs = []
    mname, sname = f"{rid}.manifest.json", f"{rid}.sha256"
    ma, sa = assets.get(mname), assets.get(sname)
    for name, x in ((mname, ma), (sname, sa)):
        if x is None or x.get("state") != "uploaded":
            probs.append(f"{name} {'missing' if x is None else 'state ' + str(x.get('state'))}")
    if probs:
        return None, None, None, probs
    mb, sb = fetch(ma), fetch(sa)
    for name, x, b in ((mname, ma, mb), (sname, sa, sb)):
        if len(b) != x["size"]:
            probs.append(f"{name}: downloaded {len(b)} bytes, asset size {x['size']}")
        if x.get("digest") and x["digest"] != "sha256:" + hashlib.sha256(b).hexdigest():
            probs.append(f"{name}: digest mismatch")
    try:
        m = json.loads(mb)
        sums = parse_sums(sb.decode())
    except Exception as e:
        return None, None, None, probs + [f"unreadable manifest / sha256 ({e})"]
    if m.get("region") != rid:
        probs.append(f"manifest region {m.get('region')!r}")
    if not isinstance(m.get("sequenceNumber"), int) or not isinstance(m.get("timestamp"), str) \
            or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", m["timestamp"]):
        probs.append(f"manifest sequenceNumber / timestamp malformed: {m.get('sequenceNumber')!r} / {m.get('timestamp')!r}")
    kinds = sorted(fe["kind"] for fe in m["files"])
    if kinds != sorted(KINDS):
        probs.append(f"manifest file kinds {kinds}, expected {sorted(KINDS)}")
    cov = m.get("coverage")
    if cov is not None and (not isinstance(cov, dict) or cov.get("name") != f"{rid}.coverage.geojson"
                            or not isinstance(cov.get("size"), int) or not isinstance(cov.get("sha256"), str)):
        return m, sb, mb, probs + [f"manifest coverage malformed: {cov!r}"[:300]]
    want = {fe["name"]: fe["sha256"] for fe in region_set(m)}
    if sums != want:
        probs.append(f"{sname} lists {sorted(sums)}, manifest {sorted(want)} (or hashes differ)")
    for fe in region_set(m):
        if not region_asset_re(rid).match(fe["name"]):
            probs.append(f"unexpected file name {fe['name']}")
        why = asset_ok(assets.get(fe["name"]), fe["size"], fe["sha256"])
        if why:
            probs.append(f"{fe['name']}: {why}")
    return m, sb, mb, probs


EXTRACTORS = {"geofabrik": "[Geofabrik](https://download.geofabrik.de/)",
              "openstreetmap.fr": "[OpenStreetMap France](https://download.openstreetmap.fr/extracts/)",
              "openstreetmap.fr-europe": "[OpenStreetMap France](https://download.openstreetmap.fr/extracts/) (its europe extract, clipped to the country)",
              "openstreetmap.fr-parent": "[OpenStreetMap France](https://download.openstreetmap.fr/extracts/) (its continent extract, clipped to the country)"}


def source_name(m):
    """The source a region's PBF came from (manifests before the field existed: Geofabrik)."""
    s = m.get("source")
    return (s.get("name") if isinstance(s, dict) else None) or "geofabrik"


def notes(tag, ms, repo_code):
    lines = [
        f"Map data release `{tag}`.",
        "",
        f"**Map data {ATTRIBUTION}.** Data from [OpenStreetMap](https://www.openstreetmap.org/copyright), "
        f"extracts by {' and '.join(EXTRACTORS.get(n, n) for n in sorted({source_name(m) for m in ms}))}. This database is made "
        "available under the [Open Database License](https://opendatacommons.org/licenses/odbl/1-0/); see `LICENSE-DATA`.",
        "",
        "| region | OSM data as of | source (sequence) | HXB | routing graph | admin areas | search index | coverage | tolerance | pipeline |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    for m in ms:
        f = {fe["kind"]: fe for fe in m["files"]}
        cell = lambda k: f"`{f[k]['name']}` {human_mb(f[k]['size'])}" if k in f else "-"
        c = m.get("coverage")
        ccell = f"`{c['name']}` {c.get('vertices', '?')} vertices" if c else "-"
        lines.append(
            f"| {m['region']} | {m['timestamp']} | {source_name(m)} ({m['sequenceNumber']}) | {cell('hxb')} | {cell('route')} | {cell('areas')} "
            f"| {cell('search')} | {ccell} | {m['tolerance_m']} m | `{m['pipeline_version']}` |"
        )
    bl = [m for m in ms if m.get("bundle")]
    if bl:
        lines += ["", "The full files of each region are one bundle, `<region>.tar.zst` (the data files and the coverage polygon "
                  "in a tar, `zstd -19 --long=27`; members, sizes and sha256 in `<region>.manifest.json` `bundle`): "
                  + "; ".join(f"{m['region']} {human_mb(m['bundle']['size'])} (of {human_mb(sum(x['size'] for x in m['bundle']['members']))})" for m in bl)
                  + ". `rust-maps fetch` / `update` download and unpack it; **binaries from before the bundles cannot install this "
                  "release** (update `rust-maps`)."]
    pl = [(m["region"], fe["kind"], p) for m in ms for fe in m["files"] for p in fe.get("patches") or []]
    if pl:
        lines += ["", "Patches from earlier releases (`rust-maps update` downloads these instead of the whole files): "
                  + "; ".join(f"{r} {k} `{p['name']}` {human_mb(p['size']) if p['size'] >= 1e6 else f'{p["size"] / 1e3:.1f} kB'}" for r, k, p in pl) + "."]
    shas = sorted({m["code_sha"] for m in ms})
    bins = sorted({(m.get("binaries") or {}).get("tag") or "?" for m in ms})
    fm = ms[0]["formats"]
    lines += [
        "",
        f"Formats: HXB v{fm['hxb']}, routing graph v{fm['route']} (mode a: references the HXB file), "
        f"admin areas v{fm.get('areas', '?')}, search index v{fm.get('search', '?')} (both tied to the HXB). "
        f"Built with the prebuilt binaries {', '.join(f'`{b}`' for b in bins)} ({repo_code} @ {', '.join(s[:12] for s in shas)}). "
        "Each HXB was checked with `hxb-verify`, a smoke route and a smoke search."
        + (" `<region>.coverage.geojson` is the extract polygon of the source used (holes dropped, simplified only "
           "if large, always covering the extract)." if any(m.get("coverage") for m in ms) else ""),
        "",
        "Verify downloads with `sha256sum -c SHA256SUMS --ignore-missing`. Per-region build details are in `<region>.manifest.json`; "
        "the newest release per region is listed in [`latest.json`](../../blob/main/latest.json).",
    ]
    return "\n".join(lines) + "\n"


def dry_assets(d, regions):
    """The assets the build jobs would have uploaded, from their manifests (dry run)."""
    assets, blobs = {}, {}
    for rid in regions:
        mp = os.path.join(d, f"{rid}.manifest.json")
        if not os.path.exists(mp):
            continue
        with open(mp) as f:
            m = json.load(f)
        for fe in region_set(m):
            assets[fe["name"]] = {"id": fe["name"], "name": fe["name"], "size": fe["size"], "state": "uploaded", "digest": f"sha256:{fe['sha256']}"}
        for name in (f"{rid}.sha256", f"{rid}.manifest.json"):
            p = os.path.join(d, name)
            if os.path.exists(p):
                blobs[name] = open(p, "rb").read()
                assets[name] = {"id": name, "name": name, "size": len(blobs[name]), "state": "uploaded"}
    return assets, lambda x: blobs[x["id"]]


def cmd_finalize(a):
    regions = [i["id"] for i in json.loads(a.matrix)["include"]]
    os.makedirs(a.out, exist_ok=True)
    rel = None
    if a.dry_run:
        assets, fetch = dry_assets(a.from_dir, regions) if a.from_dir else ({}, None)
        print(f"[dry-run] checking the assets the build jobs would have uploaded ({len(assets)} files)")
    else:
        rel = find_release(a.repo, a.tag)
        if rel is None:
            sys.exit(f"release {a.tag} not found in {a.repo}")
        if not rel.get("draft"):
            sys.exit(f"release {a.tag} is already published")
        assets = {x["name"]: x for x in list_assets(a.repo, rel["id"])}
        fetch = lambda x: download_asset(a.repo, x["id"])
    print(f"release {a.tag}: {len(assets)} assets; regions in this run: {', '.join(regions)}")

    complete, rows = [], []
    for rid in regions:
        m, sb, mb, probs = check_region(rid, assets, fetch)
        if probs:
            print(f"::warning::{rid}: incomplete in {a.tag}, not published: {'; '.join(probs)}")
            rows.append((rid, "not published: " + "; ".join(probs)))
            continue
        complete.append((m, sb, mb))
        rows.append((rid, "complete: " + ", ".join(f"{fe['name']} {human_mb(fe['size'])}" for fe in region_set(m))))
        print(f"{rid}: complete ({len(region_set(m))} files + manifest + sha256, sizes and hashes match)")

    keep = set()
    for m, _, _ in complete:
        keep |= {fe["name"] for fe in region_set(m)} | {f"{m['region']}.manifest.json", f"{m['region']}.sha256"}
    stray = sorted(n for n in assets if n not in keep and n not in COMBINED)
    if stray:
        print(f"removing {len(stray)} asset(s) of incomplete regions / strays: {', '.join(stray)}")
        for n in stray:
            if a.dry_run:
                print(f"  [dry-run] would delete {n}")
            else:
                delete_asset(a.repo, assets[n])

    if not complete:
        msg = f"no region is complete in {a.tag}; nothing to publish"
        print(f"::warning::{msg}")
        if a.dry_run:
            print(f"[dry-run] would delete the draft {a.tag}")
        else:
            delete_release(a.repo, rel, "no complete region")
        gh_output(published="false")
        step_summary(f"### Release `{a.tag}`: not published\n\n{msg}\n\n" + "".join(f"- {r}: {s}\n" for r, s in rows))
        return

    ms = [m for m, _, _ in complete]
    for m, sb, mb in complete:
        with open(os.path.join(a.out, f"{m['region']}.manifest.json"), "wb") as f:
            f.write(mb)
        with open(os.path.join(a.out, f"{m['region']}.sha256"), "wb") as f:
            f.write(sb)
    date = now_utc().strftime("%Y-%m-%d")
    pvs = sorted({m["pipeline_version"] for m in ms})
    combined = {
        "schema": 1,
        "tag": a.tag,
        "created": now_utc().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "pipeline_version": pvs[0] if len(pvs) == 1 else pvs,
        "attribution": ATTRIBUTION,
        "regions": {m["region"]: m for m in ms},
    }
    with open(os.path.join(a.out, "manifest.json"), "w") as f:
        json.dump(combined, f, indent=2)
        f.write("\n")
    sums = []
    for m, sb, mb in complete:
        sums += [f"{fe['sha256']}  {fe['name']}" for fe in region_set(m)]
        sums += [f"{hashlib.sha256(sb).hexdigest()}  {m['region']}.sha256", f"{hashlib.sha256(mb).hexdigest()}  {m['region']}.manifest.json"]
    sums.append(f"{sha256_file(os.path.join(a.out, 'manifest.json'))}  manifest.json")
    with open(os.path.join(a.out, "SHA256SUMS"), "w") as f:
        f.write("\n".join(sums) + "\n")
    body = notes(a.tag, ms, a.code_repo)
    with open(os.path.join(a.out, "release-notes.md"), "w") as f:
        f.write(body)
    title = release_title(date, [m["region"] for m in ms])

    print(f"tag: {a.tag}\ntitle: {title}\nassets:")
    for line in sums:
        name = line.split("  ", 1)[1]
        size = assets[name]["size"] if name in assets else os.path.getsize(os.path.join(a.out, name))
        print(f"  {name:32} {human_mb(size):>10}")
    print("--- release notes ---\n" + body + "---------------------")
    if a.dry_run:
        print(f"[dry-run] would upload manifest.json + SHA256SUMS, set the title and notes, and publish {a.tag}")
    else:
        for name in COMBINED:
            p = os.path.join(a.out, name)
            gh(["release", "upload", a.tag, p, "--repo", a.repo, "--clobber"])
        have = {x["name"]: x for x in list_assets(a.repo, rel["id"])}
        for name in COMBINED:
            p = os.path.join(a.out, name)
            why = asset_ok(have.get(name), os.path.getsize(p), sha256_file(p))
            if why:
                sys.exit(f"uploaded {name}: {why}")
        missing = [n for n in keep if n not in have]
        if missing:
            sys.exit(f"assets disappeared before publishing: {missing}")
        publish_draft(a.repo, rel, a.tag, title, body)
        print(f"published release {a.tag}: https://github.com/{a.repo}/releases/tag/{a.tag}")
    gh_output(published="true")
    step_summary(f"### Release `{a.tag}`{' (dry run, not published)' if a.dry_run else ''}\n\n"
                 + "".join(f"- {r}: {s}\n" for r, s in rows) + f"\n{body}\n")


PATCH_RETRY_SLEEP = [10, 30, 60, 120]  # between attempts of a release PATCH (tests set this to zeros)


def patch_release(path, body, done):
    """PATCHes a release, retried on transient failures. GitHub can answer a PATCH it carried out
    with a 5xx (2026-12-17: HTTP 500, empty body), so before each retry the release is read and
    `done(release)` decides whether the change is already there. Returns the release."""
    for attempt in range(len(PATCH_RETRY_SLEEP) + 1):
        if attempt:
            time.sleep(PATCH_RETRY_SLEEP[attempt - 1])
            cur = api_get(path)
            if cur and done(cur):
                print(f"  PATCH {path}: already applied (the failed answer was the reply only)", flush=True)
                return cur
        try:
            return api_write("PATCH", path, body)
        except TransientError as e:
            if attempt == len(PATCH_RETRY_SLEEP):
                raise
            print(f"::warning::PATCH {path}: {e}; retrying in {PATCH_RETRY_SLEEP[attempt]} s", flush=True)


# GitHub refuses a release name beyond 1024 characters with a bare "Validation Failed" (HTTP 422):
# a first build of 101 regions (North America, 2026-12-18) named every region in 1282.
TITLE_MAX = 200


def release_title(date, regions):
    """`Map data <date> (<regions>)`, or the region count when the names would make it long."""
    title = f"Map data {date} ({', '.join(regions)})"
    return title if len(title) <= TITLE_MAX else f"Map data {date} ({len(regions)} regions)"


def publish_draft(repo, rel, tag, title, body):
    """Sets the title and notes and un-drafts the release. Every PATCH names tag_name and
    target_commitish: a PATCH of a draft without them can publish it under GitHub's placeholder
    tag `untagged-<hash>` (the first real publish did), so every download URL 404s. Checks the
    published tag and repairs it once; fails if it is still wrong."""
    path = f"repos/{repo}/releases/{rel['id']}"
    keep = {"tag_name": tag, "target_commitish": "main"}
    patch_release(path, keep | {"name": title, "body": body}, lambda r: r.get("name") == title and r.get("body") == body)
    r = patch_release(path, keep | {"draft": False, "make_latest": "true"}, lambda r: not r.get("draft") and r.get("tag_name") == tag)
    if not r or r.get("tag_name") != tag or r.get("draft"):
        got = r.get("tag_name") if r else None
        print(f"::warning::release {rel['id']} published as tag {got!r}, not {tag}; setting the tag again", flush=True)
        r = api_write("PATCH", path, keep)
        if not r or r.get("tag_name") != tag or r.get("draft"):
            sys.exit(f"release {rel['id']}: published with tag {r.get('tag_name') if r else None!r}, expected {tag}")
        if got and got.startswith("untagged-"):
            api_write("DELETE", f"repos/{repo}/git/refs/tags/{got}", check=False)
    return r


def cmd_discard(a):
    rel = find_release(a.repo, a.tag)
    if rel is None:
        print(f"release {a.tag} not found; nothing to clean up")
        return
    if rel.get("draft"):
        delete_release(a.repo, rel, "run failed or was cancelled before publishing")
        return
    lj = latest_json(a.repo) or {}
    users = sorted(r for r, e in (lj.get("regions") or {}).items() if e.get("release") == a.tag)
    if users:
        print(f"release {a.tag} is published and latest.json points {', '.join(users)} at it; leaving it")
    else:
        delete_release(a.repo, rel, "published, but latest.json was not updated to it")


# ---- prune ----

def binaries_in_use(repo):
    """The bin-* tags that the latest.json of `repo` and of every data repo in its index.json name.
    None when neither file is there; exits when a repo of the index has no readable latest.json."""
    index = api_get(f"repos/{repo}/contents/index.json")
    repos = [] if index is None else [e["repo"] for e in json.loads(base64.b64decode(index["content"])).get("repos", [])]
    own = latest_json(repo)
    if own is None and index is None:
        return None
    used = set()
    for lj, name in [(own, repo)] + [(latest_json(r), r) for r in repos]:
        if lj is None:
            if name != repo:
                sys.exit(f"latest.json not found in {name} (listed in index.json); refusing to prune")
            continue
        used |= {(r.get("binaries") or {}).get("tag") for r in (lj.get("regions") or {}).values()} - {None}
    return used


def cmd_prune_binaries(a):
    used = binaries_in_use(a.repo)
    if used is None:
        sys.exit("neither latest.json nor index.json found in the repo; refusing to prune")
    pinned = set(used)
    if a.in_use:
        pinned.add(a.in_use)
    try:
        with open(a.config) as f:
            spec = json.load(f).get("binaries", "latest")
        if spec != "latest":
            pinned.add(spec)
    except FileNotFoundError:
        pass
    rels = [r for r in list_releases(a.repo) if r["tag_name"].startswith("bin-") and not r.get("draft")]
    rels.sort(key=lambda r: (r.get("published_at") or r["created_at"], r["id"]), reverse=True)
    keep = {r["tag_name"] for r in rels[: a.keep]}
    delete = [r for r in rels if r["tag_name"] not in keep and r["tag_name"] not in pinned]
    print(f"binary releases: {len(rels)}; kept (newest {a.keep}): {sorted(keep)}; in use / pinned: {sorted(pinned)}")
    for r in delete:
        if a.dry_run:
            print(f"[dry-run] would delete binary release {r['tag_name']} and its tag")
        else:
            delete_release(a.repo, r, "pruned (old binaries)")
    if not delete:
        print("no binary release to prune")


def cmd_prune(a):
    lj = latest_json(a.repo)
    if lj is None:
        sys.exit("latest.json not found in the data repo; refusing to prune")
    pinned = {r.get("release") for r in lj.get("regions", {}).values()}
    every = list_releases(a.repo)
    n_drafts = delete_stale_drafts(a.repo, every, keep_tag=a.current_tag, dry_run=a.dry_run)
    rels = [r for r in every if r["tag_name"].startswith("data-") and not r.get("draft")]
    rels.sort(key=lambda r: r.get("published_at") or r["created_at"], reverse=True)
    regions_of = {}
    for r in rels:
        regions_of[r["tag_name"]] = {x["name"][: -len(".manifest.json")] for x in r.get("assets", [])
                                     if x["name"].endswith(".manifest.json") and x["name"] != "manifest.json"}
    keep = set()
    for region in set().union(set(), *regions_of.values()):
        newest = [r["tag_name"] for r in rels if region in regions_of[r["tag_name"]]]  # newest first
        keep |= set(newest[: a.keep])
    delete = []
    for r in rels:
        t = r["tag_name"]
        if t in keep or t in pinned:
            continue
        if not regions_of[t]:
            print(f"  {t}: no region manifests, left alone")
            continue
        delete.append(r)
    print(f"releases: {len(rels)}; kept (newest {a.keep} per region): {sorted(keep)}; referenced by latest.json: {sorted(t for t in pinned if t)}")
    # Hourly builds: an anchor of a region's current epoch keeps its patches (edges of the patch
    # graph) for patches.keep_patch_days; only its full files go ("thinned").
    cfg = {}
    if getattr(a, "config", None) and os.path.isfile(a.config):
        with open(a.config) as f:
            cfg = json.load(f)
    pc = cfg.get("patches") or {}
    keep_days = int(pc.get("keep_patch_days", 28))
    cutoff = now_utc() - dt.timedelta(days=keep_days)
    epochs = {rid: (e.get("head") or {}).get("epoch") for rid, e in lj.get("regions", {}).items() if e.get("head")}
    thinned = 0
    for r in delete:
        t = r["tag_name"]
        hourly_regions = [rid for rid in regions_of[t] if rid in epochs]
        young = parse_time(r.get("published_at") or r["created_at"]) >= cutoff
        if hourly_regions and young:
            thinned += thin_release(a, r, hourly_regions, epochs)
            continue
        if a.dry_run:
            print(f"[dry-run] would delete release {t} ({', '.join(sorted(regions_of[t]))}) and its tag")
        else:
            delete_release(a.repo, r, "pruned")
    # The days' patches releases beyond keep_patch_days.
    n_patch = 0
    for r in every:
        m = re.match(r"^patches-(\d{4})-(\d{2})-(\d{2})(?:-\d+)?$", r["tag_name"])
        if not m or r.get("draft"):
            continue
        day = dt.datetime(int(m[1]), int(m[2]), int(m[3]), tzinfo=dt.timezone.utc)
        if day + dt.timedelta(days=1) < cutoff:
            n_patch += 1
            if a.dry_run:
                print(f"[dry-run] would delete patches release {r['tag_name']}")
            else:
                delete_release(a.repo, r, f"patches older than {keep_days} days")
    if not delete and not n_drafts and not n_patch:
        print("nothing to prune")


def thin_release(a, r, rids, epochs):
    """Deletes the full data files of `rids` from an anchor release whose patches the patch graph
    still uses; marks the anchors' graph nodes `full: false`. Returns the files deleted."""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import hourly
    n = 0
    assets = r.get("assets") or list_assets(a.repo, r["id"])  # the release list's objects hold them
    for rid in rids:
        ma = next((x for x in assets if x["name"] == f"{rid}.manifest.json"), None)
        if ma is None:
            continue
        m = json.loads(download_release_asset(a.repo, r, ma["name"]))
        if m.get("hxb_epoch") != epochs.get(rid) or not m.get("build"):
            continue
        names = {x["name"] for x in split.full_assets(m)}
        for x in assets:
            if x["name"] in names:
                n += 1
                if a.dry_run:
                    print(f"[dry-run] would delete {r['tag_name']}/{x['name']} (patches kept)")
                else:
                    delete_asset(a.repo, x)
        if not a.dry_run:
            hourly.mark_thin(a.repo, rid, m["hxb_epoch"], m["build"])
    return n


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    s_prep = sub.add_parser("prepare")
    s_prep.add_argument("--run-id", required=True)
    s_prep.add_argument("--attempt", default="1")
    s_up = sub.add_parser("upload")
    s_up.add_argument("--dir", required=True)
    s_up.add_argument("--region", required=True)
    s_dr = sub.add_parser("discard-region")
    s_dr.add_argument("--region", required=True)
    s_fin = sub.add_parser("finalize")
    s_fin.add_argument("--matrix", required=True, help="the check job's build matrix (JSON)")
    s_fin.add_argument("--out", required=True)
    s_fin.add_argument("--from", dest="from_dir", help="dry run: directory with the regions' manifests and .sha256 files")
    s_fin.add_argument("--code-repo", default="Addemin94/rust-maps")
    s_dis = sub.add_parser("discard")
    s_pr = sub.add_parser("prune")
    s_pr.add_argument("--keep", type=int, help="releases kept per region (default: keep_releases_per_region in --config, else 4)")
    s_pr.add_argument("--config", default="pipeline/regions.json")
    s_pr.add_argument("--current-tag", help="this run's release (never treated as a stale draft)")
    s_pb = sub.add_parser("prune-binaries")
    s_pb.add_argument("--keep", type=int, help="published bin-* releases kept (default: keep_binary_releases in --config, else 5)")
    s_pb.add_argument("--config", default="pipeline/regions.json")
    s_pb.add_argument("--in-use", help="the binary release this run used (never deleted)")
    for s in (s_up, s_dr, s_fin, s_dis):
        s.add_argument("--tag", required=True)
    for s in (s_prep, s_up, s_dr, s_fin, s_dis, s_pr, s_pb):
        s.add_argument("--repo", default="Addemin94/rust-maps-data")
    for s in (s_prep, s_up, s_fin, s_pr, s_pb):
        s.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    if a.cmd == "prune-binaries" and a.keep is None:
        try:
            with open(a.config) as f:
                a.keep = int(json.load(f).get("keep_binary_releases", 5))
        except FileNotFoundError:
            a.keep = 5
    if a.cmd == "prune-binaries" and a.keep < 1:
        sys.exit("--keep must be >= 1")
    if a.cmd == "prune" and a.keep is None:
        try:
            with open(a.config) as f:
                a.keep = int(json.load(f).get("keep_releases_per_region", 4))
        except FileNotFoundError:
            a.keep = 4
    if a.cmd == "prune" and a.keep < 1:
        sys.exit("--keep must be >= 1")
    {"prepare": cmd_prepare, "upload": cmd_upload, "discard-region": cmd_discard_region, "finalize": cmd_finalize,
     "discard": cmd_discard, "prune": cmd_prune, "prune-binaries": cmd_prune_binaries}[a.cmd](a)


if __name__ == "__main__":
    main()
