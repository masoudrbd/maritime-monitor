"""Gate-C slick candidates for one pass: v2 segmentation, ERA5 hybrid gate, GeoJSON export.

Detector v2 (Solberg et al. 2007 / Brekke & Solberg 2005 style multiscale adaptive threshold, see slick_core)
is segmented once with the all-sea + NESZ gate; gate C then decides which regions are assessable
(era5_gates_run.py). Official C rule (export_gate_c.py): area >= 1 km2, contrast >= 4 dB,
NESZ margin >= 0 dB, assessable fraction (gate C) >= 0.5.

Wording: "possible slick (low-backscatter feature); not confirmed oil".
"""
from __future__ import annotations

import json
import time
from pathlib import Path

import numpy as np
from affine import Affine
from pyproj import Transformer
from rasterio.features import shapes
from shapely.geometry import mapping, shape
from shapely.ops import transform as stransform
from shapely.ops import unary_union

from . import slick_core as C
from . import wind_era5 as WE
from .settings import parse_utc, paths as _paths, pipeline_cfg, v2_params

TO_WGS = Transformer.from_crs(32640, 4326, always_xy=True).transform
SIMPLIFY_DEG = 0.0002
COORD_NDIGITS = 5
GATES = ["A", "B", "B_now", "C", "C3"]
WIND_KEEP = ["era5_u", "era5_v", "era5_speed", "era5_dir", "era5_mean3h", "era5_mean6h", "era5_mean12h", "era5_min3h",
             "era5_min6h", "era5_min12h", "ocn_speed", "proxy45", "cmod_era5dir", "inc", "nesz", "margin"]


def detector_params() -> dict:
    P = v2_params()
    P["k_seed_db"] = pipeline_cfg()["slicks"]["k_seed_db"]      # wind_grids.py: P["k_seed_db"] = 3
    P["sweep_min_area_km2"] = 1.0                                # era5_gates_run.py
    return P


def is_c_candidate(row: dict, rule: dict | None = None) -> bool:
    r = rule or pipeline_cfg()["slicks"]
    af = (row.get("assess_frac_g") or {}).get("C")
    return (row.get("area_km2", 0) >= r["min_area_km2"] and np.isfinite(row.get("contrast_db", np.nan))
            and row["contrast_db"] >= r["min_contrast_db"] and row.get("nesz_margin_db", -1) >= r["min_nesz_margin_db"]
            and af is not None and af >= r["min_assessable_frac"])


def run_gates(pid: str, t_mid_utc: str, era5: dict | None) -> dict:
    """Segment once, apply the gates, write <work>/slicks/<pid>_gates_result.json, labels and wind400.npz."""
    P_ = _paths().ensure()
    t0 = time.time()
    P = detector_params()
    I40, valid40, aux = C.load_pass(pid, P)
    shp = I40.shape; T40 = aux["T40"]; fa = P["aux_px_m"] // P["base_px_m"]
    tm = parse_utc(t_mid_utc)
    o, src, hd = WE.wind_layers(pid, tm, aux, P, era5)
    valid = aux["valid400"]; nesz_ok = aux["margin400"] >= P["nesz_margin_db"]
    G = WE.make_gates(o, valid, nesz_ok)
    assert np.array_equal(G["A"], aux["assess400"]), "gate A != v2 proxy gate"
    aux_all = dict(aux); aux_all["assess400"] = valid & nesz_ok
    lab, rows, st = C.segment(I40, valid40, aux_all, P)
    npx = np.bincount(lab.ravel(), minlength=len(rows) + 1)
    gate40 = {k: C.up(g.astype(np.uint8), fa, shp) for k, g in G.items()}
    for k, g40 in gate40.items():
        af = np.bincount(lab.ravel(), weights=g40.ravel(), minlength=len(rows) + 1) / np.maximum(npx, 1)
        for r in rows:
            r.setdefault("assess_frac_g", {})[k] = float(af[r["rid"]])
    sea40 = valid40.sum()
    pct = {k: float(100 * (g40.astype(bool) & valid40).sum() / max(sea40, 1)) for k, g40 in gate40.items()}
    med = lambda x: float(np.nanmedian(np.where(valid, x, np.nan))) if np.isfinite(np.where(valid, x, np.nan)).any() else None
    resc = G["C"] & ~G["A"]
    res = dict(pass_id=pid, t_mid_utc=t_mid_utc.rstrip("Z"), model_src=src, era5_history=bool(src == "ERA5"), params=P, gates=GATES,
               assess_pct=pct, rescued_pct_of_sea=float(100 * (resc & valid).sum() / max(valid.sum(), 1)),
               sea_km2=float(sea40 * (P["base_px_m"] / 1000) ** 2), heading_deg=hd,
               wind_med=dict(era5=med(o["era5_speed"]), proxy45=med(o["proxy45"]), cmod_era5dir=med(o["cmod_era5dir"]),
                             era5_mean6h=med(o["era5_mean6h"]), era5_min6h=med(o["era5_min6h"])),
               rows=rows, stats=st, t_total_s=round(time.time() - t0, 1))
    out = P_.slicks; out.mkdir(parents=True, exist_ok=True)
    (out / f"{pid}_gates_result.json").write_text(json.dumps(res))
    np.savez_compressed(out / f"{pid}_labels.npz", lab=lab, T40=np.array(T40)[:6])
    np.savez_compressed(P_.wind / f"{pid}_wind400.npz", T400=np.array(aux["T400"])[:6], t_mid_utc=res["t_mid_utc"], model_src=src,
                        heading_deg=hd, valid400=valid, **{k: o[k] for k in WIND_KEEP}, **{f"gate_{k}": G[k] for k in G})
    del I40, valid40, aux, aux_all, lab, o, gate40
    return res


