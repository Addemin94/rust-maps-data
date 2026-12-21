"""Unit tests for the pipeline scripts (standard library only; GitHub and the download sources are mocked).

    python3 -m unittest discover -s scripts/tests -v
"""

import base64
import contextlib
import hashlib
import importlib.util
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
import urllib.error
from unittest import mock

SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, f"{name}.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


binaries = load("binaries")
check_updates = load("check_updates")
build_region = load("build_region")
sources = load("sources")
coverage = load("coverage")
update_latest = load("update_latest")
publish = load("publish")
builder_state = load("builder_state")

SHA = "e35266598fef1fd52df4eeb6e2b8738f3b8e1385"
FORMATS = {"hxb": 4, "route": 7, "overlay": 2, "areas": 3, "search": 1}
X86 = "x86_64-unknown-linux-gnu"


def sha(b):
    return hashlib.sha256(b).hexdigest()


def tmpdir():
    return tempfile.TemporaryDirectory(dir=os.environ.get("TEST_TMPDIR"))


def make_tarball(path, top, files, extra=None):
    """files: name -> (bytes, mode). extra(tar): add hostile members."""
    with tarfile.open(path, "w:gz") as t:
        d = tarfile.TarInfo(top)
        d.type, d.mode = tarfile.DIRTYPE, 0o755
        t.addfile(d)
        for n, (data, mode) in files.items():
            ti = tarfile.TarInfo(f"{top}/{n}")
            ti.size, ti.mode = len(data), mode
            t.addfile(ti, io.BytesIO(data))
        if extra:
            extra(t)


class FakeRepo:
    """Releases with assets whose bytes live in memory; replaces list_releases / download_asset."""

    def __init__(self):
        self.releases, self.blobs, self.next_id = [], {}, 1

    def add(self, tag, assets, draft=False, prerelease=False, published="2026-12-01T00:00:00Z"):
        rel = {"id": self.next_id, "tag_name": tag, "draft": draft, "prerelease": prerelease,
               "created_at": published, "published_at": None if draft else published, "assets": []}
        self.next_id += 1
        for name, data in assets.items():
            aid = self.next_id
            self.next_id += 1
            self.blobs[aid] = data
            rel["assets"].append({"id": aid, "name": name, "size": len(data), "state": "uploaded",
                                  "browser_download_url": f"https://example.invalid/{tag}/{name}"})
        self.releases.append(rel)
        return rel

    def list_releases(self, repo):
        return list(self.releases)

    def download_asset(self, repo, asset, dest, rel=None):
        with open(dest, "wb") as f:
            f.write(self.blobs[asset["id"]])

    def download_release_asset(self, repo, rel, name, dest=None):
        tag = rel if isinstance(rel, str) else rel["tag_name"]
        r = next(r for r in self.releases if r["tag_name"] == tag)
        aid = next(a["id"] for a in r["assets"] if a["name"] == name)
        data = self.blobs[aid]
        if dest is None:
            return data
        with open(dest, "wb") as f:
            f.write(data)
        return dest


def bin_release(repo, tag, workdir, version="0.1.0-e352665", fake_version_json=None, tamper=None, draft=False,
                published="2026-12-01T00:00:00Z"):
    """A complete bin-* release (x86_64 tarball with shell-script 'binaries')."""
    vj = fake_version_json or {"name": "rust-maps", "version": "0.1.0", "git_sha": SHA, "target": X86, "formats": FORMATS}
    script = ("#!/bin/sh\ncat <<'EOF'\n" + json.dumps(vj) + "\nEOF\n").encode()
    bins = {"rust-maps": script, "server": b"#!/bin/sh\n", "route_build": b"#!/bin/sh\n"}
    manifest = {"schema": 1, "git_sha": SHA, "target": X86, "formats": FORMATS,
                "binaries": {b: {"size": len(d), "sha256": sha(d)} for b, d in bins.items()}}
    top = f"rust-maps-{version}-{X86}"
    tp = os.path.join(workdir, f"{tag}.tar.gz")
    make_tarball(tp, top, {**{b: (d, 0o755) for b, d in bins.items()}, "manifest.json": (json.dumps(manifest).encode(), 0o644)})
    tar = open(tp, "rb").read()
    asset = f"{top}.tar.gz"
    bj = {"schema": 1, "tag": tag, "version": version, "git_sha": SHA, "formats": FORMATS,
          "targets": {X86: {"asset": asset, "size": len(tar), "sha256": sha(tar), "binaries": manifest["binaries"]}}}
    bjb = json.dumps(bj).encode()
    sums = f"{sha(tar)}  {asset}\n{sha(bjb)}  binaries.json\n".encode()
    if tamper == "tarball":
        tar = tar[:-1] + bytes([tar[-1] ^ 1])
    if tamper == "binaries.json":
        bjb = bjb.replace(b'"schema": 1', b'"schema": 2')
    return repo.add(tag, {asset: tar, "SHA256SUMS": sums, "binaries.json": bjb}, draft=draft, published=published)


class PipelineVersion(unittest.TestCase):
    def test_derived(self):
        self.assertEqual(binaries.pipeline_version(FORMATS), "hxb4-route7-ovl2-areas3-search1")
        self.assertEqual(binaries.pipeline_version(FORMATS, "r1"), "hxb4-route7-ovl2-areas3-search1-r1")

    def test_new_format_changes_it(self):
        self.assertEqual(binaries.pipeline_version({**FORMATS, "tiles": 1}), "hxb4-route7-ovl2-areas3-search1-tiles1")
        self.assertNotEqual(binaries.pipeline_version({**FORMATS, "route": 8}), binaries.pipeline_version(FORMATS))

    def test_rejects_bad_input(self):
        for bad in ({}, {"hxb": 4}, {**FORMATS, "hxb": "4"}, {**FORMATS, "hxb": -1}, {**FORMATS, "Bad Key": 1}, {**FORMATS, "hxb": True}):
            with self.assertRaises(ValueError, msg=bad):
                binaries.pipeline_version(bad)
        with self.assertRaises(ValueError):
            binaries.pipeline_version(FORMATS, "r1; rm -rf /")


class Resolve(unittest.TestCase):
    def setUp(self):
        self.repo = FakeRepo()
        self.tmp = tmpdir()
        self.d = self.tmp.name
        p1 = mock.patch.object(binaries, "list_releases", self.repo.list_releases)
        p2 = mock.patch.object(binaries, "download_asset", self.repo.download_asset)
        p1.start(), p2.start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.tmp.cleanup)

    def test_latest_is_newest_published(self):
        bin_release(self.repo, "bin-0.1.0-aaaaaaa", self.d, published="2026-12-01T00:00:00Z")
        bin_release(self.repo, "bin-0.1.0-bbbbbbb", self.d, published="2026-12-05T00:00:00Z")
        bin_release(self.repo, "bin-0.1.0-ccccccc", self.d, draft=True)
        self.repo.add("data-2026-12-07-r1", {"manifest.json": b"{}"}, published="2026-12-07T00:00:00Z")
        self.repo.add("bin-0.2.0-ddddddd", {"binaries.json": b"{}"}, prerelease=True, published="2026-12-08T00:00:00Z")
        r = binaries.resolve("o/r", "latest", "", os.path.join(self.d, "w"))
        self.assertEqual(r["tag"], "bin-0.1.0-bbbbbbb")
        self.assertFalse(r["draft"])
        self.assertEqual(r["pipeline_version"], "hxb4-route7-ovl2-areas3-search1")
        self.assertEqual(r["commit"], SHA)

    def test_explicit_draft(self):
        bin_release(self.repo, "bin-0.1.0-ccccccc", self.d, draft=True)
        r = binaries.resolve("o/r", "bin-0.1.0-ccccccc", "r2", os.path.join(self.d, "w"))
        self.assertTrue(r["draft"])
        self.assertTrue(r["pipeline_version"].endswith("-r2"))

    def test_errors(self):
        with self.assertRaises(LookupError):
            binaries.resolve("o/r", "latest", "", self.d)
        with self.assertRaises(ValueError):
            binaries.resolve("o/r", "bin-$(id)", "", self.d)
        bin_release(self.repo, "bin-bad", self.d, tamper="binaries.json")
        with self.assertRaisesRegex(ValueError, "does not match SHA256SUMS"):
            binaries.resolve("o/r", "bin-bad", "", os.path.join(self.d, "w"))


class Fetch(unittest.TestCase):
    def setUp(self):
        self.repo = FakeRepo()
        self.tmp = tmpdir()
        self.d = self.tmp.name
        mock.patch.object(binaries, "list_releases", self.repo.list_releases).start()
        mock.patch.object(binaries, "download_asset", self.repo.download_asset).start()
        mock.patch.object(binaries.publish, "download_release_asset", self.repo.download_release_asset).start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.tmp.cleanup)

    def resolved(self, tag):
        return binaries.resolve("o/r", tag, "", os.path.join(self.d, "w-" + tag))

    def test_ok_runs_version(self):
        bin_release(self.repo, "bin-ok", self.d)
        r = self.resolved("bin-ok")
        with mock.patch.object(binaries, "list_releases", side_effect=AssertionError("published fetch listed releases")), \
                contextlib.redirect_stdout(io.StringIO()):
            root = binaries.fetch("o/r", r, X86, os.path.join(self.d, "dest"))
        self.assertTrue(os.access(os.path.join(root, "rust-maps"), os.X_OK))

    def test_draft_uses_the_api(self):
        bin_release(self.repo, "bin-d", self.d, draft=True)
        r = self.resolved("bin-d")
        listed = []
        orig = self.repo.list_releases

        def list_releases(repo):
            listed.append(repo)
            return orig(repo)
        with mock.patch.object(binaries, "list_releases", list_releases), \
                contextlib.redirect_stdout(io.StringIO()):
            root = binaries.fetch("o/r", r, X86, os.path.join(self.d, "dest-d"))
        self.assertTrue(os.access(os.path.join(root, "rust-maps"), os.X_OK))
        self.assertEqual(listed, ["o/r"])

    def test_tampered_tarball_is_not_extracted(self):
        rel = bin_release(self.repo, "bin-t", self.d)
        r = self.resolved("bin-t")
        a = next(x for x in rel["assets"] if x["name"].endswith(".tar.gz"))
        b = self.repo.blobs[a["id"]]
        self.repo.blobs[a["id"]] = b[:-1] + bytes([b[-1] ^ 1])
        dest = os.path.join(self.d, "dest")
        with self.assertRaisesRegex(ValueError, "not extracting"), contextlib.redirect_stdout(io.StringIO()):
            binaries.fetch("o/r", r, X86, dest)
        self.assertFalse(os.path.exists(os.path.join(dest, "x")))

    def test_wrong_commit_reported_by_binary(self):
        bin_release(self.repo, "bin-v", self.d, fake_version_json={"name": "rust-maps", "version": "0.1.0", "git_sha": "0" * 40,
                                                                   "target": X86, "formats": FORMATS})
        with self.assertRaisesRegex(ValueError, "rust-maps version reports"), contextlib.redirect_stdout(io.StringIO()):
            binaries.fetch("o/r", self.resolved("bin-v"), X86, os.path.join(self.d, "dest"))

    def test_safe_extract_rejects_hostile_members(self):
        def traversal(t):
            ti = tarfile.TarInfo("top/../../evil")
            ti.size = 1
            t.addfile(ti, io.BytesIO(b"x"))

        def symlink(t):
            ti = tarfile.TarInfo("top/link")
            ti.type, ti.linkname = tarfile.SYMTYPE, "/etc/passwd"
            t.addfile(ti)

        def second_top(t):
            ti = tarfile.TarInfo("other")
            ti.size = 1
            t.addfile(ti, io.BytesIO(b"x"))

        for i, extra in enumerate((traversal, symlink, second_top)):
            p = os.path.join(self.d, f"h{i}.tar.gz")
            make_tarball(p, "top", {"a": (b"a", 0o644)}, extra)
            with self.assertRaises(ValueError, msg=extra.__name__):
                binaries.safe_extract(p, os.path.join(self.d, f"out{i}"))
            self.assertFalse(os.path.exists(os.path.join(self.d, "evil")))


GF_STATE = "https://download.geofabrik.de/europe/sweden-updates/state.txt"
FR_STATE = "https://download.openstreetmap.fr/extracts/europe/sweden.state.txt"
CFG_SOURCES = sources.default_sources()


def state_txt(seq, ts):
    return f"sequenceNumber={seq}\ntimestamp={ts.replace(':', chr(92) + ':')}\n".encode()


