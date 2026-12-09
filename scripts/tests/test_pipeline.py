"""Unit tests for the pipeline scripts (standard library only; GitHub and Geofabrik are mocked).

    python3 -m unittest discover -s scripts/tests -v
"""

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
from unittest import mock

SCRIPTS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")


def load(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(SCRIPTS, f"{name}.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


binaries = load("binaries")
check_updates = load("check_updates")
update_latest = load("update_latest")
publish = load("publish")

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

    def download_asset(self, repo, asset, dest):
        with open(dest, "wb") as f:
            f.write(self.blobs[asset["id"]])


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
        self.addCleanup(mock.patch.stopall)
        self.addCleanup(self.tmp.cleanup)

    def resolved(self, tag):
        return binaries.resolve("o/r", tag, "", os.path.join(self.d, "w-" + tag))

    def test_ok_runs_version(self):
        bin_release(self.repo, "bin-ok", self.d)
        with contextlib.redirect_stdout(io.StringIO()):
            root = binaries.fetch("o/r", self.resolved("bin-ok"), X86, os.path.join(self.d, "dest"))
        self.assertTrue(os.access(os.path.join(root, "rust-maps"), os.X_OK))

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


class CheckUpdates(unittest.TestCase):
    def run_check(self, latest, mode="all", force="false", pv="hxb4-route7-ovl2-areas3-search1", seq=5000):
        with tmpdir() as d:
            cfg = {"data_repo": "o/r", "regions": [
                {"id": "sweden", "geofabrik": "europe/sweden", "enabled": True, "tolerance": 1},
                {"id": "luxembourg", "geofabrik": "europe/luxembourg", "enabled": False, "tolerance": 1}]}
            cp, lp, out = (os.path.join(d, n) for n in ("regions.json", "latest.json", "out"))
            json.dump(cfg, open(cp, "w"))
            json.dump(latest, open(lp, "w"))
            argv = ["check_updates.py", "--config", cp, "--latest", lp, "--pipeline-version", pv, "--mode", mode, "--force", force]
            state = f"sequenceNumber={seq}\ntimestamp=2026-12-08T20\\:21\\:52Z\n".encode()
            with mock.patch.object(sys, "argv", argv), mock.patch.object(check_updates, "fetch", lambda url, **k: state), \
                    mock.patch.dict(os.environ, {"GITHUB_OUTPUT": out}), contextlib.redirect_stdout(io.StringIO()):
                check_updates.main()
            kv = dict(line.split("=", 1) for line in open(out).read().splitlines())
            return [i["id"] for i in json.loads(kv["matrix"])["include"]], kv["any"]

    def pub(self, seq, pv):
        return {"schema": 1, "regions": {"sweden": {"sequenceNumber": seq, "pipeline_version": pv, "tolerance_m": 1}}}

    def test_all_mode(self):
        pv = "hxb4-route7-ovl2-areas3-search1"
        self.assertEqual(self.run_check(self.pub(5000, pv)), ([], "false"))
        self.assertEqual(self.run_check(self.pub(4999, pv)), (["sweden"], "true"))
        self.assertEqual(self.run_check(self.pub(5000, "hxb4-route7-areas3-search1-r1")), (["sweden"], "true"))
        self.assertEqual(self.run_check(self.pub(5000, pv), force="true"), (["sweden"], "true"))
        self.assertEqual(self.run_check({"schema": 1, "regions": {}}), (["sweden"], "true"))

    def test_pipeline_mode_ignores_new_data(self):
        pv = "hxb4-route7-ovl2-areas3-search1"
        self.assertEqual(self.run_check(self.pub(4000, pv), mode="pipeline"), ([], "false"))
        self.assertEqual(self.run_check(self.pub(4000, "old"), mode="pipeline"), (["sweden"], "true"))
        self.assertEqual(self.run_check({"schema": 1, "regions": {}}, mode="pipeline"), ([], "false"))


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
        self.assertNotIn("binaries", e["luxembourg"])
        merged = update_latest.merge({"schema": 1, "regions": {"norway": {"release": "x"}}}, e)
        self.assertEqual(sorted(merged["regions"]), ["luxembourg", "norway", "sweden"])
        self.assertEqual(merged["schema"], 1)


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
                    mock.patch.object(publish, "list_releases", lambda repo: rels), \
                    mock.patch.object(publish, "delete_release", lambda repo, r, why: deleted.append(r["tag_name"])), \
                    contextlib.redirect_stdout(io.StringIO()):
                publish.cmd_prune_binaries(a)
        # newest 3: bin-9, bin-8, bin-7; latest.json: bin-2; in use: bin-4; pinned in config: bin-1
        self.assertEqual(sorted(deleted), ["bin-3", "bin-5", "bin-6"])

    def test_refuses_without_latest_json(self):
        a = mock.Mock(repo="o/r", keep=3, in_use=None, config="/nonexistent", dry_run=True)
        with mock.patch.object(publish, "latest_json", lambda repo: None), self.assertRaises(SystemExit):
            publish.cmd_prune_binaries(a)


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


if __name__ == "__main__":
    unittest.main()
