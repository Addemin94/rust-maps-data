# rust-maps-data

Prebuilt map data for [rust-maps](https://github.com/Addemin94/rust-maps): OpenStreetMap
converted to the compact **HXB** format (Hilbert heX Blocks) plus a routing graph, ready to
serve from a Raspberry Pi.

## Files

Each release (`data-YYYY-MM-DD`) contains, per region:

| File | What |
|---|---|
| `<region>.1m.hxb` | All OSM data for the region, positions within 1 m |
| `<region>.route` | Routing graph (car / bike / foot, MLD overlay, ferries) |
| `SHA256SUMS` | Checksums |
| `manifest.json` | Region, OSM data timestamp, format versions, sizes |

`latest.json` in this repository always points at the newest files for every region.

Builds run weekly, and only for regions whose OSM data changed since the last release.

## Serving

```
server --hxb <region>.1m.hxb --route <region>.route --port 8090
```

## License

The data is © OpenStreetMap contributors and available under the
[Open Database License (ODbL) 1.0](https://opendatacommons.org/licenses/odbl/1-0/).
See [LICENSE-DATA](LICENSE-DATA). Source extracts: [Geofabrik](https://download.geofabrik.de/).
