#!/usr/bin/env python3
"""Step 3a vessel detection core (ring statistics, constants), reused by v3b.

Vendored from the 2026-11-25 handover detector; algorithm unchanged. The legacy
per-pass runner that used fixed box paths was removed (see vessels_run.py).

Original note: local, on already-downloaded S1 GRD sigma0 tiles.

No openEO calls. Reads linear sigma0 VV/VH GeoTIFFs (EPSG:32640, 20 m) and the
v2 land mask (+200 m buffer) rasterized on the same grids.
"""
from __future__ import annotations
import json, math, sys, time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np
import rasterio
from pyproj import Transformer
from scipy import ndimage as ndi
from scipy.special import gammainccinv
from scipy.stats import norm

PFA = 1e-6
PFA_CONFIRM = 1e-3
PIX = 20.0
GUARD_R = 12      # px -> 25x25 px = 500 m guard window
OUTER_R = 37      # px -> 75x75 px = 1.5 km outer window (ring 500 m -> 1.5 km)
MIN_RING_FRAC = 0.30
TRIM_Z = 3.0      # pass-1 bright pixels (> mu + 3 sigma) removed from background
TRIM_DILATE = 2
MIN_PIXELS = 2
SIZE_DB_BELOW_PEAK = 15.0
SMALL_LEN_M = 50.0
AMB_DMIN, AMB_DMAX, AMB_LAT = 4500.0, 6600.0, 250.0
AMB_DB = 15.0
SL_BRIGHT_DB = 15.0
SL_RADIUS = 1000.0
SL_ANGLE = 10.0
SL_DB = 12.0
DEDUPE_M = 100.0
CHUNK = 1500
PAD = OUTER_R + 4
HEADING = {"ASC": 348.0, "DES": 192.0}   # nominal S1 track heading at ~26 N
T_GAUSS = float(norm.isf(PFA))
T_CONF = float(norm.isf(PFA_CONFIRM))

to_wgs = Transformer.from_crs("EPSG:32640", "EPSG:4326", always_xy=True)


def box_sum(a, r):
    s = 2 * r + 1
    return ndi.uniform_filter(a, size=s, mode="constant", cval=0.0) * (s * s)


def ring_stats(x, valid):
    xv = np.where(valid, x, 0.0)
    v = valid.astype(np.float64)
    n = box_sum(v, OUTER_R) - box_sum(v, GUARD_R)
    s1 = box_sum(xv, OUTER_R) - box_sum(xv, GUARD_R)
    s2 = box_sum(xv * xv, OUTER_R) - box_sum(xv * xv, GUARD_R)
    ring_size = (2 * OUTER_R + 1) ** 2 - (2 * GUARD_R + 1) ** 2
    ok = n >= MIN_RING_FRAC * ring_size
    nn = np.maximum(n, 1.0)
    mu = s1 / nn
    var = np.maximum(s2 / nn - mu * mu, 1e-12)
    return mu, np.sqrt(var), ok


def cfar_channel(x, sea):
    """Two-pass (trimmed) ring CFAR. Returns gamma det, gauss det, z, ratio(peak/thr)."""
    mu, sd, ok = ring_stats(x, sea)
    bright = sea & ok & (x > mu + TRIM_Z * sd)
    bright = ndi.binary_dilation(bright, iterations=TRIM_DILATE)
    mu, sd, ok = ring_stats(x, sea & ~bright)
    z = np.where(ok & sea, (x - mu) / sd, 0.0)
    gauss = ok & sea & (z > T_GAUSS)
    # Gamma (method-of-moments ENL) threshold, evaluated only where z > 3
    gam = np.zeros_like(gauss)
    ratio = np.zeros(x.shape, dtype=np.float32)
    cand = ok & sea & (z > 3.0)
    if cand.any():
        L = np.clip((mu[cand] / sd[cand]) ** 2, 0.5, 100.0)
        thr = mu[cand] * gammainccinv(L, PFA) / L
        r = x[cand] / thr
        gam[cand] = r > 1.0
        ratio[cand] = r
    return gam, gauss, z.astype(np.float32), ratio


