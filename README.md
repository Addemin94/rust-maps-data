# rust-maps-data

Prebuilt map data and binaries for **rust-maps**, a compact OpenStreetMap backend (reverse and
forward geocoding, routing, road snapping, map matching) meant to serve a whole region, and one
day the planet, from a Raspberry Pi. The map data is OpenStreetMap converted to the **HXB**
format (Hilbert heX Blocks) plus a routing graph, an admin-areas sidecar and a search index.

This repository holds three things:

| What | Where |
|---|---|
| **Map data** (ODbL) | releases `data-YYYY-MM-DD-r<run>`, one set of files per region |
| **`latest.json`** | on `main`: the newest release of every region; read by `rust-maps fetch` / `update` |
| **Prebuilt binaries** | releases `bin-<version>-<shortsha>` (manual run) or `bin-v<x.y.z>` (version tag): `rust-maps`, `server`, `route_build` for x86_64 and aarch64 Linux |
| **The map pipeline** | `.github/workflows/build-maps.yml`, `scripts/`, `pipeline/regions.json`; documented in [`pipeline/README.md`](pipeline/README.md) |

The rust-maps source code is in a private repository; only the binaries are published here.

## Map data

Each `data-…` release contains, per region (sizes: Sweden, release `data-2026-12-11-r48759051129`).
The four data files and the coverage polygon are published as **one bundle**, `<region>.tar.zst`
(a tar of them, `zstd -19 --long=27`, the `.hxb` at level 3 in a frame of its own; Sweden 435 MB -> 382 MB: the `.hxb` is already
entropy-coded, the others shrink to 55-65 %); the table describes its members, which are not
assets of their own (releases before the bundles have them as separate files):

