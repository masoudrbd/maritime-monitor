# v2 port — progress notes

These are dated working notes. The current product is described in the repository README.
The pipeline on `main` is `.github/workflows/pipeline_v2.yml` (backend `cdse_cog`), with the
schedule at 04:30, 16:30, and 10:15 UTC. `viewer/project.html` is a redirect to
https://masoudbanafsheh.com/projects/maritime-environmental-monitor/ .
The opening bullets below record an earlier state of this port (a local branch, dispatch only).
Later sections supersede them.

## Log, as written during the port (local branch feat/actions-pipeline-v2, not pushed)

Last update: 2026-12-04 00:40 CET (Europe/Rome).

## Done (commit b01d598 + this note)
- All v2 modules in src/maritime_monitor/v2; workflow .github/workflows/pipeline_v2.yml (dispatch only, schedule commented).
- tests: 36 pass (16 new in tests/v2, 20 legacy).
- End-to-end on 20261120_S1C_R166_DES (local work dir /workspace/mm-port/work, cached Mac ERA5 nc, no openEO):
  - COG read: grid, sea px 118177126, 47270.9 km2, VV p2/p50/p99 -46.93/-26.22/-15.36 identical to the Mac report; geoid corrected; 366 s; peak anon 6.2 GB (4 threads).
  - Gates: 519 objects, 18 C candidates, all row fields identical except validation-only cer_hits/ocn (not available here).
  - wind400.npz identical (max diff 6e-4 m/s on cmod).
  - Vessels: 1215 detections (1 heading differs by 1 deg) -> 1069 after static filter, identical to the published file.
  - Attribution: 18 slicks, 15 with source (14 high, 1 medium), same as published. wind_mean6h/radar_wind differ slightly because the published
    slicks_attributed (30 Nov) predates the refreshed wind_era5.json (1 Dec); our wind_era5.json is identical to the published one.
  - Radar overlay: alpha identical, RGB small WebP encoder diffs; footprint area diff 0.012%.
  - Optical: same S2 date/tiles, bbox ~0.01 deg different (footprint method), coverage 0.654 vs 0.655.
  - Radar-only fallback run OK (model_src radar_only_ERA5_pending, wind_flag ERA5_not_yet_available).
  - Deploy dry run against /maritime-monitor-test: connected, 40 passes remote, nothing uploaded.
- Full pass wall time ~6 min COG + ~5.5 min rest.

