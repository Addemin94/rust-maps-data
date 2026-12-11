#!/usr/bin/env python3
"""Download sources of the OSM extracts (shared by check_updates.py and build_region.py).

A source serves, per region, a PBF, optionally an .md5 file, and an Osmosis state.txt with the
replication sequenceNumber and timestamp. `sources` in pipeline/regions.json lists them in order
of preference (default: DEFAULT below, Geofabrik then openstreetmap.fr). Each entry:

  {"name": "openstreetmap.fr", "region_key": "osmfr",
   "pbf":   "https://download.openstreetmap.fr/extracts/{path}-latest.osm.pbf",
   "md5":   null,
   "state": "https://download.openstreetmap.fr/extracts/{path}.state.txt",
   "poly":  "https://download.openstreetmap.fr/polygons/{path}.poly"}

`poly` is the extract's Osmosis polygon (published as <region>.coverage.geojson, scripts/coverage.py);
when the key is missing, the default of a known source name (DEFAULT_POLY) is used, `null` means
the source has none (no coverage file for builds from it).

`replication` (optional): the source's minute replication directory for the region
(`https://download.openstreetmap.fr/replication/{path}/minute`): hourly builds (patches.hourly)
roll the OSM state forward with its diffs; the extract of the same source is the base.

`{path}` is the region's value of `region_key` (e.g. "osmfr": "europe/sweden"), falling back
to its `geofabrik` path. A region may restrict / reorder its sources with "sources": [names].

Sequence numbers are source-specific (Geofabrik: daily, openstreetmap.fr: minutely); only
timestamps are comparable across sources.

The scripts run with `python3 -I` (no script directory on sys.path), so they load this file by
its path next to them (importlib), not with `import`.
"""

import datetime as dt
import re

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,40}$")
PATH_RE = re.compile(r"^[a-z0-9][a-z0-9/_-]{0,120}$")


def default_poly(name, geofabrik_base="https://download.geofabrik.de"):
    """The extract polygon URL template of a known source (None for other names)."""
    return {"geofabrik": geofabrik_base.rstrip("/") + "/{path}.poly",  # redirects to <path>/<name>.poly
            "openstreetmap.fr": "https://download.openstreetmap.fr/polygons/{path}.poly"}.get(name)


def default_sources(geofabrik_base="https://download.geofabrik.de"):
    g = geofabrik_base.rstrip("/")
    return [
        {"name": "geofabrik", "region_key": "geofabrik",
         "pbf": g + "/{path}-latest.osm.pbf", "md5": g + "/{path}-latest.osm.pbf.md5",
         "state": g + "/{path}-updates/state.txt",  # Geofabrik redirects to <path>/updates/state.txt
         "poly": default_poly("geofabrik", g)},
        {"name": "openstreetmap.fr", "region_key": "osmfr",
         "pbf": "https://download.openstreetmap.fr/extracts/{path}-latest.osm.pbf", "md5": None,
         "state": "https://download.openstreetmap.fr/extracts/{path}.state.txt",
         "poly": default_poly("openstreetmap.fr")},
    ]


def config_sources(cfg):
    """The configured sources, validated (name -> definition, in order)."""
    srcs = cfg.get("sources") or default_sources(cfg.get("geofabrik_base", "https://download.geofabrik.de"))
    out = {}
    for s in srcs:
        name = s.get("name", "")
        if not NAME_RE.match(name) or name in out:
            raise ValueError(f"source name {name!r} invalid or repeated")
        s = dict(s)
        if "poly" not in s:
            s["poly"] = default_poly(name, cfg.get("geofabrik_base", "https://download.geofabrik.de"))
        for k in ("pbf", "state", "md5", "poly", "replication"):
            v = s.get(k)
            if v is None and k in ("md5", "poly", "replication"):
                continue
            if not isinstance(v, str) or not v.startswith("https://") or "{path}" not in v:
                raise ValueError(f"source {name}: {k} must be an https:// URL template with {{path}}")
        out[name] = s
    if not out:
        raise ValueError("no sources configured")
    return out


def region_sources(cfg, region):
    """The region's sources in order: [{name, path, pbf, md5 (URL or None), state, poly (URL or None)}]."""
    defs = config_sources(cfg)
    names = region.get("sources") or list(defs)
    out = []
    for name in names:
        if name not in defs:
            raise ValueError(f"region {region['id']}: unknown source {name!r} (known: {', '.join(defs)})")
        d = defs[name]
        path = region.get(d.get("region_key") or "geofabrik") or region.get("geofabrik")
        if not isinstance(path, str) or not PATH_RE.match(path) or ".." in path:
            raise ValueError(f"region {region['id']}: bad {name} path {path!r}")
        fill = lambda t: t.replace("{path}", path) if t else None
        out.append({"name": name, "path": path, "pbf": fill(d["pbf"]), "md5": fill(d.get("md5")), "state": fill(d["state"]),
                    "poly": fill(d.get("poly")), "replication": fill(d.get("replication"))})
    return out


def published_source(entry):
    """Name of the source a published latest.json entry was built from. Entries written before
    the source was recorded were all built from Geofabrik."""
    s = (entry or {}).get("source")
    if isinstance(s, dict):
        s = s.get("name")
    return s if isinstance(s, str) and s else "geofabrik"


def parse_ts(s):
    """Replication timestamp (2026-12-09T02:47:50Z, ':' possibly escaped) -> aware datetime, or None."""
    if not s:
        return None
    try:
        return dt.datetime.strptime(str(s).replace("\\:", ":"), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError:
        return None


def parse_state(text):
    """Osmosis state.txt: key=value lines, ':' escaped as '\\:'."""
    out = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().replace("\\:", ":").replace("\\=", "=")
    if "sequenceNumber" not in out:
        raise ValueError("state.txt has no sequenceNumber")
    return {"sequenceNumber": int(out["sequenceNumber"]), "timestamp": out.get("timestamp", "")}
