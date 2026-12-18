#!/usr/bin/env python3
"""Find, download and verify the prebuilt rust-maps binaries (the `bin-*` releases of this repo).

The binaries are built and published by the (private) source repository's release workflow:
each `bin-*` release holds `rust-maps-<version>-<target>.tar.gz` per target, `SHA256SUMS` and
`binaries.json` (version, commit, file format versions, per-target asset size and sha256).

  binaries.py resolve [--config pipeline/regions.json] [--spec latest|bin-…] [--out FILE]
      Picks the release: --spec (a workflow input) if given, else the config's "binaries":
      "latest" = the newest published (non-draft, non-prerelease) bin-* release; a tag names a
      release explicitly (also a draft, which needs a token that can write this repo).
      Downloads its SHA256SUMS and binaries.json, checks binaries.json against SHA256SUMS, and
      derives pipeline_version from its formats plus the config's optional pipeline_suffix, e.g.
      hxb4-route7-ovl2-areas3-search1[-r1]. Writes FILE (JSON) and $GITHUB_OUTPUT: tag, commit,
      version, draft, pipeline_version, resolved (the JSON, one line).

  binaries.py fetch --resolved FILE --dest DIR [--target x86_64-unknown-linux-gnu]
      Downloads the target's tarball and SHA256SUMS, checks the tarball's sha256 against both
      SHA256SUMS and the resolved binaries.json BEFORE extracting, extracts it safely (regular
      files and directories only, no absolute or `..` paths, no links), checks each binary
      against the tarball's manifest.json, runs `rust-maps version --json` and checks its
      commit and formats. Writes `bin_dir=` to $GITHUB_OUTPUT.

Uses `gh` (GH_TOKEN) for the GitHub API; without a usable `gh`, reads fall back to the public,
unauthenticated API (published releases only). A published release's assets are downloaded from
their public URLs (no API request: every region job fetches the binaries, and the token's hourly
budget is shared by all of them); a draft's through the API. Standard-library Python (`python3 -I`).
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import publish  # noqa: E402  (public release downloads, retried)

TAG_RE = re.compile(r"bin-[0-9A-Za-z.+-]{1,100}")
SUFFIX_RE = re.compile(r"[0-9A-Za-z.]{0,32}")
DEFAULT_TARGET = "x86_64-unknown-linux-gnu"
BINARIES = ("rust-maps", "server", "route_build")
# Format name -> prefix in pipeline_version, in this order; formats the binaries report beyond
# these are appended (sorted) so a new file format also changes pipeline_version.
FORMAT_PREFIX = (("hxb", "hxb"), ("route", "route"), ("overlay", "ovl"), ("areas", "areas"), ("search", "search"))
UA = "rust-maps-data-pipeline/1 (+https://github.com/Addemin94/rust-maps-data)"


# ---- GitHub API (tests replace these) ----

def api_get(path):
    """GET https://api.github.com/<path> as JSON; None on 404. Shares publish.api_get's
    classification: a rate limit, 5xx or network failure raises TransientError (never a silent
    public-API fallback that hides drafts or turns a transient failure into "no release")."""
    return publish.api_get(path)


def list_releases(repo):
    out, page = [], 1
    while True:
        batch = api_get(f"repos/{repo}/releases?per_page=100&page={page}") or []
        out += batch
        if len(batch) < 100:
            return out
        page += 1


def download_asset(repo, asset, dest, rel=None):
    """Writes the asset's bytes to dest: from its public URL when `rel` (its release) is published,
    else through the API (drafts work with a write token)."""
    if rel is not None and not rel.get("draft"):
        publish.download_release_asset(repo, rel["tag_name"], asset["name"], dest)
        return
    with open(dest, "wb") as f:
        try:
            p = subprocess.run(["gh", "api", "-H", "Accept: application/octet-stream", f"repos/{repo}/releases/assets/{asset['id']}"],
                               stdout=f, stderr=subprocess.PIPE)
            if p.returncode == 0:
                return
            err = p.stderr.decode("utf-8", "replace").strip()
        except FileNotFoundError:
            err = "gh not installed"
    url = asset.get("browser_download_url")
    if not url:
        raise RuntimeError(f"download {asset['name']}: {err}")
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=120) as r, open(dest, "wb") as f:
            shutil.copyfileobj(r, f, 1 << 20)
    except Exception as e:
        raise RuntimeError(f"download {asset['name']}: gh failed ({err}); {url}: {e}")


# ---- helpers ----

def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


def read_text(path):
    with open(path) as f:
        return f.read()


def parse_sums(text):
    out = {}
    for line in text.splitlines():
        if line.strip():
            digest, name = line.split(None, 1)
            if not re.fullmatch(r"[0-9a-f]{64}", digest.lower()):
                raise ValueError(f"bad SHA256SUMS line {line!r}")
            out[name.strip().lstrip("*")] = digest.lower()
    return out


def gh_output(**kv):
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


def pipeline_version(formats, suffix=""):
    """hxb4-route7-ovl2-areas3-search1[-<suffix>] from the binaries' format versions."""
    if not isinstance(formats, dict) or not formats:
        raise ValueError("binaries report no formats")
    for k, v in formats.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]*", k) or not isinstance(v, int) or isinstance(v, bool) or v < 0:
            raise ValueError(f"bad format entry {k!r}: {v!r}")
    missing = [k for k, _ in FORMAT_PREFIX if k not in formats]
    if missing:
        raise ValueError(f"binaries report no version for {missing}")
    known = dict(FORMAT_PREFIX)
    parts = [f"{p}{formats[k]}" for k, p in FORMAT_PREFIX] + [f"{k}{formats[k]}" for k in sorted(formats) if k not in known]
    suffix = suffix or ""
    if not SUFFIX_RE.fullmatch(suffix):
        raise ValueError(f"bad pipeline_suffix {suffix!r} (letters, digits, '.', at most 32)")
    return "-".join(parts) + (f"-{suffix}" if suffix else "")