def process_tile(tif, mask_tif):
    with rasterio.open(tif) as ds:
        vv = ds.read(1).astype(np.float64)
        vh = ds.read(2).astype(np.float64)
        tr = ds.transform
    with rasterio.open(mask_tif) as ms:
        excl = ms.read(1)
    finite = np.isfinite(vv) & np.isfinite(vh) & (vv > 0)
    sea = finite & (excl == 0)
    H, W = vv.shape
    vv0 = np.where(finite, vv, 0.0)
    vh0 = np.where(finite, vh, 0.0)
    del vv, vh
    gvv = np.zeros((H, W), bool); gvh = np.zeros((H, W), bool)
    bvv = np.zeros((H, W), bool); bvh = np.zeros((H, W), bool)
    zvv = np.zeros((H, W), np.float32); zvh = np.zeros((H, W), np.float32)
    rvv = np.zeros((H, W), np.float32); rvh = np.zeros((H, W), np.float32)
    for r0 in range(0, H, CHUNK):
        r1 = min(H, r0 + CHUNK)
        a0, a1 = max(0, r0 - PAD), min(H, r1 + PAD)
        sl = slice(r0 - a0, r0 - a0 + (r1 - r0))
        for x, G, B, Z, R in ((vv0, gvv, bvv, zvv, rvv), (vh0, gvh, bvh, zvh, rvh)):
            g, b, z, rr = cfar_channel(x[a0:a1], sea[a0:a1])
            G[r0:r1], B[r0:r1], Z[r0:r1], R[r0:r1] = g[sl], b[sl], z[sl], rr[sl]
    det = gvv | gvh
    lab, n = ndi.label(det, structure=np.ones((3, 3), bool))
    bad = ~sea
    stats = Counter(raw_objects=int(n),
                    gauss_baseline_objects_vv=int(ndi.label(bvv, structure=np.ones((3, 3)))[1]),
                    gamma_objects_vv=int(ndi.label(gvv, structure=np.ones((3, 3)))[1]),
                    gamma_objects_vh=int(ndi.label(gvh, structure=np.ones((3, 3)))[1]))
    objs = []
    for i, s in enumerate(ndi.find_objects(lab), start=1):
        if s is None:
            continue
        ys, xs = s
        m = lab[s] == i
        npx = int(m.sum())
        if npx < MIN_PIXELS:
            stats["drop_min_pixels"] += 1
            continue
        y0, y1 = max(0, ys.start - 1), min(H, ys.stop + 1)
        x0, x1 = max(0, xs.start - 1), min(W, xs.stop + 1)
        touches_border = ys.start == 0 or xs.start == 0 or ys.stop == H or xs.stop == W
        mm = lab[y0:y1, x0:x1] == i
        ring = ndi.binary_dilation(mm) & ~mm
        if touches_border or (bad[y0:y1, x0:x1] & ring).any():
            stats["drop_touch_mask_buffer_or_edge"] += 1
            continue
        in_vv = bool(gvv[s][m].any()); in_vh = bool(gvh[s][m].any())
        zv = float(zvv[s][m].max()); zh = float(zvh[s][m].max())
        if not ((in_vv and zh >= T_CONF) or (in_vh and zv >= T_CONF)):
            stats["drop_no_crosspol_confirmation"] += 1
            continue
        pv = vv0[s][m]; ph = vh0[s][m]
        peak = float(pv.max())
        rr_, cc_ = np.nonzero(m)
        keep = pv >= peak / (10 ** (SIZE_DB_BELOW_PEAK / 10))
        rr_k, cc_k, w = rr_[keep] + ys.start, cc_[keep] + xs.start, pv[keep]
        E = tr.c + (cc_k + 0.5) * tr.a
        N = tr.f + (rr_k + 0.5) * tr.e
        ec, nc = float(np.average(E, weights=w)), float(np.average(N, weights=w))
        if len(E) >= 2:
            C = np.cov(np.vstack([E - ec, N - nc]))
            vals, vecs = np.linalg.eigh(C)
            major = vecs[:, 1]
            pa = (E - ec) * major[0] + (N - nc) * major[1]
            pb = (E - ec) * (-major[1]) + (N - nc) * major[0]
            length = float(pa.max() - pa.min() + PIX)
            width = float(pb.max() - pb.min() + PIX)
            heading = math.degrees(math.atan2(major[0], major[1])) % 180.0
        else:
            length = width = PIX
            heading = None
        lon, lat = to_wgs.transform(ec, nc)
        objs.append(dict(E=ec, N=nc, lon=lon, lat=lat, npx=npx, length=length, width=width,
                         heading=heading, peak_vv=peak, peak_vh=float(ph.max()),
                         z_vv=zv, z_vh=zh,
                         ratio_db=float(10 * np.log10(max(rvv[s][m].max(), rvh[s][m].max(), 1e-6))),
                         det=("VV+VH" if in_vv and in_vh else ("VV" if in_vv else "VH"))))
    return objs, stats


def axis_angle(dx, dy):
    return math.degrees(math.atan2(dx, dy)) % 180.0


def ang_diff(a, b):
    d = abs(a - b) % 180.0
    return min(d, 180.0 - d)


def scene_filters(objs, direction, stats):
    # tile-overlap duplicates
    objs.sort(key=lambda o: -o["peak_vv"])
    kept = []
    from scipy.spatial import cKDTree
    if objs:
        tree = cKDTree(np.array([[o["E"], o["N"]] for o in objs]))
        removed = set()
        for i, o in enumerate(objs):
            if i in removed:
                continue
            for j in tree.query_ball_point([o["E"], o["N"]], DEDUPE_M):
                if j > i:
                    removed.add(j)
            kept.append(o)
        stats["drop_tile_overlap_duplicate"] += len(objs) - len(kept)
    objs = kept
    if not objs:
        return objs
    az = HEADING[direction] % 180.0
    rg = (az + 90.0) % 180.0
    XY = np.array([[o["E"], o["N"]] for o in objs])
    tree = cKDTree(XY)
    pdb = np.array([10 * math.log10(o["peak_vv"]) for o in objs])
    drop = {}
    for i, o in enumerate(objs):
        for j in tree.query_ball_point(XY[i], AMB_DMAX + AMB_LAT):
            if j == i or pdb[j] < pdb[i] + AMB_DB:
                continue
            dx, dy = XY[i] - XY[j]
            ua = (math.sin(math.radians(az)), math.cos(math.radians(az)))
            along = dx * ua[0] + dy * ua[1]
            lateral = abs(-dx * ua[1] + dy * ua[0])
            if AMB_DMIN <= abs(along) <= AMB_DMAX and lateral <= AMB_LAT:
                drop[i] = "drop_azimuth_ambiguity"; break
        if i in drop:
            continue
        for j in tree.query_ball_point(XY[i], SL_RADIUS):
            if j == i or pdb[j] < SL_BRIGHT_DB or pdb[j] < pdb[i] + SL_DB:
                continue
            dx, dy = XY[i] - XY[j]
            a = axis_angle(dx, dy)
            if ang_diff(a, az) <= SL_ANGLE or ang_diff(a, rg) <= SL_ANGLE:
                drop[i] = "drop_sidelobe_cross"; break
    for k in drop.values():
        stats[k] += 1
    return [o for i, o in enumerate(objs) if i not in drop]
