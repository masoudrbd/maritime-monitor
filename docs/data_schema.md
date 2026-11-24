# Public data layout for the map viewer

The pipeline writes a stable, public data layout under `output/` for the
companion map viewer (a separate component; this document is the contract).
Paths below are relative to `output/`. Coordinates are **WGS84 / EPSG:4326**,
longitude–latitude order, unless noted.

## `index.json`

Top-level manifest of processed passes, newest first.

```json
{
  "product": "Maritime Environmental Monitor",
  "generated_utc": "2026-11-24T12:00:00Z",
  "passes": [ { "…": "see pass record" } ]
}
```

Each element of `passes` has:

| Field | Type | Meaning |
| --- | --- | --- |
| `pass_id` | string | Stable id, e.g. `20261123_S1D_R130_ASC` |
| `date_utc` | string | Acquisition mid-time, ISO-8601 with `Z` |
| `date_rome` | string | Same instant in Europe/Rome (`CET`/`CEST`) |
| `platform` | string | `S1A` / `S1C` / `S1D` |
| `relative_orbit` | number | Relative orbit number |
| `orbit_direction` | string | `ASCENDING` or `DESCENDING` |
| `zone_id` | string | AOI id (`hormuz`, …) |
| `aoi_name` | string | Human-readable AOI name |
| `bbox` | `[west, south, east, north]` | Geographic bounds of the overlay / detections |
| `counts` | object | `slicks_total`, `slicks_high`, `slicks_medium`, `slicks_low`, `slicks_low_wind_unreliable`, `ships`, `ais_matched`, `no_ais_broadcast_observed` |
| `wind_ms` | number or null | Scene-level wind speed (m/s) |
| `wind_summary` | string | Free-text wind note |
| `low_wind` | boolean | True when scene wind is below 3 m/s (slicks are not alerted) |
| `files` | object | Relative paths, see below |
| `radar_overlay_bounds` | object | `{west, south, east, north, crs}` with `crs` always `"EPSG:4326"` — use as Leaflet `imageOverlay` bounds `[[south, west], [north, east]]` |
| `radar_overlay_source` | string | `sentinel1_sigma0_vv` when a SAR raster was available, otherwise `land_ocean_fallback` |
| `radar_overlay_crs` | string | Always `EPSG:4326` |
| `coastal_dropped` | number | High/medium slicks omitted from the public layer because they touch the 1 km coastal / mudflat buffer |
| `low_wind_flagged` | number | Slicks flagged `low_wind_unreliable` in the public layer |

### `files`

| Key | Path | Contents |
| --- | --- | --- |
| `summary` | `<pass_id>/summary.json` | Full machine-readable pass summary (science archive) |
| `detections` | `<pass_id>/detections.geojson` | Full FeatureCollection (all slicks, all ships, full properties) |
| `detections_web` | `<pass_id>/detections_web.geojson` | Slim public layer for the map viewer (see below) |
| `quicklook` | `<pass_id>/quicklook.png` | Cartographic preview (not georeferenced) |
| `radar_overlay` | `<pass_id>/radar_overlay.png` | North-up, unannotated image in EPSG:4326 for `L.imageOverlay` |

## `detections_web.geojson`

A GeoJSON FeatureCollection containing:

- **Slicks** with `confidence` of `high` or `medium` only, polygons simplified to ~30 m, and **not** touching the 1 km coastal / tidal-flat buffer.
- **All ships** (CFAR vessel detections) and any AIS-only contacts.

Each feature has this property set (no other keys should be required by the viewer):

| Property | Type | Present on | Meaning |
| --- | --- | --- | --- |
| `id` | string | all | Detection id or MMSI |
| `type` | string | all | `slick`, `ship`, or `ais_only` |
| `confidence` | string or null | slicks | `high` or `medium` (null on ships) |
| `area_km2` | number or null | slicks | Area in square kilometres |
| `wind` | number or null | slicks | Local (or scene) wind speed in m/s |
| `ais_status` | string or null | ships | e.g. `ais_matched`, `no_ais_broadcast_observed`, `unverified_no_ais_traffic` |
| `mmsi` | string or null | ships | MMSI when the ship was AIS-matched |
| `low_wind_unreliable` | boolean | slicks | True when scene or local wind is below 3 m/s; still shown, but not alerted |
| `nearest_ship_km` | number or null | slicks | Distance to the nearest CFAR ship, when known |

Low-confidence slicks, and slicks that hug the shore or intertidal mudflats, remain in the full `detections.geojson` archive only.

## Radar overlay

`radar_overlay.png` is a north-up RGB image with **no labels, grid, or legend**. Its geographic extent is `radar_overlay_bounds` in `index.json` (and repeated on the pass record). When a Sentinel-1 GeoTIFF was available it is a dB-stretched σ⁰ VV greyscale with land shaded; otherwise it is a land/ocean fallback of the same bounds (`radar_overlay_source` tells the difference).

Leaflet example:

```js
const b = pass.radar_overlay_bounds;
L.imageOverlay(`${base}/${pass.files.radar_overlay}`, [
  [b.south, b.west],
  [b.north, b.east],
]).addTo(map);
```

## Low-wind and alerting policy (for the viewer)

If `low_wind` is true, or a slick has `low_wind_unreliable: true`, the slick is **data-only**: it must not be presented as an alert. The cartographic quicklook shows a prominent low-wind banner in that case.