def pick_release(releases, spec):
    """The release for spec ("latest" or a bin-* tag), or raises."""
    if spec == "latest":
        cands = [r for r in releases if r["tag_name"].startswith("bin-") and not r.get("draft") and not r.get("prerelease")
                 and any(x["name"] == "binaries.json" for x in r.get("assets", []))]
        if not cands:
            raise LookupError("no published bin-* release with binaries.json; publish the binaries first "
                              "(source repo: Actions -> Release binaries), or name a tag")
        return max(cands, key=lambda r: (r.get("published_at") or r["created_at"], r["id"]))
    if not TAG_RE.fullmatch(spec):
        raise ValueError(f"bad binaries spec {spec!r}: 'latest' or a bin-* tag")
    hits = [r for r in releases if r["tag_name"] == spec]
    if not hits:
        raise LookupError(f"no release {spec} (a draft is only visible to a token that can write the repo)")
    return hits[0]


def asset(rel, name):
    a = next((x for x in rel.get("assets", []) if x["name"] == name), None)
    if a is None:
        raise LookupError(f"release {rel['tag_name']} has no asset {name}")
    return a


# ---- resolve ----

def resolve(repo, spec, suffix, workdir):
    rel = pick_release(list_releases(repo), spec)
    tag = rel["tag_name"]
    if not TAG_RE.fullmatch(tag):
        raise ValueError(f"bad tag {tag!r}")
    os.makedirs(workdir, exist_ok=True)
    sums_p, bj_p = os.path.join(workdir, "SHA256SUMS"), os.path.join(workdir, "binaries.json")
    download_asset(repo, asset(rel, "SHA256SUMS"), sums_p, rel)
    download_asset(repo, asset(rel, "binaries.json"), bj_p, rel)
    sums = parse_sums(read_text(sums_p))
    if sums.get("binaries.json") != sha256_file(bj_p):
        raise ValueError(f"{tag}: binaries.json does not match SHA256SUMS")
    bj = json.loads(read_text(bj_p))
    if bj.get("tag") != tag:
        raise ValueError(f"{tag}: binaries.json is for {bj.get('tag')!r}")
    if not re.fullmatch(r"[0-9a-f]{40}", str(bj.get("git_sha"))):
        raise ValueError(f"{tag}: bad git_sha {bj.get('git_sha')!r}")
    for t, x in (bj.get("targets") or {}).items():
        if sums.get(x["asset"]) != x["sha256"]:
            raise ValueError(f"{tag}: {x['asset']} sha256 differs between binaries.json and SHA256SUMS")
    return {
        "tag": tag,
        "draft": bool(rel.get("draft")),
        "version": bj.get("version"),
        "commit": bj["git_sha"],
        "formats": bj["formats"],
        "pipeline_version": pipeline_version(bj["formats"], suffix),
        "targets": {t: {"asset": x["asset"], "size": x["size"], "sha256": x["sha256"]} for t, x in bj["targets"].items()},
    }


def cmd_resolve(a):
    with open(a.config) as f:
        cfg = json.load(f)
    spec = (a.spec or "").strip() or cfg.get("binaries", "latest")
    # The hub's (a data repo of a hub has no binaries of its own), else this repo's.
    repo = a.repo or cfg.get("hub_repo") or cfg["data_repo"]
    r = resolve(repo, spec, cfg.get("pipeline_suffix", ""), a.workdir)
    if a.out:
        with open(a.out, "w") as f:
            json.dump(r, f, indent=2)
            f.write("\n")
    print(f"binaries: {r['tag']}{' (draft)' if r['draft'] else ''}, version {r['version']}, commit {r['commit'][:12]}, "
          f"formats {r['formats']} -> pipeline_version {r['pipeline_version']}")
    gh_output(tag=r["tag"], commit=r["commit"], version=r["version"], draft=str(r["draft"]).lower(),
              pipeline_version=r["pipeline_version"], resolved=json.dumps(r, separators=(",", ":")))


# ---- fetch ----

