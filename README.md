# Maritime Environmental Monitor

Automated, open-source observations of possible sea-surface slicks and their possible sources around the
Strait of Hormuz, from free Copernicus Sentinel-1 radar data. A GitHub Actions pipeline processes every
new pass of relative orbits 57 (ascending) and 166 (descending) and publishes it to a web map.

**Live map:** https://masoudbanafsheh.com/wp-content/maritime-monitor/
**About and methods:** https://masoudbanafsheh.com/projects/maritime-environmental-monitor/
([Italiano](https://masoudbanafsheh.com/it/projects/maritime-environmental-monitor/), [فارسی](https://masoudbanafsheh.com/fa/projects/maritime-environmental-monitor/))

The map folder's `project.html` only redirects to the English project page.

> **Observations only.** A slick candidate is an area of low radar backscatter that may be oil; it is not a
> confirmed spill. A possible source is a nearby radar vessel or static structure upwind of the slick; it is not
> an identification and not a legal finding. Vessels are labelled "radar vessel (AIS not yet checked)" because AIS
> matching is switched off (no free AIS feed covers the area well); "not broadcasting AIS" is only used after a
> real AIS check.

## How it works

1. **Discover** new Sentinel-1 IW GRD passes over the study box (free CDSE STAC search).
2. **Read radar** — calibrated σ⁰ VV/VH from the Copernicus Data Space COG products with HTTP range reads of the
   sea blocks only (~1.1 GB per pass), terrain-corrected onto a fixed 20 m grid and land-masked. No openEO credits.
3. **Slick candidates** — low-backscatter regions against the local sea background (adaptive threshold, ring
   contrast, size/shape limits) with a hybrid wind gate (about 3–12 m/s). Wind is ECMWF ERA5 10 m components
   (u and v) plus a CMOD5.n radar wind speed that uses the ERA5 direction when ERA5 is available.
   ERA5 lags by ~5 days: until it is released the pass is published with a radar-only gate (CMOD5.n at a fixed
   45° relative direction) and re-processed later.
4. **Radar vessels** — CFAR detection of bright point targets; persistent static structures are filtered out.
5. **Possible source** — objects touching the slick or within 1 km (high), or within 10 km and ±40° upwind (medium).
6. **Viewer layers** — Sentinel-1 radar overlay, nearest clear Sentinel-2 image, ERA5 wind, `index.json`.
7. **Deploy** — data-only SFTP upload of the new pass folders, then the merged `data/index.json`.

Runs are scheduled at 04:30 and 16:30 UTC (after the R166 descending and R057 ascending passes) plus a daily
10:15 UTC catch-up for late products and ERA5 re-runs. A run with nothing new ends after the discovery job
(about a minute).

Push alerts on [ntfy](https://ntfy.sh) are live. A pass is announced when its largest slick candidate reaches a
subscriber tier: All ≥ 25 km², Medium ≥ 50 km², Large ≥ 75 km², on the topics `{NTFY_TOPIC}-all`,
`{NTFY_TOPIC}-medium`, and `{NTFY_TOPIC}-large`. Email through Brevo is configured — sender
`alerts@masoudbanafsheh.com`, one list for each of those area tiers — and is coming soon, pending Brevo account
approval.

## Limitations

- Sentinel-1C and Sentinel-1D each repeat a relative orbit every 12 days, so each of these orbits is acquired about twice per cycle. Most of the time the area is not observed.
- Look-alikes (biogenic films, low wind, rain cells, upwelling, fronts) produce false candidates; thin or small slicks are missed.
- Radar vessel sizes are approximate; small boats are not detected. AIS matching is built but off.
- The possible-source rule is a first-cut wind screen, not a drift model.

## Repository layout

- `src/maritime_monitor/v2/` — the pipeline (see the table below); `tests/v2/` — unit tests (`python -m pytest -q tests/v2`).
- `config/v2/` — run settings and thresholds (no secrets); `state/v2/passes.json` — processed passes.
- `viewer/` — the web map (OpenLayers, no build step); the deployed site is this folder plus `data/<pass_id>/`.
- `web/` — archived v1 Leaflet preview. It is not the live map. See `web/README.md`.
- `data/` — study area, land masks, static structures; `data/ais/` — optional AIS pass-window recordings.
- `docs/` — the current public data layout (`docs/data_schema.md`), port notes, and the archived v1 (openEO) pipeline (`docs/legacy_v1.md`).

## Pipeline (`.github/workflows/pipeline_v2.yml`)

This is the pipeline behind the current viewer. It runs on a GitHub-hosted runner only; no box or local machine is needed.
It reports observations only: possible slicks (low-backscatter features, not confirmed oil), radar vessel detections
("AIS not yet checked"), and wind/optical context.

| Step | Module (`src/maritime_monitor/v2/`) | Notes |
|---|---|---|
| Discover new passes | `discovery.py`, `state.py` | Free CDSE STAC search, orbits R057 ASC and R166 DES over the full processing box. State in `state/v2/passes.json`. |
| sigma0 VV+VH, 20 m EPSG:32640 | `s1_cog_read.py` (default) / `s1_openeo.py` (optional) | Default is the free CDSE COG partial read (HTTP range requests on sea blocks only, ~1.1 GB per pass). It is the same method as all published passes. It uses calibration LUTs, thermal noise removal and geoid-corrected GCP geocoding onto the common orbit grid. openEO is off unless `MM_ALLOW_OPENEO=1`, with a credit guard (`config/v2/pipeline.json` → `sigma0.openeo`). |
| Wind | `wind_era5.py`, `cmod5n.py` | ERA5 10 m u and v from the CDS (key from a secret), plus a CMOD5.n radar wind speed. ERA5 lags by ~5 days. Until it arrives, the pass is published with the radar-only gate (`model_src = radar_only_ERA5_pending`, `wind_flag = ERA5_not_yet_available`) and re-run after `retry_after_days`. |
| Slicks | `slick_core.py`, `slicks.py`, `cmod5n.py` | v2 multiscale detector, hybrid gate C. Official rule: area ≥ 1 km², contrast ≥ 4 dB, NESZ margin ≥ 0, assessable fraction ≥ 0.5. Adds the `low_model_wind` flag. |
| Radar vessels | `vessels_run.py`, `vessels_v3a.py`, `vessels_v3b.py`, `static_filter.py` | Gamma CFAR, PFA 1e-6, tiled 2048 px + 150 px margin. Detections within 100 m of `static_structures_v1` are removed. |
| AIS matching (off by default) | `ais_match.py` | Works with any provider through adapters: `recorded_aisstream` (reference; reads the pass-window recordings in `data/ais/`), plus `vesselfinder` and `marinetraffic` stubs (key from `AIS_API_KEY`). Positions are interpolated to acquisition time per MMSI (linear, or dead reckoning within 10 min). Matching is one-to-one, nearest first, within 1 km. When AIS is off, every vessel gets `ais: {}` and the label "AIS not yet checked". |
| Possible source | `attribution.py` | Strict rule: ≤ 1 km = high; ≤ 10 km and ±40° upwind = medium. |
| Viewer layers | `web_radar.py`, `optical_s2.py`, `index_build.py` | Radar overlay (EPSG:3857 webp), footprint, `wind_era5.json`, Sentinel-2 L2A mosaic from Earth Search, and the `index.json` entry. |
| Deploy | `deploy_sftp.py` | Separate job, data only: new pass folders first, then the merged `data/index.json` last. Scheduled runs deploy to production; the deploy is refused if the pass count would drop or the production index is unreadable. The viewer files are only uploaded by hand (`--with-viewer`). Replaced pass folders and the old index are kept as a run artifact; nothing is deleted and `.htaccess` is never touched. |
| Alerts | `alerts.py` | After a successful production deploy: passes that are new in the published `index.json` (before vs after) go out only if the largest slick candidate meets a subscriber tier (All ≥ 25 km², Medium ≥ 50 km², Large ≥ 75 km²). Push (live): one ntfy topic per tier (`{NTFY_TOPIC}-all`, `-medium`, `-large`); a pass is posted to every tier it qualifies for. Email (coming soon): one campaign per tier per run through Brevo, sender `alerts@masoudbanafsheh.com`, one list per tier; a contact on several lists gets only the lowest-bar digest. Buttondown is an unused alternative. A sent-log (`state/v2/alerts_sent.json`) prevents duplicates; radar-only passes use the same area bars, are labelled *preliminary*, and are not announced again after the ERA5 re-run. The job runs when `alerts.enabled` is true or the repository variable `MM_ALERTS` is `1`. Email also needs `BREVO_API_KEY` and waits on Brevo account approval. |

Run locally (no secrets printed; the work directory holds large rasters and is git-ignored):

```bash
pip install -r requirements-v2.txt
export PYTHONPATH=src MM_WORK_DIR=$PWD/work MM_SITE_DIR=$PWD/work/site
python -m maritime_monitor.v2.run discover
python -m maritime_monitor.v2.run process --pass-id 20261120_S1C_R166_DES --keep-rasters
python -m maritime_monitor.v2.deploy_sftp --target test          # dry run; add --apply to upload
python -m pytest -q tests/v2
```

### Secrets (Settings → Secrets and variables → Actions). Names only, never commit values

| Secret | Used by | Required |
|---|---|---|
| `CDSE_USER`, `CDSE_PASSWORD` | sigma0 COG read (CDSE login for the S3/HTTPS asset range reads); openEO backend | yes |
| `CDSAPI_KEY` | ERA5 from the Copernicus Climate Data Store | yes (without it, every pass uses the radar-only fallback) |
| `CDSAPI_URL` | CDS endpoint, default `https://cds.climate.copernicus.eu/api` | no |
| `SFTP_HOST`, `SFTP_PORT`, `SFTP_USER`, `SFTP_PASS` | deploy job | yes for deploy |
| `SFTP_HOST_KEY` | pins the server key (`ssh-ed25519 AAAA…` line) | recommended |
| `AIS_API_KEY` | AIS provider adapter (vesselfinder / marinetraffic), when AIS matching is enabled | no |
| `AISSTREAM_API_KEY` | pass-window recorder (`ais_record.yml`, zone `mem_v2_footprints` = full R057/R166 box) | only for recording |
| `NTFY_TOPIC` (+ optional `NTFY_SERVER`, `NTFY_TOKEN`) | alerts job (push). `NTFY_TOPIC` is the topic *base*; the three public topics are `{base}-all`, `{base}-medium`, `{base}-large`. The name is public by design (subscribers need it) | only when alerts are enabled |
| `BREVO_API_KEY` (+ repository variable `BREVO_SENDER_EMAIL`, verified sender `alerts@masoudbanafsheh.com`) | alerts job (email campaigns to the three Brevo lists: 25, 50, and 75 km²) | email is configured and coming soon (Brevo account approval) |
| `BUTTONDOWN_API_KEY` | alternative email provider (config `alerts.email.provider`) | no |

Repository variables (not secret): `MM_READ_WORKERS` (default 2), `MM_ALLOW_OPENEO` (unset = openEO blocked), `MM_SITE_URL`, `MM_ALERTS` (1 = alerts on, 0 = off; overrides the config).
Two environments exist, `test` and `production`. Scheduled runs deploy to `production` without a manual approval step, so no required reviewer is set on it.

In a public repository, secrets stay encrypted. They are not passed to workflows started from forks, and GitHub masks them in logs.
Do not add `pull_request_target` triggers. Keep `workflow_dispatch` restricted to collaborators (the default).

### Runner limits (design)

- **Time.** One job is limited to 6 h. `limits.job_budget_minutes` (300) stops new passes before the limit. Scheduled and manual workflow runs pass `--max-passes 2`. The config value `limits.max_passes_per_run` is 1 and applies only when that flag is omitted. A pass takes ~10–20 min: COG read ~6 min, gates ~1 min, vessels ~3–6 min, ERA5 queue 0–25 min.
- **Disk.** One pass needs ~1.6 GB of sigma0 plus ~1 GB of scratch. The rasters are deleted after each pass; only viewer files (~5–10 MB per pass) move on as an artifact.
- **RAM.** The COG read uses disk-backed arrays (`MM_LOWMEM`, on by default). Peak measured ~6.2 GB with 4 read threads; use `MM_READ_WORKERS=2` on 7 GB private runners. Vessel tiles use about 2 GB per worker (`MM_VESSEL_WORKERS`, default 2). Public-repo runners (4 vCPU / 16 GB) have headroom.

## Data sources and attribution

- Contains modified Copernicus Sentinel data (Sentinel-1 and Sentinel-2), ESA / European Commission. Sentinel-1 via the
  Copernicus Data Space Ecosystem; Sentinel-2 L2A via the Element84 Earth Search STAC catalogue.
- ERA5 hourly single levels (Hersbach et al. 2020), Copernicus Climate Change Service (C3S) Climate Data Store.
  Neither the European Commission nor ECMWF is responsible for any use of this information.
- Esri World Imagery basemap (Esri, Maxar, Earthstar Geographics and the GIS user community), used as a fallback background.
- Static-structure filtering cross-checks offshore infrastructure labels from Global Fishing Watch (CC BY-NC 4.0).
- SkyTruth Cerulean (CC BY-SA 4.0): human-reviewed slicks used as a method reference and for threshold validation.
  No Cerulean geometries are included in this repository or on the map.
- OpenLayers (BSD-2-Clause) and proj4js (MIT) in `viewer/vendor/`.

## Licence

Code: MIT (see `LICENSE`). Map data and outputs produced by this pipeline: CC BY 4.0, with the attributions above
(see `LICENSE` for the details and the exceptions for third-party material).