# ------------------------------------------------------------------ export (from export_gate_c.py)
def affine6(arr) -> Affine:
    a = np.asarray(arr).astype(float).ravel()[:6]
    return Affine(*[float(x) for x in a])


def round_geom(g, nd=COORD_NDIGITS):
    def _r(x, y, z=None):
        return (round(x, nd), round(y, nd)) if z is None else (round(x, nd), round(y, nd), z)
    return stransform(_r, g)


def sample_wind(wind, x_utm: float, y_utm: float) -> dict:
    T = affine6(wind["T400"])
    col = int(np.floor((x_utm - T.c) / T.a)); row = int(np.floor((y_utm - T.f) / T.e))
    h, w = wind["era5_speed"].shape
    src = str(np.asarray(wind["model_src"]).item() if np.ndim(wind["model_src"]) == 0 else wind["model_src"])
    out = {"wind_source": src, "wind_ms": None, "wind_from_deg": None, "wind_flag": None}
    if src.startswith("radar_only"):
        out["wind_flag"] = "ERA5_not_yet_available"
        return out
    if not (0 <= row < h and 0 <= col < w):
        return out
    sp = wind["era5_speed"][row, col]; dg = wind["era5_dir"][row, col]
    out["wind_ms"] = float(sp) if np.isfinite(sp) else None
    out["wind_from_deg"] = float(dg) if np.isfinite(dg) else None
    out["wind_source"] = "ERA5"
    return out


def polygonize_labels(lab: np.ndarray, transform: Affine, ids) -> dict:
    ids = [int(i) for i in ids]
    if not ids:
        return {}
    m = np.isin(lab, np.array(ids, dtype=lab.dtype))
    lab_k = np.where(m, lab, 0).astype(np.int32)
    geoms: dict = {}
    for g, v in shapes(lab_k, mask=m, transform=transform):
        geoms.setdefault(int(v), []).append(shape(g))
    return {k: unary_union(vs) for k, vs in geoms.items()}


def feature_of(poly_utm, props: dict) -> dict | None:
    if poly_utm is None or poly_utm.is_empty:
        return None
    gw = round_geom(stransform(TO_WGS, poly_utm).simplify(SIMPLIFY_DEG, preserve_topology=True))
    if gw.is_empty:
        return None
    c = gw.centroid
    props = dict(props); props["lon"] = round(c.x, COORD_NDIGITS); props["lat"] = round(c.y, COORD_NDIGITS)
    return {"type": "Feature", "geometry": mapping(gw), "properties": props}


def export_gate_c(pid: str, dest: Path) -> dict:
    P_ = _paths().ensure()
    res = json.loads((P_.slicks / f"{pid}_gates_result.json").read_text())
    z = np.load(P_.slicks / f"{pid}_labels.npz"); lab, T40 = z["lab"], affine6(z["T40"])
    keep = [r for r in res["rows"] if is_c_candidate(r)]
    geoms = polygonize_labels(lab, T40, [r["rid"] for r in keep])
    wind = np.load(P_.wind / f"{pid}_wind400.npz")
    tmid = res.get("t_mid_utc") or ""
    model_src = res.get("model_src") or "ERA5"
    feats = []
    for r in keep:
        poly = geoms.get(int(r["rid"]))
        if poly is None or poly.is_empty:
            continue
        cu = poly.centroid
        props = {"type": "slick", "feature_type": "slick_candidate_v2", "pass_id": pid,
                 "detection_id": f"{pid}_v2C_{int(r['rid']):05d}", "rid": int(r["rid"]),
                 "area_km2": round(float(r["area_km2"]), 3),
                 "contrast_db": round(float(r["contrast_db"]), 2) if r.get("contrast_db") is not None else None,
                 "acq_utc": (tmid + "Z") if tmid and not str(tmid).endswith("Z") else tmid,
                 "data_status": "gate_c", **sample_wind(wind, cu.x, cu.y)}
        f = feature_of(poly, props)
        if f:
            feats.append(f)
    meta = {"pass_id": pid, "gate": "C", "detector": "v2 low-backscatter slick detection, hybrid wind gate C", "data_status": "gate_c",
            "n_features": len(feats), "model_src": model_src,
            "wording": "possible slick (low-backscatter feature); not confirmed oil"}
    if model_src.startswith("radar_only"):
        meta["wind_note"] = "ERA5 not yet released: gate C reduces to the radar-only gate A; re-processed when ERA5 arrives."
    fc = {"type": "FeatureCollection", "features": feats, "properties": meta}
    dest.mkdir(parents=True, exist_ok=True)
    (dest / "slicks_gate_c.geojson").write_text(json.dumps(fc, ensure_ascii=False))
    return {"pass_id": pid, "n": len(feats), "model_src": model_src}


def low_model_wind(props: dict) -> bool | None:
    """Viewer flag: ERA5 pass-time < 3 m/s OR 6 h mean < 3 m/s, AND radar background (CMOD5.n) 3-12 m/s."""
    w, m6, rad = props.get("wind_ms"), props.get("wind_mean6h_ms"), props.get("radar_wind_ms")
    if w is None or rad is None:
        return None
    low = (w < 3.0) or (m6 is not None and m6 < 3.0)
    return bool(low and 3.0 <= rad <= 12.0)


