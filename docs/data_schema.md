# Public data layout (current viewer)

The v2 pipeline writes the files the live map reads. Paths below are relative to the
public `data/` directory (on the site, `…/wp-content/maritime-monitor/data/`).
Coordinates are **WGS84 / EPSG:4326**, longitude–latitude, unless noted.
The pipeline module is `src/maritime_monitor/v2/index_build.py`.

The live map uses the layout below. The archived v1 exporter (`web/`, `monitor.yml`) wrote a
different layout (Leaflet `imageOverlay`, `detections_web.geojson`, `radar_overlay.png`),
described in [`legacy_v1.md`](legacy_v1.md).

## `index.json`

Top-level catalogue of processed passes, oldest first. `default_pass` is the pass the map opens.

```json
{
  "product": "Maritime Environmental Monitor",
  "generated_utc": "2026-12-04T00:00:00Z",
  "data_status": "gate_c",
  "data_note": "AIS is not yet checked.",
  "aoi": { "zone_id": "hormuz", "name": "Strait of Hormuz Bottleneck", "bbox": [] },
  "processing_bbox": [],
  "credit_optical": "Contains modified Copernicus Sentinel data",
  "default_pass": "20261202_S1C_R166_DES",
  "passes": [ { "…": "see pass record" } ]
}
```

Each element of `passes` has:

| Field | Type | Meaning |
| --- | --- | --- |
| `pass_id` | string | Stable id, e.g. `20261202_S1C_R166_DES` (date in Europe/Rome, platform, relative orbit, direction) |
| `rev` | string | Revision of this pass's files. The viewer adds it to URLs so a re-processed pass is not served from the host cache |
| `date_utc` | string | Acquisition mid-time, ISO-8601 with `Z` |
| `date_rome` | string | Same instant in Europe/Rome, long form |
| `date_rome_short` | string | Short Europe/Rome label |
| `platform` | string | `S1C` or `S1D` on current passes |
| `relative_orbit` | number | `57` (ascending) or `166` (descending) |
| `orbit_direction` | string | `ASCENDING` or `DESCENDING` |
| `zone_id` | string | `hormuz` |
| `aoi_name` | string | Human-readable area name |
| `bbox` | `[west, south, east, north]` | Legacy study box stored on the pass record |
| `data_status` | string | `gate_c` |
| `expected_c_candidates` | number | Count of gate-C slick candidates |
| `counts` | object | `slicks`, `slicks_with_source`, `ships` (radar vessels after the static-structure filter) |
| `model_src` | string | `ERA5` when reanalysis wind was available; `radar_only_ERA5_pending` until then. Older passes may say `ECMWF_in_OCN` |
| `wind_available` | boolean | True when `model_src` is `ERA5` |
| `wind_note` | string | Present on radar-only passes: ERA5 is not released yet and the pass will be re-processed |
| `radar_available` | boolean | True when the radar WebP was written |
| `files` | object | Paths relative to `data/`, see below |
| `radar_overlay_bounds` | object | `{west, south, east, north, crs}` with `crs` `"EPSG:4326"` |
| `radar_bounds_3857` | `[minx, miny, maxx, maxy]` | Same image in EPSG:3857, the CRS of the WebP |
| `optical` | object | Sentinel-2 L2A mosaic metadata when a scene was found |
| `optical_overlay_bounds` | object | Geographic bounds of the optical WebP |
| `optical_bounds_3857` | array | Same optical image in EPSG:3857 |

### `files`

| Key | Path | Contents |
| --- | --- | --- |
| `slicks` | `<pass_id>/slicks_attributed.geojson` | Gate-C slick candidates with a possible-source record |
| `vessels` | `<pass_id>/vessels_v3b.geojson` | Radar vessels after static-structure filtering |
| `radar_overlay` | `<pass_id>/radar_overlay_3857.webp` | Sentinel-1 σ⁰ image in EPSG:3857 |
| `wind` | `<pass_id>/wind_era5.json` | ERA5 u/v and speed, plus CMOD5.n radar speed, on a geographic grid |
| `radar_footprint` | `<pass_id>/radar_footprint.geojson` | Radar footprint polygon |
| `optical` | `<pass_id>/optical_s2.webp` | Sentinel-2 true-colour mosaic, when available |
| `optical_overlay` | same file as `optical` | Alias used by the viewer |

## Slick candidates

`slicks_attributed.geojson` is a GeoJSON FeatureCollection. Each feature is a possible slick
(a low-backscatter region that passed gate C). It is not a confirmed spill.

Properties written for the map include:

| Property | Meaning |
| --- | --- |
| `type` | `slick` |
| `feature_type` | `slick_candidate_v2` |
| `area_km2` | Area in square kilometres. The official gate keeps areas of at least 1 km² |
| `contrast_db` | Contrast against the local sea background |
| `wind_source` | `ERA5`, or the radar-only source string when ERA5 is not yet available |
| `wind_ms` | ERA5 wind speed at the slick (m/s), when ERA5 is available |
| `wind_from_deg` | Meteorological wind-from direction |
| `wind_mean6h_ms` | ERA5 mean speed over the previous 6 hours, when available |
| `radar_wind_ms` | CMOD5.n radar wind speed (m/s) |
| `wind_flag` | `ERA5_not_yet_available` on radar-only passes |
| `low_model_wind` | True when the model wind is below 3 m/s (pass time or 6 h mean) and the radar wind is still in the 3–12 m/s window; null when those speeds are missing |
| `likely_source` | Possible source, or “No nearby source found”. See below |

`likely_source` fields: `kind` (`radar_vessel` or `static_structure`), `id`, `distance_km`,
`bearing_deg`, `level` (`high`, `medium`, or `none`), and `label`.
High means the object touches the slick or lies within 1 km. Medium means within 10 km and within ±40° of upwind.
The label is a location description, not an identification.

## Wind file

`wind_era5.json` stores `model_src`, `wind_flag`, and a grid of `u` (eastward), `v` (northward),
`speed`, optional `mean6h`, and `radar_speed` (CMOD5.n). Units are m/s.
On a radar-only pass the model components are empty and only `radar_speed` is filled.

## Radar overlay

`radar_overlay_3857.webp` is a north-up image in EPSG:3857 with land and the 200 m coastal buffer
cut out of the alpha channel. Place it with `radar_bounds_3857` (Web Mercator) or
`radar_overlay_bounds` (geographic).
