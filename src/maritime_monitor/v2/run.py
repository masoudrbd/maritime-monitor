"""Maritime Environmental Monitor v2 pipeline CLI.

  python -m maritime_monitor.v2.run discover            # list new / due passes (no login needed)
  python -m maritime_monitor.v2.run process [--pass-id ID] [--max-passes N]
  python -m maritime_monitor.v2.run deploy  [--target test|production] [--apply]
  python -m maritime_monitor.v2.alerts run --before index_before.json [--dry-run]   (push + email alerts)

process writes <site>/data/<pass_id>/ (viewer files + index_entry.json) and updates
state/v2/passes.json. Large rasters stay in the work dir and are deleted after each pass
(unless --keep-rasters), so a GitHub runner's disk is enough.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
import traceback
from pathlib import Path

from . import discovery, http as cdse_http, state
from .settings import mask_path, parse_pass_id, parse_utc, paths, pipeline_cfg, utc_now_iso


def _pass_record(pid: str, st: dict) -> dict:
    """Pass description for a pass id given by hand (times from state or recomputed after the read)."""
    info = parse_pass_id(pid)
    rec = st["passes"].get(pid, {})
    d = {"pass_id": pid, "date_rome": f"{pid[:4]}-{pid[4:6]}-{pid[6:8]}", "orbit": info["orbit"],
         "direction": info["direction"], "platform": info["platform"], "slices": []}
    if rec.get("t_mid_utc"):
        d["t_mid_utc"] = rec["t_mid_utc"]
    return d


def sigma0(d: dict, backend: str) -> Path:
    P = paths().ensure()
    tif = P.sigma0_tif(d["pass_id"])
    if tif.exists() and (P.logs / f"step2a_report_{d['pass_id']}.json").exists():
        print(f"[sigma0] reuse {tif.name}")
        return tif
    if backend == "openeo":
        from . import s1_openeo

        return s1_openeo.fetch_pass(d["pass_id"], d["t_start_utc"], d["t_end_utc"],
                                    f"R{d['orbit']:03d}_{'ASC' if d['direction'] == 'ASCENDING' else 'DES'}")
    from . import s1_cog_read

    rc = s1_cog_read.main(["--date", d["date_rome"], "--orbit", str(d["orbit"]), "--direction", d["direction"],
                           "--pass-id", d["pass_id"], "--skip-quicklook"])
    if rc != 0 or not tif.exists():
        raise RuntimeError("sigma0 read failed")
    return tif


def process_one(d: dict, backend: str, keep_rasters: bool = False, skip_optical: bool = False) -> dict:
    from . import attribution, optical_s2, slicks, vessels_run, web_radar, wind_era5
    from .index_build import build_entry

    pid = d["pass_id"]
    P = paths().ensure()
    dest = P.pass_out(pid)
    dest.mkdir(parents=True, exist_ok=True)
    t0 = time.time()
    tif = sigma0(d, backend)
    rep = json.loads((P.logs / f"step2a_report_{pid}.json").read_text())
    ids = [s["product_id"] for s in rep.get("transfer", {}).get("slices", [])]
    if ids:
        d.update(discovery.pass_times(ids))
    t_mid = d["t_mid_utc"]
    print(f"[{pid}] t_mid {t_mid}Z, sea {rep['grid']['sea_area_km2']} km2, geoid {rep.get('geoid_corrected')}")

    era5_reason = None
    files = [Path(f) for f in os.environ.get("MM_ERA5_FILES", "").split(os.pathsep) if f]
    if not files:
        files, era5_reason = wind_era5.fetch_era5(pid, parse_utc(t_mid))
    era5 = wind_era5.load_era5(files) if files else None
    res = slicks.run_gates(pid, t_mid, era5)
    n_c = sum(1 for r in res["rows"] if slicks.is_c_candidate(r))
    print(f"[{pid}] gates: model {res['model_src']}, {len(res['rows'])} objects, {n_c} C candidates")

    vinfo = vessels_run.detect(pid)
    vrep = vessels_run.static_filter(pid, dest)
    from . import ais_match
    from .settings import study_area

    arep = ais_match.annotate_pass(dest / "vessels_v3b.geojson", t_mid, tuple(study_area()["processing_bbox"]))
    print(f"[{pid}] AIS: {arep}")
    print(f"[{pid}] vessels: {vinfo.get('n_detections')} detections; filter {json.dumps(vrep.get('counts', vrep))[:200]}")

    geoms = web_radar.load_mask_geoms(mask_path("exclusion_core_geojson"), mask_path("exclusion_buffer200_geojson"))
    rmeta = web_radar.build_radar(pid, tif, dest, geoms)
    b = rmeta["bounds"]
    bounds = (b["west"], b["south"], b["east"], b["north"])
    web_radar.build_wind(pid, P.wind / f"{pid}_wind400.npz", dest, bounds)
    slicks.export_gate_c(pid, dest)
    summ = attribution.attribute_pass(dest, mask_path("static_structures_viewer_geojson"), slicks.low_model_wind)

    if pipeline_cfg().get("optical", {}).get("enabled", True) and not skip_optical:
        vw, _, _, _ = web_radar.valid_wgs_and_utm(tif)
        pad = optical_s2.FOOTPRINT_PAD_DEG
        aoi = [round(vw[0], 4) - pad, round(vw[1], 4) - pad, round(vw[2], 4) + pad, round(vw[3], 4) + pad]
        try:
            optical_s2.process_pass(pid, t_mid, P.site_data, overwrite=True, aoi=aoi)
        except Exception as e:  # optical is a backdrop only; never block the pass
            print(f"[{pid}] optical skipped: {type(e).__name__}: {e}")

    entry = build_entry(pid, t_mid, dest, res["model_src"], era5_reason=era5_reason)
    sl = (entry.get("files") or {}).get("slicks")
    if not sl or not (dest.parent / sl).exists():  # same rule the deploy applies; fail this pass, not the batch
        raise RuntimeError("pass has no slicks file in its index entry")
    (dest / "index_entry.json").write_text(json.dumps(entry, ensure_ascii=False, indent=1))
    if not keep_rasters:
        for p in (tif, P.raw_grd / pid):
            if p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            elif p.exists():
                p.unlink()
    return {"pass_id": pid, "t_mid_utc": t_mid, "model_src": res["model_src"], "era5_reason": era5_reason,
            "counts": entry["counts"],
            "attribution": {k: v for k, v in summ.items() if k in ("n", "by_level")}, "elapsed_s": round(time.time() - t0, 1)}


def _clock(a):
    return parse_utc(a.now) if getattr(a, "now", None) else None


def _lookback(a) -> int | None:
    if getattr(a, "since_days", None) is not None:
        return a.since_days
    return a.lookback_days


def _github_output(**kv) -> None:
    out = os.environ.get("GITHUB_OUTPUT")
    if not out:
        return
    with open(out, "a") as fh:
        for k, v in kv.items():
            fh.write(f"{k}={v}\n")


def _apply_test_options(st: dict) -> dict:
    """Rehearsal-only test hooks (empty outside a rehearsal). Returns the options in force."""
    from .rehearsal import rehearsal_test_options

    opts = rehearsal_test_options()
    for pid in opts.get("forget", []):
        if st["passes"].pop(pid, None) is not None:
            print(f"rehearsal: forgetting {pid} in the (unpushed) rehearsal state so it looks new", flush=True)
    if opts.get("stac429"):
        cdse_http.inject_failures(opts["stac429"], match="stac")
        print(f"rehearsal: the next {opts['stac429']} STAC request(s) get a synthetic HTTP 429", flush=True)
    return opts


def cmd_discover(a) -> int:
    st = state.load()
    _apply_test_options(st)
    now = _clock(a)
    try:
        found = discovery.discover(now=now, lookback_days=_lookback(a))
    except cdse_http.RetryError as e:
        print(f"discovery failed after retries: {e}", flush=True)
        if a.on_error == "skip":
            print("skipped, will retry next hour", flush=True)
            if a.out:
                Path(a.out).write_text("[]\n")
            _github_output(discovery_skipped=1, n_todo=0)
            return 0
        return 1
    todo = state.todo(st, found, now=now, catchup=a.catchup)
    print(json.dumps({"discovered": [d["pass_id"] for d in found], "todo": [d["pass_id"] for d in todo]}, indent=1))
    if a.out:
        Path(a.out).write_text(json.dumps(todo, indent=1))
    # A scheduled run that succeeds after a recorded CDSE outage should clear the outage log.
    from . import notices
    if notices.load_log().get("discovery_outage"):
        _github_output(clear_outage=1)
    return 0


ERA5_FIRST_WAIT_MINUTES = 1.5  # long enough to see a CDS rejection (20-45 s); a queued job is reused by the next run


def cmd_process(a) -> int:
    cfg = pipeline_cfg()
    backend = a.backend or cfg["sigma0"]["backend"]
    if os.environ.get("MM_REHEARSAL") == "1":
        from .rehearsal import choose_backend

        backend, skip = choose_backend(backend, rehearsal=True, use_openeo=os.environ.get("MM_ALLOW_OPENEO") == "1")
        if skip:
            print(skip, flush=True)
    max_n = a.max_passes or int(cfg["limits"]["max_passes_per_run"])
    budget_s = 60 * float(a.budget_minutes or cfg["limits"]["job_budget_minutes"])
    st = state.load()
    opts = _apply_test_options(st)
    forced_fail = set(opts.get("fail", []))
    now = _clock(a)
    if a.pass_id:
        todo = [_pass_record(p, st) for p in a.pass_id]
    else:
        todo = state.todo(st, discovery.discover(now=now, lookback_days=_lookback(a)), now=now, catchup=a.catchup)
    selected = [d["pass_id"] for d in todo]
    queue = todo  # every pass that is due; max_n counts passes actually processed, not ERA5 deferrals
    todo = todo[:max_n]
    if backend == "openeo":
        from .s1_openeo import budget_check

        budget_check(len(todo))
    if a.catchup:
        print(f"catch-up: {len(selected)} pass(es) to do in the last {_lookback(a)} days; "
              f"this run takes up to {len(todo)}: {', '.join(d['pass_id'] for d in todo) or '-'}", flush=True)
    from . import wind_era5

    wind_era5.reset_run_state()
    # A pass already on the site radar-only only needs its ERA5 wind. Ask CDS first (seconds); when ERA5 is
    # not obtainable now, leave the published pass alone instead of spending ~10 min reprocessing it radar-only.
    era5_first = bool(wind_era5._cds_credentials()) and not os.environ.get("MM_ERA5_FILES") and not a.pass_id
    deferred: dict[str, str] = {}
    t_start = time.time()
    done = []
    failed: list[str] = []
    for d in queue:
        if len(done) + len(failed) >= max_n:
            break
        rec0 = st["passes"].get(d["pass_id"]) or {}
        if era5_first and rec0.get("status") == "era5_pending" and d.get("t_mid_utc"):
            files, why = wind_era5.fetch_era5(d["pass_id"], parse_utc(d["t_mid_utc"]), wait_minutes=ERA5_FIRST_WAIT_MINUTES)
            if not files:
                rec = state.defer_era5(st, d["pass_id"], why or wind_era5.REASON_UNAVAILABLE, now=now)
                deferred[d["pass_id"]] = rec["era5_reason"]
                print(f"[{d['pass_id']}] ERA5 not available now ({rec['era5_reason']}); the radar-only pass stays as published "
                      f"and is not reprocessed; next ERA5 try after {rec['retry_after_utc']}", flush=True)
                if not a.no_state:
                    state.save(st)
                continue
        elapsed = time.time() - t_start
        if done and elapsed + 1.2 * max(x["elapsed_s"] for x in done) > budget_s:
            print(f"time budget reached; leaving {d['pass_id']} for the next run")
            break
        try:
            if d["pass_id"] in forced_fail:
                raise RuntimeError("rehearsal: forced failure (window fail=...)")
            r = process_one(d, backend, keep_rasters=a.keep_rasters, skip_optical=a.skip_optical)
            status = "published" if r["model_src"] == "ERA5" else "era5_pending"
            rec = st["passes"].get(d["pass_id"], {})
            mark_kw = dict(t_mid_utc=r["t_mid_utc"], model_src=r["model_src"], counts=r["counts"],
                           attempts=rec.get("attempts", 0) + 1, processed_utc=utc_now_iso())
            if r.get("era5_reason"):
                mark_kw["era5_reason"] = r["era5_reason"]
            state.mark(st, d["pass_id"], status, now=now, **mark_kw)
            done.append(r)
        except Exception as e:  # one bad pass never stops the others or the deploy of the good ones
            traceback.print_exc()
            rec = state.mark_failure(st, d["pass_id"], e, now=now, t_mid_utc=d.get("t_mid_utc"))
            failed.append(d["pass_id"])
            nxt = rec.get("next_retry_utc")
            print(f"[{d['pass_id']}] FAILED ({rec['fail_count']}/{state.MAX_FAILURES}): {rec['last_error']}; "
                  + (f"next try after {nxt}" if nxt else "giving up (failed_skipped)"), flush=True)
            shutil.rmtree(paths().pass_out(d["pass_id"]), ignore_errors=True)  # no half-built folder reaches the deploy
        if not a.no_state:
            state.save(st)
    print(json.dumps({"processed": done}, indent=1))
    skipped_now = [p for p in failed if st["passes"].get(p, {}).get("status") == "failed_skipped"]
    if skipped_now and os.environ.get("MM_REHEARSAL") != "1" and not a.no_state:
        from .notices import notify_skipped

        if notify_skipped(st, skipped_now):
            state.save(st)  # stamps skip_notified_utc so the notice goes out only once
    if a.report:
        from .rehearsal import FOCUS_PASS, process_report

        process_report(a.report, selected=selected, done=done, state=st, focus=FOCUS_PASS)
    if a.catchup_report:
        from .catchup import write_report

        crep = write_report(a.catchup_report, todo=selected, done=done, failed=failed, lookback_days=_lookback(a),
                            state=st, now=now, deferred=deferred)
        print(f"catch-up: processed {len(done)}, failed {len(failed)}, waiting for ERA5 {len(deferred)}, "
              f"passes left {crep['n_left']}", flush=True)
    # Per-pass failures are recorded in the state file (backoff, then failed_skipped) and are not a pipeline
    # failure: exit 0 so the deploy of the good passes goes ahead. A crash outside the loop still exits non-zero.
    return 0


def cmd_deploy(a) -> int:
    from . import deploy_sftp

    argv = ["--target", a.target] + (["--apply"] if a.apply else []) + (["--with-viewer"] if a.with_viewer else [])
    for p in a.pass_id or []:
        argv += ["--pass-id", p]
    return deploy_sftp.main(argv)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="maritime_monitor.v2.run")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("discover"); p.add_argument("--lookback-days", type=int); p.add_argument("--out")
    p.add_argument("--since-days", type=int); p.add_argument("--now", default=None)
    p.add_argument("--catchup", action="store_true", help="manual catch-up: also re-run radar-only passes of any age")
    p.add_argument("--on-error", choices=["fail", "skip"], default="fail",
                   help="skip: exit 0 after retries fail (hourly runs retry next hour). fail: exit 1 (manual).")
    p = sub.add_parser("process")
    p.add_argument("--pass-id", action="append"); p.add_argument("--max-passes", type=int)
    p.add_argument("--backend", choices=["cdse_cog", "openeo"]); p.add_argument("--lookback-days", type=int)
    p.add_argument("--since-days", type=int); p.add_argument("--now", default=None)
    p.add_argument("--budget-minutes", type=float); p.add_argument("--keep-rasters", action="store_true")
    p.add_argument("--skip-optical", action="store_true"); p.add_argument("--no-state", action="store_true")
    p.add_argument("--report", default=None)
    p.add_argument("--catchup", action="store_true", help="manual catch-up: also re-run radar-only passes of any age")
    p.add_argument("--catchup-report", default=None, help="write the catch-up progress JSON here")
    p = sub.add_parser("deploy")
    p.add_argument("--target", choices=["test", "production"], default="test")
    p.add_argument("--apply", action="store_true"); p.add_argument("--with-viewer", action="store_true")
    p.add_argument("--pass-id", action="append")
    a = ap.parse_args(argv)
    return {"discover": cmd_discover, "process": cmd_process, "deploy": cmd_deploy}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