class CheckUpdates(unittest.TestCase):
    PV = "hxb4-route7-ovl2-areas3-search1"

    def run_check(self, latest, mode="all", force="false", pv=PV, seq=5000, states=None, source="", expect_exit=None):
        """states: state.txt URL -> bytes, or an exception to raise (default: Geofabrik `seq`, osm.fr down).
        Returns (selected ids, any, matrix entries, probed URLs)."""
        if states is None:
            states = {GF_STATE: state_txt(seq, "2026-12-08T20:21:52Z"), FR_STATE: check_updates.HostDown("down")}
        probed = []

        def probe(url, **k):
            probed.append(url)
            v = states.get(url, check_updates.HostDown(f"{url}: unreachable"))
            if isinstance(v, Exception):
                raise v
            return v

        with tmpdir() as d:
            cfg = {"data_repo": "o/r", "sources": CFG_SOURCES, "regions": [
                {"id": "sweden", "geofabrik": "europe/sweden", "enabled": True, "tolerance": 1},
                {"id": "luxembourg", "geofabrik": "europe/luxembourg", "enabled": False, "tolerance": 1}]}
            cp, lp, out = (os.path.join(d, n) for n in ("regions.json", "latest.json", "out"))
            json.dump(cfg, open(cp, "w"))
            json.dump(latest, open(lp, "w"))
            argv = ["check_updates.py", "--config", cp, "--latest", lp, "--pipeline-version", pv, "--mode", mode, "--force", force,
                    "--source", source]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(check_updates, "probe", probe), \
                    mock.patch.dict(os.environ, {"GITHUB_OUTPUT": out}), contextlib.redirect_stdout(io.StringIO()):
                if expect_exit is not None:
                    with self.assertRaises(SystemExit) as cm:
                        check_updates.main()
                    self.assertEqual(cm.exception.code, expect_exit)
                else:
                    check_updates.main()
            kv = dict(line.split("=", 1) for line in open(out).read().splitlines())
            inc = json.loads(kv["matrix"])["include"]
            return [i["id"] for i in inc], kv["any"], inc, probed

    def pub(self, seq, pv=PV, source=None, ts="2026-12-08T20:21:52Z"):
        e = {"sequenceNumber": seq, "timestamp": ts, "pipeline_version": pv, "tolerance_m": 1}
        if source:
            e["source"] = {"name": source, "url": "https://x.invalid/a.pbf", "sha256": "0" * 64, "timestamp": ts}
        return {"schema": 1, "regions": {"sweden": e}}

    def test_all_mode(self):
        pv = self.PV
        self.assertEqual(self.run_check(self.pub(5000, pv))[:2], ([], "false"))
        self.assertEqual(self.run_check(self.pub(4999, pv))[:2], (["sweden"], "true"))
        self.assertEqual(self.run_check(self.pub(5000, "hxb4-route7-areas3-search1-r1"))[:2], (["sweden"], "true"))
        self.assertEqual(self.run_check(self.pub(5000, pv), force="true")[:2], (["sweden"], "true"))
        self.assertEqual(self.run_check({"schema": 1, "regions": {}})[:2], (["sweden"], "true"))

    def test_pipeline_mode_ignores_new_data(self):
        self.assertEqual(self.run_check(self.pub(4000), mode="pipeline")[:2], ([], "false"))
        self.assertEqual(self.run_check(self.pub(4000, "old"), mode="pipeline")[:2], (["sweden"], "true"))
        self.assertEqual(self.run_check({"schema": 1, "regions": {}}, mode="pipeline")[:2], ([], "false"))

    def test_geofabrik_down_uses_osmfr(self):
        states = {GF_STATE: check_updates.HostDown("Network is unreachable"), FR_STATE: state_txt(7407126, "2026-12-09T02:47:50Z")}
        ids, any_, inc, probed = self.run_check({"schema": 1, "regions": {}}, states=states)
        self.assertEqual((ids, any_), (["sweden"], "true"))
        self.assertEqual(inc[0]["source"], "openstreetmap.fr")
        self.assertEqual(inc[0]["sources"], ["openstreetmap.fr"])  # Geofabrik found down: no fallback to it
        self.assertEqual(probed, [GF_STATE, FR_STATE])  # one probe each

    def test_both_up_prefers_last_used(self):
        states = {GF_STATE: state_txt(5001, "2026-12-09T20:21:52Z"), FR_STATE: state_txt(7407126, "2026-12-09T02:47:50Z")}
        # last built from osm.fr: osm.fr first, Geofabrik not even probed, same-source sequence compare
        ids, _, inc, probed = self.run_check(self.pub(7407000, source="openstreetmap.fr"), states=states)
        self.assertEqual(ids, ["sweden"])
        self.assertEqual((inc[0]["source"], inc[0]["sources"]), ("openstreetmap.fr", ["openstreetmap.fr", "geofabrik"]))
        self.assertEqual(probed, [FR_STATE])
        self.assertIn("7407000 -> 7407126", inc[0]["reason"])
        # last built from Geofabrik (no `source` recorded = Geofabrik): Geofabrik
        ids, _, inc, probed = self.run_check(self.pub(5000), states=states)
        self.assertEqual((inc[0]["source"], probed), ("geofabrik", [GF_STATE]))
        # forced source
        _, _, inc, probed = self.run_check(self.pub(5000), states=states, source="openstreetmap.fr")
        self.assertEqual((inc[0]["source"], inc[0]["sources"], probed), ("openstreetmap.fr", ["openstreetmap.fr"], [FR_STATE]))

    def test_source_switch_compares_timestamps(self):
        down = check_updates.HostDown("down")
        # published from Geofabrik 2026-12-08T20:21Z (seq 5000); osm.fr's far larger minutely sequence alone means nothing
        older = {GF_STATE: down, FR_STATE: state_txt(7407126, "2026-12-08T10:00:00Z")}
        self.assertEqual(self.run_check(self.pub(5000), states=older)[:2], ([], "false"))
        newer = {GF_STATE: down, FR_STATE: state_txt(7407126, "2026-12-09T02:47:50Z")}
        ids, _, inc, _ = self.run_check(self.pub(5000), states=newer)
        self.assertEqual(ids, ["sweden"])
        self.assertIn("geofabrik 2026-12-08T20:21:52Z -> openstreetmap.fr 2026-12-09T02:47:50Z", inc[0]["reason"])
        # and back: published from osm.fr (huge seq), osm.fr down, Geofabrik newer by time but smaller seq
        back = {FR_STATE: down, GF_STATE: state_txt(5001, "2026-12-09T20:21:52Z")}
        ids, _, inc, _ = self.run_check(self.pub(7407126, source="openstreetmap.fr", ts="2026-12-09T02:47:50Z"), states=back)
        self.assertEqual((ids, inc[0]["source"]), (["sweden"], "geofabrik"))

    def test_region_file_missing_is_not_host_down(self):
        err = urllib.error.HTTPError(GF_STATE, 404, "Not Found", {}, None)
        states = {GF_STATE: err, FR_STATE: state_txt(7407126, "2026-12-09T02:47:50Z")}
        _, _, inc, _ = self.run_check({"schema": 1, "regions": {}}, states=states)
        self.assertEqual(inc[0]["sources"], ["openstreetmap.fr", "geofabrik"])  # host answered: still a fallback

    def test_all_down_fails_without_matrix(self):
        down = check_updates.HostDown("down")
        ids, any_, _, probed = self.run_check(self.pub(5000), force="true", states={GF_STATE: down, FR_STATE: down}, expect_exit=1)
        self.assertEqual((ids, any_), ([], "false"))  # prepare (draft) is skipped
        self.assertEqual(probed, [GF_STATE, FR_STATE])


class FakeResp:
    def __init__(self, url, body=b"", headers=None):
        self.url, self.body, self.pos, self.headers = url, body, 0, headers or {}

    def read(self, n=-1):
        n = len(self.body) - self.pos if n is None or n < 0 else n
        b = self.body[self.pos:self.pos + n]
        self.pos += len(b)
        return b

    def geturl(self):
        return self.url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeHTTP:
    """url (+ method) -> queue of responses or exceptions; the last one repeats."""

    def __init__(self, routes):
        self.routes, self.calls = {k: list(v) if isinstance(v, list) else [v] for k, v in routes.items()}, []

    def __call__(self, url, timeout=60, method=None):
        key = f"HEAD {url}" if method == "HEAD" else url
        self.calls.append(key)
        q = self.routes.get(key)
        if not q:
            raise OSError(f"[Errno 101] Network is unreachable ({key})")
        v = q.pop(0) if len(q) > 1 else q[0]
        if isinstance(v, Exception):
            raise v
        body, headers = v
        return FakeResp(url, body, headers)


PBF = b"\x00\x00\x00\x0dOSMHeader-fake-pbf-bytes" * 1000
GF = {"name": "geofabrik", "pbf": "https://gf.invalid/s.pbf", "md5": "https://gf.invalid/s.pbf.md5", "state": "https://gf.invalid/state.txt"}
FR = {"name": "openstreetmap.fr", "pbf": "https://fr.invalid/s.pbf", "md5": None, "state": "https://fr.invalid/s.state.txt"}
FR_STATE_TXT = (state_txt(7407126, "2026-12-09T02:47:50Z"), {})


def pbf_resp(body=PBF, etag='"a-1"', lm="Wed, 09 Dec 2026 02:50:04 GMT", length=None):
    h = {"Content-Length": str(len(body) if length is None else length)}
    if etag:
        h["ETag"] = etag
    if lm:
        h["Last-Modified"] = lm
    return body, h


class Download(unittest.TestCase):
    def setUp(self):
        self.tmp = tmpdir()
        self.dest = os.path.join(self.tmp.name, "x.osm.pbf")
        self.addCleanup(self.tmp.cleanup)
        mock.patch.object(build_region.time, "sleep", lambda s: None).start()
        mock.patch.object(build_region, "addresses", lambda url: ["192.0.2.1"]).start()
        self.addCleanup(mock.patch.stopall)
        self.out = contextlib.redirect_stdout(io.StringIO())
        self.out.__enter__()
        self.addCleanup(self.out.__exit__, None, None, None)

    def http(self, routes):
        h = FakeHTTP(routes)
        mock.patch.object(build_region, "open_url", h).start()
        return h

    def test_md5_source_as_before(self):
        md5 = hashlib.md5(PBF).hexdigest()
        self.http({GF["state"]: (state_txt(5000, "2026-12-08T20:21:52Z"), {}), GF["pbf"]: pbf_resp(),
                   GF["md5"]: (f"{md5}  sweden-latest.osm.pbf\n".encode(), {})})
        src, r, fails = build_region.fetch_any([GF, FR], self.dest)
        self.assertEqual((src["name"], r["md5"], r["sha256"], fails), ("geofabrik", md5, sha(PBF), []))
        self.assertIn("md5 matches geofabrik .md5", r["integrity"])

    def test_md5_mismatch_retries(self):
        md5 = hashlib.md5(PBF).hexdigest()
        h = self.http({GF["state"]: (state_txt(5000, "2026-12-08T20:21:52Z"), {}), GF["pbf"]: pbf_resp(),
                       GF["md5"]: [(b"0" * 32 + b"\n", {}), (md5.encode(), {})]})
        src, r, _ = build_region.fetch_any([GF], self.dest)
        self.assertEqual((r["attempts"], h.calls.count(GF["pbf"])), (2, 2))

    def test_no_md5_uses_content_length_and_etag(self):
        h = self.http({FR["state"]: FR_STATE_TXT, FR["pbf"]: pbf_resp(), f"HEAD {FR['pbf']}": pbf_resp(b"", length=len(PBF))})
        src, r, _ = build_region.fetch_any([FR], self.dest)
        self.assertEqual((src["name"], r["sha256"], r["size"], r["attempts"]), ("openstreetmap.fr", sha(PBF), len(PBF), 1))
        self.assertIn("Content-Length", r["integrity"])
        self.assertIn('ETag "a-1"', r["integrity"])
        self.assertIn(f"HEAD {FR['pbf']}", h.calls)
        self.assertEqual(open(self.dest, "rb").read(), PBF)

    def test_replaced_mid_download_retries(self):
        new = PBF + b"more"
        h = self.http({FR["state"]: FR_STATE_TXT,
                       FR["pbf"]: [pbf_resp(), pbf_resp(new, etag='"b-2"')],
                       # after the 1st download the server already has the new file; after the 2nd it is unchanged
                       f"HEAD {FR['pbf']}": [pbf_resp(b"", etag='"b-2"', length=len(new)), pbf_resp(b"", etag='"b-2"', length=len(new))]})
        src, r, _ = build_region.fetch_any([FR], self.dest)
        self.assertEqual((r["attempts"], r["sha256"], r["etag"]), (2, sha(new), '"b-2"'))
        self.assertEqual(h.calls.count(FR["pbf"]), 2)

    def test_always_replaced_gives_up_on_the_source(self):
        self.http({FR["state"]: FR_STATE_TXT, FR["pbf"]: pbf_resp(), f"HEAD {FR['pbf']}": pbf_resp(b"", etag='"other"', length=len(PBF))})
        with self.assertRaisesRegex(build_region.SourceFailed, "changed during each of 3 downloads"):
            build_region.fetch_any([FR], self.dest)

    def test_short_download_falls_back_to_next_source_once(self):
        h = self.http({GF["state"]: (state_txt(5000, "2026-12-08T20:21:52Z"), {}), GF["pbf"]: pbf_resp(length=len(PBF) + 10),
                       FR["state"]: FR_STATE_TXT, FR["pbf"]: pbf_resp(), f"HEAD {FR['pbf']}": pbf_resp(b"", length=len(PBF))})
        src, r, fails = build_region.fetch_any([GF, FR], self.dest)
        self.assertEqual(src["name"], "openstreetmap.fr")
        self.assertEqual([f["source"] for f in fails], ["geofabrik"])
        self.assertIn("short download", fails[0]["error"])
        self.assertEqual(h.calls.count(GF["pbf"]), 1)  # one full attempt per source

    def test_no_content_length_without_md5_is_refused(self):
        self.http({FR["state"]: FR_STATE_TXT, FR["pbf"]: (PBF, {"ETag": '"a"'})})
        with self.assertRaisesRegex(build_region.SourceFailed, "no Content-Length and no .md5"):
            build_region.fetch_any([FR], self.dest)

    def test_all_down_is_a_clear_failure(self):
        h = self.http({})
        with self.assertRaises(build_region.SourceFailed) as cm:
            build_region.fetch_any([GF, FR], self.dest)
        msg = str(cm.exception)
        self.assertIn("no source delivered the PBF", msg)
        self.assertIn("geofabrik:", msg)
        self.assertIn("openstreetmap.fr:", msg)
        self.assertIn("Network is unreachable", msg)
        self.assertFalse(os.path.exists(self.dest))
        self.assertFalse(any(c in h.calls for c in (GF["pbf"], FR["pbf"])))  # state.txt failed first: no PBF request


class Sources(unittest.TestCase):
    def test_paths_and_order(self):
        cfg = {"regions": []}
        r = {"id": "x", "geofabrik": "europe/germany/bayern"}
        s = sources.region_sources(cfg, r)
        self.assertEqual([x["name"] for x in s], ["geofabrik", "openstreetmap.fr"])
        self.assertEqual(s[1]["pbf"], "https://download.openstreetmap.fr/extracts/europe/germany/bayern-latest.osm.pbf")
        self.assertIsNone(s[1]["md5"])
        s = sources.region_sources(cfg, {**r, "osmfr": "europe/germany/bavaria", "sources": ["openstreetmap.fr"]})
        self.assertEqual([x["state"] for x in s], ["https://download.openstreetmap.fr/extracts/europe/germany/bavaria.state.txt"])
        for bad in ({**r, "geofabrik": "../etc"}, {**r, "sources": ["nope"]}, {**r, "geofabrik": "Europe/X"}):
            with self.assertRaises(ValueError):
                sources.region_sources(cfg, bad)
        with self.assertRaises(ValueError):
            sources.config_sources({"sources": [{"name": "a", "pbf": "http://x/{path}", "state": "https://x/{path}"}]})

    def test_repo_config(self):
        with open(os.path.join(SCRIPTS, "..", "pipeline", "regions.json")) as f:
            cfg = json.load(f)
        for r in cfg["regions"]:
            names = [s["name"] for s in sources.region_sources(cfg, r)]
            # Every region resolves; Geofabrik daily diffs first, except Sweden (osm.fr minute diffs).
            # openstreetmap.fr's extract where it has the country, else Geofabrik's; the diffs are the
            # planet's (patches.replication), clipped per region.
            want = ["openstreetmap.fr"] if r.get("osmfr") else ["openstreetmap.fr-europe"]
            if r.get("osmfr_parent"):
                self.assertTrue(os.path.isfile(os.path.join(SCRIPTS, "..", r["poly"])), r["id"])
            self.assertEqual(names, want, r["id"])
        self.assertTrue(cfg["patches"]["replication"].startswith("https://planet.openstreetmap.org/"))

    def test_published_source(self):
        self.assertEqual(sources.published_source({"sequenceNumber": 1}), "geofabrik")
        self.assertEqual(sources.published_source({"source": {"name": "openstreetmap.fr"}}), "openstreetmap.fr")


