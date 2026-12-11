#!/usr/bin/env python3
"""A local stand-in for the `gh` CLI (the subset the pipeline scripts use), backed by a directory:
releases with assets and a repository's files (the contents API). For local dry runs of the whole
pipeline (scripts/tests/local_pipeline.py) without touching GitHub.

  FAKE_GH_ROOT=<dir> fake_gh.py api [-X METHOD] [-H header]... <path> [--input -]
  FAKE_GH_ROOT=<dir> fake_gh.py release upload <tag> <file>... --repo R [--clobber]
  FAKE_GH_ROOT=<dir> fake_gh.py release download <tag> --repo R --dir D [--clobber] [--pattern P]...

  <dir>/state.json   releases (assets: id, name, size, state, digest) and the next id
  <dir>/assets/<id>  asset bytes
  <dir>/repo/<path>  the repository's files (latest.json, graph/...)

`serve <port>` serves <dir> like GitHub for `rust-maps update --base-url http://127.0.0.1:<port>`:
/latest.json and /graph/... from repo/, /releases/download/<tag>/<name> from the assets.
"""

import base64
import datetime as dt
import fnmatch
import hashlib
import json
import os
import shutil
import sys

ROOT = os.environ.get("FAKE_GH_ROOT", "")


def now():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def load():
    p = os.path.join(ROOT, "state.json")
    if os.path.isfile(p):
        with open(p) as f:
            return json.load(f)
    return {"next": 1, "releases": []}


def save(st):
    os.makedirs(ROOT, exist_ok=True)
    tmp = os.path.join(ROOT, "state.json.tmp")
    with open(tmp, "w") as f:
        json.dump(st, f, indent=1)
    os.replace(tmp, os.path.join(ROOT, "state.json"))


def fail(code, msg=""):
    sys.stderr.write(f"gh: HTTP {code}{': ' + msg if msg else ''}\n")
    sys.exit(1)


def out(obj):
    sys.stdout.write(json.dumps(obj))


def rel_view(r):
    return {k: v for k, v in r.items() if k != "assets"} | {"assets": [dict(a) for a in r["assets"]]}


def blob_sha(b):
    return hashlib.sha1(b"blob %d\0" % len(b) + b).hexdigest()


def api(args):
    method, path, body, accept = "GET", None, None, ""
    i = 0
    while i < len(args):
        a = args[i]
        if a == "-X":
            method = args[i + 1]
            i += 2
        elif a == "-H":
            if args[i + 1].lower().startswith("accept:"):
                accept = args[i + 1]
            i += 2
        elif a == "--input":
            body = json.loads(sys.stdin.read() or "null")
            i += 2
        else:
            path = a.lstrip("/")
            i += 1
    path, _, query = path.partition("?")
    q = dict(x.split("=", 1) for x in query.split("&") if "=" in x)
    parts = path.split("/")
    if parts[0] != "repos" or len(parts) < 4:
        fail(404)
    rest = parts[3:]
    st = load()
    rels = st["releases"]
    if rest[0] == "contents":
        fp = os.path.join(ROOT, "repo", *rest[1:])
        if method == "GET":
            if not os.path.isfile(fp):
                fail(404)
            b = open(fp, "rb").read()
            return out({"content": base64.b64encode(b).decode(), "sha": blob_sha(b)})
        if method == "PUT":
            cur = blob_sha(open(fp, "rb").read()) if os.path.isfile(fp) else None
            if cur != body.get("sha"):
                fail(409, "sha mismatch")
            os.makedirs(os.path.dirname(fp), exist_ok=True)
            b = base64.b64decode(body["content"])
            open(fp, "wb").write(b)
            return out({"commit": {"sha": blob_sha(b + body["message"].encode())}})
        if method == "DELETE":
            if os.path.isfile(fp):
                os.remove(fp)
            return out({})
        fail(405)
    if rest[0] == "git" and method == "DELETE":
        return out({}) if any(r["tag_name"] == rest[-1] for r in rels) else fail(422)
    if rest[0] != "releases":
        fail(404)
    if len(rest) == 1:
        if method == "GET":
            page, per = int(q.get("page", 1)), int(q.get("per_page", 30))
            srt = sorted(rels, key=lambda r: r["created_at"], reverse=True)
            return out([rel_view(r) for r in srt[(page - 1) * per: page * per]])
        if method == "POST":
            if any(r["tag_name"] == body["tag_name"] for r in rels):
                fail(422, "already_exists")
            r = {"id": st["next"], "tag_name": body["tag_name"], "name": body.get("name"), "body": body.get("body"),
                 "draft": bool(body.get("draft")), "prerelease": bool(body.get("prerelease")), "created_at": now(),
                 "published_at": None if body.get("draft") else now(), "assets": []}
            st["next"] += 1
            rels.append(r)
            save(st)
            return out(rel_view(r))
    if rest[1] == "tags":
        r = next((r for r in rels if r["tag_name"] == rest[2]), None)
        return out(rel_view(r)) if r and not r["draft"] else fail(404)
    if rest[1] == "assets":
        aid = int(rest[2])
        for r in rels:
            for x in r["assets"]:
                if x["id"] == aid:
                    if method == "DELETE":
                        r["assets"].remove(x)
                        save(st)
                        os.remove(os.path.join(ROOT, "assets", str(aid)))
                        return out({})
                    sys.stdout.buffer.write(open(os.path.join(ROOT, "assets", str(aid)), "rb").read())
                    return
        fail(404)
    rid = int(rest[1])
    r = next((r for r in rels if r["id"] == rid), None)
    if r is None:
        fail(404)
    if len(rest) == 3 and rest[2] == "assets":
        page, per = int(q.get("page", 1)), int(q.get("per_page", 30))
        return out(r["assets"][(page - 1) * per: page * per])
    if method == "PATCH":
        for k in ("name", "body", "tag_name"):
            if k in body:
                r[k] = body[k]
        if body.get("draft") is False and r["draft"]:
            r["draft"], r["published_at"] = False, now()
        save(st)
        return out(rel_view(r))
    if method == "DELETE":
        for x in r["assets"]:
            os.remove(os.path.join(ROOT, "assets", str(x["id"])))
        rels.remove(r)
        save(st)
        return out({})
    return out(rel_view(r))


