#!/usr/bin/env python3
"""Rebuild Sentinel-1 VV web overlays from the FULL downloaded raster
footprint (not the old 54.2–58.5E / 25.0–27.6N processing bbox), with
land + 200 m buffer cut out of the alpha.

Also rebuilds compact ERA5 wind grids over the same footprint and a
simplified footprint outline GeoJSON.

Vendored from slicks/simple_pipeline/export_radar_full_footprint.py (method unchanged);
the Mac default paths and the batch main() were removed. Called per pass by run.py.
No openEO, no downloads.
"""
from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

import numpy as np
import rasterio
from affine import Affine
from PIL import Image
from pyproj import Transformer
from rasterio.enums import Resampling
from rasterio.features import rasterize, shapes
from rasterio.windows import from_bounds
from rasterio.warp import reproject
from shapely.geometry import mapping, shape, box
from shapely.ops import transform as shp_transform, unary_union

MAX_PX = 2560
WIND_CELL_DEG = 0.05
TO_3857 = Transformer.from_crs(4326, 3857, always_xy=True)
TO_WGS = Transformer.from_crs(32640, 4326, always_xy=True)
TO_WGS_3857 = Transformer.from_crs(3857, 4326, always_xy=True)


def load_ids(pass_times: Path) -> list[str]:
    t = json.loads(pass_times.read_text())
    if isinstance(t, dict) and "passes" in t:
        t = t["passes"]
    return [p["pass_id"] if isinstance(p, dict) else p for p in t]