def region_manifest(rid="sweden", with_binaries=True):
    m = {"region": rid, "timestamp": "2026-12-08T20:21:52Z", "sequenceNumber": 5000, "pipeline_version": "pv", "tolerance_m": 1,
         "code_sha": SHA, "built": "2026-12-09T05:00:00Z",
         "formats": {"hxb": 4, "route": 7, "route_mode": "a", "areas": 3, "search": 1, "overlay": 2},
         "files": [{"kind": k, "name": f"{rid}.{n}", "size": 10, "sha256": "0" * 64}
                   for k, n in (("hxb", "1m.hxb"), ("route", "route"), ("areas", "areas"), ("search", "search"))]}
    if with_binaries:
        m["binaries"] = {"tag": "bin-0.1.0-e352665", "version": "0.1.0-e352665", "commit": SHA, "target": X86, "formats": FORMATS}
    return m


class UpdateLatest(unittest.TestCase):
    def test_logical_sha256_passes_through_only_when_present(self):
        m = region_manifest()
        m["files"][0]["logical_sha256"] = "ab" * 32
        with tmpdir() as d:
            json.dump(m, open(os.path.join(d, "sweden.manifest.json"), "w"))
            json.dump(region_manifest("luxembourg"), open(os.path.join(d, "luxembourg.manifest.json"), "w"))
            e = update_latest.entries(d, "o/r", "data-x")
        self.assertEqual(e["sweden"]["files"]["hxb"]["logical_sha256"], "ab" * 32)
        self.assertNotIn("logical_sha256", e["sweden"]["files"]["route"])
        self.assertNotIn("logical_sha256", e["luxembourg"]["files"]["hxb"])
        node = hourly.node_from_manifest(dict(m, build="20261209T0500Z", region="sweden"), "t", True)
        self.assertEqual(node["files"]["hxb"]["logical_sha256"], "ab" * 32)
        self.assertEqual(hourly.head_of(node, None)["files"]["hxb"]["logical_sha256"], "ab" * 32)
        old = hourly.node_from_manifest(dict(region_manifest(), build="20261209T0500Z"), "t", True)
        self.assertNotIn("logical_sha256", old["files"]["hxb"])

    def test_entries_keep_schema_and_add_binaries(self):
        with tmpdir() as d:
            json.dump(region_manifest(), open(os.path.join(d, "sweden.manifest.json"), "w"))
            json.dump(region_manifest("luxembourg", False), open(os.path.join(d, "luxembourg.manifest.json"), "w"))
            e = update_latest.entries(d, "o/r", "data-2026-12-09-r1")
        s = e["sweden"]
        for k in ("release", "timestamp", "sequenceNumber", "pipeline_version", "tolerance_m", "code_sha", "built", "formats", "files", "manifest_url"):
            self.assertIn(k, s)
        self.assertEqual(s["binaries"], {"tag": "bin-0.1.0-e352665", "version": "0.1.0-e352665", "commit": SHA})
        self.assertEqual(s["files"]["hxb"]["url"], "https://github.com/o/r/releases/download/data-2026-12-09-r1/sweden.1m.hxb")
        self.assertEqual(s["files"]["hxb"]["patches"], [])  # HXB v5 patches: none built yet
        self.assertNotIn("patches", s["files"]["route"])
        self.assertNotIn("binaries", e["luxembourg"])
        self.assertNotIn("source", e["luxembourg"])  # no source recorded: no entry
        merged = update_latest.merge({"schema": 1, "regions": {"norway": {"release": "x"}}}, e)
        self.assertEqual(sorted(merged["regions"]), ["luxembourg", "norway", "sweden"])
        self.assertEqual(merged["schema"], 1)


    def test_hxb_patches_pass_through(self):
        m = region_manifest()
        m["files"][0]["patches"] = [{"name": "sweden.1m.from-abcd.patch", "size": 7, "sha256": "c" * 64, "base_sha256": "d" * 64,
                                     "epoch": "00112233aabbccdd"}]
        with tmpdir() as d:
            json.dump(m, open(os.path.join(d, "sweden.manifest.json"), "w"))
            e = update_latest.entries(d, "o/r", "data-x")["sweden"]
        self.assertEqual(e["files"]["hxb"]["patches"], [{"name": "sweden.1m.from-abcd.patch",
                                                         "url": "https://github.com/o/r/releases/download/data-x/sweden.1m.from-abcd.patch",
                                                         "size": 7, "sha256": "c" * 64, "base_sha256": "d" * 64, "epoch": "00112233aabbccdd"}])

    def test_source_entry(self):
        m = region_manifest()
        m["source"] = {"name": "openstreetmap.fr", "url": "https://download.openstreetmap.fr/extracts/europe/sweden-latest.osm.pbf",
                       "sha256": "a" * 64, "size": 1191475014, "md5": "b" * 32}
        with tmpdir() as d:
            json.dump(m, open(os.path.join(d, "sweden.manifest.json"), "w"))
            e = update_latest.entries(d, "o/r", "data-x")["sweden"]
        self.assertEqual(e["source"], {"name": "openstreetmap.fr", "url": m["source"]["url"], "sha256": "a" * 64,
                                       "size": 1191475014, "timestamp": "2026-12-08T20:21:52Z"})
        self.assertEqual(e["sequenceNumber"], 5000)
        old = {"source": {"url": "https://download.geofabrik.de/europe/sweden-latest.osm.pbf", "md5": "c" * 32}, "timestamp": "t"}
        self.assertEqual(update_latest.source_entry(old)["name"], "geofabrik")
        self.assertIsNone(update_latest.source_entry({"source": {"url": None, "local_file": "x.pbf"}}))


class PublishDraft(unittest.TestCase):
    def run_publish(self, replies):
        calls = []

        def fake(method, path, body=None, check=True):
            calls.append((method, path, body))
            return replies.pop(0) if replies else None
        with mock.patch.object(publish, "api_write", fake), contextlib.redirect_stdout(io.StringIO()):
            r = publish.publish_draft("o/r", {"id": 7}, "data-x", "T", "B")
        return r, calls

    def test_every_patch_names_the_tag(self):
        r, calls = self.run_publish([{"tag_name": "data-x", "draft": True}, {"tag_name": "data-x", "draft": False}])
        self.assertEqual(r["tag_name"], "data-x")
        self.assertEqual(len(calls), 2)
        for method, path, body in calls:
            self.assertEqual((method, path, body["tag_name"], body["target_commitish"]), ("PATCH", "repos/o/r/releases/7", "data-x", "main"))
        self.assertIs(calls[1][2]["draft"], False)

    def test_untagged_publish_is_repaired(self):
        r, calls = self.run_publish([{}, {"tag_name": "untagged-abc", "draft": False}, {"tag_name": "data-x", "draft": False}, None])
        self.assertEqual(r["tag_name"], "data-x")
        self.assertEqual(calls[2][2], {"tag_name": "data-x", "target_commitish": "main"})
        self.assertEqual(calls[3][:2], ("DELETE", "repos/o/r/git/refs/tags/untagged-abc"))

    def test_still_wrong_fails(self):
        with self.assertRaises(SystemExit):
            self.run_publish([{}, {"tag_name": "untagged-abc", "draft": False}, {"tag_name": "untagged-abc", "draft": False}])

    def run_5xx(self, after_failure):
        """The publishing PATCH fails with GitHub's empty-body 5xx; the release then reads as
        `after_failure`."""
        calls = []

        def fake(method, path, body=None, check=True):
            calls.append((method, path, body))
            if body.get("draft") is False and sum(1 for c in calls if c[2].get("draft") is False) == 1:
                raise publish.TransientError("gh api -X PATCH -H: exit 1: unexpected end of JSON input")
            return {"tag_name": "data-x", "draft": body.get("draft", True), "name": "T", "body": "B"}
        with mock.patch.object(publish, "api_write", fake), mock.patch.object(publish, "api_get", lambda path: after_failure), \
                mock.patch.object(publish, "PATCH_RETRY_SLEEP", [0, 0, 0, 0]), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            r = publish.publish_draft("o/r", {"id": 7}, "data-x", "T", "B")
        return r, calls

    def test_5xx_after_the_publish_took_effect(self):
        # GitHub published the release but answered 500: no second PATCH, the read release counts.
        r, calls = self.run_5xx({"tag_name": "data-x", "draft": False})
        self.assertEqual(len(calls), 2)
        self.assertEqual((r["tag_name"], r["draft"]), ("data-x", False))

    def test_5xx_before_the_publish_took_effect(self):
        # Still a draft after the 500: the PATCH is sent again.
        r, calls = self.run_5xx({"tag_name": "data-x", "draft": True})
        self.assertEqual(len(calls), 3)
        self.assertIs(calls[2][2]["draft"], False)
        self.assertIs(r["draft"], False)

    def test_empty_body_error_is_transient(self):
        self.assertTrue(publish.transient_gh("unexpected end of JSON input"))
        self.assertFalse(publish.transient_gh("gh: Not Found (HTTP 404)"))


class PruneBinaries(unittest.TestCase):
    def test_keeps_newest_used_and_pinned(self):
        rels = [{"id": i, "tag_name": f"bin-{i}", "draft": False, "created_at": f"2026-11-{i:02d}T00:00:00Z",
                 "published_at": f"2026-11-{i:02d}T00:00:00Z"} for i in range(1, 10)]
        rels.append({"id": 50, "tag_name": "bin-draft", "draft": True, "created_at": "2026-01-01T00:00:00Z", "published_at": None})
        rels.append({"id": 51, "tag_name": "data-2026-01-01", "draft": False, "created_at": "2026-01-01T00:00:00Z", "published_at": "2026-01-01T00:00:00Z"})
        lj = {"regions": {"sweden": {"release": "data-x", "binaries": {"tag": "bin-2"}}, "lux": {"release": "data-y"}}}
        deleted = []
        with tmpdir() as d:
            cfg = os.path.join(d, "regions.json")
            json.dump({"binaries": "bin-1"}, open(cfg, "w"))
            a = mock.Mock(repo="o/r", keep=3, in_use="bin-4", config=cfg, dry_run=False)
            with mock.patch.object(publish, "latest_json", lambda repo: lj), \
                    mock.patch.object(publish, "api_get", lambda path: None), \
                    mock.patch.object(publish, "list_releases", lambda repo: rels), \
                    mock.patch.object(publish, "delete_release", lambda repo, r, why: deleted.append(r["tag_name"])), \
                    contextlib.redirect_stdout(io.StringIO()):
                publish.cmd_prune_binaries(a)
        # newest 3: bin-9, bin-8, bin-7; latest.json: bin-2; in use: bin-4; pinned in config: bin-1
        self.assertEqual(sorted(deleted), ["bin-3", "bin-5", "bin-6"])

    def test_refuses_without_latest_json(self):
        a = mock.Mock(repo="o/r", keep=3, in_use=None, config="/nonexistent", dry_run=True)
        with mock.patch.object(publish, "latest_json", lambda repo: None), \
                mock.patch.object(publish, "api_get", lambda path: None), self.assertRaises(SystemExit):
            publish.cmd_prune_binaries(a)

    def test_hub_keeps_what_the_indexed_repos_use(self):
        index = {"content": base64.b64encode(json.dumps(
            {"repos": [{"name": "a", "repo": "o/a"}, {"name": "b", "repo": "o/b"}]}).encode()).decode()}
        ljs = {"o/a": {"regions": {"x": {"binaries": {"tag": "bin-1"}}}},
               "o/b": {"regions": {"y": {"binaries": {"tag": "bin-2"}}, "z": {}}}}
        with mock.patch.object(publish, "api_get", lambda path: index if path.endswith("index.json") else None), \
                mock.patch.object(publish, "latest_json", lambda repo: ljs.get(repo)):
            self.assertEqual(publish.binaries_in_use("o/hub"), {"bin-1", "bin-2"})
            ljs.pop("o/b")
            with self.assertRaises(SystemExit):
                publish.binaries_in_use("o/hub")


class FinalizeDryRun(unittest.TestCase):
    def test_notes_name_the_binaries(self):
        with tmpdir() as d:
            src, out = os.path.join(d, "src"), os.path.join(d, "out")
            os.makedirs(src)
            m = region_manifest()
            json.dump(m, open(os.path.join(src, "sweden.manifest.json"), "w"))
            open(os.path.join(src, "sweden.sha256"), "w").write("".join(f"{f['sha256']}  {f['name']}\n" for f in m["files"]))
            a = mock.Mock(matrix='{"include":[{"id":"sweden"}]}', out=out, dry_run=True, from_dir=src, repo="o/r", tag="dry-run-x",
                          code_repo="Addemin94/rust-maps")
            with contextlib.redirect_stdout(io.StringIO()) as so:
                publish.cmd_finalize(a)
            notes = open(os.path.join(out, "release-notes.md")).read()
        self.assertIn("`bin-0.1.0-e352665`", notes)
        self.assertIn("sweden: complete", so.getvalue())


# ---- coverage polygons ----

MONACO_POLY = """none
1
   7.456283E+00   4.374326E+01
   7.595671E+00   4.352067E+01
   7.487181E+00   4.348382E+01
   7.417316E+00   4.372397E+01
   7.408583E+00   4.372958E+01
   7.409892E+00   4.373106E+01
   7.412432E+00   4.373207E+01
   7.411995E+00   4.373475E+01
   7.421361E+00   4.374075E+01
   7.422745E+00   4.374231E+01
   7.424507E+00   4.374122E+01
   7.427498E+00   4.374386E+01
   7.428432E+00   4.374628E+01
   7.430337E+00   4.374943E+01
   7.435657E+00   4.375031E+01
   7.436556E+00   4.375096E+01
   7.436454E+00   4.375293E+01
   7.438892E+00   4.375157E+01
   7.439429E+00   4.374990E+01
   7.456283E+00   4.374326E+01
END
END
"""


def poly_text(rings, name="test", scale=5):
    """rings: [(section name, [(x, y) integers in units of 10^-scale degrees])] -> .poly text."""
    out = [name]
    for sect, pts in rings:
        out.append(sect)
        out += [f"\t{x / 10 ** scale:.{scale}f}\t{y / 10 ** scale:.{scale}f}" for x, y in pts]
        out.append("END")
    out.append("END")
    return "\n".join(out) + "\n"