def release(args):
    sub, rest = args[0], args[1:]
    tag = rest[0]
    files, opts, i = [], {"--pattern": []}, 1
    while i < len(rest):
        a = rest[i]
        if a in ("--repo", "--dir"):
            opts[a] = rest[i + 1]
            i += 2
        elif a == "--pattern":
            opts["--pattern"].append(rest[i + 1])
            i += 2
        elif a.startswith("--"):
            i += 1
        else:
            files.append(a)
            i += 1
    st = load()
    r = next((r for r in st["releases"] if r["tag_name"] == tag), None)
    if r is None:
        sys.stderr.write(f"release not found: {tag}\n")
        sys.exit(1)
    os.makedirs(os.path.join(ROOT, "assets"), exist_ok=True)
    if sub == "upload":
        for fp in files:
            b = open(fp, "rb").read()
            name = os.path.basename(fp)
            r["assets"] = [x for x in r["assets"] if x["name"] != name]
            x = {"id": st["next"], "name": name, "size": len(b), "state": "uploaded", "digest": "sha256:" + hashlib.sha256(b).hexdigest()}
            st["next"] += 1
            shutil.copyfile(fp, os.path.join(ROOT, "assets", str(x["id"])))
            r["assets"].append(x)
        save(st)
    elif sub == "download":
        d = opts.get("--dir", ".")
        os.makedirs(d, exist_ok=True)
        got = 0
        for x in r["assets"]:
            if not opts["--pattern"] or any(fnmatch.fnmatch(x["name"], p) for p in opts["--pattern"]):
                shutil.copyfile(os.path.join(ROOT, "assets", str(x["id"])), os.path.join(d, x["name"]))
                got += 1
        if not got:
            sys.stderr.write("no assets match\n")
            sys.exit(1)
    else:
        sys.exit(f"fake gh: release {sub} not supported")


def serve(port):
    import http.server

    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            p = self.path.split("?")[0].lstrip("/")
            data = None
            if p.startswith("releases/download/"):
                _, _, tag, name = p.split("/", 3)
                st = load()
                r = next((r for r in st["releases"] if r["tag_name"] == tag and not r["draft"]), None)
                x = next((x for x in (r or {}).get("assets", []) if x["name"] == name), None)
                if x:
                    data = open(os.path.join(ROOT, "assets", str(x["id"])), "rb").read()
            elif ".." not in p and os.path.isfile(os.path.join(ROOT, "repo", p)):
                data = open(os.path.join(ROOT, "repo", p), "rb").read()
            if data is None:
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start = 0
            rng = self.headers.get("Range")
            if rng and rng.startswith("bytes="):
                start = int(rng[6:].split("-")[0])
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{len(data) - 1}/{len(data)}")
            else:
                self.send_response(200)
            self.send_header("Content-Length", str(len(data) - start))
            self.end_headers()
            self.wfile.write(data[start:])

    http.server.ThreadingHTTPServer(("127.0.0.1", int(port)), H).serve_forever()


def main():
    if not ROOT:
        sys.exit("FAKE_GH_ROOT is not set")
    a = sys.argv[1:]
    if a[:1] == ["api"]:
        api(a[1:])
    elif a[:1] == ["release"]:
        release(a[1:])
    elif a[:1] == ["serve"]:
        serve(a[1])
    else:
        sys.exit(f"fake gh: {' '.join(a[:2])} not supported")


if __name__ == "__main__":
    main()
