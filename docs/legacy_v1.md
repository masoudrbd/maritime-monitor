# Legacy v1 pipeline (openEO, archived)

This describes the first, openEO-based version (`run.py`, `src/maritime_monitor/*` outside `v2/`, `web/`, `monitor.yml`, schedule disabled). It is kept for reference only; the live site uses the v2 pipeline described in the main README.

## Original README

Automated, zero-infrastructure-cost pipeline for monitoring **surface oil slick candidates** (with multi-factor look-alike filtering & confidence scoring), **radar vessel traffic**, and **AIS transponder correlation** over the **Strait of Hormuz and Persian Gulf** using Copernicus Sentinel-1 IW GRD data on the **Copernicus Data Space Ecosystem (CDSE)** openEO backend.

Designed to run unattended on **GitHub Actions** (free tier) or locally on **macOS / Linux**, with push notifications via **ntfy.sh** and optional publishing to WordPress.

---

## Architecture & Look-Alike Filtering

1. **Catalog check (`catalog.py`)**: Queries CDSE STAC (`stac.dataspace.copernicus.eu/v1/search`, OData fallback) for new Sentinel-1 IW GRD (`VV` + `VH`) scenes over the configured AOI (`hormuz` by default, or `hormuz_wide`, `central_gulf`, `northern_gulf`, `persian_gulf_all`, or custom bbox/GeoJSON).
2. **Backscatter (`openeo_client.py`)**: Authenticates headlessly to `https://openeo.dataspace.copernicus.eu` (OAuth client, refresh token, or `CDSE_USER`/`CDSE_PASSWORD`), splits overlaps into ≤ 150 km tiles, and runs `sar_backscatter(coefficient="sigma0-ellipsoid", noise_removal=True)` at 20 m UTM with `job_options` (`python-memory` 3G, needed by the Orfeo backscatter worker), respecting CDSE's 2-concurrent-job cap. **Do not request `ellipsoid_incidence_angle=True`**: CDSE advertises the option and `validate_process_graph` returns no errors, but the batch job then fails at runtime with FeatureUnsupported and often empty logs ([forum thread](https://forum.dataspace.copernicus.eu/t/error-in-sar-backscatter-when-ellipsoid-incidence-angle-true/5247)). Incidence for CMOD5.n is estimated locally from the IW right-looking swath geometry and orbit direction (near ~29°, far ~46°). On job failure the client prints `job.logs()`; if they are empty it prints the job id and this hint.
3. **Land masking (`land_mask.py`)**: Rasterizes a higher-resolution Gulf land mask (`data/persian_gulf_land_hres.geojson`, GSHHG full-resolution coastline plus OSM tidal flats / mud) with a configurable **1 km** coastal buffer. Slicks that still touch the buffered shoreline are dropped from alerts and from the public web layer (they remain in the full `detections.geojson` archive only if produced before the filter). Natural Earth 10 m is kept as a fallback.
4. **Oil slick detection (`detectors/oil_spill.py`)**: Adaptive 5 km local ocean VV background + low-backscatter patch threshold (`<= -19 dB` and `>= 3.5 dB` contrast on 2× linear-averaged ~40 m spacing), computing `contrast_db`, `edge_sharpness_db_per_100m`, `filament_score`, `bright_rim_excess_db`, `major_axis_deg_180`, and `bg_1km_vv_db`.
5. **Multi-factor look-alike scoring (`wind.py`, `rain.py`, `optical.py`, `context.py`, `confidence.py`)**:
   - **Wind**: Sentinel-1 L2 OCN (`IW_OCN__2S` OWI wind via CDSE OData) + local ~1 km **CMOD5.n** inversion from `VV` + estimated IW incidence angle, optionally guided by **ERA5** (`cdsapi`) or **Copernicus Marine** (`copernicusmarine`) wind direction. If **scene or local wind is below 3.0 m/s**, slicks are marked `low_wind_unreliable`, kept in the data products, and **not alerted** (calm-sea look-alikes are common). Winds `> 10.5 m/s` are noted and lightly penalized (wave dispersion).
   - **Rain cells**: NASA **GPM IMERG Half-Hourly V07** (`GPM_3IMERGHHE`/`L`) precipitation rate via OPeNDAP subsetting + SAR gust-front morphology heuristic (roundish dark core with bright rim excess `>= +1.3 dB`).
   - **Natural films & optical confirmation**: Optional **Sentinel-3 OLCI L2 Water** chlorophyll checks are **off by default** (`enable_olci_chl = False`; pass `--enable-olci` to turn them on) so a missing `chl_oc4me.nc` asset cannot spend openEO credits on a failed job. Optional **Sentinel-2 L2A** (`SCL` water/cloud mask) within ±1 day is still queried only for top candidate slick bounding boxes (`max_optical_checks_per_run = 3`). Use `--no-optical` to skip both.
   - **Maritime context boosts**: Proximity to CFAR-detected ships, **straight trail alignment** behind a vessel, and proximity to offshore platforms/terminals and shipping lanes (`data/persian_gulf_maritime_context.geojson`, 491 OSM features, with optional Overpass query outside the Gulf).
   - Every slick outputs an itemized `score_breakdown` and `lookalike_factors` in `detections.geojson` and `summary.json`. All external datasets are optional/pluggable; the pipeline runs cleanly even when optional keys are absent.
