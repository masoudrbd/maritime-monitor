# Maritime Environmental Monitor

Automated, open-source observations of possible sea-surface slicks and their possible sources around the
Strait of Hormuz, from free Copernicus Sentinel-1 radar data. A GitHub Actions pipeline processes every
new pass of relative orbits 57 (ascending) and 166 (descending) and publishes it to a web map.

**Live map:** https://masoudbanafsheh.com/wp-content/maritime-monitor/ · **About and methods:** https://masoudbanafsheh.com/wp-content/maritime-monitor/project.html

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
   contrast, size/shape limits) with a hybrid wind gate (about 3–12 m/s) using ECMWF ERA5 and a CMOD5.n radar wind.
   ERA5 lags by ~5 days: until it is released the pass is published with a radar-only gate and re-processed later.
4. **Radar vessels** — CFAR detection of bright point targets; persistent static structures are filtered out.
5. **Possible source** — objects touching the slick or within 1 km (high), or within 10 km and ±40° upwind (medium).
6. **Viewer layers** — Sentinel-1 radar overlay, nearest clear Sentinel-2 image, ERA5 wind, `index.json`.
7. **Deploy** — data-only SFTP upload of the new pass folders, then the merged `data/index.json`.

Runs are scheduled at 04:30 and 16:30 UTC (after the R166 and R057 passes) plus a daily 10:15 UTC catch-up for
late products and ERA5 re-runs. A run with nothing new ends after the one-minute discovery job.

## Limitations

- Two passes per 12-day cycle per orbit, so most of the time the area is not observed.
- Look-alikes (biogenic films, low wind, rain cells, upwelling, fronts) produce false candidates; thin or small slicks are missed.
- Radar vessel sizes are approximate; small boats are not detected. AIS matching is built but off.
- The possible-source rule is a first-cut wind screen, not a drift model.

## Repository layout

- `src/maritime_monitor/v2/` — the pipeline (see the table below); `tests/v2/` — unit tests (`python -m pytest -q tests/v2`).
- `config/v2/` — run settings and thresholds (no secrets); `state/v2/passes.json` — processed passes.
- `viewer/` — the web map (OpenLayers, no build step); the deployed site is this folder plus `data/<pass_id>/`.
- `data/` — study area, land masks, static structures; `data/ais/` — optional AIS pass-window recordings.
- `docs/` — data schema, port notes, and the archived v1 (openEO) pipeline (`docs/legacy_v1.md`).

## Pipeline (`.github/workflows/pipeline_v2.yml`)

This is the pipeline behind the current viewer. It runs on a GitHub-hosted runner only; no box or local machine is needed.
It reports observations only: possible slicks (low-backscatter features, not confirmed oil), radar vessel detections
("AIS not yet checked"), and wind/optical context.