# Independent exact predicates (not the module's) for the containment checks.
def _o(a, b, c):
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _on(p, a, b):
    return _o(a, b, p) == 0 and min(a[0], b[0]) <= p[0] <= max(a[0], b[0]) and min(a[1], b[1]) <= p[1] <= max(a[1], b[1])


def _in_closed(p, ring):
    """Even-odd ray casting with an explicit on-boundary test."""
    inside = False
    for i in range(len(ring)):
        a, b = ring[i], ring[(i + 1) % len(ring)]
        if _on(p, a, b):
            return True
        if (a[1] > p[1]) != (b[1] > p[1]):
            lhs, rhs = (p[0] - a[0]) * (b[1] - a[1]), (p[1] - a[1]) * (b[0] - a[0])
            if (lhs < rhs) if b[1] > a[1] else (lhs > rhs):
                inside = not inside
    return inside


def _cross(p1, p2, q1, q2):
    """Proper crossing of two segments."""
    d1, d2, d3, d4 = _o(q1, q2, p1), _o(q1, q2, p2), _o(p1, p2, q1), _o(p1, p2, q2)
    return d1 * d2 < 0 and d3 * d4 < 0


def _edges(ring):
    return [(ring[i], ring[(i + 1) % len(ring)]) for i in range(len(ring))]


def _bbox_apart(e, f):
    return (max(e[0][0], e[1][0]) < min(f[0][0], f[1][0]) or max(f[0][0], f[1][0]) < min(e[0][0], e[1][0])
            or max(e[0][1], e[1][1]) < min(f[0][1], f[1][1]) or max(f[0][1], f[1][1]) < min(e[0][1], e[1][1]))


def int_rings(fc, scale):
    g = fc["features"][0]["geometry"]
    polys = [g["coordinates"]] if g["type"] == "Polygon" else g["coordinates"]
    out = []
    for p in polys:
        assert len(p) == 1, "no holes"
        r = p[0]
        assert r[0] == r[-1], "closed"
        out.append([(round(x * 10 ** scale), round(y * 10 ** scale)) for x, y in r[:-1]])
    return out


def star(n, seed, fjords=True, radius=100000):
    """A jagged star-shaped (simple, if the radius is large enough for the integer rounding) ring of
    n vertices, counter-clockwise, in 1e-5 degrees."""
    import math
    import random
    rnd = random.Random(seed)
    pts = []
    for i in range(n):
        t = 2 * math.pi * i / n
        r = radius * (1 + 0.3 * math.sin(5 * t)) * rnd.uniform(0.6, 1.0)
        if fjords and rnd.random() < 0.02:
            r *= 0.05  # a deep, narrow inlet
        pts.append((1500000 + round(r * math.cos(t)), 5500000 + round(r * math.sin(t))))
    return pts


def comb(teeth, depth=50000, w=1000, top=60000):
    """A comb: a bar with `teeth` deep slots cut from the top (simple, not star-shaped), counter-clockwise."""
    pts = [(0, 0), (2 * w * teeth + w, 0), (2 * w * teeth + w, top)]
    for i in range(teeth, 0, -1):
        x = 2 * w * i
        pts += [(x, top), (x, top - depth), (x - w, top - depth), (x - w, top)]
    pts.append((0, top))
    out = []
    for p in pts:
        if not out or out[-1] != p:
            out.append(p)
    return out