## Added after the interruption (t99u scope)
- src/maritime_monitor/v2/ais_match.py: provider-agnostic AIS matching, OFF by default (pipeline.json ais.enabled=false).
  Adapters: recorded_aisstream (reference; data/ais/*/manifest windows), vesselfinder + marinetraffic stubs (AIS_API_KEY).
  Interpolation (linear / dead reckoning <= 10 min), one-to-one nearest match <= 1 km, sparse-coverage -> unverified.
  Off -> every vessel gets ais: {} and "AIS not yet checked". Wired into run.process_one after the static filter.
  tests/v2/test_ais_match.py (7 synthetic tests). Total tests: 43 pass.
- Recorder box: new zone mem_v2_footprints = processing bbox 53.85-58.49E / 24.09-27.78N (data/aoi_zones.geojson);
  ais_record.yml default zone switched to it (the workflow's existing schedule left unchanged). Pass prediction for
  this zone lists R057 ASC and R166 DES (plus other orbits).
- Finding: both existing recordings (20261127_S1C_R093_DES, 20261129_S1C_R130_ASC) have 0 positions (AISStream sent
  only a subscription confirmation) and neither is an R057/R166 pass.
- ERA5 client retries bounded (maximum_tries 4, 30 s) so a CDS outage cannot eat the job budget.

## GitHub Actions TEST run, 4 Dec 2026 (pass 20261202_S1C_R166_DES, backend cdse_cog, target test, no openEO)
- pipeline_v2.yml added to main as one commit (8ee3ebb, only that file, no schedule) so workflow_dispatch works; dispatch uses the
  branch's copy of the file (`--ref feat/actions-pipeline-v2`). Main's copy is the earlier version: it is dispatch-only and harmless.
- Run 1 (47237227329): process ran fine (~19 min) but FAILED at upload-artifact: it rejects paths containing `..`
  (MM_WORK_DIR/MM_SITE_DIR were `${{ github.workspace }}/../mm-*`). Fix 35bc743: dirs now `${{ github.workspace }}/mm-work|mm-site`.
- Run 2 (47240095685): success. process 22 min 24 s (job 01:01:58-01:24:22 UTC), deploy 2 min 31 s; total 25 min 32 s.
  Pass: 13 slicks (7 with a source: 7 high, 6 none), 1022 vessels (1164 detections, 142 static structures removed),
  148 gate objects, 13 gate-C candidates, S2 optical 28 Nov. COG read 1143 MB of 2694 MB (57.6% saved).
  ERA5: CDS request answered 400 "invalid request" (a 2 Dec pass is inside the ~5 day ERA5 lag) -> radar-only fallback,
  model_src radar_only_ERA5_pending, wind_available false; re-run after retry_after_days 6. Peak memory is not shown in
  the Actions UI (no failures from memory with MM_READ_WORKERS=2).
- Deploy (data only, `viewer untouched`): 10 files to /maritime-monitor-test; index.html / js / css not changed
  (index.html and js/app.js hashes equal to the pre-run backup). TEST index.json: 41 passes, default pass unchanged,
  the 40 old entries identical to the backup. New pass files all 200. State commit 8b63a74 (state/v2/passes.json, 41 passes).
- Backup of TEST before the run: /workspace/backups/maritime-monitor-test_20261204_pre_actions_run (393 files, 170 MB);
  the run's deploy-backup artifact holds the remote index.json.
- Note: the deploy job's `--with-viewer` is never used by the workflow; viewer updates stay manual.

## Go-live r3, 4 Dec 2026 (night, CET)
- Viewer release r3-20261204 (cache tag in MEM_CACHE and on every css/js URL) built from the staging viewer
  (r2a fixes) + all 40 passes with the EPSG:3857 Sentinel-2 remosaic (40/40 ok) + the Actions-run pass 20261202.
  `viewer/` in this repo is that release (source of truth). project.html rewritten (observations-only disclaimer,
  methods, limitations, references, credits, licence, repo link).
- Host edge cache: an overwritten file keeps being served for ~2-3 min under the same URL. The viewer now adds a
  10-minute bucket to index.json and the per-pass `rev` (index_build.build_entry) to that pass's files.
- TEST then PRODUCTION full release deploy (index.json + index.html last); production backup first
  (34 files, 33.6 MB), then the 8 old v1 files of 20261121_S1D_R093_DES / 20261123_S1D_R130_ASC were removed.
  Live: https://masoudbanafsheh.com/wp-content/maritime-monitor/ (41 passes).
- Workflow: schedule 04:30 + 16:30 UTC (after the R166 / R057 passes) and 10:15 UTC catch-up (late products,
  ERA5 re-runs). A `check` job runs discovery first (~10 s) so empty runs stop there. Scheduled runs deploy DATA ONLY
  to production; deploy_sftp.check_index refuses a missing production index, fewer passes than before, or fewer than
  `deploy.min_passes_production` (41). The production environment has no required reviewer (it would block the
  scheduled deploys).
- Secret scan of the full history (gitleaks, trufflehog, known values, run logs, artifacts): clean. Repo made public.
- Licence: MIT (code), CC BY 4.0 (outputs); the static-structure layer uses Global Fishing Watch labels (CC BY-NC 4.0).

## Open / next
- Live ERA5 fetch test (free CDS), 00:21-00:45 CET: CDS read timeouts + queue; after the 20 min deadline it fell back cleanly (files [] in 1418 s). Data path not verified live; rerun `MM_WORK_DIR=../work_fb python ../era5_live.py`.
- Open for Masoud: a link to the map from the main site (WordPress/root), the GFW credit/licence question, AIS stays off.
- Mac temp folder ~/mmport_tmp (my copies) not deleted — needs the owner's OK.