def safe_extract(tar_path, dest):
    """Extracts a tarball of regular files and directories under one top-level directory."""
    with tarfile.open(tar_path, "r:gz") as t:
        members = t.getmembers()
        tops = set()
        for m in members:
            n = m.name
            if n.startswith("/") or "\\" in n or any(p in ("..", "") for p in n.rstrip("/").split("/")):
                raise ValueError(f"unsafe path in tarball: {n!r}")
            if not (m.isfile() or m.isdir()):
                raise ValueError(f"tarball member {n!r} is not a regular file or directory")
            tops.add(n.split("/", 1)[0])
        if len(tops) != 1:
            raise ValueError(f"tarball must have one top-level directory, has {sorted(tops)}")
        kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
        t.extractall(dest, members=members, **kw)
    return os.path.join(dest, tops.pop())


def fetch(repo, resolved, target, dest, run_version=True):
    tag = resolved["tag"]
    if target not in resolved["targets"]:
        raise LookupError(f"{tag} has no {target} build")
    want = resolved["targets"][target]
    if not re.fullmatch(r"rust-maps-[0-9A-Za-z._+-]+\.tar\.gz", want["asset"]):
        raise ValueError(f"bad asset name {want['asset']!r}")
    dl = os.path.join(dest, "download")
    os.makedirs(dl, exist_ok=True)
    tar_p, sums_p = os.path.join(dl, want["asset"]), os.path.join(dl, "SHA256SUMS")
    if resolved.get("draft"):
        # A draft release is only visible to a write token: list it and download through the API.
        rel = pick_release(list_releases(repo), tag)
        download_asset(repo, asset(rel, "SHA256SUMS"), sums_p, rel)
        download_asset(repo, asset(rel, want["asset"]), tar_p, rel)
    else:
        # Published: no API call at all (every region job downloads these).
        publish.download_release_asset(repo, tag, "SHA256SUMS", sums_p)
        publish.download_release_asset(repo, tag, want["asset"], tar_p)
    got = sha256_file(tar_p)
    listed = parse_sums(read_text(sums_p)).get(want["asset"])
    if got != listed or got != want["sha256"] or os.path.getsize(tar_p) != want["size"]:
        raise ValueError(f"{want['asset']}: sha256 {got} / {os.path.getsize(tar_p)} bytes, SHA256SUMS {listed}, "
                         f"binaries.json {want['sha256']} / {want['size']} bytes; not extracting")
    print(f"{want['asset']}: sha256 {got} matches SHA256SUMS and binaries.json")
    root = safe_extract(tar_p, os.path.join(dest, "x"))
    m = json.loads(read_text(os.path.join(root, "manifest.json")))
    if m.get("git_sha") != resolved["commit"] or m.get("target") != target or m.get("formats") != resolved["formats"]:
        raise ValueError(f"manifest.json ({m.get('git_sha')}, {m.get('target')}, {m.get('formats')}) does not match {tag}")
    for b in BINARIES:
        p = os.path.join(root, b)
        x = m["binaries"][b]
        if not os.path.isfile(p) or sha256_file(p) != x["sha256"] or os.path.getsize(p) != x["size"]:
            raise ValueError(f"{b} does not match manifest.json")
        os.chmod(p, 0o755)
    if run_version:
        p = subprocess.run([os.path.join(root, "rust-maps"), "version", "--json"], capture_output=True, text=True, timeout=60)
        if p.returncode != 0:
            raise RuntimeError(f"rust-maps version --json: exit {p.returncode}: {p.stderr.strip()}")
        v = json.loads(p.stdout)
        if v.get("git_sha") != resolved["commit"] or v.get("formats") != resolved["formats"]:
            raise ValueError(f"rust-maps version reports {v.get('git_sha')} {v.get('formats')}, expected {resolved['commit']} {resolved['formats']}")
        print(f"rust-maps version: {v['version']} commit {v['git_sha'][:12]} formats {v['formats']}")
    os.remove(tar_p)
    return root


def cmd_fetch(a):
    with open(a.resolved) as f:
        resolved = json.load(f)
    repo = a.repo or "Addemin94/rust-maps-data"
    root = fetch(repo, resolved, a.target, a.dest)
    print(f"bin_dir={root}")
    gh_output(bin_dir=root)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("resolve")
    r.add_argument("--config", default="pipeline/regions.json")
    r.add_argument("--spec", default="", help="'latest' or a bin-* tag (default: the config's \"binaries\")")
    r.add_argument("--repo", help="default: the config's hub_repo, else its data_repo")
    r.add_argument("--out", help="write the resolved release as JSON")
    r.add_argument("--workdir", default=os.path.join(os.environ.get("RUNNER_TEMP", "."), "binaries-resolve"))
    f = sub.add_parser("fetch")
    f.add_argument("--resolved", required=True, help="the JSON `resolve` wrote")
    f.add_argument("--dest", required=True)
    f.add_argument("--target", default=DEFAULT_TARGET)
    f.add_argument("--repo")
    a = ap.parse_args()
    try:
        {"resolve": cmd_resolve, "fetch": cmd_fetch}[a.cmd](a)
    except (LookupError, ValueError, RuntimeError) as e:
        print(f"::error::{e}")
        sys.exit(1)


if __name__ == "__main__":
    main()