class Coverage(unittest.TestCase):
    def assert_covers(self, orig, new):
        """Every original vertex inside-or-on, no original edge properly crosses a new edge, the new ring is simple."""
        for p in orig:
            self.assertTrue(_in_closed(p, new), f"vertex {p} outside")
        ne = _edges(new)
        for e in _edges(orig):
            for f in ne:
                if not _bbox_apart(e, f):
                    self.assertFalse(_cross(e[0], e[1], f[0], f[1]), f"edge {e} crosses {f}")
        self.assertEqual(len(set(new)), len(new))
        for i in range(len(ne)):
            for j in range(i + 2, len(ne)):
                if not (i == 0 and j == len(ne) - 1) and not _bbox_apart(ne[i], ne[j]):
                    self.assertFalse(_cross(*ne[i], *ne[j]), "simplified ring self-intersects")
        self.assertGreater(coverage.area2(new), 0, "counter-clockwise")

    def test_parse_holes_and_multiple_outers(self):
        sq = lambda x0, y0, s: [(x0, y0), (x0 + s, y0), (x0 + s, y0 + s), (x0, y0 + s), (x0, y0)]
        text = poly_text([("1", sq(0, 0, 1000000)), ("!1", sq(200000, 200000, 100000)),
                          ("2", sq(2000000, 2000000, 1000000)[::-1])])  # clockwise input
        text = text.replace("\t20.00000\t20.00000", "   2.000000E+01   2.000000E+01")  # E-notation as Geofabrik writes it
        p = coverage.parse_poly(text)
        self.assertEqual([(r["name"], r["hole"], len(r["points"])) for r in p["rings"]], [("1", False, 5), ("!1", True, 5), ("2", False, 5)])
        fc, info = coverage.coverage_geojson(text, region="r", source="geofabrik", polygon_url="https://x/r.poly")
        self.assertEqual(fc["type"], "FeatureCollection")
        self.assertEqual(len(fc["features"]), 1)
        f = fc["features"][0]
        self.assertEqual(f["geometry"]["type"], "MultiPolygon")
        self.assertEqual(f["properties"], {"region": "r", "source": "geofabrik", "polygon_url": "https://x/r.poly", "vertices_original": 12,
                                           "vertices": 8, "simplified": False, "holes_dropped": 1, "covering": True})
        self.assertEqual(fc["bbox"], [0.0, 0.0, 30.0, 30.0])
        self.assertEqual(f["bbox"], fc["bbox"])
        rings = int_rings(fc, 5)
        self.assertEqual(len(rings), 2)
        for r in rings:
            self.assertGreater(coverage.area2(r), 0)
        self.assertEqual(sorted(rings[1]), sorted([(2000000, 2000000), (3000000, 2000000), (3000000, 3000000), (2000000, 3000000)]))
        # One outer ring: a Polygon; written in compact JSON that parses back the same.
        fc1, _ = coverage.coverage_geojson(poly_text([("a", sq(0, 0, 1000))]))
        self.assertEqual(fc1["features"][0]["geometry"]["type"], "Polygon")
        self.assertEqual(json.loads(coverage.dumps(fc1)), fc1)

    def test_parse_errors(self):
        good = poly_text([("1", [(0, 0), (10, 0), (10, 10)])])
        coverage.parse_poly(good)
        for bad in ("", good.rsplit("END", 1)[0], good.replace("\t0.00010\t0.00000", "\t1 2 3"),
                    good.replace("0.00010", "abc"), "x\n!1\n0 0\n1 0\n1 1\nEND\nEND\n", good + "junk\n",
                    good.replace("0.00010", "200")):
            with self.assertRaises(ValueError, msg=repr(bad)):
                coverage.coverage_geojson(bad)
        with self.assertRaises(ValueError):  # degenerate ring
            coverage.coverage_geojson("x\n1\n0 0\n1 1\n2 2\nEND\nEND\n")

    def test_coordinates_are_the_input_decimals(self):
        fc, info = coverage.coverage_geojson(MONACO_POLY, region="monaco", source="geofabrik")
        self.assertEqual((info["vertices"], info["vertices_original"], info["simplified"]), (19, 19, False))
        ring = fc["features"][0]["geometry"]["coordinates"][0]
        self.assertIn([7.595671, 43.52067], ring)
        self.assertEqual(fc["bbox"], [7.408583, 43.48382, 7.595671, 43.75293])

    def test_real_polygon_simplified_covers(self):
        orig = [(round(float(x) * 1e6), round(float(y) * 1e6)) for x, y in coverage.parse_poly(MONACO_POLY)["rings"][0]["points"][:-1]]
        if coverage.area2(orig) < 0:
            orig = orig[::-1]
        for target in (15, 10, 6, 3):
            fc, info = coverage.coverage_geojson(MONACO_POLY, max_vertices=target)
            self.assertTrue(info["simplified"])
            self.assertEqual(info["hull_rings"], 0)
            new = int_rings(fc, 6)[0]
            self.assertLess(len(new), 19)
            self.assertTrue(set(new) <= set(orig), "only input vertices are kept")
            self.assert_covers(orig, new)

    def test_jagged_star_simplified_covers(self):
        orig = star(3000, seed=7)
        fc, info = coverage.coverage_geojson(poly_text([("1", orig + orig[:1])]), max_vertices=200)
        self.assertTrue(info["simplified"])
        self.assertLessEqual(info["vertices"], 200)
        self.assertEqual(info["vertices_original"], 3000)
        self.assertEqual(info["hull_rings"], 0)
        new = int_rings(fc, 5)[0]
        self.assert_covers(orig, new)

    def test_clockwise_comb_with_island_in_a_slot(self):
        c = comb(40)
        island = [(2 * 1000 * 20 - 800, 20000), (2 * 1000 * 20 - 200, 20000), (2 * 1000 * 20 - 500, 30000)]  # inside slot 20
        text = poly_text([("1", c[::-1] + c[-1:]), ("2", island + island[:1])])
        fc, info = coverage.coverage_geojson(text, max_vertices=60)
        main, isl = int_rings(fc, 5)
        self.assert_covers(c, main)
        self.assert_covers(island, isl)
        self.assertEqual((info["vertices"], info["hull_rings"]), (60, 0))
        # The slot holding the island stays open: the island is not inside the simplified bar.
        for p in island:
            self.assertFalse(_in_closed(p, main))

    def test_self_intersecting_input_still_covered(self):
        # A bowtie (figure eight, lobes of different size) with jagged edges: not simple, so the pocket
        # filling may not cover it; the vertex check then falls back to the hull, which does.
        def jag(p, q, n=60):
            return [(p[0] + (q[0] - p[0]) * i // n + (300 if i % 2 else 0), p[1] + (q[1] - p[1]) * i // n) for i in range(n)]
        a, b, c, d = (0, 0), (100000, 100000), (100000, 40000), (0, 100000)
        pts = jag(a, b) + jag(b, c) + jag(c, d) + jag(d, a)
        fc, info = coverage.coverage_geojson(poly_text([("1", pts + pts[:1])]), max_vertices=50)
        self.assertTrue(info["simplified"])
        new = int_rings(fc, 5)[0]
        for p in pts:
            self.assertTrue(_in_closed(p, new))

    def test_fetch_retries_then_fails(self):
        mock.patch.object(coverage, "RETRY_SLEEP", [0, 0]).start()
        self.addCleanup(mock.patch.stopall)
        url = "https://poly.invalid/europe/monaco.poly"
        h = FakeHTTP({url: [OSError("down"), (MONACO_POLY.encode(), {})]})
        mock.patch.object(coverage, "open_url", lambda u, timeout=60: h(u, timeout)).start()
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(coverage.fetch_poly(url), MONACO_POLY)
            self.assertEqual(len(h.calls), 2)
            h2 = FakeHTTP({})
            mock.patch.object(coverage, "open_url", lambda u, timeout=60: h2(u, timeout)).start()
            with self.assertRaises(RuntimeError):
                coverage.fetch_poly(url)
        self.assertEqual(len(h2.calls), 3)

    def test_build_region_make_coverage(self):
        url = "https://download.openstreetmap.fr/polygons/europe/monaco.poly"
        mock.patch.object(build_region.coverage, "fetch_poly", lambda u: MONACO_POLY if u == url else 1 / 0).start()
        self.addCleanup(mock.patch.stopall)
        with tmpdir() as d:
            self.assertIsNone(build_region.make_coverage({"name": "x", "poly": None}, "monaco", d))
            c = build_region.make_coverage({"name": "openstreetmap.fr", "poly": url}, "monaco", d)
            p = os.path.join(d, "monaco.coverage.geojson")
            data = open(p, "rb").read()
        self.assertEqual({k: c[k] for k in ("name", "size", "sha256", "source", "polygon_url", "vertices", "simplified")},
                         {"name": "monaco.coverage.geojson", "size": len(data), "sha256": sha(data), "source": "openstreetmap.fr",
                          "polygon_url": url, "vertices": 19, "simplified": False})
        self.assertEqual(c["bbox"], [7.408583, 43.48382, 7.595671, 43.75293])
        fc = json.loads(data)
        self.assertEqual(fc["features"][0]["properties"]["source"], "openstreetmap.fr")
        self.assertEqual(fc["features"][0]["properties"]["region"], "monaco")

    def test_source_poly_urls(self):
        s = sources.region_sources({"regions": []}, {"id": "x", "geofabrik": "europe/monaco"})
        self.assertEqual([x["poly"] for x in s], ["https://download.geofabrik.de/europe/monaco.poly",
                                                  "https://download.openstreetmap.fr/polygons/europe/monaco.poly"])
        cfg = {"sources": [{"name": "geofabrik", "pbf": "https://g/{path}.pbf", "md5": None, "state": "https://g/{path}.txt"},
                           {"name": "mirror", "pbf": "https://m/{path}.pbf", "state": "https://m/{path}.txt"},
                           {"name": "nopoly", "pbf": "https://n/{path}.pbf", "state": "https://n/{path}.txt", "poly": None}],
               "geofabrik_base": "https://gf.example"}
        s = sources.region_sources(cfg, {"id": "x", "geofabrik": "europe/monaco"})
        self.assertEqual([x["poly"] for x in s], ["https://gf.example/europe/monaco.poly", None, None])
        with self.assertRaises(ValueError):
            sources.config_sources({"sources": [{"name": "a", "pbf": "https://x/{path}", "state": "https://x/{path}", "poly": "http://x/{path}"}]})
        # A data repo's config (the hub's own has no regions).
        cfg = {"sources": [{"name": "openstreetmap.fr", "region_key": "osmfr", "pbf": "https://download.openstreetmap.fr/extracts/{path}-latest.osm.pbf",
                            "md5": None, "state": "https://download.openstreetmap.fr/extracts/{path}.state.txt",
                            "poly": "https://download.openstreetmap.fr/polygons/{path}.poly"}]}
        r = {"id": "sweden", "osmfr": "europe/sweden", "sources": ["openstreetmap.fr"]}
        self.assertEqual([x["poly"] for x in sources.region_sources(cfg, r)], ["https://download.openstreetmap.fr/polygons/europe/sweden.poly"])


def with_coverage(m, data=b'{"type":"FeatureCollection"}\n'):
    rid = m["region"]
    m["coverage"] = {"name": f"{rid}.coverage.geojson", "size": len(data), "sha256": sha(data), "bbox": [10.5, 55.0, 24.2, 69.1],
                     "source": "openstreetmap.fr", "polygon_url": f"https://download.openstreetmap.fr/polygons/europe/{rid}.poly",
                     "vertices": 381, "vertices_original": 381, "simplified": False, "holes_dropped": 0}
    return m


def sums_text(m, extra=True):
    fs = list(m["files"]) + ([m["coverage"]] if extra and m.get("coverage") else [])
    return "".join(f"{f['sha256']}  {f['name']}\n" for f in fs)


class CoveragePublish(unittest.TestCase):
    def test_latest_entry(self):
        with tmpdir() as d:
            json.dump(with_coverage(region_manifest()), open(os.path.join(d, "sweden.manifest.json"), "w"))
            json.dump(region_manifest("luxembourg"), open(os.path.join(d, "luxembourg.manifest.json"), "w"))
            e = update_latest.entries(d, "o/r", "data-x")
        c = e["sweden"]["coverage"]
        self.assertEqual(c, {"name": "sweden.coverage.geojson", "url": "https://github.com/o/r/releases/download/data-x/sweden.coverage.geojson",
                             "size": 29, "sha256": sha(b'{"type":"FeatureCollection"}\n'), "bbox": [10.5, 55.0, 24.2, 69.1],
                             "source": "openstreetmap.fr"})
        self.assertEqual(sorted(e["sweden"]["files"]), ["areas", "hxb", "route", "search"])  # not a file kind
        self.assertNotIn("coverage", e["luxembourg"])  # older manifests: no key

    def finalize(self, manifests, sums=None):
        with tmpdir() as d:
            src, out = os.path.join(d, "src"), os.path.join(d, "out")
            os.makedirs(src)
            for m in manifests:
                json.dump(m, open(os.path.join(src, f"{m['region']}.manifest.json"), "w"))
                open(os.path.join(src, f"{m['region']}.sha256"), "w").write((sums or {}).get(m["region"], sums_text(m)))
            matrix = json.dumps({"include": [{"id": m["region"]} for m in manifests]})
            a = mock.Mock(matrix=matrix, out=out, dry_run=True, from_dir=src, repo="o/r", tag="dry-run-x", code_repo="Addemin94/rust-maps")
            with contextlib.redirect_stdout(io.StringIO()) as so:
                publish.cmd_finalize(a)
            res = {n: open(os.path.join(out, n)).read() for n in os.listdir(out)} if os.path.isdir(out) else {}
        return so.getvalue(), res

    def test_finalize_with_and_without_coverage(self):
        sw, lu = with_coverage(region_manifest()), region_manifest("luxembourg")
        log, res = self.finalize([sw, lu])
        self.assertIn("sweden: complete (5 files", log)
        self.assertIn("luxembourg: complete (4 files", log)
        self.assertIn(f"{sw['coverage']['sha256']}  sweden.coverage.geojson", res["SHA256SUMS"])
        self.assertNotIn("luxembourg.coverage", res["SHA256SUMS"])
        self.assertIn("`sweden.coverage.geojson` 381 vertices", res["release-notes.md"])
        with tmpdir() as d:
            open(os.path.join(d, "sweden.manifest.json"), "w").write(res["sweden.manifest.json"])
            open(os.path.join(d, "luxembourg.manifest.json"), "w").write(res["luxembourg.manifest.json"])
            e = update_latest.entries(d, "o/r", "data-x")
        self.assertIn("coverage", e["sweden"])
        self.assertNotIn("coverage", e["luxembourg"])

    def test_finalize_rejects_sha256_without_coverage(self):
        sw = with_coverage(region_manifest())
        log, res = self.finalize([sw], sums={"sweden": sums_text(sw, extra=False)})
        self.assertIn("sweden: incomplete", log)
        self.assertNotIn("SHA256SUMS", res)

    def test_check_region_needs_the_coverage_asset(self):
        m = with_coverage(region_manifest())
        mb, sb = json.dumps(m).encode(), sums_text(m).encode()
        blobs = {"sweden.manifest.json": mb, "sweden.sha256": sb}
        assets = {n: {"id": n, "name": n, "size": len(b), "state": "uploaded"} for n, b in blobs.items()}
        for fe in publish.region_set(m):
            assets[fe["name"]] = {"id": fe["name"], "name": fe["name"], "size": fe["size"], "state": "uploaded", "digest": f"sha256:{fe['sha256']}"}
        fetch = lambda x: blobs[x["id"]]
        self.assertEqual(publish.check_region("sweden", assets, fetch)[3], [])
        bad = dict(assets, **{"sweden.coverage.geojson": dict(assets["sweden.coverage.geojson"], size=1)})
        self.assertTrue(any("coverage" in p for p in publish.check_region("sweden", bad, fetch)[3]))
        del bad["sweden.coverage.geojson"]
        self.assertTrue(any("sweden.coverage.geojson: missing" in p for p in publish.check_region("sweden", bad, fetch)[3]))
        self.assertTrue(publish.region_asset_re("sweden").match("sweden.coverage.geojson"))
        # HXB v5 builder-side state is never a release asset.
        self.assertFalse(publish.region_asset_re("sweden").match("sweden.1m.epoch"))
        self.assertFalse(publish.region_asset_re("sweden").match("sweden.1m.idents"))

    def test_upload_plan_and_cleanup(self):
        data = b'{"type":"FeatureCollection"}\n'
        m = with_coverage(region_manifest(), data)
        with tmpdir() as d:
            for fe in m["files"]:
                open(os.path.join(d, fe["name"]), "wb").write(b"x" * fe["size"])
            open(os.path.join(d, "sweden.coverage.geojson"), "wb").write(data)
            json.dump(m, open(os.path.join(d, "sweden.manifest.json"), "w"))
            open(os.path.join(d, "sweden.sha256"), "w").write(sums_text(m))
            _, plan = publish.region_files(d, "sweden")
            names = [n for n, _, _ in plan]
            self.assertEqual(names[4:], ["sweden.coverage.geojson", "sweden.sha256", "sweden.manifest.json"])
            a = mock.Mock(dir=d, region="sweden", dry_run=True, repo="o/r", tag="dry-run-x")
            with contextlib.redirect_stdout(io.StringIO()):
                publish.cmd_upload(a)
            self.assertEqual(sorted(os.listdir(d)), ["sweden.manifest.json", "sweden.sha256"])


class ApiBudgets(unittest.TestCase):
    def test_pending_split(self):
        import check_updates as cu
        self.assertEqual(cu.pending_want({"pending_nodes": list(range(33105))}, "anchor", {}), 56)
        self.assertEqual(cu.pending_want({"pending_nodes": []}, "anchor", {}), 0)
        self.assertEqual(cu.pending_want({"pending_nodes": [1]}, "hourly", {}), 0)
        self.assertEqual(cu.pending_want({"resync": True}, "anchor", {}), 60)            # before pending lists: edge scan
        self.assertEqual(cu.pending_want({}, "anchor", {"osmfr_parent": "europe"}), 0)   # cut with complete ways
        cfg = {"patches": {"api_budget_per_run": 500, "api_budget_per_region": 6}}
        inc = [{"api_pending": 60}, {"api_pending": 56}] + [{"api_pending": 0}] * 47
        self.assertEqual(cu.api_budgets(cfg, inc), 6)
        self.assertEqual([i["api_pending"] for i in inc[:2]], [60, 56])                 # 500 - 6 * 49 = 206 covers it
        inc = [{"api_pending": 60} for _ in range(49)]
        cu.api_budgets(cfg, inc)
        self.assertLessEqual(sum(i["api_pending"] for i in inc) + 6 * 49, 500)


if __name__ == "__main__":
    unittest.main()


class BordersTest(unittest.TestCase):
    def test_latest_merges_border_graphs(self):
        with tempfile.TemporaryDirectory() as d:
            e = {"release": "data-x", "name": "nordics.borders", "size": 3, "sha256": "a" * 64, "cut_hash": "h",
                 "regions": {"sweden": "b" * 64, "norway": "c" * 64}}
            with open(os.path.join(d, "nordics.borders.entry.json"), "w") as f:
                json.dump(e, f)
            b = update_latest.border_entries(d, "o/r")
            self.assertEqual(b["nordics"]["url"], "https://github.com/o/r/releases/download/data-x/nordics.borders")
            cur = {"regions": {}, "borders": {"other": {"x": 1}}}
            m = update_latest.merge(cur, {}, b)
            self.assertEqual(sorted(m["borders"]), ["nordics", "other"])
            self.assertNotIn("borders", update_latest.merge({"regions": {}}, {}, {}))

    def test_cut_set_config(self):
        cfg = {"cut_sets": {"s": {"enabled": False, "cuts": "x", "regions": ["a"]}}}
        self.assertIsNone(build_region.cut_of(cfg, "a"))
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s.cuts.json")
            with open(p, "w") as f:
                json.dump({"format": "rust-maps-cuts", "hash": "h", "regions": [{"id": "a"}]}, f)
            cfg = {"cut_sets": {"s": {"enabled": True, "cuts": p, "regions": ["a"]}}}
            self.assertEqual(build_region.cut_of(cfg, "a"), {"set": "s", "path": p, "hash": "h"})
            self.assertIsNone(build_region.cut_of(cfg, "b"))

    def test_region_set_lists_the_cut_file(self):
        m = {"files": [], "cut": {"name": "a.cuts.json", "size": 1, "sha256": "d" * 64}}
        self.assertEqual(publish.region_set(m)[-1]["name"], "a.cuts.json")
        self.assertTrue(publish.region_asset_re("a").match("a.cuts.json"))


class Patches(unittest.TestCase):
    """Patch bases (builder_state.py), patch files in the release set and in latest.json."""

    def rel(self, tag, published):
        return {"tag_name": tag, "draft": False, "published_at": published}

    def man(self, pv="pv1", epoch="00112233aabbccdd", started="2026-12-01T00:00:00Z"):
        return {"pipeline_version": pv, "hxb_epoch": epoch, "hxb_epoch_started": started}

    def test_pick_bases(self):
        now = publish.parse_time("2026-12-11T00:00:00Z")
        pc = dict(builder_state.DEFAULTS)
        ms = [(self.rel("data-3", "2026-12-10T00:00:00Z"), self.man()),
              (self.rel("data-2", "2026-12-09T00:00:00Z"), self.man()),
              (self.rel("data-1", "2026-12-08T00:00:00Z"), self.man())]
        bases, epoch, started, _ = builder_state.pick_bases(ms, "pv1", pc, now)
        self.assertEqual([r["tag_name"] for r, _ in bases], ["data-3", "data-2"])
        self.assertEqual((epoch, started), ("00112233aabbccdd", "2026-12-01T00:00:00Z"))
        # Another epoch in between: only the newest epoch's releases.
        ms[1] = (ms[1][0], self.man(epoch="ffffffffffffffff"))
        bases, _, _, _ = builder_state.pick_bases(ms, "pv1", pc, now)
        self.assertEqual([r["tag_name"] for r, _ in bases], ["data-3", "data-1"])
        # Fresh epoch: new pipeline_version, an old epoch, not v5, disabled, nothing published.
        for args in ((ms, "pv2", pc), ([(ms[0][0], self.man(started="2026-11-01T00:00:00Z"))], "pv1", pc),
                     ([(ms[0][0], self.man(epoch=None))], "pv1", pc), (ms, "pv1", pc | {"enabled": False}), ([], "pv1", pc)):
            self.assertEqual(builder_state.pick_bases(*args, now)[0], [], args[1:])

    def test_region_set_and_names(self):
        p1 = {"name": "sweden.1m.from-0123456789ab.patch", "size": 5, "sha256": "c" * 64, "base_sha256": "d" * 64, "epoch": "e" * 16}
        p2 = {"name": "sweden.route.from-ba9876543210.patch", "size": 6, "sha256": "f" * 64, "base_sha256": "a" * 64}
        m = {"files": [{"kind": "hxb", "name": "sweden.1m.hxb", "size": 1, "sha256": "1" * 64, "patches": [p1]},
                       {"kind": "route", "name": "sweden.route", "size": 2, "sha256": "2" * 64, "patches": [p2]}]}
        names = [fe["name"] for fe in publish.region_set(m)]
        self.assertEqual(names, ["sweden.1m.hxb", "sweden.route", p1["name"], p2["name"]])
        pat = publish.region_asset_re("sweden")
        for n in names + ["sweden.search.from-0123456789ab.patch", "sweden.areas.from-0123456789ab.patch"]:
            self.assertTrue(pat.match(n), n)
        for n in ["sweden.route.from-xyz.patch", "norway.1m.from-0123456789ab.patch", "sweden.route.patch"]:
            self.assertFalse(pat.match(n), n)
        e = update_latest.file_entry(m["files"][1], "https://x")
        self.assertEqual(e["patches"], [{"name": p2["name"], "url": f"https://x/{p2['name']}", "size": 6, "sha256": "f" * 64, "base_sha256": "a" * 64}])
        self.assertNotIn("patches", update_latest.file_entry({"kind": "search", "name": "s", "size": 1, "sha256": "3" * 64}, "https://x"))


patch_graph = load("patch_graph")
hourly = load("hourly")
REP = "https://download.openstreetmap.fr/replication/europe/sweden/minute"
REP_STATE = REP + "/state.txt"


def node(bid, files, patches=None, full=False, level=0, release="patches-x"):
    return {"build": bid, "release": release, "full": full, "level": level,
            "files": {k: {"name": f"s.{k}", "size": sz, "sha256": sh} for k, (sh, sz) in files.items()},
            "patches": {k: [{"from": f, "name": n, "size": sz, "sha256": "e" * 64, "base_sha256": b} for f, n, sz, b in ps]
                        for k, ps in (patches or {}).items()}}


class PatchGraph(unittest.TestCase):
    """scripts/patch_graph.py: build ids, levels, bases, cheapest paths."""

    def test_ids_levels_bases(self):
        self.assertEqual(patch_graph.build_id("2026-12-11T14:00:36Z"), "20261211T1400Z")
        self.assertEqual(patch_graph.build_id("2026-12-11T14\\:00\\:36Z"), "20261211T1400Z")
        lv = [6, 24]
        self.assertEqual(patch_graph.level_of("20261211T0105Z", None, lv), 2)
        self.assertEqual(patch_graph.level_of("20261211T0105Z", "20261211T0010Z", lv), 0)
        self.assertEqual(patch_graph.level_of("20261211T0605Z", "20261211T0510Z", lv), 1)
        self.assertEqual(patch_graph.level_of("20261212T0005Z", "20261211T2310Z", lv), 2)
        builds = [{"build": "a", "level": 2}, {"build": "b", "level": 0}, {"build": "c", "level": 1}, {"build": "d", "level": 0}]
        self.assertEqual(patch_graph.bases_for(builds, lv, 0, False), ["d", "c"])  # hourly: prev + last 6 h anchor
        self.assertEqual(patch_graph.bases_for(builds, lv, 1, False), ["d", "c", "a"])  # 6 h anchor: + last daily
        self.assertEqual(patch_graph.bases_for(builds, lv, 2, False), ["d", "c", "a"])  # daily: + previous daily
        self.assertEqual(patch_graph.bases_for(builds[:2], lv, 2, True), ["b", "a"])
        self.assertEqual(patch_graph.bases_for(builds + [{"build": "e", "level": 0}], lv, 2, True), ["e", "c", "a"])
        self.assertEqual(patch_graph.bases_for(builds, [24], 1, True), ["d", "c", "a"])  # c: a daily anchor in a [24] scheme
        self.assertEqual(patch_graph.bases_for([], lv, 2, True), [])
        self.assertEqual(patch_graph.patch_asset("sweden", "20261211T1400Z", "sweden.1m.from-0123456789ab.patch"),
                         "sweden.20261211T1400Z.1m.from-0123456789ab.patch")

    def test_best_path(self):
        A, B, C, D = ("a" * 64, "b" * 64, "c" * 64, "d" * 64)
        g = [node("b0", {"hxb": (A, 1000)}, full=True, level=2),
             node("b1", {"hxb": (B, 1000)}, {"hxb": [("b0", "p01", 5, A)]}),
             node("b2", {"hxb": (C, 1000)}, {"hxb": [("b1", "p12", 5, B), ("b0", "p02", 12, A)]}),
             node("b3", {"hxb": (D, 1000)}, {"hxb": [("b2", "p23", 5, C)]})]
        start, full, steps = patch_graph.best_path(g, "hxb", [], "b3")
        self.assertEqual((start, full, [p["name"] for _, p in steps]), ("b0", True, ["p01", "p12", "p23"]))  # 15 < 17
        start, full, steps = patch_graph.best_path(g, "hxb", ["b2"], "b3")
        self.assertEqual((start, full, [p["name"] for _, p in steps]), ("b2", False, ["p23"]))
        self.assertEqual(patch_graph.best_path(g, "hxb", [], "b0")[2], [])
        self.assertIsNone(patch_graph.best_path(g, "hxb", [], "zz"))

    def test_day_files(self):
        with tmpdir() as d:
            patch_graph.add_build(d, "sweden", "e" * 16, {"build": "20261211T0100Z", "files": {}})
            patch_graph.add_build(d, "sweden", "e" * 16, {"build": "20261211T0000Z", "files": {}})
            patch_graph.add_build(d, "sweden", "e" * 16, {"build": "20261211T0100Z", "files": {}, "x": 1})
            b = patch_graph.load_days(d, "sweden", "e" * 16, ["20261211", "20261210"])
            self.assertEqual([x["build"] for x in b], ["20261211T0000Z", "20261211T0100Z"])
            self.assertEqual(b[1].get("x"), 1)


class HourlyCheck(CheckUpdates):
    """check_updates.py with patches.hourly: anchor / hourly / nothing per region."""

    def run_h(self, latest, rep_seq, rep_ts, **kw):
        srcs = [dict(s) for s in sources.default_sources()]
        for s in srcs:
            if s["name"] == "openstreetmap.fr":
                s["replication"] = "https://download.openstreetmap.fr/replication/{path}/minute"
        states = {GF_STATE: state_txt(5000, "2026-12-10T20:21:52Z"), FR_STATE: state_txt(7407125, "2026-12-09T02:46:48Z"),
                  REP_STATE: state_txt(rep_seq, rep_ts)}
        with mock.patch.object(sys.modules[__name__], "CFG_SOURCES", srcs):
            orig = json.dump

            def dump(obj, fp, *a, **k):
                if isinstance(obj, dict) and "regions" in obj and "data_repo" in obj:
                    obj = dict(obj) | {"patches": {"hourly": True}}
                return orig(obj, fp, *a, **k)
            with mock.patch.object(json, "dump", dump):
                return self.run_check(latest, states=states, **kw)

    def head(self, seq, ts, anchor_ts):
        e = self.pub(5000, ts=anchor_ts)
        e["regions"]["sweden"]["head"] = {"build": patch_graph.build_id(ts), "sequenceNumber": seq, "timestamp": ts, "stream": REP}
        return e

    def test_modes(self):
        # Legacy Geofabrik entry from yesterday, minute data of today: the first anchor.
        ids, _, inc, _ = self.run_h(self.pub(5000, ts="2026-12-10T20:21:52Z"), 7410621, "2026-12-11T14:02:36Z")
        self.assertEqual((ids, inc[0]["mode"], inc[0]["sequence"], inc[0]["replication"]), (["sweden"], "anchor", 7410621, REP))
        self.assertEqual(inc[0]["sources"][0], "openstreetmap.fr")
        # Head of today, newer minute data today: hourly.
        lj = self.head(7410500, "2026-12-11T12:00:00Z", "2026-12-11T00:10:00Z")
        ids, _, inc, _ = self.run_h(lj, 7410621, "2026-12-11T14:02:36Z")
        self.assertEqual(inc[0]["mode"], "hourly")
        # Nothing new: nothing built.
        self.assertEqual(self.run_h(lj, 7410500, "2026-12-11T12:00:00Z")[:2], ([], "false"))
        # A new UTC day: anchor.
        self.assertEqual(self.run_h(lj, 7411900, "2026-12-12T00:20:00Z")[2][0]["mode"], "anchor")
        # A new pipeline version: anchor even without new data.
        self.assertEqual(self.run_h(lj, 7410500, "2026-12-11T12:00:00Z", pv="other")[2][0]["mode"], "anchor")


class HourlyPublish(unittest.TestCase):
    """hourly.py: graph nodes, latest.json heads, uploads into the day's patches release."""

    def manifest(self):
        return {"region": "sweden", "build": "20261211T1400Z", "level": 0, "mode": "hourly", "publish": "patches",
                "timestamp": "2026-12-11T14:00:36Z", "sequenceNumber": 7410621, "built": "x", "stream": REP,
                "hxb_epoch": "e" * 16, "hxb_epoch_started": "2026-12-10T00:00:00Z",
                "files": [{"kind": "hxb", "name": "sweden.1m.hxb", "size": 10, "sha256": "a" * 64,
                           "patches": [{"name": "sweden.1m.from-bbbbbbbbbbbb.patch", "size": 3, "sha256": sha(b"pat"), "base_sha256": "b" * 64,
                                        "from": "20261211T1300Z"}]},
                          {"kind": "areas", "name": "sweden.areas", "size": 5, "sha256": "c" * 64}]}

    def test_node_and_head(self):
        m = self.manifest()
        n = hourly.node_from_manifest(m, "patches-2026-12-11", False, lambda x: patch_graph.patch_asset("sweden", m["build"], x))
        self.assertEqual(n["patches"]["hxb"][0]["name"], "sweden.20261211T1400Z.1m.from-bbbbbbbbbbbb.patch")
        self.assertEqual(n["patches"]["hxb"][0]["from"], "20261211T1300Z")
        self.assertNotIn("areas", n["patches"])
        lj = {"schema": 1, "regions": {"sweden": {"release": "data-x", "files": {}, "head": {"epoch": "e" * 16, "graph": {"days": ["20261210"]}}}}}
        j = hourly.set_head(lj, "sweden", n)
        h = j["regions"]["sweden"]["head"]
        self.assertEqual((h["build"], h["release"], h["full"], h["stream"]), ("20261211T1400Z", "patches-2026-12-11", False, REP))
        self.assertEqual(h["graph"], {"path": "graph/sweden/" + "e" * 16, "days": ["20261210", "20261211"]})
        self.assertEqual(h["files"]["hxb"]["patches"][0]["base_sha256"], "b" * 64)
        self.assertEqual(j["regions"]["sweden"]["release"], "data-x")  # the anchor stays
        # Another epoch: the days start again.
        lj["regions"]["sweden"]["head"]["epoch"] = "f" * 16
        self.assertEqual(hourly.set_head(lj, "sweden", n)["regions"]["sweden"]["head"]["graph"]["days"], ["20261211"])

    def test_upload(self):
        m = self.manifest()
        with tmpdir() as d:
            json.dump(m, open(os.path.join(d, "sweden.manifest.json"), "w"))
            open(os.path.join(d, "sweden.1m.from-bbbbbbbbbbbb.patch"), "wb").write(b"pat")
            open(os.path.join(d, "sweden.1m.hxb"), "wb").write(b"0123456789")
            uploaded = []

            def upload_asset(repo, rel, path, name=None, have=None):
                uploaded.append((repo, rel["id"], name, open(path, "rb").read()))
                b = open(path, "rb").read()
                return {"name": name, "size": len(b), "state": "uploaded", "digest": "sha256:" + sha(b)}
            with mock.patch.object(hourly.publish, "upload_asset", upload_asset), \
                    mock.patch.object(hourly.publish, "api_get", lambda p: {"id": 7, "tag_name": "patches-2026-12-11", "assets": []}), \
                    mock.patch.object(hourly.publish, "list_assets", side_effect=AssertionError("listed the release")), \
                    mock.patch.object(hourly.publish, "step_summary", lambda t: None), contextlib.redirect_stdout(io.StringIO()):
                hourly.cmd_upload(argparse_ns(region="sweden", dir=d, repo="o/r", dry_run=False))
            self.assertEqual(uploaded, [("o/r", 7, "sweden.20261211T1400Z.1m.from-bbbbbbbbbbbb.patch", b"pat")])
            n = json.load(open(os.path.join(d, "sweden.node.json")))
            self.assertEqual((n["release"], n["full"]), ("patches-2026-12-11", False))
            self.assertFalse(os.path.exists(os.path.join(d, "sweden.1m.hxb")))

    def test_upload_asset_one_request_by_id(self):
        with tmpdir() as d:
            p = os.path.join(d, "p.bin")
            open(p, "wb").write(b"payload")
            rel = {"id": 7, "tag_name": "patches-2026-12-11", "draft": False, "assets": []}
            done = mock.Mock(returncode=0, stdout=json.dumps({"name": "p.bin", "size": 7, "state": "uploaded"}), stderr="")
            with mock.patch.object(publish, "gh", return_value=done) as gh:
                a = publish.upload_asset("o/r", rel, p)
            self.assertEqual((a["name"], a["state"]), ("p.bin", "uploaded"))
            gh.assert_called_once()
            args = gh.call_args[0][0]
            self.assertIn("https://uploads.github.com/repos/o/r/releases/7/assets?name=p.bin", args)
            self.assertEqual(args[args.index("--input") + 1], p)
        # An existing asset of the same name is deleted once, then uploaded (one POST).
        rel = {"id": 7, "tag_name": "r", "assets": [{"id": 99, "name": "p.bin"}]}
        with mock.patch.object(publish, "gh", return_value=done) as gh, \
                mock.patch.object(publish, "delete_asset") as delete:
            publish.upload_asset("o/r", rel, p, have=rel["assets"])
        delete.assert_called_once_with("o/r", rel["assets"][0])
        self.assertEqual(gh.call_count, 1)
        self.assertEqual(gh.call_args[0][0][:3], ["api", "-X", "POST"])


class Bundles(unittest.TestCase):
    """Full files published as one <region>.tar.zst (scripts/split.py)."""

    def test_bundle_round_trip_and_parts(self):
        split = load("split")
        with tmpdir() as d:
            blobs = {"sweden.1m.hxb": os.urandom(3000), "sweden.route": b"route" * 4000, "sweden.coverage.geojson": b"{}"}
            for n, b in blobs.items():
                open(os.path.join(d, n), "wb").write(b)
            with mock.patch.object(split, "SPLIT_BYTES", 1000), mock.patch.object(split, "BUNDLE_LEVEL", 3):
                be = split.bundle(d, "sweden", list(blobs))
            self.assertEqual(be["name"], "sweden.tar.zst")
            self.assertEqual([m["name"] for m in be["members"]], list(blobs))
            self.assertEqual([(m["size"], m["sha256"]) for m in be["members"]], [(len(b), sha(b)) for b in blobs.values()])
            self.assertTrue(be["parts"] and sum(p["size"] for p in be["parts"]) == be["size"])
            self.assertEqual([x["name"] for x in split.assets(be)], [p["name"] for p in be["parts"]])
            self.assertLess(be["size"], sum(map(len, blobs.values())))
            out = os.path.join(d, "out")
            os.makedirs(out)
            got = split.unbundle(os.path.join(d, "sweden.tar.zst"), be, out, ["sweden.route"])
            self.assertEqual(list(got), ["sweden.route"])
            self.assertEqual(open(got["sweden.route"], "rb").read(), blobs["sweden.route"])
            bad = dict(be, members=[dict(m, sha256="0" * 64) for m in be["members"]])
            with self.assertRaises(RuntimeError):
                split.unbundle(os.path.join(d, "sweden.tar.zst"), bad, out, ["sweden.1m.hxb"])
            with self.assertRaises(RuntimeError):
                split.unbundle(os.path.join(d, "sweden.tar.zst"), be, out, ["sweden.search"])

    def test_assets_latest_and_graph_with_a_bundle(self):
        b = {"name": "sweden.tar.zst", "size": 5, "sha256": "b" * 64, "members": [{"name": "sweden.route", "size": 2, "sha256": "2" * 64}]}
        p = {"name": "sweden.route.from-ba9876543210.patch", "size": 6, "sha256": "f" * 64, "base_sha256": "a" * 64}
        m = {"region": "sweden", "build": "20261211T1700Z", "files": [{"kind": "route", "name": "sweden.route", "size": 2, "sha256": "2" * 64, "patches": [p]}],
             "bundle": b}
        self.assertEqual([x["name"] for x in publish.region_set(m)], ["sweden.tar.zst", p["name"]])
        pat = publish.region_asset_re("sweden")
        for n in ("sweden.tar.zst", "sweden.tar.zst.part000"):
            self.assertTrue(pat.match(n), n)
        e = update_latest.bundle_entry(b, "https://x/dl")
        self.assertEqual((e["url"], e["members"]), ("https://x/dl/sweden.tar.zst", b["members"]))
        fe = update_latest.file_entry(m["files"][0], "https://x/dl", True)
        self.assertNotIn("url", fe)
        hourly = load("hourly")
        self.assertEqual(hourly.node_from_manifest(m, "data-x", True)["bundle"], b)
        self.assertNotIn("bundle", hourly.node_from_manifest(m, "patches-x", False))


def argparse_ns(**k):
    import argparse
    return argparse.Namespace(**k)


planet_diffs = load("planet_diffs")
schedule = load("schedule")


class PlanetDiffs(unittest.TestCase):
    """planet_diffs.py: the planet-diffs release store, per-region fetch."""

    def test_wanted_and_names(self):
        self.assertEqual(planet_diffs.wanted(10, 12), [(10, "osc.gz"), (11, "osc.gz"), (12, "osc.gz"), (9, "state.txt"), (12, "state.txt")])
        # The hub's whole window: every diff and every state file (a region may start anywhere).
        self.assertEqual(sorted(planet_diffs.window(10, 11)), [(9, "state.txt"), (10, "osc.gz"), (10, "state.txt"), (11, "osc.gz"), (11, "state.txt")])
        self.assertEqual(planet_diffs.asset_name(124941, "osc.gz"), "000124941.osc.gz")
        self.assertEqual(planet_diffs.parse_asset("000124941.state.txt"), (124941, "state.txt"))
        self.assertIsNone(planet_diffs.parse_asset("x.osc.gz"))

    def test_expired(self):
        names = ["000000100.osc.gz", "000000100.state.txt", "000000150.osc.gz", "README"]
        self.assertEqual(planet_diffs.expired(names, 300, 192), ["000000100.osc.gz", "000000100.state.txt"])

    def test_fetch_only_the_range_from_the_bases_sequence(self):
        got = []
        files = {f"{s:09d}.osc.gz": b"\x1f\x8bdiff" for s in range(95, 106)}
        files |= {f"{s:09d}.state.txt": b"sequenceNumber=%d\n" % s for s in range(95, 106)}

        def fake_get(url, tries=4, sleep=None):
            name = url.rsplit("/", 1)[1]
            got.append(name)
            if "/releases/download/planet-diffs/" not in url or name not in files:
                raise RuntimeError("404")
            return files[name]

        with tempfile.TemporaryDirectory() as d, mock.patch.object(planet_diffs, "get", fake_get):
            bases = os.path.join(d, "bases.json")
            with open(bases, "w") as f:
                json.dump({"pbf": {"sequence": 99, "base_url": "https://planet.example/replication/hour/"}}, f)
            planet_diffs.main(["fetch", "--from", "101", "--to", "103", "--dir", os.path.join(d, "diffs"),
                               "--url", "https://planet.example/replication/hour", "--bases", bases, "--repo", "o/r"])
            self.assertEqual(sorted(got), sorted(["000000100.osc.gz", "000000101.osc.gz", "000000102.osc.gz", "000000103.osc.gz",
                                                  "000000099.state.txt", "000000103.state.txt"]))
            self.assertTrue(os.path.isfile(os.path.join(d, "diffs", "000", "000", "100.osc.gz")))
            self.assertTrue(os.path.isfile(os.path.join(d, "diffs", "000", "000", "099.state.txt")))

    def test_fetch_missing_file_comes_from_the_planet(self):
        def fake_get(url, tries=4, sleep=None):
            if "/releases/download/" in url:
                raise RuntimeError("404")
            return b"sequenceNumber=1\n" if url.endswith(".state.txt") else b"\x1f\x8bdiff"

        with tempfile.TemporaryDirectory() as d, mock.patch.object(planet_diffs, "get", fake_get), \
                mock.patch.object(planet_diffs.time, "sleep", lambda s: None):
            planet_diffs.main(["fetch", "--from", "5", "--to", "5", "--dir", d, "--url", "https://planet.example/h", "--repo", "o/r"])
            self.assertTrue(os.path.isfile(os.path.join(d, "000", "000", "005.osc.gz")))


class StateSave(unittest.TestCase):
    def test_state_save_days_and_diffs_retention(self):
        cfg = {"patches": {}, "regions": [{"id": "a", "enabled": True}, {"id": "b", "enabled": True, "state_save_days": 7},
                                          {"id": "c", "enabled": False, "state_save_days": 30}]}
        pc = builder_state.patch_cfg(cfg)
        self.assertEqual(builder_state.state_save_days(pc, cfg["regions"][0]), 1)
        self.assertEqual(builder_state.state_save_days(pc, cfg["regions"][1]), 7)
        self.assertEqual(builder_state.diffs_keep_hours(cfg), 9 * 24)
        self.assertEqual(builder_state.diffs_keep_hours({"regions": [{"id": "a", "enabled": True}]}), 8 * 24)

    def test_pbf_size_order(self):
        self.assertEqual(check_updates.pbf_size({"size": 5}, {"source": {"size": 9}}), 5)
        self.assertEqual(check_updates.pbf_size(None, {"source": {"size": 9}}), 9)
        self.assertIsNone(check_updates.pbf_size(None, {}))


class Schedule(unittest.TestCase):
    """schedule.py: one build per 6-hour slot, robust to dropped ticks."""

    import datetime as _dt
    T = staticmethod(lambda s: Schedule._dt.datetime.fromisoformat(s + "+00:00"))

    def latest(self, ts):
        return {"regions": {"a": {"timestamp": "2026-12-14T00:00:00Z", "head": {"timestamp": ts}}, "b": {"timestamp": "2026-12-13T00:00:00Z"}}}

    def mkrun(self, status="completed", event="workflow_dispatch", actor="github-actions[bot]", created="2026-12-14T06:17:00Z", wf="build-maps"):
        return {"workflow": wf, "status": status, "event": event, "actor": actor, "created_at": created}

    def test_due_when_the_slot_has_no_data(self):
        go, why = schedule.decide(self.T("2026-12-14T06:17:00"), self.latest("2026-12-14T03:00:00Z"), [])
        self.assertTrue(go, why)

    def test_dropped_ticks_dispatch_later_in_the_slot(self):
        go, _ = schedule.decide(self.T("2026-12-14T09:47:00"), self.latest("2026-12-14T03:00:00Z"), [self.mkrun(created="2026-12-14T00:20:00Z")])
        self.assertTrue(go)

    def test_slot_already_built(self):
        go, why = schedule.decide(self.T("2026-12-14T07:17:00"), self.latest("2026-12-14T06:00:00Z"), [])
        self.assertFalse(go)
        self.assertIn("already built", why)

    def test_active_run_blocks(self):
        for st in ("queued", "in_progress", "waiting", "pending"):
            go, _ = schedule.decide(self.T("2026-12-14T12:17:00"), self.latest("2026-12-14T03:00:00Z"), [self.mkrun(status=st, wf="bases")])
            self.assertFalse(go)

    def test_one_gate_dispatch_per_slot(self):
        # The slot's run finished without data of this slot (or failed): retried next slot, not every 30 minutes.
        go, why = schedule.decide(self.T("2026-12-14T07:47:00"), self.latest("2026-12-14T05:00:00Z"), [self.mkrun(created="2026-12-14T06:17:30Z")])
        self.assertFalse(go)
        self.assertIn("next slot", why)
        # A manual dispatch does not use up the slot; the gate's own does.
        go, _ = schedule.decide(self.T("2026-12-14T07:47:00"), self.latest("2026-12-14T05:00:00Z"), [self.mkrun(actor="someone", created="2026-12-14T06:17:30Z")])
        self.assertTrue(go)

    def test_late_run_does_not_use_up_the_next_slot(self):
        # Dispatched at 11:47, data to 11:00, finished 12:40: slot 12 is still due.
        go, _ = schedule.decide(self.T("2026-12-14T12:47:00"), self.latest("2026-12-14T11:00:00Z"), [self.mkrun(created="2026-12-14T11:47:00Z")])
        self.assertTrue(go)

    def test_daily_slots_with_an_offset(self):
        # A hub's data repo: daily from 02:00 UTC.
        self.assertEqual(schedule.slot_start(self.T("2026-12-14T01:47:00"), 24, 2), self.T("2026-12-13T02:00:00"))
        self.assertEqual(schedule.slot_start(self.T("2026-12-14T02:17:00"), 24, 2), self.T("2026-12-14T02:00:00"))
        self.assertEqual(schedule.slot_start(self.T("2026-12-14T13:17:00"), 6, 2), self.T("2026-12-14T08:00:00"))
        go, why = schedule.decide(self.T("2026-12-14T13:17:00"), self.latest("2026-12-14T03:00:00Z"), [], 24, 2)
        self.assertFalse(go, why)
        go, _ = schedule.decide(self.T("2026-12-15T02:17:00"), self.latest("2026-12-14T03:00:00Z"), [], 24, 2)
        self.assertTrue(go)

    def test_periodic_bases(self):
        now = self.T("2026-12-20T12:17:00")
        ok = dict(self.mkrun(wf="bases", created="2026-11-10T03:00:00Z"), conclusion="success")
        bad = dict(self.mkrun(wf="bases", created="2026-12-19T03:00:00Z"), conclusion="failure")
        self.assertEqual(schedule.bases_due(now, [ok, bad], 0)[0], False, "off")
        self.assertTrue(schedule.bases_due(now, [ok, bad], 35)[0], "40 days since the last good one")
        self.assertFalse(schedule.bases_due(now, [dict(ok, created_at="2026-12-01T03:00:00Z")], 35)[0])
        self.assertFalse(schedule.bases_due(now, [bad], 35)[0], "never succeeded: the first is by hand")

    def test_new_binaries_announced_once(self):
        latest = {"regions": {"a": {"binaries": {"tag": "bin-0.1.0-aaaaaaa"}}, "b": {"binaries": {"tag": "bin-0.1.0-bbbbbbb"}}}}
        self.assertIsNone(schedule.new_binaries("bin-0.1.0-bbbbbbb", latest, []), "in use")
        self.assertEqual(schedule.new_binaries("bin-0.1.0-ccccccc", latest, []), "bin-0.1.0-ccccccc")
        run = dict(self.mkrun(), title="Build maps for bin-0.1.0-ccccccc")
        self.assertIsNone(schedule.new_binaries("bin-0.1.0-ccccccc", latest, [run]), "announced already")
        self.assertIsNone(schedule.new_binaries("bin-0.1.0-ccccccc", {"regions": {}}, []), "nothing built yet")
        self.assertIsNone(schedule.new_binaries(None, latest, []))


class ApiBudget(unittest.TestCase):
    """The GITHUB_TOKEN's hourly request budget (shared by every region job of a run): published
    assets from their public URLs, lazy patch base selection, transient failures fail the job."""

    RID, PV, EPOCH = "jersey", "pv1", "00112233aabbccdd"

    def setUp(self):
        self.pub = builder_state.publish  # the module instance the scripts share
        self.real_gh, self.real_api_get = self.pub.gh, self.pub.api_get
        self.tmp = tmpdir()
        self.d = self.tmp.name
        self.urls, self.api, self.blobs, self.failures = [], [], {}, {}
        mock.patch.object(self.pub, "DL_RETRY_SLEEP", [0, 0, 0]).start()
        mock.patch.object(self.pub, "open_url", self.open_url).start()
        mock.patch.object(self.pub, "api_get", self.api_get).start()
        # No `gh` at all: an API download or `gh release download` would fail the test.
        mock.patch.object(self.pub, "gh", mock.Mock(side_effect=AssertionError("gh called"))).start()
        mock.patch.object(self.pub, "gh_bytes", mock.Mock(side_effect=AssertionError("gh api download"))).start()
        mock.patch.dict(os.environ, {"RELEASES_DOWNLOAD_BASE": ""}).start()
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.tmp.cleanup)
        self.rels = []

    # -- a fake GitHub: public download URLs and the API --

    def open_url(self, url, timeout):
        self.urls.append(url)
        q = self.failures.get(url)
        if q:
            e = q.pop(0)
            if e is not None:
                raise e
        if url not in self.blobs:
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        return FakeResp(url, self.blobs[url], {"Content-Length": str(len(self.blobs[url]))})

    def api_get(self, path):
        self.api.append(path)
        if "/releases?" in path:
            return [dict(r) for r in self.rels] if "page=1" in path else []
        if "/releases/tags/" in path:
            tag = path.rsplit("/", 1)[1]
            return next((dict(r) for r in self.rels if r["tag_name"] == tag and not r.get("draft")), None)
        raise AssertionError(f"unexpected API GET {path}")

    def url(self, tag, name):
        return f"https://github.com/o/r/releases/download/{tag}/{name}"

    def release(self, tag, published, files, draft=False, prerelease=False):
        r = {"id": len(self.rels) + 1, "tag_name": tag, "draft": draft, "prerelease": prerelease,
             "created_at": published, "published_at": None if draft else published, "assets": []}
        for i, (name, data) in enumerate(files.items()):
            r["assets"].append({"id": 1000 * r["id"] + i, "name": name, "size": len(data), "state": "uploaded"})
            self.blobs[self.url(tag, name)] = data
        self.rels.append(r)
        return r

    def data_release(self, tag, published, epoch=None, started="2026-12-01T00:00:00Z", pv=None):
        files = {f"{self.RID}.1m.hxb": tag.encode() + b"-hxb", f"{self.RID}.route": tag.encode() + b"-route",
                 f"{self.RID}.areas": b"areas", f"{self.RID}.search": b"search"}
        kinds = dict(zip(files, ("hxb", "route", "areas", "search")))
        m = {"region": self.RID, "pipeline_version": pv or self.PV, "hxb_epoch": epoch or self.EPOCH, "hxb_epoch_started": started,
             "timestamp": published, "files": [{"kind": kinds[n], "name": n, "size": len(b), "sha256": sha(b)} for n, b in files.items()]}
        return self.release(tag, published, files | {f"{self.RID}.manifest.json": json.dumps(m).encode()})

    def manifest_urls(self):
        return [u for u in self.urls if u.endswith(".manifest.json")]

    def fetch(self):
        cfg = os.path.join(self.d, "regions.json")
        json.dump({"data_repo": "o/r", "regions": [], "patches": {"bases": 2}}, open(cfg, "w"))
        json.dump({"schema": 1, "regions": {}}, open(os.path.join(self.d, "latest.json"), "w"))  # the checkout's
        dest = os.path.join(self.d, "builder")
        argv = ["builder_state.py", "fetch", "--config", cfg, "--repo", "o/r", "--region", self.RID, "--pipeline-version", self.PV,
                "--dest", dest, "--root", self.d]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(builder_state, "now_utc", lambda: publish.parse_time("2026-12-11T00:00:00Z")), \
                contextlib.redirect_stdout(io.StringIO()) as out:
            builder_state.main()
        return json.load(open(os.path.join(dest, "bases.json"))), out.getvalue()

    # -- tests --

    def test_lazy_selection_downloads_only_the_needed_manifests(self):
        for i in range(1, 7):
            self.data_release(f"data-{i}", f"2026-12-0{i + 2}T00:00:00Z")
        self.release("data-9-draft", "2026-12-10T00:00:00Z", {f"{self.RID}.manifest.json": b"{}"}, draft=True)
        now, pc = publish.parse_time("2026-12-11T00:00:00Z"), dict(builder_state.DEFAULTS)
        bases, epoch, _, why = builder_state.pick_bases(builder_state.region_manifests("o/r", self.RID), self.PV, pc, now)
        self.assertEqual([r["tag_name"] for r, _ in bases], ["data-6", "data-5"])
        self.assertEqual(self.manifest_urls(), [self.url("data-6", f"{self.RID}.manifest.json"), self.url("data-5", f"{self.RID}.manifest.json")])
        self.assertEqual(self.api, ["repos/o/r/releases?per_page=100&page=1"])
        # The same outcome as reading every manifest first (the old way).
        self.assertEqual(builder_state.pick_bases(list(builder_state.region_manifests("o/r", self.RID)), self.PV, pc, now)[1:],
                         (epoch, "2026-12-01T00:00:00Z", why))

    def test_lazy_selection_skips_other_epochs_and_stops_before_the_epoch(self):
        self.data_release("data-1", "2026-12-03T00:00:00Z", epoch="ffffffffffffffff")
        self.data_release("data-2", "2026-12-04T00:00:00Z", epoch="ffffffffffffffff")
        self.data_release("data-3", "2026-12-08T00:00:00Z", started="2026-12-07T00:00:00Z")
        self.data_release("data-4", "2026-12-09T00:00:00Z", epoch="eeeeeeeeeeeeeeee", started="2026-12-07T00:00:00Z")
        self.data_release("data-5", "2026-12-10T00:00:00Z", started="2026-12-07T00:00:00Z")
        now, pc = publish.parse_time("2026-12-11T00:00:00Z"), dict(builder_state.DEFAULTS)
        bases, _, _, _ = builder_state.pick_bases(builder_state.region_manifests("o/r", self.RID), self.PV, pc, now)
        self.assertEqual([r["tag_name"] for r, _ in bases], ["data-5", "data-3"])  # data-4: another epoch, skipped
        self.assertEqual(len(self.manifest_urls()), 3)
        # Only one release of the epoch: the scan stops at the first release older than its start.
        self.urls.clear()
        bases, _, _, _ = builder_state.pick_bases(builder_state.region_manifests("o/r", self.RID), self.PV, pc | {"bases": 3}, now)
        self.assertEqual([r["tag_name"] for r, _ in bases], ["data-5", "data-3"])
        self.assertEqual(len(self.manifest_urls()), 4)  # data-5, -4, -3, then data-2 (before the epoch): stop

    def test_fetch_uses_public_urls_and_two_api_requests(self):
        self.data_release("data-1", "2026-12-08T00:00:00Z")
        self.data_release("data-2", "2026-12-09T00:00:00Z")
        r3 = self.data_release("data-3", "2026-12-10T00:00:00Z")
        hxb3 = next(a for a in r3["assets"] if a["name"].endswith(".hxb"))
        idents = b"identity state"
        self.release("builder-state", "2026-12-01T00:00:00Z", {
            f"{self.RID}.1m.idents": idents,
            f"{self.RID}.idents.json": json.dumps({"hxb_sha256": sha(b"data-3-hxb"), "size": len(idents), "sha256": sha(idents),
                                                    "name": f"{self.RID}.1m.idents"}).encode()}, prerelease=True)
        self.assertTrue(hxb3)
        b, _ = self.fetch()
        self.assertEqual([x["tag"] for x in b["bases"]], ["data-3", "data-2"])
        self.assertTrue(b["idents"])
        self.assertEqual(open(os.path.join(self.d, "builder", "state", f"{self.RID}.idents"), "rb").read(), idents)
        # Two API requests in all (the release list, the state release); everything else public.
        self.assertEqual(self.api, ["repos/o/r/releases?per_page=100&page=1", "repos/o/r/releases/tags/builder-state"])
        self.assertTrue(all(u.startswith("https://github.com/o/r/releases/download/") for u in self.urls))

    def test_transient_manifest_failure_fails_instead_of_a_fresh_epoch(self):
        self.data_release("data-1", "2026-12-09T00:00:00Z")
        self.data_release("data-2", "2026-12-10T00:00:00Z")
        u = self.url("data-2", f"{self.RID}.manifest.json")
        for e in (urllib.error.HTTPError(u, 503, "Service Unavailable", {}, None), urllib.error.URLError("timed out"),
                  urllib.error.HTTPError(u, 403, "rate limit exceeded", {"X-RateLimit-Remaining": "0"}, None)):
            self.failures[u] = [e] * 4  # every attempt
            self.urls.clear()
            with self.assertRaises(SystemExit) as cm:
                self.fetch()
            self.assertEqual(cm.exception.code, 1)
            self.assertEqual(self.urls.count(u), 4)  # retried, then given up
            self.assertFalse(os.path.exists(os.path.join(self.d, "builder", "bases.json")), e)
        # A transient failure that clears on a retry: the normal bases.
        self.failures[u] = [urllib.error.HTTPError(u, 502, "Bad Gateway", {}, None), None]
        b, _ = self.fetch()
        self.assertEqual([x["tag"] for x in b["bases"]], ["data-2", "data-1"])

    def test_transient_api_failure_fails_instead_of_a_fresh_epoch(self):
        self.data_release("data-1", "2026-12-10T00:00:00Z")
        mock.patch.object(self.pub, "api_get", mock.Mock(side_effect=self.pub.TransientError("HTTP 403: API rate limit exceeded for installation"))).start()
        with self.assertRaises(SystemExit) as cm:
            self.fetch()
        self.assertEqual(cm.exception.code, 1)
        self.assertFalse(os.path.exists(os.path.join(self.d, "builder", "bases.json")))

    def test_missing_or_corrupt_manifest_is_skipped(self):
        self.data_release("data-1", "2026-12-08T00:00:00Z")
        self.data_release("data-2", "2026-12-09T00:00:00Z")
        self.data_release("data-3", "2026-12-10T00:00:00Z")
        del self.blobs[self.url("data-3", f"{self.RID}.manifest.json")]  # pruned meanwhile: 404
        self.blobs[self.url("data-2", f"{self.RID}.manifest.json")] = b"{not json"
        b, out = self.fetch()
        self.assertEqual([x["tag"] for x in b["bases"]], ["data-1"])
        self.assertIn("data-3: jersey.manifest.json unreadable", out)
        self.assertEqual(self.urls.count(self.url("data-3", f"{self.RID}.manifest.json")), 1)  # 404: not retried

    def test_damaged_base_still_falls_back_to_a_fresh_epoch(self):
        self.data_release("data-1", "2026-12-10T00:00:00Z")
        self.blobs[self.url("data-1", f"{self.RID}.route")] = b"tampered"
        b, out = self.fetch()
        self.assertEqual((b["bases"], b["epoch"]), ([], None))
        self.assertIn("building a fresh epoch", out)

    def test_published_assets_public_drafts_through_the_api(self):
        rel = self.release("data-1", "2026-12-10T00:00:00Z", {"x.json": b"{}"})
        self.assertEqual(self.pub.download_release_asset("o/r", rel, "x.json"), b"{}")
        self.assertEqual(self.pub.download_release_asset("o/r", "data-1", "x.json"), b"{}")
        self.assertEqual(self.urls, [self.url("data-1", "x.json")] * 2)
        draft = self.release("data-2", "2026-12-10T00:00:00Z", {"y.json": b"[1]"}, draft=True)
        api = mock.Mock(return_value=b"[1]")
        with mock.patch.object(self.pub, "download_asset", api):
            p = os.path.join(self.d, "y.json")
            self.pub.download_release_asset("o/r", draft, "y.json", p)
        api.assert_called_once_with("o/r", draft["assets"][0]["id"])
        self.assertEqual(open(p, "rb").read(), b"[1]")
        self.assertEqual(len(self.urls), 2)  # no public URL tried for the draft
        with self.assertRaises(self.pub.MissingAsset):
            self.pub.download_release_asset("o/r", draft, "nope.json")
        # The binaries: a published bin-* release's assets from the public URL too.
        b = self.release("bin-1", "2026-12-10T00:00:00Z", {"SHA256SUMS": b"sums"})
        with mock.patch.object(binaries.publish, "open_url", self.open_url):
            binaries.download_asset("o/r", b["assets"][0], os.path.join(self.d, "sums"), b)
        self.assertEqual(open(os.path.join(self.d, "sums"), "rb").read(), b"sums")
        self.assertEqual(self.urls[-1], self.url("bin-1", "SHA256SUMS"))

    def test_http_get_retries_and_classifies(self):
        u = "https://github.com/o/r/releases/download/t/f"
        self.blobs[u] = b"0123456789"
        self.failures[u] = [ConnectionResetError("reset"), urllib.error.HTTPError(u, 500, "x", {}, None)]
        self.assertEqual(self.pub.http_get(u), b"0123456789")
        self.assertEqual(self.urls.count(u), 3)
        # A short body is retried too (into a file: via .part).
        real = self.open_url
        calls = []

        def short(url, timeout):
            calls.append(url)
            return FakeResp(url, b"01234", {"Content-Length": "10"}) if len(calls) == 1 else real(url, timeout)
        with mock.patch.object(self.pub, "open_url", short):
            p = self.pub.http_get(u, os.path.join(self.d, "f"))
        self.assertEqual((open(p, "rb").read(), len(calls)), (b"0123456789", 2))
        self.assertFalse(os.path.exists(p + ".part"))
        with self.assertRaises(self.pub.MissingAsset):
            self.pub.http_get(u + "-missing")
        self.assertEqual(self.urls.count(u + "-missing"), 1)
        self.failures[u] = [urllib.error.HTTPError(u, 400, "Bad Request", {}, None)]
        with self.assertRaises(RuntimeError) as cm:
            self.pub.http_get(u)
        self.assertFalse(self.pub.is_transient(cm.exception))

    def test_error_classification(self):
        pub = self.pub
        for msg in ("gh: API rate limit exceeded for installation ID 1 (HTTP 403)", "HTTP 502: Bad Gateway", "HTTP 429",
                    "Post https://uploads.github.com/x: read: connection reset by peer", "net/http: TLS handshake timeout",
                    "dial tcp: lookup api.github.com: no such host", "You have exceeded a secondary rate limit"):
            self.assertTrue(pub.transient_gh(msg), msg)
        for msg in ("HTTP 404: Not Found", "HTTP 403: Resource not accessible by integration", "HTTP 422: Validation Failed", ""):
            self.assertFalse(pub.transient_gh(msg), msg)
        h = lambda code, hdrs=None, reason="x": urllib.error.HTTPError("u", code, reason, hdrs or {}, None)
        for e in (h(500), h(503), h(429), h(408), h(403, {"X-RateLimit-Remaining": "0"}), h(403, reason="API rate limit exceeded"),
                  urllib.error.URLError("timed out"), TimeoutError(), ConnectionResetError(), pub.TransientError("x")):
            self.assertTrue(pub.is_transient(e), e)
        for e in (h(404), h(403), h(401), ValueError("bad json"), pub.MissingAsset("x"), RuntimeError("sha256 differs")):
            self.assertFalse(pub.is_transient(e), e)
        # `gh` failing on a rate limit raises TransientError (a RuntimeError: old callers still catch it).
        with mock.patch.object(pub, "gh", self.real_gh), \
                mock.patch.object(pub.time, "sleep", lambda s: None), \
                mock.patch.object(pub.subprocess, "run", lambda *a, **k: mock.Mock(returncode=1, stdout="", stderr="gh: API rate limit exceeded (HTTP 403)")):
            with self.assertRaises(pub.TransientError):
                pub.gh(["api", "x"])
        # api_get: `gh` rate-limited and the public API's fallback too -> TransientError, not None.
        failed = mock.Mock(returncode=1, stdout="", stderr="gh: API rate limit exceeded for installation ID 1 (HTTP 403)")
        with mock.patch.object(pub, "gh", lambda *a, **k: failed), \
                mock.patch.object(pub.urllib.request, "urlopen", mock.Mock(side_effect=h(403, {"X-RateLimit-Remaining": "0"}))):
            with self.assertRaises(pub.TransientError):
                self.real_api_get("repos/o/r/releases/tags/builder-state")
        # A transient gh failure (5xx / network) raises instead of falling back to the public API.
        failed500 = mock.Mock(returncode=1, stdout="", stderr="gh: HTTP 502: Bad Gateway")
        with mock.patch.object(pub, "gh", lambda *a, **k: failed500), \
                mock.patch.object(pub.urllib.request, "urlopen", mock.Mock(side_effect=AssertionError("public API fallback"))):
            with self.assertRaises(pub.TransientError):
                self.real_api_get("repos/o/r/releases/tags/builder-state")


class PutAfter5xx(unittest.TestCase):
    """A contents PUT GitHub carried out but answered with an empty-body 500 (2026-12-17): the
    retry reads the file, finds only "updated" would change, and stops (no second commit)."""

    def test_write_done_despite_the_error(self):
        store = {"text": json.dumps({"schema": 1, "updated": "t0", "regions": {}}), "puts": 0}

        def get(repo, path, branch="main"):
            return store["text"], "sha"

        def put(repo, path, text, sha, message, branch="main"):
            store["puts"] += 1
            store["text"] = text  # the write happened ...
            return mock.Mock(returncode=1, stdout="", stderr="unexpected end of JSON input")  # ... the reply failed

        stamps = iter(["t1", "t2", "t3"])

        def upd(old):
            j = json.loads(old)
            j["regions"] = {"germany": {"head": "20261217T1500Z"}}
            j["updated"] = next(stamps)
            return json.dumps(j)
        with mock.patch.object(hourly, "contents_get", get), mock.patch.object(hourly, "contents_put", put), \
                mock.patch.object(hourly.time, "sleep", lambda s: None), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            hourly.put_with_retry("o/r", "latest.json", upd, "m")
        self.assertEqual(store["puts"], 1)
        self.assertEqual(json.loads(store["text"])["regions"]["germany"]["head"], "20261217T1500Z")

    def test_same_content(self):
        self.assertTrue(hourly.same_content('{"a": 1, "updated": "x"}', '{"updated": "y", "a": 1}'))
        self.assertFalse(hourly.same_content('{"a": 2, "updated": "x"}', '{"a": 1, "updated": "x"}'))
        self.assertFalse(hourly.same_content('{"a": 1}', None))
        self.assertTrue(hourly.same_content("plain", "plain"))
