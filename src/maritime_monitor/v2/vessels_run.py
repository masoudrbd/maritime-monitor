"""Radar vessel detection for one pass: v3b ring CFAR, tile by tile, then the static-structure filter.

Method (unchanged from static_structures/scripts/detect_bright_targets_per_date.py, which produced the 40 published
passes): two-pass trimmed ring statistics, Gamma threshold PFA 1e-6 on calibrated linear sigma0, VV+VH, region growing,
azimuth-ambiguity / side-lobe / wake filters (vessels_v3b). Sea restriction = land mask v2 core (already NaN) + 200 m
buffer. Then ship_static_filter_v1 (static_filter.py) removes detections within 100 m of the final static-structure list.

AIS is not joined here: every kept detection is a "radar vessel (AIS not yet checked)".
"""
from __future__ import annotations

import json
import multiprocessing as mp
import os
import time
import traceback
from collections import Counter
from pathlib import Path

import numpy as np
import rasterio
from affine import Affine
from rasterio.io import MemoryFile
from rasterio.windows import Window

from . import vessels_v3b as V
from .settings import DATA_DIR, mask_path, parse_pass_id, paths as _paths, pipeline_cfg, rome_now, study_area
from .static_filter import StaticFilter, write_outputs


def _tile(args):
    tif, mask_p, win_full, core, transform_t, tname, direction = args
    try:
        r0, c0, h, w = win_full
        win = Window(c0, r0, w, h)
        with rasterio.open(mask_p) as m:
            x0 = transform_t[2] + c0 * 20.0; y0 = transform_t[5] - r0 * 20.0
            mc = int(round((x0 - m.transform.c) / 20.0)); mr = int(round((m.transform.f - y0) / 20.0))
            excl = m.read(1, window=Window(mc, mr, w, h), boundless=True, fill_value=1)
        if not (excl == 0).any():
            return tname, [], [], {}
        with rasterio.open(tif) as s:
            data = s.read(window=win)
        vv = data[0]
        if not (np.isfinite(vv) & (vv > 0) & (excl == 0)).any() or not np.isfinite(data[1]).any():
            return tname, [], [], {}
        tr = Affine(20.0, 0, x0, 0, -20.0, y0)
        prof = dict(driver="GTiff", height=h, width=w, crs="EPSG:32640", transform=tr)
        stats = Counter()
        with MemoryFile() as mf1, MemoryFile() as mf2:
            with mf1.open(count=2, dtype="float32", **prof) as d:
                d.write(data.astype(np.float32))
            with mf2.open(count=1, dtype="uint8", **prof) as d:
                d.write(excl.astype(np.uint8), 1)
            objs, raw = V.process_tile(mf1.name, mf2.name, tname, stats)
        cr0, cc0, ch, cw = core
        ex0 = x0 + (cc0 - c0) * 20.0; ex1 = ex0 + cw * 20.0
        ny1 = y0 - (cr0 - r0) * 20.0; ny0 = ny1 - ch * 20.0
        keep = [o for o in objs if ex0 <= o["E"] < ex1 and ny0 <= o["N"] < ny1]
        raw_keep = [r for r in raw if ex0 - 3000 <= r["E"] < ex1 + 3000 and ny0 - 3000 <= r["N"] < ny1 + 3000]
        keep = [{k: (float(v) if isinstance(v, (np.floating,)) else (bool(v) if isinstance(v, np.bool_) else v)) for k, v in o.items()} for o in keep]
        return tname, keep, raw_keep, dict(stats)
    except Exception:
        return tname, None, None, {"error": traceback.format_exc()[-800:]}