| Step | Module (`src/maritime_monitor/v2/`) | Notes |
|---|---|---|
| Discover new passes | `discovery.py`, `state.py` | Free CDSE STAC search, orbits R057 ASC and R166 DES over the full processing box. State in `state/v2/passes.json`. |
| sigma0 VV+VH, 20 m EPSG:32640 | `s1_cog_read.py` (default) / `s1_openeo.py` (optional) | Default is the free CDSE COG partial read (HTTP range requests on sea blocks only, ~1.1 GB per pass). It is the same method as all published passes. It uses calibration LUTs, thermal noise removal and geoid-corrected GCP geocoding onto the common orbit grid. openEO is off unless `MM_ALLOW_OPENEO=1`, with a credit guard (`config/v2/pipeline.json` → `sigma0.openeo`). |
| Wind | `wind_era5.py` | ERA5 single levels from the CDS (key from a secret). ERA5 lags by ~5 days. Until it arrives, the pass is published with the radar-only gate (`model_src = radar_only_ERA5_pending`, `wind_flag = ERA5_not_yet_available`) and re-run after `retry_after_days`. |
| Slicks | `slick_core.py`, `slicks.py`, `cmod5n.py` | v2 multiscale detector, hybrid gate C. Official rule: area ≥ 1 km², contrast ≥ 4 dB, NESZ margin ≥ 0, assessable fraction ≥ 0.5. Adds the `low_model_wind` flag. |
| Radar vessels | `vessels_run.py`, `vessels_v3a.py`, `vessels_v3b.py`, `static_filter.py` | Gamma CFAR, PFA 1e-6, tiled 2048 px + 150 px margin. Detections within 100 m of `static_structures_v1` are removed. |
| AIS matching (off by default) | `ais_match.py` | Works with any provider through adapters: `recorded_aisstream` (reference; reads the pass-window recordings in `data/ais/`), plus `vesselfinder` and `marinetraffic` stubs (key from `AIS_API_KEY`). Positions are interpolated to acquisition time per MMSI (linear, or dead reckoning within 10 min). Matching is one-to-one, nearest first, within 1 km. When AIS is off, every vessel gets `ais: {}` and the label "AIS not yet checked". |
| Possible source | `attribution.py` | Strict rule: ≤ 1 km = high; ≤ 10 km and ±40° upwind = medium. |
| Viewer layers | `web_radar.py`, `optical_s2.py`, `index_build.py` | Radar overlay (EPSG:3857 webp), footprint, `wind_era5.json`, Sentinel-2 L2A mosaic from Earth Search, and the `index.json` entry. |
| Deploy | `deploy_sftp.py` | Separate job, data only: new pass folders first, then the merged `data/index.json` last. Scheduled runs deploy to production; the deploy is refused if the pass count would drop or the production index is unreadable. The viewer files (index.html, js, css, vendor) are never uploaded by the workflow (scheduled, manual, catch-up or rehearsal) unless the repo variable `MM_DEPLOY_VIEWER` is `1`; by hand, `--with-viewer` also needs `MM_DEPLOY_VIEWER=1`. Passes are committed to `state/v2/passes.json` only after the live upload worked. If another run has committed state in the meantime, the two files are merged (every pass is kept; a published / ERA5 record wins over radar-only / pending) instead of failing on a rebase conflict. Replaced pass folders and the old index are kept as a run artifact; nothing is deleted and `.htaccess` is never touched. |
| Alerts | `alerts.py` | After a successful production deploy: passes that are new in the published `index.json` (before vs after) go out only if the largest slick candidate meets a subscriber tier (All ≥ 25 km², Medium ≥ 50 km², Large ≥ 75 km²; about 5.4, 3.3 and 2.3 passes a month on the 43-pass archive). Push: one ntfy topic per tier (`{NTFY_TOPIC}-all/medium/large`); a pass is posted to every tier it qualifies for. Email: one campaign per tier per run through Brevo (default; one contact list per tier, a contact on several lists gets only the lowest-bar digest) or Buttondown (alternative). A sent-log (`state/v2/alerts_sent.json`, seeded with all existing passes) prevents duplicates; radar-only passes use the same area bars, are labelled *preliminary*, and are not announced again after the ERA5 re-run. Push is on when `alerts.enabled` is true in `config/v2/pipeline.json`, unless the repo variable `MM_ALERTS` is `0` (`1` forces on). Email is on when `alerts.email.enabled` is true, unless the repo variable `MM_EMAIL_ALERTS` is `0` (`1` forces on). A Brevo HTTP 403 is logged and does not fail the alerts job. |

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
| `BREVO_API_KEY` (+ repo variable `BREVO_SENDER_EMAIL`, a verified Brevo sender) | alerts job (email campaigns to the three Brevo lists) | only for email alerts |
| `BUTTONDOWN_API_KEY` | alternative email provider (config `alerts.email.provider`) | no |

Repository variables (not secret): `MM_READ_WORKERS` (default 2), `MM_ALLOW_OPENEO` (unset = openEO blocked), `MM_SITE_URL`, `MM_ALERTS` (1 = alerts on, 0 = off; overrides the config), `MM_EMAIL_ALERTS` (1 = email on, 0 = off; overrides `alerts.email.enabled`), `MM_DEPLOY_VIEWER` (unset = data-only deploys; 1 = also upload the viewer files), `MM_PREVIEW_REMOTE` (rehearsal folder on the SFTP root; default `config/v2/pipeline.json` `deploy.preview_remote`; `skip` = no rehearsal upload; a missing folder is created data-only).
Two environments exist, `test` and `production`. Scheduled runs deploy to `production` without a manual approval step, so no required reviewer is set on it.

In a public repository, secrets stay encrypted. They are not passed to workflows started from forks, and GitHub masks them in logs.
Do not add `pull_request_target` triggers. Keep `workflow_dispatch` restricted to collaborators (the default).

### Catch-up (missing passes)

Actions → *Maritime Environmental Monitor v2 pipeline* → Run workflow, with **rehearsal unchecked**, `deploy_target` = production,
`dry_run` unchecked, `window` = `catchup=200` (look back 200 days) and `max_passes` = 15. The run processes every pass of
the window that is not in `state/v2/passes.json`, plus radar-only passes whose ERA5 re-run is due (any age), up to `max_passes`
(the 300-minute budget stops earlier if passes are slow). Each pass is merged into the live `data/index.json`; existing passes
are never dropped. Catch-up passes send no push or email alerts. ERA5 requests wait at most 30 min in the CDS queue; a pass
that times out is published radar-only and picked up again by the next catch-up run. The job summary ends with
**Passes left: N**; run again with the same inputs until it says 0.

### Schedule, retries and alerts