6. **Ship detection & AIS (`detectors/ship_cfar.py`, `ais.py`)**: 2D censored annulus CFAR on `VH`+`VV` at 20 m, cross-checked against **AISStream.io** (live/cached) or **Global Fishing Watch API v3** (`public-global-sar-presence:latest`).
7. **Outputs, Alerts & Observation Helper (`visualize.py`, `publish.py`, `alerts.py`, `compare_claim.py`)**: Quicklook PNG, GeoJSON, `summary.json`, `ntfy.sh` / Telegram / SMTP alerts, optional WordPress REST / SFTP upload, and neutral location/date observation summaries.

---

## Dataset Availability: Copernicus CDSE vs. External Services

| Factor | Dataset / Source | Hosted on CDSE? | Auth Needed | Notes |
|---|---|---|---|---|
| SAR Backscatter | `SENTINEL1_GRD` (`sigma0-ellipsoid` only; no incidence band) | **Yes (CDSE openEO)** | `OPENEO_CLIENT_ID`/`SECRET`, `OPENEO_REFRESH_TOKEN`, or `CDSE_USER`/`CDSE_PASSWORD` | Primary SAR processing (~8–25 credits/tile). Incidence estimated locally. |
| S1 Level-2 Ocean Wind | `SENTINEL-1` `IW_OCN__2S` (`owiWindSpeed`) | **Yes (CDSE OData)** | `CDSE_USER`/`CDSE_PASSWORD` (or OAuth client) | **0 openEO credits** (~14 MB `.nc` node). |
| Chlorophyll / Algal Blooms | `SENTINEL3_OLCI_L2_WATER` (`CHL_NN`, `CHL_OC4ME`, `FLAGS`) | **Yes (CDSE openEO)** | Same openEO auth | Queried only for candidate slick bboxes. |
| Optical Sheen / Cloud Mask | `SENTINEL2_L2A` (`SCL`, `B02`, `B08`, `B11`) | **Yes (CDSE openEO)** | Same openEO auth | Queried only for candidate slick bboxes (±1 day). |
| Reanalysis Wind (u10/v10) | ECMWF **ERA5** (`reanalysis-era5-single-levels`) | **No (Copernicus CDS)** | `CDSAPI_KEY` (optional `cdsapi` pkg) | Free CDS account; ~5-day lag. |
| NRT/MY Ocean Wind | **Copernicus Marine** (`cmems_obs-wind_glo_phy_nrt_l4_0.125deg_PT1H`) | **No (CMEMS)** | `CMEMS_USERNAME`/`CMEMS_PASSWORD` (optional `copernicusmarine` pkg) | Free CMEMS account; near-real-time. |
| Half-Hourly Rain Rate | NASA **GPM IMERG V07** (`GPM_3IMERGHHE`/`L`) | **No (NASA Earthdata)** | `EARTHDATA_TOKEN` or `EARTHDATA_USER`/`PASS` | Free Earthdata login; ~4 h Early / 14 h Late lag; ~1 KB OPeNDAP subset. |
| Offshore Platforms & Lanes | **OpenStreetMap** (`man_made=offshore_platform`, `seamark:type`) | **No (Bundled + Overpass)** | None | 491 Persian Gulf features bundled offline in `data/`. |