def detect(pid: str, workers: int | None = None) -> dict:
    """Run v3b over the pass grid. Writes <work>/vessels/<pid>_detections.geojson and returns the report."""
    P_ = _paths().ensure(); cfg = study_area(); vc = pipeline_cfg()["vessels"]
    info_pid = parse_pass_id(pid); code = info_pid["orbit_code"]
    g = cfg["orbit_grids"][code]; W, H, tr = g["width"], g["height"], Affine(*g["transform"][:6])
    tif = P_.sigma0_tif(pid)
    mask_p = mask_path("landmask_buffer200_20m_tif")
    direction = "ASC" if pid.endswith("ASC") else "DES"
    core_px, mg = vc["tile_core_px"], vc["tile_margin_px"]
    jobs = []
    for r in range(0, H, core_px):
        for c in range(0, W, core_px):
            ch, cw = min(core_px, H - r), min(core_px, W - c)
            r0, c0 = max(0, r - mg), max(0, c - mg); r1, c1 = min(H, r + ch + mg), min(W, c + cw + mg)
            jobs.append((str(tif), str(mask_p), (r0, c0, r1 - r0, c1 - c0), (r, c, ch, cw), tuple(tr)[:6],
                         f"t{r//core_px:02d}_{c//core_px:02d}", direction))
    n_workers = workers or int(os.environ.get("MM_VESSEL_WORKERS") or 0) or vc.get("workers") or max(1, min(2, (os.cpu_count() or 2)))  # ~2 GB per worker
    t0 = time.time()
    objs, raw, stats = [], [], Counter(); errs = []
    ctx = mp.get_context("spawn")
    with ctx.Pool(n_workers) as pool:
        for tname, o, rw, st in pool.imap_unordered(_tile, jobs):
            if o is None:
                errs.append((tname, st.get("error"))); continue
            objs += o; raw += rw; stats.update(st)
    if errs:
        raise RuntimeError(f"{pid}: tile errors {errs[:2]}")
    stats["after_tile_filters"] = len(objs)
    final, _ghosts = V.scene_filters(objs, raw, direction, stats)
    stats["final"] = len(final)
    final.sort(key=lambda o: (-o["lat"], o["lon"]))
    rows = []
    for k, o in enumerate(final, 1):
        rows.append(dict(id=f"{pid}_det_{k:05d}", pass_id=pid, orbit=code, lon=round(o["lon"], 6), lat=round(o["lat"], 6),
                         x_utm40=round(o["E"], 1), y_utm40=round(o["N"], 1), peak_vv_db=round(o["peak_db"], 2),
                         peak_vh_db=round(o["peak_vh_db"], 2), bg_vv_db=round(o["bg_db"], 2), cfar_margin_db=round(o["margin"], 2),
                         pixel_count=o["npx"], region_px=o["region_px"], length_m=round(o["length"]), width_m=round(o["width"]),
                         heading_deg=None if o["heading"] is None else round(o["heading"]), detected_in=o["det"]))
    feats = [{"type": "Feature", "geometry": {"type": "Point", "coordinates": [r["lon"], r["lat"]]}, "properties": r} for r in rows]
    P_.vessels.mkdir(parents=True, exist_ok=True)
    (P_.vessels / f"{pid}_detections.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": feats}))
    info = dict(pass_id=pid, orbit=code, n_detections=len(rows), n_tiles=len(jobs), workers=n_workers,
                elapsed_sec=round(time.time() - t0, 1), finished_rome=rome_now(), filters={k: int(v) for k, v in stats.items()})
    (P_.vessels / f"{pid}_detections.done.json").write_text(json.dumps(info, indent=1))
    return info


def static_filter(pid: str, dest: Path) -> dict:
    """Split detections into kept / removed; the kept file is the published vessels_v3b.geojson."""
    P_ = _paths().ensure(); cfg = study_area(); sf = cfg["ship_static_filter"]; ff = sf["filter"]
    fl = json.loads((DATA_DIR / cfg["paths"]["final_static_list_geojson"]).read_text())
    filt = StaticFilter(fl, cfg["crs"], ff["distance_m"], ff["classes"], sf["version"])
    det = json.loads((P_.vessels / f"{pid}_detections.geojson").read_text())
    kept, removed, report = filt.split(det, pid)
    write_outputs(P_.vessels / pid, kept, removed, report)
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "vessels_v3b.geojson").write_text(json.dumps(kept))
    return report