def valid_wgs_and_utm(tif: Path, factor_target=800):
    """Return (valid_wgs west,south,east,north), utm bounds of valid pixels, src crs."""
    with rasterio.open(tif) as ds:
        w, h = ds.width, ds.height
        factor = max(1, int(max(w, h) / factor_target))
        arr = ds.read(
            1,
            out_shape=(max(1, h // factor), max(1, w // factor)),
            resampling=Resampling.nearest,
        )
        nodata = ds.nodata
        if nodata is not None:
            m = np.isfinite(arr) & (arr != nodata) & (arr > 0)
        else:
            m = np.isfinite(arr) & (arr > 0)
        rows, cols = np.where(m)
        if len(rows) == 0:
            raise RuntimeError(f"no valid sea pixels in {tif.name}")
        sy, sx = h / arr.shape[0], w / arr.shape[1]
        tr = ds.transform

        def rc_xy(c, r):
            return tr * (c * sx, r * sy)

        # pad 2 coarse pixels
        c0, c1 = max(0, cols.min() - 2), min(arr.shape[1], cols.max() + 2)
        r0, r1 = max(0, rows.min() - 2), min(arr.shape[0], rows.max() + 2)
        corners = [rc_xy(c, r) for c, r in ((c0, r0), (c1, r0), (c0, r1), (c1, r1))]
        minx = min(x for x, y in corners)
        maxx = max(x for x, y in corners)
        miny = min(y for x, y in corners)
        maxy = max(y for x, y in corners)
        lls = [TO_WGS.transform(x, y) for x, y in corners]
        west, east = min(x for x, y in lls), max(x for x, y in lls)
        south, north = min(y for x, y in lls), max(y for x, y in lls)
        return (west, south, east, north), (minx, miny, maxx, maxy), ds.crs, float(m.mean())


def dest_3857(west, south, east, north, max_px=MAX_PX):
    x0, y0 = TO_3857.transform(west, south)
    x1, y1 = TO_3857.transform(east, north)
    width_m, height_m = x1 - x0, y1 - y0
    if width_m >= height_m:
        w = max_px
        h = max(1, int(round(max_px * height_m / width_m)))
    else:
        h = max_px
        w = max(1, int(round(max_px * width_m / height_m)))
    tr = Affine(width_m / w, 0, x0, 0, -height_m / h, y1)
    return tr, w, h, (x0, y0, x1, y1)


def load_mask_geoms(core_p: Path, buf_p: Path):
    """Load mask polygons without geopandas (Mac venv has pyogrio but no geopandas)."""
    geoms = []
    for p in (core_p, buf_p):
        if not p.exists():
            raise SystemExit(f"mask missing: {p}")
        fc = json.loads(p.read_text())
        for feat in fc.get("features") or []:
            g = shape(feat["geometry"])
            if g is None or g.is_empty:
                continue
            geoms.append(shp_transform(lambda x, y, z=None: TO_3857.transform(x, y), g))
    return geoms


def outline_from_alpha(alpha, tr, min_area=100):
    """Simplified WGS84 MultiPolygon of opaque radar pixels."""
    mask = (alpha > 0).astype(np.uint8)
    polys = []
    for geom, val in shapes(mask, mask=mask, transform=tr):
        if val != 1:
            continue
        g = shape(geom)
        if g.area < min_area:
            continue
        polys.append(g)
    if not polys:
        return None
    u = unary_union(polys)
    # simplify in mercator metres (~400 m)
    u = u.simplify(400, preserve_topology=True)
    u_wgs = shp_transform(lambda x, y, z=None: TO_WGS_3857.transform(x, y), u)
    u_wgs = u_wgs.simplify(0.002, preserve_topology=True)
    return u_wgs


def build_radar(pid, tif, dest, mask_geoms):
    dest.mkdir(parents=True, exist_ok=True)
    valid_wgs, utm_b, src_crs, vfrac = valid_wgs_and_utm(tif)
    west, south, east, north = valid_wgs
    dst_tr, dw, dh, b3857 = dest_3857(west, south, east, north)
    minx, miny, maxx, maxy = utm_b
    with rasterio.open(tif) as ds:
        win = from_bounds(minx, miny, maxx, maxy, transform=ds.transform)
        win = win.round_offsets().round_lengths()
        src_res = abs(ds.transform.a)
        factor = max(1, int(round(80.0 / src_res)))
        oh = max(1, int(win.height) // factor)
        ow = max(1, int(win.width) // factor)
        vv = ds.read(
            1, window=win, out_shape=(oh, ow),
            resampling=Resampling.average, boundless=True, fill_value=np.nan,
        )
        src_tr = rasterio.windows.transform(win, ds.transform)
        src_tr = Affine(
            src_tr.a * (win.width / ow), src_tr.b, src_tr.c,
            src_tr.d, src_tr.e * (win.height / oh), src_tr.f,
        )
        src_crs = ds.crs
    vv = np.where(np.isfinite(vv) & (vv > 0), vv, np.nan).astype(np.float32)
    dst = np.full((dh, dw), np.nan, np.float32)
    reproject(
        source=vv, destination=dst,
        src_transform=src_tr, src_crs=src_crs,
        dst_transform=dst_tr, dst_crs="EPSG:3857",
        resampling=Resampling.average, src_nodata=np.nan, dst_nodata=np.nan,
    )
    del vv
    sea = np.isfinite(dst) & (dst > 0)
    if not sea.any():
        raise RuntimeError(f"{pid}: no sea pixels in overlay window")
    # land + 200 m buffer out of alpha
    if mask_geoms:
        extent = box(b3857[0], b3857[1], b3857[2], b3857[3])
        clipped = []
        for g in mask_geoms:
            g2 = g.intersection(extent)
            if not g2.is_empty:
                clipped.append(g2)
        if clipped:
            excl = rasterize(
                ((g, 1) for g in clipped),
                out_shape=(dh, dw), transform=dst_tr, fill=0, dtype="uint8",
            )
            sea = sea & (excl == 0)
    db = np.full(dst.shape, np.nan, np.float32)
    db[sea] = (10.0 * np.log10(np.maximum(dst[sea], 1e-12))).astype(np.float32)
    p2, p99_8 = (float(x) for x in np.nanpercentile(db[sea], [2, 99.8]))
    lo, hi = p2, max(p99_8, p2 + 1.0)
    gray = np.zeros(dst.shape, np.uint8)
    alpha = np.zeros(dst.shape, np.uint8)
    t = np.clip((db[sea] - lo) / (hi - lo), 0, 1)
    gray[sea] = np.round(255 * t).astype(np.uint8)
    alpha[sea] = 255
    rgba = np.dstack([gray, gray, gray, alpha])
    webp = dest / "radar_overlay_3857.webp"
    Image.fromarray(rgba, "RGBA").save(webp, format="WEBP", quality=82, method=4)
    outline = outline_from_alpha(alpha, dst_tr)
    if outline is not None and not outline.is_empty:
        fc = {
            "type": "FeatureCollection",
            "name": "radar_footprint",
            "features": [{
                "type": "Feature",
                "properties": {"pass_id": pid, "kind": "radar_footprint"},
                "geometry": mapping(outline),
            }],
        }
        (dest / "radar_footprint.geojson").write_text(json.dumps(fc))
    meta = {
        "pass_id": pid,
        "crs": "EPSG:3857",
        "encoding": "pre_stretched_rgba",
        "width": dw,
        "height": dh,
        "bounds": {"west": round(west, 5), "south": round(south, 5),
                   "east": round(east, 5), "north": round(north, 5), "crs": "EPSG:4326"},
        "bounds_3857": [b3857[0], b3857[1], b3857[2], b3857[3]],
        "source": str(tif.name) + " VV",
        "source_crs": str(src_crs),
        "stretch": {"sea_p2": round(p2, 3), "sea_p99_8": round(p99_8, 3),
                    "db_min": round(p2, 3), "db_max": round(hi, 3)},
        "file": f"{pid}/radar_overlay_3857.webp",
        "footprint_file": f"{pid}/radar_footprint.geojson",
        "bytes": webp.stat().st_size,
        "credit": "Contains modified Copernicus Sentinel data",
        "sea_fraction": round(float((alpha > 0).mean()), 4),
        "valid_frac_source": round(vfrac, 4),
        "clip": "full_downloaded_footprint",
        "land_mask": "exclusion_core union exclusion_buffer200",
    }
    (dest / "radar_overlay_3857.json").write_text(json.dumps(meta, indent=2))
    return meta


def _cell(arr, row, col):
    if arr is None:
        return None
    v = arr[row, col]
    if not np.isfinite(v):
        return None
    return round(float(v), 3)


def build_wind(pid, npz_path, dest, bounds_wgs):
    dest.mkdir(parents=True, exist_ok=True)
    west, south, east, north = bounds_wgs
    nx = max(24, int(round((east - west) / WIND_CELL_DEG)))
    ny = max(16, int(round((north - south) / WIND_CELL_DEG)))
    z = np.load(npz_path)
    T = np.asarray(z["T400"]).astype(float).ravel()[:6]
    a, c, e, f = float(T[0]), float(T[2]), float(T[4]), float(T[5])
    model_src = str(np.asarray(z["model_src"]).item() if np.ndim(z["model_src"]) == 0 else z["model_src"])
    t_mid = str(np.asarray(z["t_mid_utc"]).item() if "t_mid_utc" in z.files else "")
    use_ocn = "ECMWF" in model_src.upper()
    radar_only = model_src.startswith("radar_only")
    if radar_only:
        # ERA5 not released yet for this pass: no model wind; keep the radar (CMOD5.n) speed only.
        u = v = speed = np.full(z["proxy45"].shape, np.nan, np.float32)
        mean6h = None
        flag = "ERA5_not_yet_available"
    elif use_ocn:
        u = z["ocn_u"] if "ocn_u" in z.files else z["era5_u"]
        v = z["ocn_v"] if "ocn_v" in z.files else z["era5_v"]
        speed = z["ocn_ecmwf_speed"] if "ocn_ecmwf_speed" in z.files else z["era5_speed"]
        mean6h = None
        flag = "ECMWF_in_OCN_no_history"
    else:
        u, v, speed = z["era5_u"], z["era5_v"], z["era5_speed"]
        mean6h = z["era5_mean6h"] if "era5_mean6h" in z.files else None
        flag = None
    radar = z["cmod_era5dir"] if "cmod_era5dir" in z.files else None
    if radar_only and "proxy45" in z.files:
        radar = z["proxy45"]
    H, W = speed.shape
    TO_UTM = Transformer.from_crs(4326, 32640, always_xy=True)
    uu = [[None] * nx for _ in range(ny)]
    vv = [[None] * nx for _ in range(ny)]
    sp = [[None] * nx for _ in range(ny)]
    m6 = [[None] * nx for _ in range(ny)]
    rd = [[None] * nx for _ in range(ny)]
    n_ok = 0
    for row in range(ny):
        lat = north - (row + 0.5) * (north - south) / ny
        for col in range(nx):
            lon = west + (col + 0.5) * (east - west) / nx
            x, y = TO_UTM.transform(lon, lat)
            ic = int(np.floor((x - c) / a))
            ir = int(np.floor((y - f) / e))
            if not (0 <= ir < H and 0 <= ic < W):
                continue
            su, sv, ss = _cell(u, ir, ic), _cell(v, ir, ic), _cell(speed, ir, ic)
            uu[row][col], vv[row][col], sp[row][col] = su, sv, ss
            if mean6h is not None:
                m6[row][col] = _cell(mean6h, ir, ic)
            if radar is not None:
                rd[row][col] = _cell(radar, ir, ic)
            if ss is not None or (radar_only and rd[row][col] is not None):
                n_ok += 1
    out = {
        "pass_id": pid,
        "t_mid_utc": t_mid,
        "model_src": model_src,
        "wind_flag": flag,
        "units": "m/s",
        "convention": "u eastward, v northward. Meteorological from-direction is atan2(-u,-v) deg clockwise from north.",
        "grid": {
            "crs": "EPSG:4326",
            "west": west, "south": south, "east": east, "north": north,
            "nx": nx, "ny": ny,
            "u": uu, "v": vv, "speed": sp,
            "mean6h": m6 if mean6h is not None else None,
            "radar_speed": rd,
        },
        "n_valid": n_ok,
        "credit": "ERA5: Copernicus Climate Change Service. Contains modified Copernicus Sentinel data.",
    }
    if radar_only:
        out["note"] = "ERA5 is not yet released for this pass (about 5 days latency). Only the radar-derived wind speed is shown; the pass is re-processed when ERA5 arrives."
    (dest / "wind_era5.json").write_text(json.dumps(out, separators=(",", ":")))
    return {"pass_id": pid, "n_valid": n_ok, "model_src": model_src, "wind_flag": flag,
            "bytes": (dest / "wind_era5.json").stat().st_size, "nx": nx, "ny": ny}