---

## 1. Local Setup (macOS Homebrew Python 3.11)

```bash
brew install python@3.11
cd maritime_monitor
python3.11 -m venv .venv
source .venv/bin/activate

pip install --upgrade pip
pip install -r requirements.txt

# Optional external wind packages (only needed if using ERA5 / CMEMS):
# pip install cdsapi copernicusmarine

cp .env.example .env
```

Run the synthetic test suite (0 CDSE credits):

```bash
PYTHONPATH=src python tests/test_detectors_and_pipeline.py
```

---

## 2. Obtaining Free Credentials

### Required for CDSE Satellite Processing
- **openEO**: Register at [dataspace.copernicus.eu](https://dataspace.copernicus.eu/). For unattended runs (this box, GitHub Actions, a cron job), use one of: an OAuth2 client in the [Sentinel Hub Dashboard](https://shapps.dataspace.copernicus.eu/dashboard/) (`OPENEO_CLIENT_ID` + `OPENEO_CLIENT_SECRET`, contacting CDSE support if you need to link your personal 10k-credit quota); `python scripts/get_openeo_token.py` once locally to get `OPENEO_REFRESH_TOKEN`; or `CDSE_USER` + `CDSE_PASSWORD` (the client exchanges them for a refresh token via the CDSE identity endpoint — the public openEO client does not accept a direct username/password grant).
- **CDSE OData (for S1 L2 OCN wind, and also openEO auth if `OPENEO_*` are empty)**: Set `CDSE_USER` and `CDSE_PASSWORD` (free CDSE login) to download ~14 MB OWI wind NetCDF nodes at 0 openEO credits.

### Optional Look-Alike Filtering Credentials
- **NASA Earthdata (GPM IMERG rain)**: Free registration at [urs.earthdata.nasa.gov](https://urs.earthdata.nasa.gov/). Generate a Bearer token under **Generate Token** -> `EARTHDATA_TOKEN` (make sure "NASA GESDISC DATA ARCHIVE" is authorized under Applications in your Earthdata profile).
- **Copernicus CDS (ERA5 wind)**: Free account at [cds.climate.copernicus.eu](https://cds.climate.copernicus.eu/) -> copy API key to `CDSAPI_KEY` (and install `cdsapi`).
- **Copernicus Marine (CMEMS wind)**: Free account at [marine.copernicus.eu](https://marine.copernicus.eu/) -> `CMEMS_USERNAME` / `CMEMS_PASSWORD` (and install `copernicusmarine`).

### Phone Alerts, AIS & Optional WordPress
- **ntfy.sh**: Install the **ntfy** app (iOS/Android), subscribe to a private random topic, and set `NTFY_TOPIC`.
- **AISStream.io**: Free WebSocket key at [aisstream.io](https://aisstream.io/) -> `AISSTREAM_API_KEY`. (Use `scripts/ais_collector.py` on an always-on device for exact pass-time AIS matching (radar vessels not broadcasting AIS), since AISStream has no history replay.)
- **Global Fishing Watch**: Free non-commercial token at [globalfishingwatch.org/our-apis](https://globalfishingwatch.org/our-apis/) -> `GFW_API_TOKEN` (~5-day lag).
- **WordPress (`masoudbanafsheh.com`)**: WP Application Password (`WP_URL`, `WP_USER`, `WP_APP_PASSWORD`) or IONOS SFTP (`SFTP_HOST`, `SFTP_USER`, `SFTP_PASS`, `SFTP_REMOTE_DIR=/public/wp-content/uploads/maritime-monitor`). That uploads path is historical. The live map is `https://masoudbanafsheh.com/wp-content/maritime-monitor/`.

---

## 3. Running Locally & GitHub Actions

```bash
# Dry-run with live CDSE catalog & openEO graph validation (0 credits)
python run.py --dry-run --validate --zone hormuz

# Run once on newest unprocessed pass (with all configured look-alike checks)
python run.py --once --zone hormuz

# Run without targeted OLCI/S2 optical jobs (saves openEO credits)
python run.py --once --zone hormuz --no-optical

# Run on a local GeoTIFF offline (0 credits)
python run.py --local-tiff path/to/backscatter.tif --date 2026-11-20

# Predict upcoming Sentinel-1 IW passes (ESA KML, 0 openEO credits)
python run.py --predict-passes --zone hormuz --days 14

# Neutral location/date observation helper
python -m maritime_monitor.compare_claim \
  --date 2026-11-20 --lat 26.55 --lon 56.45 --radius-km 25 \
  --claim "Reported surface sheen near Strait of Hormuz"
```

Add all desired keys from `.env.example` under **GitHub → Settings → Secrets and variables → Actions**. The original design ran `.github/workflows/monitor.yml` every 6 hours. That cron is commented out. The live schedule is `pipeline_v2.yml` (see the repository README).

---

## 3b. Predicting Passes and Recording AIS

AISStream.io is **real-time only** (no historical replay), and Sentinel-1 GRD products typically become available on CDSE hours after acquisition. To compare CFAR vessel detections with broadcasts actually observed at pass time, the pipeline now:

1. **Predicts upcoming IW passes** over the AOI from ESA's published Sentinel-1 acquisition-plan KML files ([Sentinel Online — Acquisition Plans](https://sentinels.copernicus.eu/copernicus/sentinel-1/acquisition-plans); SentiWiki's document library points at the same page). Platforms covered: Sentinel-1C and 1D, plus 1A if a current plan still exists. If the KML cannot be fetched, the predictor falls back to extrapolating the **12-day repeat cycle** from recent CDSE catalog passes (STAC/OData, 0 openEO credits).
2. **Records AISStream.io** position reports and static data (name, MMSI, type, dimensions) over the AOI plus a 0.3° buffer, from 30 minutes before pass start to 30 minutes after pass end, into compressed `data/ais/<pass_id>/positions.jsonl.gz` and `static.jsonl.gz`.
3. **Matches** at processing time: each MMSI is interpolated to the exact acquisition instant (linear if two fixes bracket the time; otherwise dead-reckoned with SOG/COG when the gap is ≤ 10 minutes). CFAR targets are paired within **500 m** (configurable `ais_match_radius_m`) with a length sanity check. Labels are `ais_matched`, `no_ais_broadcast_observed` (neutral wording for a CFAR target with no AIS in the window), or `ais_only` (AIS present, no radar detection). If no recording exists, Global Fishing Watch v3 SAR presence is used for older passes and is noted as lagging by a few days.

```bash
# Predict the next 14 days of Hormuz IW passes (UTC and Europe/Rome times)
python run.py --predict-passes --zone hormuz --days 14

# If the next pass window starts within 5 hours, sleep until then and record
python scripts/ais_collector.py --record-next-pass --zone hormuz --max-wait-hours 5

# Short live smoke test (does not wait for a pass)
python scripts/ais_collector.py --zone hormuz --duration 180
```

### GitHub Actions design (`ais_record.yml`)

A second workflow runs on a **2-hour cron** (`20 */2 * * *`) plus manual dispatch. Each tick predicts the next Hormuz passes and, **only if** the AIS window starts within the next **2.5 hours**, sleeps until that window and records until it ends. GitHub-hosted jobs may run for up to **6 hours**, which is enough for a 2.5 h wait plus a ~1 hour recording. Most ticks exit in a minute or two; long runs happen only around real overpasses (a handful per week on the bottleneck AOI).

Recordings are uploaded as a workflow artifact **and committed** to `data/ais/<pass_id>/`. The original text expected the 6-hourly `monitor.yml` job to read them. That schedule is disabled. The v2 AIS matcher can read the same files when matching is enabled; it is off by default. Commits use `[skip ci]` to avoid a loop.

**Trade-offs (no paid runner required):**

- **Pros:** Free on a public repo; no extra VM; the monitor job sees committed JSONL automatically; a 2 h cadence with a 2.5 h look-ahead still reaches a window that starts 30 min before the pass.
- **Cons:** GitHub may queue a hosted runner, so a job might start a few minutes late and clip the beginning of the window. Public-repo minutes / private-repo quotas apply (long jobs are infrequent). Committing AIS into git will grow the repository (recordings are gzipped and should stay small for this AOI; prune older `data/ais/*` folders if needed). A repo that stays private must have Actions enabled and `AISSTREAM_API_KEY` stored as a secret.
- **More reliable alternative:** an always-on local machine (or a small home server) running `scripts/ais_collector.py --record-next-pass` from a systemd timer every 15–30 minutes. That avoids Actions queue delay. The Actions workflow is the zero-cost cloud option.

The `monitor.yml` 6-hour catalog cron described here is commented out. Zones in that archived workflow are unchanged.

AISStream coverage can be sparse in the Strait of Hormuz even when the same client receives a steady stream in other regions. A subscription confirmation with `CompressionEnabled: true` only means the socket and key were accepted, not that terrestrial AIS is being received in the AOI. The recorder will still store an empty window (manifest `position_count: 0`); the monitor then falls back to GFW v3 historical presence, which typically lags a few days.

## 3c. Public web data layout and cartographic quicklook

Each processed pass writes a stable public layout under `output/` for a companion map viewer (the viewer itself lives in `web/` and is maintained separately):

- `output/index.json` — list of passes (date, `pass_id`, counts, wind, bbox, file paths, overlay bounds)
- `output/<pass_id>/detections_web.geojson` — simplified high/medium slicks + all ships, with a tight property set (`id`, `type`, `confidence`, `area_km2`, `wind`, `ais_status`, `mmsi`)
- `output/<pass_id>/radar_overlay.png` — north-up, unannotated EPSG:4326 image for a Leaflet `imageOverlay`, with bounds in `index.json`

The current public schema is documented in [`data_schema.md`](data_schema.md). The bullets above are the archived v1 layout.

The cartographic `quicklook.png` uses a grey σ⁰ VV backdrop, shaded land, only high/medium slicks as filled polygons with small numeric IDs, a side table (ID, area, confidence, local wind, nearest ship), AIS-coloured ship markers, a scale bar, north arrow, lat/lon grid, and a prominent low-wind banner when wind is below 3 m/s. If the SAR raster is not on disk, the map degrades to a land/ocean fallback.

## 4. Free-Tier Budget & Limitations


- **CDSE openEO**: **10,000 credits/month**, max **2 concurrent jobs**. Hormuz bottleneck passes (`hormuz` zone, 1–2 tiles at 20 m) cost ~15–30 credits/pass. Targeted OLCI/S2 checks run only on up to 3 candidate slick bboxes ≥ 0.30 km² (~2–5 credits each), keeping monthly usage comfortably under 1,200 credits.
- **Look-alike caveats**: Even with wind, rain, OLCI chlorophyll, and S2 optical checks, biogenic films under cloudy skies, thermal fronts, or localized sub-grid wind shadows (< 1 km) can still produce low-backscatter SAR patches. Confidence scores are decision-support indicators, not chemical proof.
- **Revisit & AIS**: Same-geometry revisit is 6–12 days (1–2 days across S1A/S1C/S1D); small non-metallic boats (< 25 m) may fall below CFAR detection thresholds; terrestrial AIS coverage can have offshore gaps.
