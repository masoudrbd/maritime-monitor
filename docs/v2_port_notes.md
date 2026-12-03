# v2 port — progress notes (local branch feat/actions-pipeline-v2, not pushed)

Last update: 2026-12-04 00:2x CET (Europe/Rome).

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

## Open / next
- Live ERA5 fetch test (free CDS) was queued at interruption; rerun: `MM_WORK_DIR=../work_fb python ../era5_live.py`.
- Approvals needed: push, secrets, environments, schedule, public release, backend choice (cdse_cog instead of openEO).
- Mac temp folder ~/mmport_tmp (my copies) not deleted — needs the owner's OK.
