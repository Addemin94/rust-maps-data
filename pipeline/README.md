# Map data pipeline

## Hub and data repos

This repo (`Addemin94/rust-maps-data`) is the **hub**: the scripts, the reusable workflows
(`pipeline-build.yml`, `pipeline-schedule.yml`, `pipeline-bases.yml`), the binaries (`bin-*`
releases), the planet diffs (`planet-diffs` release, synced hourly by `planet-diffs.yml`, the
last `planet_diffs_keep_days` = 14 days with every state file) and `index.json`, which lists the
**data repos**, one per continent. A data repo has its `pipeline/regions.json` (`data_repo`,
`hub_repo`, its regions), `pipeline/polys/`, its releases, `builder-state`, `latest.json` and
`graph/`, and three thin workflows calling the hub's at a pinned commit (`uses: …@<sha>` and
`pipeline_ref: <sha>`): `build-maps.yml` (`max_parallel`: the account's 20 concurrent jobs are
shared by every repo), `schedule.yml` (`slot_hours`, `offset_hours`, `binaries_repo`,
`bases_days`) and `bases.yml`. Everything below describes one data repo (written for Europe,
`rust-maps-data-europe`, which was this repo before the hub).

**Bases from the continent extract.** A region is either built from its own osm.fr extract
(`osmfr`; the first build and every `resync_days` download it) or cut from its continent's
extract (`osmfr_parent`, with a committed `poly`): `bases.yml` downloads the continent extract
**once** and cuts every such region from it with `rust-maps extract`, `batch_size` (20) regions
per pass over the file (memory), storing each cut as the region's OSM state and deleting it
before the next batch (disk). One request to osm.fr per continent instead of one per country.
The data repos of other continents cut every region this way. With `bases_days` (35) the
schedule gate dispatches `bases.yml` with `if_newer` when the last successful bases run is
older: it compares osm.fr's `<continent>.state.txt` with every region's base
(`<id>.osm.pbf.json` `extract_timestamp`, public URL) and downloads nothing unless the
continent extract is newer. Continent extracts are refreshed about weekly, so a fresh base is up
to two weeks old; the region's next build catches up with the hourly diffs (hence the 14-day
window).

