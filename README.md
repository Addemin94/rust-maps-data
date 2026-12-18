# rust-maps-data

The hub of the prebuilt data for **rust-maps**, a compact OpenStreetMap backend (reverse and
forward geocoding, routing, road snapping, map matching) meant to serve a whole region, and one
day the planet, from a Raspberry Pi.

| What | Where |
|---|---|
| **The data repos** | [`index.json`](index.json): one repo per continent, each with its map data releases and its `latest.json`. `rust-maps fetch` / `update` and the server's region management read the index, then every repo's `latest.json`, and download each region from its own repo |
| **Prebuilt binaries** | releases `bin-<version>-<shortsha>`: `rust-maps`, `server`, `route_build` for x86_64 and aarch64 Linux (published by the rust-maps release workflow; `rust-maps self-update` and the server's software update read them here) |
| **The map pipeline** | `scripts/` and the reusable workflows `.github/workflows/pipeline-build.yml`, `pipeline-schedule.yml`, `pipeline-bases.yml`, which every data repo calls at a pinned commit; documented in [`pipeline/README.md`](pipeline/README.md) |
| **Planet diffs** | the release `planet-diffs`: the planet's hourly replication diffs of the last days, synced hourly by `planet-diffs.yml` (which also prunes old binary releases); every data repo's region jobs read their range from it |

| Data repo | Regions |
|---|---|
| [`rust-maps-data-europe`](https://github.com/Addemin94/rust-maps-data-europe) | the European countries |
| [`rust-maps-data-south-america`](https://github.com/Addemin94/rust-maps-data-south-america) | the South American countries |
| [`rust-maps-data-oceania`](https://github.com/Addemin94/rust-maps-data-oceania) | Australia, New Zealand and the Pacific islands |

## A data repo

`pipeline/regions.json` (its regions, `data_repo`, `hub_repo`), `pipeline/polys/` (cut
polygons), `latest.json` and `graph/` (written by the builds), and three thin workflows calling
the hub's at one commit (`uses: Addemin94/rust-maps-data/.github/workflows/pipeline-build.yml@<sha>`
and `pipeline_ref: <sha>`; the same in `schedule.yml` and `bases.yml`). Each publishes with its
own `GITHUB_TOKEN`; new binaries reach it through its schedule gate (`binaries_repo`), no
cross-repo token.

## Licence

The map data is © OpenStreetMap contributors, available under the Open Database License (ODbL
1.0); see [`LICENSE-DATA`](LICENSE-DATA). The rust-maps source code is in a private repository;
only the binaries are published here.