- **Hourly run** (`17 * * * *`). It looks 10 days back and keeps a retry queue in `state/v2/passes.json`, so a slot that GitHub drops or delays is simply covered by the next hour. A run processes only when (a) a pass in the window is not done yet, (b) a failed pass is past its `next_retry_utc`, or (c) an ERA5 redo of a radar-only pass is due. Otherwise the cheap `check` job ends in about a minute and nothing is committed or uploaded.
- **A pass that fails** is recorded in the state file (`fail_count`, `last_error`, `next_retry_utc`) and retried after 2 h, 4 h, 8 h, 8 h. After 5 failed tries (about 22 h) it becomes `failed_skipped`, one ntfy notice ("MEM: pass X skipped after 5 tries: reason") goes to the `NTFY_TOPIC` topic, and the pipeline never waits on it again. Retry it by hand with the `pass_id` input. One failing pass never stops the other passes or the deploy of the good ones; the site stays live.
- **CDSE calls retry** on HTTP 429/502/503/504 and connection errors (exponential backoff, jitter, honouring `Retry-After`). Catalogue discovery waits up to about 10 minutes and uses one bbox+date-range STAC search, with a short pause between pages. Token and COG/asset downloads use the same helper. ERA5 uses the CDS client, which already retries on its own.
- **A scheduled discovery that still fails after retries** exits cleanly (*skipped, will retry next hour*): nothing is processed or uploaded, and no failure alert is sent unless discovery has failed for 6 h in a row (`state/v2/notify_log.json`). A manual run, including catch-up, still fails so you can see it and retry.
- **A pipeline-level failure** (deploy, state push, or a manual discovery failure) posts *MEM pipeline failed* with the run link to the `NTFY_TOPIC` topic itself (not the `-all/-medium/-large` alert topics), at most once per 6 h per identical failure (`state/v2/notify_log.json`). Per-pass retries do not alert.
- **Hourly and manual runs** use different concurrency groups (in one group, a queued hourly run would replace a pending manual catch-up, because GitHub keeps one pending run per group). An hourly run does nothing while a manual run is queued or running, and a manual production run waits (up to 90 min) for a running hourly run (`runguard.py`). Uploads are serialised by a job-level group on the deploy job. Runs read the latest state files from the default branch at the start, so a run that waited in the queue never works from stale state.

### Keeper: keeping the hourly run alive with GitHub only

GitHub's cron timer is best-effort and drops slots (the hourly `17 * * * *` run, and even the 2-hourly AIS recorder, fire only a few
times a day). Nothing outside GitHub is needed to cover that:

- `keeper.yml` runs as a chain of ~1 h jobs. Every 15 min it checks the run list; if no hourly-path production run of `pipeline_v2.yml`
  (the cron, or a dispatch with `window=hourly`) was created in the last 70 min, it dispatches one with `rehearsal=false window=hourly`.
  It does nothing while a real manual run (e.g. a catch-up) is queued or running, and it never touches rehearsals. At the end of the cycle
  it dispatches itself for the next one. `workflow_dispatch` is the one event a `GITHUB_TOKEN` is allowed to create, so no personal token is needed.
- `keeper.yml` also has its own two cron lines (`41 * * * *`, `11 */2 * * *`), which only restart a chain that broke.
- The pipeline's `check` job dispatches `keeper.yml` when no keeper run is queued or running, so each side revives the other.
  Either side re-enables the other if GitHub disabled it for 60 days of inactivity (`disabled_inactivity`); a workflow disabled by hand stays off.
- One keeper at a time (concurrency group, nothing cancelled while running). Duplicate hourly runs are harmless (nothing due = about a minute).
- Kill switch: repository variable `MM_KEEPER=off`. Test: run *Keeper* with `dry_run=true` (logs what it would dispatch, dispatches and chains nothing).
- Public repository: minutes are free. A private repository would use about 24 runner-hours a day for the keeper; turn it off then.

Manual equivalent of one keeper dispatch: `gh workflow run pipeline_v2.yml -f rehearsal=false -f window=hourly`.
`window=hourly` behaves like the cron: same concurrency group, steps aside for a manual run, 2 passes, quiet discovery skip.

### Rehearsal test keys

A rehearsal (rehearsal checked) never pushes state, uploads only to the preview folder, and posts TEST notices only to the
topic in repo variable `MM_REHEARSAL_NTFY_TOPIC` (unset = no ntfy at all). Its `window` field takes `since=10;now=2026-12-02T06:00:00Z`
plus test-only keys that are ignored outside a rehearsal: `forget=PID[,PID]` (treat those passes as missing from state so they look new),
`fail=PID[,PID]` (force those passes to fail, to check the retry fields in the rehearsal-state artifact) and `stac429=N`
(the first N STAC requests get a synthetic HTTP 429, to exercise the retries).

### Runner limits (design)

- **Time.** One job is limited to 6 h. `limits.job_budget_minutes` (300) and the per-run pass limit (2 on hourly runs) stop new passes before the limit. A pass takes ~10–20 min: COG read ~6 min, gates ~1 min, vessels ~3–6 min, ERA5 queue 0–90 min.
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