`.github/workflows/build-maps.yml` runs **once per 6-hour UTC slot** (00, 06, 12, 18; see
[Schedule](#schedule)), when new binaries are released, and by hand. It turns OSM data into the on-device files and publishes
them in releases of this repository (`Addemin94/rust-maps-data`). Every region keeps its OSM data
current with replication diffs (`patches.hourly`; see
[Hourly builds and the patch graph](#hourly-builds-and-the-patch-graph), which despite the name
now runs on the 6-hour schedule): a **daily anchor** (the first build of each UTC day) publishes
full files and patches as a `data-…` release, any later build of the day **patches only** into
the day's `patches-YYYY-MM-DD` release.

**Regions** (49: the European countries; Russia is its own top-level region, Turkey and Georgia
are included), each on its own, all from **openstreetmap.fr** (no other provider):
- **24 from their own osm.fr extract** (`osmfr` path; the extract's `.poly` is the clip and
  coverage polygon): `andorra`, `austria`, `belgium`, `czech-republic`, `denmark`, `finland`, `france`, `germany`, `guernsey`, `ireland-and-northern-ireland`, `italy`, `jersey`, `luxembourg`, `monaco`, `netherlands`, `norway`, `poland`, `portugal`, `slovakia`, `spain`, `sweden`, `switzerland`, `turkey`, `united-kingdom`. `ireland-and-northern-ireland` is osm.fr's
  `ireland` (the whole island), `guernsey` and `jersey` are osm.fr's `guernesey` and `jersey`.
- **25 cut from osm.fr's europe extract** (`osmfr_parent: europe`), because osm.fr has no
  extract of them: `albania`, `belarus`, `bosnia-herzegovina`, `bulgaria`, `croatia`, `cyprus`, `estonia`, `faroe-islands`, `georgia`, `greece`, `hungary`, `iceland`, `isle-of-man`, `kosovo`, `latvia`, `liechtenstein`, `lithuania`, `macedonia`, `malta`, `moldova`, `montenegro`, `romania`, `serbia`, `slovenia`, `ukraine` (osm.fr's own Ukraine extract has been a dead link since 2026-11-19: an empty `ukraine.state.txt`, a 404 PBF). Their polygon is the country's
  admin_level=2 boundary (one OSM API request each, `scripts/admin_poly.py`, covering-simplified by
  `coverage.py`, committed as `pipeline/polys/<id>.geojson`); `.github/workflows/bases.yml`
  downloads the europe extract once (~41 GB), cuts them all with `rust-maps extract` (complete
  ways) and stores each as the region's OSM state. The map builds never download for them; a
  resync means running `bases.yml` again.

**Diffs and how gentle:** every region rolls forward with the **planet's hourly diffs**
(`patches.replication`: https://planet.openstreetmap.org/replication/hour), downloaded **once per
run** by the `diffs` job (6 files per 6-hour run whatever the number of regions, each fetched once)
into the release **`planet-diffs`** (a prerelease, not map data; one asset per file,
`<sequence:09d>.osc.gz` and `.state.txt`, the last 8 days or `state_save_days` + 2 days if longer;
`scripts/planet_diffs.py sync`). Each region job fetches **only its own range** (from its OSM
state's sequence to the run's cut-off; ~24 files, ~110 MB for a daily anchor) from the release's
public download URLs (`planet_diffs.py fetch`, a few in parallel, no API calls); a file the
release lacks comes from the planet.
Each region clips them to its extract polygon (`rust-maps builder --poly`, rust-maps
`src/osc_clip.rs`): changes to elements the region has are kept, new nodes inside the polygon,
new ways with a node inside (with all their nodes) and relations with a member in the region;
missing nodes of such ways come from the OSM API (batched, one request at a time with a pause, an
identifying User-Agent, no retries; at most `patches.api_budget_per_run` (500) requests per run:
`api_budget_per_region` (6) per region for the diffs' ways, the rest for the edge). Nodes missing
at the edge (a fresh osm.fr extract leaves out the outside nodes of crossing ways; whatever a
budget leaves out) are kept as pending with the OSM state (`pending_nodes` in
`<id>.osm.pbf.json`), and each daily anchor asks for them with its own budget (`api_pending` in
the matrix: ≤ 60 requests of 600 ids, by need, within the run's rest; `builder --pending
--pending-budget`); an incomplete edge never causes a new extract download. All regions roll
to the same cut-off (the newest planet hour at the check).
The **base extract** is openstreetmap.fr's (or, for the regions above, cut from its europe
extract), downloaded only for the first build, or every `patches.resync_days` (35) when the source has a newer one;
a fresh extract also gets the missing nodes of ways crossing its polygon's edge (osm.fr extracts
leave them out). The extract polygon (exact, unsimplified) is the clip polygon and the published
coverage polygon, kept with the OSM state. Hourly instead of 6-hourly is a change of
`SLOT_HOURS` in `scripts/schedule.py` only.

### Schedule

GitHub's scheduled events are best effort: build-maps' own cron `17 0,6,12,18 * * *` fired about
once a day from 2026-12-12 to 12-14 (03:45, 07:32, 14:44 UTC; the other ticks were dropped — no
run was cancelled or skipped by the concurrency group). So build-maps has no cron:
`.github/workflows/schedule.yml` runs every 30 minutes (`17,47 * * * *`, ~15 s, no concurrency
group, so it never waits for, replaces or cancels a build) and `scripts/schedule.py` dispatches
build-maps (`gh workflow run`, default inputs: a normal run, not forced) when
- no build-maps or bases run is queued, waiting or in progress;
- the current 6-hour slot has no data yet: the newest region data time in latest.json (read
  through the API, `head.timestamp`) is before the slot's start (a run dispatched late in a slot,
  whose data predates the next slot, does not use that one up);
- the gate has not dispatched in this slot already (a failed run is retried in the next slot,
  not every 30 minutes).
A dropped tick just means the next one, 30 minutes later, dispatches. Running it by hand with
`dry_run` prints the decision. The concurrency group `build-maps` (`cancel-in-progress: false`)
never cancels a running build; at most one run waits behind it.

| File | What |
|---|---|
| `<region>.<tol>.hxb` | HXB base layer (`rust-maps hxb-build --tolerance <tol>`, greedy variant) |
| `<region>.route` | routing graph, mode (a): weights from the exact map arrays, references the HXB file |
| `<region>.areas` | admin areas sidecar (`rust-maps areas-build`): the `boundary=administrative` / `boundary=postal_code` relations reverse geocoding uses for municipality, county, city and postcode; built from and tied to the `.hxb` (fingerprint) |
| `<region>.search` | search index sidecar (`rust-maps search-build`) for `/api/search` (forward geocoding, type-ahead): addresses grouped under their streets, streets, places, admin / postal areas, postcodes and named POIs, with city / municipality / county context from the `.areas`; built from and tied to the `.hxb` and `.areas` (fingerprints) |
| `<region>.coverage.geojson` | the extract polygon of the source the PBF came from, as GeoJSON (see [Coverage polygon](#coverage-polygon)): the area the data covers. Not a data file: listed in the manifest's and `latest.json`'s `coverage`, not in `files`. Newer releases only; omitted when the source has no polygon URL |
| `<region>.manifest.json` | what was built: source (name, URL, size, md5, sha256, ETag, integrity check, failed sources), PBF header sequence number and timestamp, the binaries (`bin-…` tag, commit), pipeline_version, sizes, sha256, `coverage`, build durations, smoke route and search |
| `<region>.sha256` | `sha256sum` lines of the region's four data files and its coverage file (if any) |
| `manifest.json`, `SHA256SUMS` | per release: all regions' manifests, checksums of every asset |

This repository's `latest.json` points every region at its newest release (see
[latest.json schema](#latestjson-schema)):
`https://raw.githubusercontent.com/Addemin94/rust-maps-data/main/latest.json`.

The converter is **not compiled here**. The pipeline runs the prebuilt binaries of a `bin-…`
release of this repository, which the (private) source repository's release workflow publishes:
`rust-maps-<version>-<target>.tar.gz` per target, `SHA256SUMS` and `binaries.json` (version,
commit, file format versions, per-target size and sha256).

## How a run works

```
binaries (resolve bin-…) ─> check (≈30 s) ──matrix──> prepare (draft release) ──tag──> build <region> (one job per region)
                                                                                      │ uploads its files into the draft
                                                                                      v
                                                                     publish (verify the draft, un-draft, latest.json, prune)
```

Each build job uploads its region straight into a **draft** release; drafts are invisible to the
public, and the release only becomes visible after the publish job has verified it.

0. **binaries** (`scripts/binaries.py resolve`) picks the binary release: the `binaries` input of
   a manual run, else `"binaries"` in `pipeline/regions.json` — `"latest"` (the newest published,
   non-draft `bin-…` release) or a pinned tag. It downloads that release's `SHA256SUMS` and
   `binaries.json`, checks `binaries.json` against `SHA256SUMS`, and derives **`pipeline_version`**
   from the format versions the binaries report (`rust-maps version --json`): e.g.
   `hxb5-route8-ovl2-areas3-search1`, plus `-<pipeline_suffix>` when `regions.json` sets one. For
   a `repository_dispatch` it validates the payload's tag (`bin-…`) and notes it.
1. **check** (`scripts/check_updates.py`) reads `latest.json` and, for each enabled region,
   picks a download source (see [Download sources](#download-sources)): it fetches the
   `state.txt` (a few dozen bytes) of the source the published build came from, else of the next
   source, and uses the first that answers. A region is selected when
   - the chosen source has newer data: with the **same** source as the published build, a
     greater `sequenceNumber`; with **another** source (sequence numbers are source-specific), a
     later replication `timestamp`; or the region has never been published;
   - the derived `pipeline_version` differs from the published one (new binaries with a format
     change, or a new `pipeline_suffix`);
   - the region's `tolerance` differs from the published `tolerance_m`;
   - a manual run sets `force` (all enabled regions, or only those listed in `regions`).

   A `binaries-released` dispatch (new binaries) runs the check in *pipeline* mode: only regions
   whose `pipeline_version` changed are selected, so binaries that change no file format rebuild
   nothing. If nothing is selected, `prepare`, `build` and `publish` are skipped and the run ends
   green. If **no source** of any requested region answers, the check job fails (red run, nothing
   built, no draft created); a region whose sources are all down while others are fine is skipped
   with a warning.
2. **prepare** (`publish.py prepare`) deletes drafts older than a day (left by killed runs) and
   creates the draft release `data-YYYY-MM-DD-r<run_id>` (`-<attempt>` appended for a "re-run
   all jobs"), targeting `main`. Its tag is created only when it is published.
3. **build** (one job per selected region, at most 12 in parallel, the largest PBF first so the
   longest job starts first, `fail-fast: false`): deletes the runner's preinstalled toolchains
   only when the region could need the space (8× its PBF + 15 GB, `pbf_size` in the matrix, above
   what is free; ubuntu-24.04 has ~85 GB free, so no region does today); **downloads the binaries** (`binaries.py fetch`: the x86_64
   tarball and `SHA256SUMS`; the tarball's sha256 must match both `SHA256SUMS` and the resolved
   `binaries.json` **before** anything is extracted; the extraction accepts only regular files and
   directories under one top-level directory; every binary must match the tarball's
   `manifest.json`; `rust-maps version --json` must report the release's commit and formats); then
   `scripts/build_region.py`: downloads the PBF from the chosen source (falling back to the
   region's other sources the check did not find unreachable, one full attempt each) and verifies
   it (see [What "built" means](#what-built-means-the-download-race)), fetches that source's
   extract polygon and writes `<region>.coverage.geojson` (`scripts/coverage.py`, see
   [Coverage polygon](#coverage-polygon); 3 tries, then the build fails), then one process, `rust-maps convert <pbf> --out <out>/<region> --scratch <work> --tolerance <tol>
   --variant greedy --route --areas --search --verify`: it builds the map arrays in a temporary
   directory under `<work>` (removed when it exits, also on failure), writes the HXB file, the
   routing graph (mode a), the admin areas sidecar and the search index, and verifies the HXB
   against the arrays (must print `VERIFY OK`) → PBF deleted → the builder-side files convert
   writes next to an HXB v5 (`<region>.<tol>.epoch`, the frozen epoch, and `<region>.<tol>.idents`,
   the identity state for later builds of that epoch) are moved to `<work>/builder-state/` and
   **never published** (the manifest records the epoch id as `hxb_epoch`) → smoke route with
   `route_build bench <hxb> <route> <from> <to> <profile> 1 mld` on the region's `test_route`
   (must return a route at least as long as the straight line) → areas check (magic `HXBAREAS`,
   the version the binaries report, at least one area) → search check (magic `HXBSERCH`, the
   reported version, at least one entry) → smoke search with
   `rust-maps search <search> <q> --hxb <hxb> --areas <areas>` on the region's optional
   `test_search` (a result of `expect_kind` in `expect_city` must be among the top 3) → manifest
   (with `binaries`: tag, version, commit, target, formats, and `coverage`) + checksums → upload
   (`publish.py upload`): the four data files and the coverage file, then `<region>.sha256`, then
   `<region>.manifest.json` **last** (a region counts as complete only when its manifest is
   there). Each file is uploaded with `gh release upload --clobber`, retried up to 4 times, and
   checked against the local size and sha256 (GitHub's asset digest). If the upload or anything
   before it fails, or the run is cancelled, a cleanup step deletes the region's assets from the
   draft again.
4. **publish** (`publish.py finalize`, `update_latest.py`, `publish.py prune`,
   `publish.py prune-binaries`) runs whenever `prepare` succeeded, also when builds failed.
   `finalize` checks every region of the matrix in the draft: `<region>.manifest.json` present,
   `<region>.sha256` lists exactly the manifest's four files (plus its `coverage` file, when the
   manifest has one; older manifests without it still pass) with the same hashes, and every file
   is present, fully uploaded, with the manifest's size and sha256 digest. Assets of incomplete
   regions (and anything else that doesn't belong) are deleted. If no region is complete, the
   draft is deleted and the run ends with a warning. Otherwise it uploads `manifest.json` and
   `SHA256SUMS`, sets the title and notes (ODbL attribution, a table of regions, the binaries
   used) and **un-drafts** the release (marked latest). Then it merges the published regions into
   `latest.json` (other regions are kept) through the contents API, using the blob sha it just
   read and retrying on a conflict. Finally it prunes: per region the newest 4 `data-…` releases
   are kept (`keep_releases_per_region`), and a release is deleted only when it is outside the
   newest 4 of every region it holds and no region in `latest.json` points at it; drafts older
   than a day are deleted too. Of the published `bin-…` releases the newest 5 are kept
   (`keep_binary_releases`), plus every one `latest.json` references, the one this run used and
   one pinned in `regions.json`; `bin-…` drafts are left alone.

A **dry run** (manual, `publish` off) resolves, checks, downloads, converts, smoke-tests and
previews the release and `latest.json`, but writes nothing: no draft, no upload, no
`latest.json` commit, no pruning (the scripts' `--dry-run`).

### Failures and cancellations

- A region that fails to build or upload does not block the others: its assets are removed
  from the draft (by its own cleanup step, or by `finalize`, which removes any region without a
  complete, matching set). The run is red; the region is retried next week (its published
  sequence did not move). Its tool logs are uploaded as the small artifact `logs-<region>`.
- A release is un-drafted only after verification, so a published release is always complete.
- If `finalize` or the `latest.json` update fails, or the run is cancelled, the publish job's
  last step (`publish.py discard`) deletes the draft — or, if it had already been published but
  `latest.json` does not point at it, the release and its tag. A release `latest.json` points
  at is never deleted.
- A run killed outright (runner lost) can leave a draft behind; it stays invisible and is
  deleted by the next run's `prepare` / `prune` once it is older than a day.
- Use **Re-run all jobs** for a failed run (new attempt, new draft). "Re-run failed jobs"
  only works while the first attempt's draft still exists, i.e. before its publish job ran.

One run at a time (`concurrency: build-maps`, a queued run waits). There are no secrets: the
workflow's own `GITHUB_TOKEN` is the only credential. It has no permissions by default
(`permissions: {}`), `contents: read` in the `check` job, and `contents: write` only in
`binaries` (GitHub shows draft releases, e.g. a `bin-…` draft named by a manual run, only to tokens
with push access; the job runs no downloaded code), `prepare`, `build` (for its download, upload
and cleanup steps) and `publish`. Within those jobs only the steps that call the API get it (as
`GH_TOKEN`); never the conversion, which runs the downloaded binaries.

### Download sources

`sources` in `pipeline/regions.json` (`scripts/sources.py`):

| Source | PBF | `state.txt` | extract polygon (`poly`) |
|---|---|---|---|
| `openstreetmap.fr` | `https://download.openstreetmap.fr/extracts/<osmfr>-latest.osm.pbf` (Sweden ≈ 1.19 GB) | `<osmfr>.state.txt` | `https://download.openstreetmap.fr/polygons/<osmfr>.poly` |
| `openstreetmap.fr-europe` | its europe extract (`<osmfr_parent>` = `europe`, ~41 GB), only for `bases.yml` | `europe.state.txt` | the region's `poly` file |

Extracts are needed only to start a region (or resync it); the diffs are the planet's
(`patches.replication`). Downloads prefer IPv4 (runners resolve IPv6 addresses they cannot reach).
Geofabrik is not used: since 2026-12-09 `download.geofabrik.de` refuses many connections from
GitHub-hosted runners, and one provider keeps every region's polygon consistent.

- The build job downloads the region's extract (one full download; retried only when the file
  was replaced during the download). If it fails, the region fails clearly (its draft assets are
  removed as for any failed build) and the next run tries again.

### What "built" means (the download race)

The source replaces the PBF and `state.txt` from time to time, possibly while the job is
downloading. The build records what it actually converted:

- **without `.md5`** (openstreetmap.fr): the bytes received must equal `Content-Length` (a
  response without it is refused), and the file must not have been replaced during the download:
  `ETag` / `Last-Modified` / `Content-Length` of the download response are compared with a `HEAD`
  right after it; if they changed, the download is retried, up to 3 times. Corruption the headers
  cannot show is caught by `rust-maps convert`, which parses the whole PBF;
- the **sha256** of the downloaded PBF is recorded in the manifest (`source.sha256`) and in
  `latest.json` (`source.sha256`), with the source's name and URL;
- `sequenceNumber` and `timestamp` from the **PBF header** (`osmosis_replication_sequence_number`
  / `_timestamp`, read with a small protobuf reader in `scripts/build_region.py`; both sources
  write them). These go into the manifest and `latest.json`, so the next check compares against
  the data that was really built, even when it is newer or older than what the check job saw.
- `state.txt` fetched before and after the download is recorded too, and used only if a PBF
  header lacks the replication fields (then flagged in `sequence_source`).

## latest.json schema

Public URL (no authentication, plain HTTPS; the CDN may serve a copy up to ~5 minutes old):

    https://raw.githubusercontent.com/Addemin94/rust-maps-data/main/latest.json

It lives on the data repo's `main` branch (not in a release) and is rewritten by every run that
publishes, one commit per update. Clients read it, pick their region and download each file from
its `url`, a direct release download URL
(`https://github.com/Addemin94/rust-maps-data/releases/download/<release>/<name>`, no API
needed, redirects to the CDN), then check `size` and `sha256`.

```json
{
  "schema": 1,
  "updated": "2026-12-14T05:02:11Z",
  "attribution": "© OpenStreetMap contributors, ODbL 1.0",
  "regions": {
    "sweden": {
      "release": "data-2026-12-14-r48300000000",
      "timestamp": "2026-12-13T20:21:52Z",
      "sequenceNumber": 4999,
      "pipeline_version": "hxb5-route8-ovl2-areas3-search1",
      "tolerance_m": 1,
      "code_sha": "b4d3baf0c2…(40 hex)",
      "built": "2026-12-14T04:58:40Z",
      "formats": { "hxb": 5, "route": 8, "route_mode": "a (exact .osmc-array weights, HXB references)", "areas": 3, "search": 1, "overlay": 2 },
      "files": {
        "hxb":    { "name": "sweden.1m.hxb", "url": "https://github.com/Addemin94/rust-maps-data/releases/download/data-2026-12-14-r48300000000/sweden.1m.hxb", "size": 301183600, "sha256": "64 hex", "patches": [] },
        "route":  { "name": "sweden.route",  "url": "https://github.com/…/releases/download/data-2026-12-14-r48300000000/sweden.route",  "size": 74064152,  "sha256": "64 hex" },
        "areas":  { "name": "sweden.areas",  "url": "https://github.com/…/releases/download/data-2026-12-14-r48300000000/sweden.areas",  "size": 111730,    "sha256": "64 hex" },
        "search": { "name": "sweden.search", "url": "https://github.com/…/releases/download/data-2026-12-14-r48300000000/sweden.search", "size": 55919237,  "sha256": "64 hex" }
      },
      "manifest_url": "https://github.com/Addemin94/rust-maps-data/releases/download/data-2026-12-14-r48300000000/sweden.manifest.json",
      "binaries": { "tag": "bin-0.1.0-b4d3baf", "version": "0.1.0-b4d3baf", "commit": "b4d3baf0c2…(40 hex)" },
      "source": { "name": "openstreetmap.fr", "url": "https://download.openstreetmap.fr/extracts/europe/sweden-latest.osm.pbf", "sha256": "64 hex", "size": 1090123456, "timestamp": "2026-12-13T20:21:52Z" },
      "coverage": { "name": "sweden.coverage.geojson", "url": "https://github.com/…/releases/download/data-2026-12-14-r48300000000/sweden.coverage.geojson", "size": 3285, "sha256": "64 hex", "bbox": [10.54138, 55.02652, 24.22472, 69.06643], "source": "geofabrik" }
    }
  }
}
```

| Field | Meaning |
|---|---|
| `schema` | `1`. Fields are only ever added within schema 1; a breaking change bumps it. |
| `updated` | when the file was last written (UTC) |
| `attribution` | required OSM attribution |
| `regions.<id>` | one entry per published region; `<id>` as in `pipeline/regions.json` |
| `.release` | the release tag holding the files (`data-YYYY-MM-DD-r<run_id>[-<attempt>]`; older releases: `data-YYYY-MM-DD`). Treat it as opaque. |
| `.sequenceNumber`, `.timestamp` | the OSM replication sequence number and timestamp of the PBF that was built (from its header; see the manifest's `sequence_source`). The **sequence number is specific to the source** (`source.name`; Geofabrik's is daily, openstreetmap.fr's minutely): it only orders builds from the same source. Across sources compare `timestamp`. |
| `.pipeline_version` | pipeline version that built it: the binaries' format versions (`hxb5-route8-ovl2-areas3-search1`) plus an optional `-<pipeline_suffix>`; changes whenever files would differ for the same OSM data. Treat it as opaque. |
| `.tolerance_m` | HXB tolerance in metres (also in the HXB file name, e.g. `1m`, `50cm`) |
| `.code_sha` | commit of the rust-maps source the binaries that built the files were compiled from |
| `.built` | when the build finished (UTC) |
| `.formats` | file format versions: `hxb`, `route`, `areas`, `search` (integers, the version in each file's header), `route_mode` (text) and, in newer entries, `overlay` (the routing overlay inside the `.route`) |
| `.files.<kind>` | `kind` ∈ `hxb`, `route`, `areas`, `search`; each `{name, url, size (bytes), sha256 (hex)}`. The four files belong together (the route, areas and search files are tied to their HXB by fingerprint); always install a region's files from one entry. |
| `.files.<kind>.patches` | newer entries: patches that turn an earlier release's file into this one, so `rust-maps update` downloads only what changed; each `{name, url, size, sha256, base_sha256 (the file it was built against)[, epoch (16 hex, hxb only)]}`. `hxb` (always present, `[]` when none): HXB v5 block patches, which also apply to other releases of the same epoch. `route`, `areas`, `search` (only when there are patches): patches of exactly the base file: `route` a structured route patch (`RMRTPAT1`; the builder carries the overlay partition over), `search` a structured search patch (`.search` v2, `HXSPATCH`), `areas` a zstd delta (any kind falls back to a zstd delta when a structured patch does not fit). Built by `rust-maps builder` from the newest `patches.bases` releases of the current epoch (see "Patches" below). Clients without a matching base download the whole file. |
| `.bundle` | newer entries: the release's full files as **one asset**, `<id>.tar.zst`: a tar of the four data files and the coverage polygon, `zstd -19 --long=27` (multithreaded; `scripts/split.py`). `{name, url, size, sha256[, parts], members: [{name, size, sha256}]}` (`size`/`sha256` of the compressed bundle; `members` uncompressed, the same as `files.<kind>`). With a bundle the raw full files are not assets (`files.<kind>` has no `url`; it still describes the installed file, and patches refer to it). `rust-maps fetch` / `update` download the bundle (resumable, `parts` over 1.9 GB), unpack the members they need straight from the stream into the staging directory and check each against `members`; `--only` unpacks just those kinds. Graph nodes of full builds and a full `head` carry the same `bundle`. Clients from before the bundles cannot install such a release (HTTP 404 on the raw file; nothing is installed); their patch updates keep working. |
| `.manifest_url` | the region's full build manifest (source md5, durations, smoke tests, …) |
| `.head` | optional (regions built hourly): the region's newest build, which may be newer than the release above (the daily anchor). `build` (id `YYYYMMDDTHHMMZ`, its data time), `release` (the release holding its patches: `patches-YYYY-MM-DD`, or the anchor's `data-…`), `full` (whether that release holds its full files), `level` (0 a build between anchors; the top level, 1 with `levels` `[24]`, a daily anchor), `timestamp`, `sequenceNumber` (of the replication `stream`), `built`, `stream` (the replication URL), `epoch`, `epoch_started`, `files.<kind>` (`name`, `size`, `sha256`, and `patches`: `[{name, size, sha256, base_sha256}]` into this build) and `graph` (`path` of the graph day files next to latest.json, `days` with builds in this epoch). Clients that know `head` install it ([patch graph](#hourly-builds-and-the-patch-graph)); older clients ignore it and follow the daily anchor. |
| `.binaries` | optional (newer entries): the `bin-…` release whose binaries built the files: `tag`, `version`, `commit` |
| `.source` | optional (newer entries; absent = Geofabrik, the provider of the first releases): the extract that was built: `name` (`openstreetmap.fr`, `openstreetmap.fr-europe`; older entries `geofabrik`), `url` of the PBF, its `sha256` and `size`, and the replication `timestamp` |
| `.coverage` | optional (newer entries; absent when the release has no coverage file): the region's [coverage polygon](#coverage-polygon) `<id>.coverage.geojson`: `name`, `url`, `size`, `sha256`, `bbox` (`[min_lon, min_lat, max_lon, max_lat]`) and the `source` whose extract polygon it is. Not one of `files` (those stay the four data kinds) |

| `.cut` | optional: the region was built for [cross-border routing](#cut-sets-and-border-graphs): its cut `set`, the cut file's `hash`, and the set file itself published with the region (`<id>.cuts.json`: `name`, `url`, `size`, `sha256`) |

`borders.<set>` (optional, top level): the [border graph](#cut-sets-and-border-graphs) of a cut
set: `release`, `name` (`<set>.borders`), `url`, `size`, `sha256`, `cut_hash`, `regions`
(`{<id>: sha256 of the .route it was built from}`), `report` (`<set>.borders.json`: matched and
unmatched border chains per border, date gaps) and `unmatched`. `rust-maps fetch` / `update`
install it as `<dir>/<set>.borders` when an installed region belongs to the set and every installed
region of the set has exactly the listed `.route`.

A region only appears once a release with its complete file set was published; regions not
rebuilt in a run keep their previous entry.

## Patches (builds of one epoch)

Every build of a region within one HXB epoch ships patches, so clients update with a fraction of the
download (Sweden, one organic day: hxb 13 MB, route 0.4 MB, search ~10 KB, areas 3 KB, vs 431 MB
whole; see rust-maps `docs/patchable-hxb.md` "Builder", `docs/patchable-route.md`,
`docs/patchable-search.md`). Daily-only regions take their bases from the newest `patches.bases`
releases; hourly regions from the patch graph (below).

1. `scripts/builder_state.py fetch` picks the bases, downloads their files and the identity state
   of the newest one (release `builder-state`, asset `<id>.<tol>.idents` + `<id>.idents.json`,
   used only when its recorded hxb sha256 is the base's). No bases (first build, new
   `pipeline_version`, an epoch older than `patches.epoch_max_days`, a missing or damaged base): a
   fresh epoch, no patches. A transient failure (API rate limit, 5xx, timeout, connection error)
   fails the job instead (the next run retries): a fresh epoch costs every client a full download.
   Manifests are read newest first and only until the bases are found; all release assets come from
   their public download URLs, which do not count against the GITHUB_TOKEN's ~1,000 API requests
   per hour that every region job of a run shares (`scripts/publish.py` "API budget").
2. `build_region.py --builder-dir` runs `rust-maps builder ... --patch-from <base>/<id>.<tol>.hxb
   ... <convert options>`: the files are encoded against the newest base's epoch (unchanged blocks
   keep their bytes), the route graph keeps the newest base's overlay partition (re-partitioned
   automatically when it drifts), the search index continues the newest base's, and patches are
   built from every base (`<id>.<tol>.from-<sha12>.patch`, `<id>.route.from-<sha12>.patch`, ...),
   each self-checked. The manifest lists them under `files[].patches` (with `from`, the base's
   build, for hourly regions), the `.sha256` too, and they are uploaded.
3. `builder_state.py save` replaces the region's identity state in `builder-state` (builder side,
   ~50 % of the `.hxb`; not map data; `check`, `prune` and latest.json ignore that release).
   Without it the next build works, its hxb patch is ~36 % larger once.

An epoch is retrained (a full download for clients) after `epoch_max_days` or a format change.

## Hourly builds and the patch graph

With `patches.hourly` on, a region whose first source with a `replication` directory has newer
diffs is built on every scheduled run (every 6 hours; the mode name `hourly` is historical; rust-maps
`docs/patchable-hxb.md`, "Hourly builds", has the measurements). `patches.levels` is `[24]`: with a
6-hour cadence a 6-hour level adds nothing, so every build gets patches from the previous build and
the last daily anchor:

- **check** reads the minute replication `state.txt`. Newer data than `head.sequenceNumber` (same
  stream; else by timestamp): mode `anchor` when its UTC day differs from the daily anchor's
  (the legacy entry), or for a full-rebuild reason (not published, `pipeline_version`, tolerance,
  forced); else `hourly`. Nothing newer: nothing runs.
- **OSM state** (release `builder-state`): `<id>.osm.pbf` (+ `.json`: sequence, timestamp, sha256,
  the last extract) is the region's PBF rolled forward to the last daily anchor, saved once a day
  (~1.2 GB for Sweden); `<id>.diffs.tar` holds the minute diffs after it, replaced every build.
  A build restores both, `rust-maps osc-fetch` downloads only the diffs not there yet (each minute
  diff is downloaded from openstreetmap.fr once), and `rust-maps builder --state ... --diffs ...`
  rolls the PBF forward and converts. An **extract** is downloaded only by a daily anchor: when
  there is no OSM state (first build, lost state), or when the state's
  last extract is older than `patches.resync_days` and the source has a newer one. An hourly
  build without OSM state does nothing (exit 3); one whose minute diffs changed no element since
  the head publishes nothing (exit 4) and only keeps the diffs.
- **Bases** (`builder_state.py fetch --mode`): from the patch graph, the previous build (the head),
  the last anchor of every level in `patches.levels` (hours; default `[6, 24]`: the first build of
  each UTC 6-hour window and of each day) and, at a daily anchor, the epoch's first build when
  `patches.epoch_edge` is on. Their files are rebuilt from a full file and patches (`rust-maps patch
  chain`, checked against the graph); the head's `.hxb` / `.route` / `.search` are the epoch,
  partition and search-index source.
- **Publishing.** An anchor goes through the usual draft `data-…` release (full files plus its
  patches), and `update_latest.py` also writes its graph node and `head`. An hourly build uploads
  its patches to `patches-YYYY-MM-DD` (published prerelease; `-2`, ... past 900 assets), named
  `<id>.<build>.<rest>` (`scripts/hourly.py upload`), then `hourly.py publish` adds its node to
  `graph/<id>/<epoch>/<YYYYMMDD>.json` and sets `latest.json`'s `head` (contents API, graph file
  first).
- **Graph day files** (next to latest.json): `{"schema": 1, "region", "epoch", "day", "builds":
  [{build, release, full, level, timestamp, sequenceNumber, built, stream, epoch, epoch_started,
  files: {kind: {name, size, sha256}}, patches: {kind: [{from, name, size, sha256,
  base_sha256}]}}]}`. A client loads the days from its installed build's day on (rust-maps
  `src/fetch/graph.rs`) and picks per file the cheapest path in bytes; it needs the graph only
  when the head's own patches do not start at its installed file.
- **Pruning** (`publish.py prune`, after each anchor): `patches-*` releases older than
  `patches.keep_patch_days` (28) are deleted; an anchor release past `keep_releases_per_region`
  that still belongs to the current epoch keeps its patches and manifest for `keep_patch_days`
  (only its full files go; its graph node gets `full: false`).
- **Concurrency**: runs never overlap (one `build-maps` group); a run that finds nothing new ends
  after the check (~1 minute); at most 12 regions build at once (`max-parallel`).
- **Files over 2 GiB** (GitHub's per-asset limit; e.g. the Germany and France PBFs, ~4.5 GB):
  any asset over 1.9 GB is uploaded as `<name>.part000`, `.part001`, ... (`scripts/split.py`);
  its entry (manifest, latest.json `files.<kind>`, graph node, builder-state metadata) lists
  `parts: [{name, size, sha256}]` next to the whole file's `size` and `sha256`. The pipeline
  reassembles and checks them; `rust-maps fetch` / `update` download the parts and concatenate
  them (a data file has not needed it yet: Germany's `.hxb` is ~1.2 GB). A region's bundle
  (`<id>.tar.zst`) over 1.9 GB is split the same way (`bundle.parts`).
- **OSM state saves**: with planet diffs each **daily anchor** saves the rolled-forward PBF (and its
  clip polygon); the builds in between restore it and apply the diffs since the anchor again (≤ 24
  hourly files from `planet-diffs`), so the big uploads happen once a day per region. A region's
  `state_save_days` (else `patches.state_save_days`, default 1) saves it only every N days; the
  builds in between replay the diffs since the saved one (the release keeps N + 2 days). Measured
  on 2026-12-14 (run 49207566029), replaying costs ~1.35 s per hourly diff for any region (the
  prefilter reads the world-wide diffs) and ~10.6 s for Germany (prefilter, clip, blob rewrite),
  while Germany's PBF save (5.6 GB) takes ~6 minutes: a weekly save would cost Germany more replay
  per build (~250 s per day of age) than it saves, so every region stays at 1. The state files
  over 1.9 GB are uploaded as parts in one `gh` call (concurrently). With per-region diffs (no `patches.replication`) a daily anchor saves it
  every `pbf_save_days` and each build keeps the diffs since in `<id>.diffs.tar`.
- **Runner disk**: the build job deletes the runner's preinstalled toolchains (~35 GB, ~2 minutes)
  only when the region's PBF × 8 + 15 GB exceeds the free space (~85 GB), works
  on the larger of `/` and `/mnt`, and `build_region.py` fails with a clear message when the free
  space is below ~5× the region's PBF.
- **Asset counts** (GitHub: 1,000 per release): a daily `data-…` release holds per region its 4
  files, coverage, `.sha256`, manifest and its patches (4 per base): ~11–15 assets, ~550 for 48 regions; a `patches-YYYY-MM-DD`
  release spills over into `-2`, `-3`, ... past 900.

## Cut sets and border graphs

Routing across separately built regions (rust-maps `docs/cross-border-routing.md`). A **cut set**
(`cut_sets.<set>` in `regions.json`: `cuts` file, `regions`, `enabled`) freezes which region owns
every point: per region the unbuffered admin border (`boundary=administrative`, admin_level 2)
clipped to the extract polygon, in `pipeline/cuts/<set>.cuts.json` (a hashed JSON file made with
`rust-maps cuts extract <region.osm.pbf> --id <id> --extract <extract.poly>` per region and
`rust-maps cuts build <id>.cut.json... -o <set>.cuts.json`, which also checks overlaps and gaps).
It changes only by hand; a change rebuilds every region of the set.

- **Build:** a region of an enabled set is converted with `--cuts <set file> --region <id>`: its
  routing graph holds its own cell plus the border chains to its neighbours. The manifest records
  `cut`, and the set file is published as `<id>.cuts.json`.
- **Border graph:** after a release is published, `scripts/borders.py build` takes the newest
  `.route` of every region of the set (this run's, else the one `latest.json` lists, sha256
  checked), runs `rust-maps borders` (seconds) and uploads `<set>.borders` and its report
  `<set>.borders.json` to the release; `update_latest.py` adds `borders.<set>`. Every release of a
  region of the set rebuilds the border graph, so it always matches the published routes. Regions
  converted from extracts of different dates still match: border chains that changed in between
  are reported as unmatched (`report`), and routes over them are unavailable until both sides
  are rebuilt. Rebuild a set's regions in one run where possible.
- **Dry run:** `scripts/borders.py build --config <regions.json with the set enabled> --tag x
  --bin rust-maps --out /some/dir --route sweden=sweden.route --route norway=norway.route
  --dry-run` builds and prints the entry without uploading.
- `nordics` (Sweden + Norway) is configured but disabled until Norway is built too.

## Coverage polygon

`<region>.coverage.geojson` says which area a region's data covers: the extract polygon (Osmosis
`.poly`) of the source the PBF was downloaded from (`poly` in `sources`), converted by
`scripts/coverage.py`. A GeoJSON FeatureCollection with exactly one Feature:

```json
{"type": "FeatureCollection", "bbox": [10.55, 55.09, 24.22, 69.1],
 "features": [{"type": "Feature", "bbox": [10.55, 55.09, 24.22, 69.1],
   "properties": {"region": "sweden", "source": "openstreetmap.fr",
                  "polygon_url": "https://download.openstreetmap.fr/polygons/europe/sweden.poly",
                  "vertices_original": 381, "vertices": 381, "simplified": false, "holes_dropped": 0, "covering": true},
   "geometry": {"type": "Polygon", "coordinates": [[[15.9, 55.73], [15.82, 55.71], "…", [15.9, 55.73]]]}}]}
```

- WGS84 `[lon, lat]`; `Polygon`, or `MultiPolygon` when the `.poly` has several outer rings;
  rings closed (first = last) and counter-clockwise; **no holes** (the `.poly`'s `!` sections are
  dropped); `bbox` is that of the written geometry. Written as compact JSON.
- The polygon always **covers** the extract polygon, never less (`covering: true`). Its vertices
  are the `.poly`'s own vertices, written with their original decimals (no rounding, no new
  points). If the outer rings have more than 2000 vertices in all, they are simplified by pocket
  filling (`simplified: true`): repeatedly the reflex (or straight) vertex whose removal adds the
  least area is removed, and only when no other vertex lies in the triangle that adds, so the
  ring stays simple and only grows; exact integer arithmetic. Convex vertices are never removed.
  Afterwards every removed vertex is checked to lie inside-or-on the result; a ring that fails
  (only possible for a self-intersecting input ring) is replaced by its convex hull.
- `vertices_original` counts every `.poly` vertex (holes included, closing repeats not),
  `vertices` the written ones.

The build fails if the source used has a polygon URL but the polygon cannot be fetched (3 tries)
or parsed; a source with `"poly": null` (and a local `--pbf` build) produces no coverage file, and
the region's manifest and `latest.json` entry then have no `coverage`.

## Configuration: `pipeline/regions.json`

```json
{
  "binaries": "latest",
  "pipeline_suffix": "",
  "data_repo": "Addemin94/rust-maps-data",
  "sources": [
    { "name": "openstreetmap.fr", "region_key": "osmfr",
      "pbf": "https://download.openstreetmap.fr/extracts/{path}-latest.osm.pbf", "md5": null,
      "state": "https://download.openstreetmap.fr/extracts/{path}.state.txt",
      "poly": "https://download.openstreetmap.fr/polygons/{path}.poly" },
    { "name": "openstreetmap.fr-europe", "region_key": "osmfr_parent",
      "pbf": "https://download.openstreetmap.fr/extracts/{path}-latest.osm.pbf", "md5": null,
      "state": "https://download.openstreetmap.fr/extracts/{path}.state.txt", "poly": null }
  ],
  "patches": { "hourly": true, "levels": [24], "replication": "https://planet.openstreetmap.org/replication/hour", "...": "..." },
  "regions": [
    { "id": "sweden", "osmfr": "europe/sweden", "sources": ["openstreetmap.fr"], "enabled": true, "tolerance": 1,
      "test_route": { "from": [57.7089, 11.9746], "to": [59.3326, 18.0649], "profile": "car" } },
    { "id": "greece", "osmfr_parent": "europe", "poly": "pipeline/polys/greece.geojson",
      "sources": ["openstreetmap.fr-europe"], "enabled": true, "tolerance": 1 }
  ]
}
```

| Key | Meaning |
|---|---|
| `binaries` | `"latest"` (newest published `bin-…` release) or a `bin-…` tag to pin the binaries |
| `pipeline_suffix` | optional, letters/digits/`.` (e.g. `r1`); appended to the derived `pipeline_version` |
| `keep_releases_per_region`, `keep_binary_releases` | pruning (see publish above) |
| `sources` | download sources: `name`, `region_key` (the region field holding its path), URL templates `pbf`, `md5` (or `null`), `state`, `poly` (the extract polygon; `null` = the region's `poly` file) with `{path}`; https only |
| `patches` | patch builds: `hourly` (builds from diffs), `levels`, `replication` (the planet's hourly diffs), `api_budget_per_run`, `resync_days`, `epoch_max_days`, `keep_patch_days`, `state_release`, … (see the sections above) |
| `regions[]` | `id` (lowercase, used in file names), `osmfr` (its osm.fr extract) or `osmfr_parent` + `poly` (cut from that extract by `bases.yml`), `sources`, `enabled`, `tolerance` (m), optional `test_route`, `test_search` |

### Add a region

1. If openstreetmap.fr has an extract of it (<https://download.openstreetmap.fr/extracts/>, with
   `<path>.state.txt` and `polygons/<path>.poly`): an entry with `osmfr: <path>` and
   `"sources": ["openstreetmap.fr"]`. Else: its admin_level=2 polygon (`scripts/admin_poly.py
   --relation <id> …`, then `coverage.py` into `pipeline/polys/<id>.geojson`), an entry with
   `osmfr_parent` (the osm.fr extract that contains it), `poly` and
   `"sources": ["openstreetmap.fr-europe"]`, and a run of `bases.yml` for it.
2. `id` (lowercase, used in file names), `enabled`, `tolerance` (metres); optionally a
   `test_route` between two points on roads inside the region (`[lat, lon]`, profile
   `car`/`bike`/`foot`) and a `test_search` (a query `q` and what must be among its top 3:
   `expect_kind`, `expect_city`).
3. Try it without publishing: run the workflow manually with `regions=<id>`, `publish=false`
   (and `force=true`).
4. Set `enabled: true` and commit; the next run builds it.

Sizing: a hosted runner has 2 vCPUs, ~7 GB RAM and ~14 GB free on `/` (plus a larger `/mnt`
scratch disk that the job uses when present). Regions up to roughly 2–3× Sweden fit; much larger
extracts (Germany, North America, planet) need a larger runner or a self-hosted one, and
GitHub release assets are limited to 2 GiB per file.


### `pipeline_version`

It is derived, not edited: the binaries' file format versions (HXB container, route graph,
routing overlay, areas, search; a format the binaries add later is appended automatically). A
new binary release that bumps any format rebuilds every enabled region (the dispatch it sends, or
the next daily run).

Set or change `pipeline_suffix` (e.g. `r1` → `r2`) to force a rebuild of every region when
published files would differ **with the same OSM data and the same formats**: a converter,
encoder, tag classification, routing profile / weight, overlay or search-ranking change, or a
conversion bug fix. Don't change it for server-only, web UI or pipeline-reporting changes, or for
a new region (new regions are built anyway). To rebuild a single region, run manually with
`force` and `regions`. A tolerance change of one region is detected automatically.

## Permissions and secrets

This repository has **no secrets**. The pipeline publishes with its own `GITHUB_TOKEN`
(`contents: write` only in the jobs that write; see "Failures and cancellations" above). The
`bin-…` releases are created by the source repository's release workflow with its
`DATA_REPO_TOKEN` (a fine-grained token limited to this repository, Contents read/write); see
the top-level [README](../README.md#how-releases-are-made).

## Running manually

A local dry run of hourly builds (no GitHub; downloads the region's openstreetmap.fr extract once
and its minute diffs; `--at-sequence` pretends the stream is at that sequence, `--force` makes an
anchor):

```sh
python3 scripts/tests/local_pipeline.py --work ~/ci/lux --bin-dir <dir with rust-maps, route_build> --region luxembourg --at-sequence 7409966
python3 scripts/tests/local_pipeline.py --work ~/ci/lux --bin-dir ... --region luxembourg --at-sequence 7410026   # hourly
FAKE_GH_ROOT=~/ci/lux/gh python3 scripts/tests/fake_gh.py serve 18771 &
rust-maps fetch luxembourg --dir ~/ci/client --base-url http://127.0.0.1:18771
```


GitHub → **Actions** → **Build maps** → **Run workflow**, or with the CLI:

```sh
# Normal run, but rebuild even if unchanged:
gh workflow run build-maps.yml --repo Addemin94/rust-maps-data -f force=true
# Dry run of one region (build, verify, smoke test, preview the release and latest.json; writes nothing):
gh workflow run build-maps.yml --repo Addemin94/rust-maps-data -f force=true -f regions=luxembourg -f publish=false
# Try a binary release before it is published (a draft works; nothing is written with publish=false):
gh workflow run build-maps.yml --repo Addemin94/rust-maps-data -f force=true -f regions=sweden -f publish=false -f binaries=bin-0.1.0-abc1234
gh run watch --repo Addemin94/rust-maps-data
```

Inputs: `force` (rebuild regardless of data state), `regions` (comma list; empty = all enabled;
disabled regions may be named explicitly), `publish` (default on; off = dry run), `binaries`
(empty = `regions.json`; `latest` or a `bin-…` tag), `source` (`auto` = the source used last,
else the first that answers; or a source name to use only that one).

### Running the scripts locally

All scripts are standard-library Python (`python3 -I`), run from the repository root:

```sh
python3 -m unittest discover -s scripts/tests -v          # unit tests (GitHub and the sources mocked)

# Which binaries, which pipeline_version? (needs `gh auth login` for drafts)
python3 -I scripts/binaries.py resolve --out ~/ci/binaries.json --workdir ~/ci/resolve
python3 -I scripts/binaries.py fetch --resolved ~/ci/binaries.json --dest ~/ci/bin
# Which regions would build, from which source? (reads state.txt + latest.json only)
python3 -I scripts/check_updates.py --pipeline-version hxb5-route8-ovl2-areas3-search1 [--force true] [--regions luxembourg] [--source openstreetmap.fr]

# Build one region from a local PBF (no download), every data command under a memory cap:
python3 -I scripts/build_region.py --region luxembourg --pbf ~/data/luxembourg-latest.osm.pbf \
    --bin-dir ~/ci/bin/x/rust-maps-<version>-x86_64-unknown-linux-gnu \
    --pipeline-version hxb5-route8-ovl2-areas3-search1 --binaries ~/ci/binaries.json \
    --out ~/ci/dist --work ~/ci/work --wrap 'systemd-run --user --scope -q -p MemoryMax=3G -p MemorySwapMax=0'

# Coverage polygon of an extract (a URL or a local .poly file):
python3 -I scripts/coverage.py --poly https://download.openstreetmap.fr/polygons/europe/luxembourg.poly \
    --region luxembourg --source openstreetmap.fr --out ~/ci/dist/luxembourg.coverage.geojson

# What would be uploaded and published (writes nothing; `upload` deletes the local data files
# afterwards, as in CI, and keeps the manifest and .sha256):
python3 -I scripts/publish.py upload --tag dry-run --dir ~/ci/dist --region luxembourg --dry-run
python3 -I scripts/publish.py finalize --tag dry-run --matrix '{"include":[{"id":"luxembourg"}]}' \
    --from ~/ci/dist --out ~/ci/publish --dry-run
python3 -I scripts/update_latest.py --dir ~/ci/publish --tag data-2026-12-09-r1 --dry-run
python3 -I scripts/publish.py prune --dry-run
python3 -I scripts/publish.py prune-binaries --dry-run
```

## Cost (runner minutes)

This repository is public, so its standard GitHub-hosted runners cost nothing (no minute quota).
A Sweden build job took ~24 minutes on a 2-vCPU runner (the extract download ~16, convert ~5,
the rest ~3; convert 311 s = map 79 + hxb 118 + route+verify 96 + areas 2 + search 17, peak
memory 5.4 GB) when it still compiled the converter; with prebuilt binaries there is no cargo
build any more. Regions up to roughly 2–3× Sweden fit a standard runner (~14 GB free disk, plus a
larger `/mnt` scratch disk when present); much larger extracts need a larger runner, and GitHub
release assets are limited to 2 GiB per file.

## Files

| File | Purpose |
|---|---|
| `.github/workflows/build-maps.yml` | the workflow (binaries → check → prepare → build matrix → publish) |
| `.github/workflows/schedule.yml`, `scripts/schedule.py` | the schedule: a gate every 30 minutes that dispatches build-maps once per 6-hour slot |
| `scripts/planet_diffs.py` | the planet's hourly diffs: `sync` into the `planet-diffs` release (diffs job), `fetch` a region's range (build job) |
| `.github/workflows/test-scripts.yml` | unit tests of the scripts on pushes and pull requests |
| `pipeline/regions.json` | regions, tolerance, test routes, test searches, binaries, `pipeline_suffix`, pruning |
| `scripts/binaries.py` | `resolve`: pick the `bin-…` release, derive `pipeline_version`; `fetch`: download, verify, extract the binaries |
| `scripts/sources.py` | download sources: URLs per region (PBF, md5, state.txt, polygon), state.txt parsing, which source a published entry came from |
| `scripts/coverage.py` | coverage polygon: `.poly` parsing, covering simplification, `<region>.coverage.geojson` |
| `scripts/check_updates.py` | source choice and change detection; emits the build matrix |
| `scripts/build_region.py` | download (with source fallback and verification), coverage polygon, `rust-maps convert --route --areas --search --verify`, smoke-test one region (route, search), check its areas and search files, write its manifest |
| `scripts/publish.py` | `prepare`: create the draft release; `upload` / `discard-region`: a build job's upload and cleanup; `finalize`: verify and publish the draft; `discard`: failure cleanup; `prune`, `prune-binaries`: delete old releases and stale drafts |
| `scripts/update_latest.py` | merge rebuilt regions into `latest.json` (hourly regions: also their anchor's graph node and `head`) |
| `scripts/builder_state.py` | patch bases (releases or the patch graph), identity state, OSM state (PBF + minute diffs) in `builder-state` |
| `scripts/patch_graph.py` | the patch graph: build ids, levels, bases, graph day files, cheapest paths |
| `scripts/hourly.py` | hourly builds: patches into `patches-YYYY-MM-DD`, graph node and `head` |
| `scripts/tests/fake_gh.py`, `scripts/tests/local_pipeline.py` | a local stand-in for `gh` (releases and repository files in a directory, plus a mirror server for `rust-maps update --base-url`) and a driver running one workflow run locally: a dry run of hourly builds without GitHub |
| `scripts/tests/` | unit tests |

## Known limitations

- A fresh osm.fr extract can lack tens of thousands of edge nodes (Norway 33,105, Finland 24,156):
  until its anchors have fetched them (one or two), some ways crossing the polygon's edge lack
  their outside nodes.
- One provider: openstreetmap.fr (extracts) and the planet (diffs). A country without an osm.fr
  extract is cut from its 41 GB europe extract (`bases.yml`, by hand), so its resync is manual.
- Regions first built from Geofabrik extracts on 2026-12-11 switch once: those with an osm.fr
  extract (Ireland) resync from it at their next daily anchor (Ukraine: cut from the europe extract, see above); the others were reseeded
  by `bases.yml` (osm.fr europe cut, admin polygon).
- When the planet replication is unreachable no build runs; the next run catches up.
- `latest.json` is rewritten (one commit, plus one for the graph day file) by every build between
  anchors: up to 6 small commits a day per region (two per build: the graph file, then latest.json).
- `raw.githubusercontent.com` caches `latest.json` for a few minutes; the check job may see a
  just-published file a little late (harmless with daily runs; `update_latest.py` itself reads
  through the API).
- Regions much larger than Sweden do not fit the standard runner (see Cost).