| File | What | Sweden |
|---|---|---|
| `<region>.tar.zst` | The bundle: the four data files and the coverage polygon below (`bundle` in the manifest and `latest.json`: name, size, sha256, and each member's name, size, sha256) | 382 MB |
| `<region>.1m.hxb` | All OSM data for the region (nodes, ways, relations, tags, ids), positions within 1 m; HXB v5 (patchable: cells, epochs, block hashes) | 301.2 MB |
| `<region>.route` | Routing graph v8 (car / bike / foot, turn restrictions, MLD overlay, ferries), references the `.hxb` | 74.1 MB |
| `<region>.areas` | Admin and postal boundaries for reverse geocoding | 0.1 MB |
| `<region>.search` | Search index for forward geocoding and type-ahead | 55.9 MB |
| `<region>.coverage.geojson` | The area the region covers: the extract polygon of the source used (GeoJSON, never smaller than the extract) | 3.3 KB |
| `<region>.cuts.json` | Only for a region of an enabled cut set (cross-border routing): the cut set file it was built with | |
| `<region>.<tol>.from-<sha12>.patch`, `<region>.route.from-<sha12>.patch`, ... | Patches into this build from earlier builds of the epoch (in `patches-YYYY-MM-DD` releases: `<region>.<build>.…patch`) | |
| `<region>.manifest.json`, `<region>.sha256` | Build details (OSM data timestamp, sequence, binaries, sizes, HXB epoch, coverage, smoke tests) and checksums | |
| `manifest.json`, `SHA256SUMS` | All regions of the release | |
| `<set>.borders`, `<set>.borders.json` | Only when a cut set is enabled: the border graph that joins the set's regions for cross-border routing, and its report (matched / unmatched border chains) | |

A region's files belong together (the `.route`, `.areas` and `.search` are tied to their `.hxb`
by fingerprints; the coverage polygon describes the same extract): install them as a set, as
`rust-maps fetch` does (it installs the four data files and `<region>.coverage.geojson`; Sweden
is 431 MB in all). [`latest.json`](latest.json) always points at the newest files of every
region; its schema is in [`pipeline/README.md`](pipeline/README.md#latestjson-schema).

**Regions:** the European countries (49; the list is in [`pipeline/README.md`](pipeline/README.md)),
each on its own, all from openstreetmap.fr: its country extract, or for 24 countries without one
a cut of its europe extract with the country's boundary.

**Builds every 6 hours and patches:** regions are kept current with the OSM planet's hourly diffs,
downloaded once per run and clipped to each region's extract polygon (base extracts from
openstreetmap.fr, only for a region's first build or a resync). The pipeline runs every 6 hours; a build
between anchors publishes patches only (release `patches-YYYY-MM-DD`: HXB block patches,
structured route and search patches, an `.areas` delta), and the first build of each UTC day is a
daily anchor with full files (a `data-…` release). `latest.json` points the region at its daily
anchor (older clients follow it daily) and its `head` at the newest build; the patch graph (which
patch turns which build into which) is in `graph/<region>/<epoch>/<day>.json`. `rust-maps update`
picks the cheapest chain of patches from the installed build (Sweden: a day ~13 MB organic /
~50 MB during a bulk import, vs 431 MB) and applies it at once. Files over GitHub's 2 GiB asset
limit are published as `<name>.partNNN` (`parts` in their entry); `rust-maps` joins them.

**Compatibility:** `rust-maps` binaries from before the bundles (`bin-…` releases older than the
one that added `<region>.tar.zst`) cannot install a release that has a bundle (its raw full files
are not published; the download fails with HTTP 404 and nothing is installed). Their patch updates
of an installed set keep working. Update the binary (`rust-maps` from the newest `bin-…` release).

Install and update with the `rust-maps` binary from a `bin-…` release:

```sh
rust-maps fetch --list
rust-maps fetch sweden --dir /srv/rust-maps            # download, verify (sha256) and install
rust-maps update --dir /srv/rust-maps                   # fetch only what changed
server --data-dir /srv/rust-maps --port 8090
```

`server --data-dir` serves every region installed in the directory, reloads a region when
`update` installs a new release, and routes across borders where a border graph is installed.

## Binaries

Each `bin-…` release holds `rust-maps-<version>-<target>.tar.gz` for `x86_64-unknown-linux-gnu`
and `aarch64-unknown-linux-gnu` (glibc 2.35+: Raspberry Pi OS bookworm, Debian 12, Ubuntu 22.04
and newer), `SHA256SUMS` and `binaries.json` (version, commit, file format versions, sha256 of
every archive and binary). An archive contains `rust-maps`, `server`, `route_build`, the `web/`
test client, `deploy/` systemd examples, `manifest.json`, `LICENSE`, `NOTICE.txt` and
`THIRD-PARTY-LICENSES.txt`.

```sh
sha256sum -c SHA256SUMS --ignore-missing
tar xzf rust-maps-<version>-aarch64-unknown-linux-gnu.tar.gz
rust-maps-<version>-aarch64-unknown-linux-gnu/rust-maps version
```

The binary releases are never marked as this repository's "latest" release; that is always the
newest map data.

## How releases are made

- **Binaries:** the source repository's workflow `release-binaries.yml` builds them on
  GitHub-hosted runners, smoke-runs `rust-maps version` (under qemu for aarch64) and creates the
  `bin-…` release here: `bin-<version>-<shortsha>` for a manual run (a draft unless `draft` is
  off), `bin-v<x.y.z>` for a version tag `v<x.y.z>`. Publishing it sends a `binaries-released`
  `repository_dispatch` to this repository. The tests run in the source repository's CI
  (`ci.yml`), not in the release workflow.
- **Map data:** `build-maps.yml` here runs every 6 hours (00:17, 06:17, 12:17, 18:17 UTC), on a
  `binaries-released` dispatch, and by hand. Regions roll their OSM data forward with replication
  diffs (state kept in the `builder-state` release); builds between anchors publish patches into
  `patches-YYYY-MM-DD` releases; the first build of each UTC day is a daily anchor going through
  the release flow below. It downloads the newest published binaries (or a pinned / named
  `bin-…` release), checks their sha256 against `SHA256SUMS` and `binaries.json` before
  extracting, rolls the regions' OSM data forward with the planet's hourly diffs, verifies and smoke-tests the
  results (a build of the current HXB epoch also ships patches from the previous releases, so
  `rust-maps update` downloads only what changed), uploads them into a draft `data-…` release, publishes it only when every region in it
  is complete, and updates `latest.json`. Its `pipeline_version` is derived from the binaries'
  file format versions, so new binaries that change a format rebuild every region, and binaries
  that change none rebuild nothing until the data changes. Old releases are pruned (newest 4 per
  region, newest 5 binary releases; anything `latest.json` references is kept). Details:
  [`pipeline/README.md`](pipeline/README.md).

## Security

- **No secrets in this repository.** The pipeline uses only its own `GITHUB_TOKEN`: read-only
  by default, `contents: write` only in the jobs that create releases or commit `latest.json`
  (and in the job that resolves the binary release, because draft releases are only visible to
  write tokens), and only for the steps that call the API.
- **The one token outside it:** the source repository holds `DATA_REPO_TOKEN`, a fine-grained
  personal access token of `Addemin94` limited to **this repository only**, with repository
  permissions **Contents: Read and write** (to create `bin-…` releases and send the
  `repository_dispatch`) and **Metadata: Read-only**. It is used only by the upload and dispatch
  steps of the source repository's release workflow. Its expiry date is shown at
  <https://github.com/settings/personal-access-tokens>; renew it there before it expires (the
  binary release then fails at its upload step; the map pipeline is unaffected).
- Workflows pin every action to a full commit SHA (enforced by the repository's Actions
  settings, which also allow only GitHub's own actions), never use `pull_request_target`,
  validate inputs and dispatch payloads before use, and pass them to scripts through environment
  variables. Workflow runs for pull requests from outside contributors need approval.
- `main` and the release tags are protected by rulesets: no force pushes or deletion of `main`;
  `data-*` and `bin-*` tags cannot be moved (deleting them, as pruning does, is allowed).
- Secret scanning, push protection and Dependabot alerts / security updates are on; Dependabot
  proposes weekly updates of the pinned actions (`.github/dependabot.yml`).

## License

The data is © OpenStreetMap contributors and available under the
[Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/).
See [LICENSE-DATA](LICENSE-DATA). Source extracts: [openstreetmap.fr](https://download.openstreetmap.fr/extracts/).
The rust-maps binaries in the `bin-…` releases are licensed under the MIT License (`LICENSE`
in each archive); third-party components are listed in the archive's `THIRD-PARTY-LICENSES.txt`.
