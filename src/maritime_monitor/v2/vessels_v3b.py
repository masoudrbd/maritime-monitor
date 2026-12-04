#!/usr/bin/env python3
"""Step 3b vessel detection (v3b) - local, no openEO. Fixes found in the Step 3a diagnosis.
 A  VH NaN = below noise floor (filled with a floor value), validity/touch tests use VV only
 B  filters: min 3 px, peak VV >= -10 dB, margin >= 6 dB, VV+VH detection required if peak < 0 dB
 C  size by region growing from the peak pixel (threshold max(bg + 6 dB, peak - 9 dB)); length > 400 m flagged
 D  azimuth-ambiguity / side-lobe / wake filters run against ALL raw CFAR objects (also those removed by other filters)
 E  duplicate rule only across tile seams (same-tile fragments merge through region growing instead)"""
from __future__ import annotations
import json, math, sys, time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo
import numpy as np, rasterio
from scipy import ndimage as ndi
from scipy.spatial import cKDTree
from scipy.special import gammainccinv
from . import vessels_v3a as D          # reuse ring_stats, constants, projections

PFA = D.PFA; PIX = 20.0
MIN_PIXELS = 3; MIN_PEAK_DB = -10.0; MIN_MARGIN_DB = 6.0; BOTH_POL_BELOW_DB = 0.0
GROW_BG_DB = 6.0; GROW_BELOW_PEAK_DB = 9.0; GROW_HALF_PX = 32
LONG_FLAG_M = 400.0; SMALL_LEN_M = 50.0
AMB_WIN = {"ASC": (4500.0, 5200.0), "DES": (5400.0, 6200.0)}; AMB_LAT = 250.0; AMB_DB = 15.0
SL_BRIGHT_DB = 15.0; SL_RADIUS = 1000.0; SL_ANGLE = 10.0; SL_DB = 12.0
WAKE_R = 600.0; WAKE_PARENT_DB = 10.0; WAKE_DIFF_DB = 20.0; WAKE_CHILD_MAX_DB = 0.0; WAKE_ASPECT = 2.0; WAKE_ALIGN = 35.0
SEAM_DEDUPE_M = 100.0
HEADING = D.HEADING

def db(x): return float(10 * np.log10(max(x, 1e-12)))

def cfar2(x, sea):
    mu, sd, ok = D.ring_stats(x, sea)
    bright = ndi.binary_dilation(sea & ok & (x > mu + D.TRIM_Z * sd), iterations=D.TRIM_DILATE)
    mu, sd, ok = D.ring_stats(x, sea & ~bright)
    z = np.where(ok & sea, (x - mu) / sd, 0.0)
    gam = np.zeros(x.shape, bool); ratio = np.zeros(x.shape, np.float32)
    cand = ok & sea & (z > 3.0)
    if cand.any():
        L = np.clip((mu[cand] / sd[cand]) ** 2, 0.5, 100.0)
        thr = mu[cand] * gammainccinv(L, PFA) / L
        r = x[cand] / thr; gam[cand] = r > 1; ratio[cand] = r
    return gam, z.astype(np.float32), ratio, mu.astype(np.float32), sd.astype(np.float32)

def process_tile(tif, mask_tif, tname, stats):
    with rasterio.open(tif) as ds:
        vv = ds.read(1).astype(np.float64); vh = ds.read(2).astype(np.float64); tr = ds.transform
    with rasterio.open(mask_tif) as ms: excl = ms.read(1)
    vhfin = np.isfinite(vh)
    floor = 0.5 * float(np.percentile(vh[vhfin][::97], 0.5)); vh = np.where(vhfin, vh, floor)   # FIX A
    finite = np.isfinite(vv) & (vv > 0)                                                        # VV validity only
    sea = finite & (excl == 0); H, W = vv.shape
    vv0 = np.where(finite, vv, 0.0); del vv
    A = {k: np.zeros((H, W), t) for k, t in [('gvv', bool), ('gvh', bool), ('zvh', np.float32), ('zvv', np.float32), ('rvv', np.float32), ('rvh', np.float32), ('muvv', np.float32)]}
    for r0 in range(0, H, D.CHUNK):
        r1 = min(H, r0 + D.CHUNK); a0, a1 = max(0, r0 - D.PAD), min(H, r1 + D.PAD); sl = slice(r0 - a0, r0 - a0 + (r1 - r0))
        g, z, r, mu, sd = cfar2(vv0[a0:a1], sea[a0:a1])
        A['gvv'][r0:r1] = g[sl]; A['zvv'][r0:r1] = z[sl]; A['rvv'][r0:r1] = r[sl]; A['muvv'][r0:r1] = mu[sl]
        g, z, r, mu, sd = cfar2(vh[a0:a1], sea[a0:a1])
        A['gvh'][r0:r1] = g[sl]; A['zvh'][r0:r1] = z[sl]; A['rvh'][r0:r1] = r[sl]
    vh_peakmap = vh
    det = A['gvv'] | A['gvh']
    lab, n = ndi.label(det, structure=np.ones((3, 3), bool))
    stats['raw_objects'] += int(n)
    raw, cands = [], []
    for i, s in enumerate(ndi.find_objects(lab), start=1):
        if s is None: continue
        ys, xs = s; m = lab[s] == i; npx = int(m.sum())
        rr, cc = np.nonzero(m); rr = rr + ys.start; cc = cc + xs.start
        pv = vv0[ys, xs][m]; k = int(np.argmax(pv)); pr, pc = int(rr[k]), int(cc[k])
        E, N = tr * (pc + 0.5, pr + 0.5); lon, lat = D.to_wgs.transform(E, N)
        peak_db = db(pv[k])
        raw.append(dict(E=float(E), N=float(N), lon=float(lon), lat=float(lat), peak_db=peak_db, npx=npx, tile=tname))   # parents for ghost/wake tests
        reason = None
        if npx < MIN_PIXELS: reason = 'too_few_pixels'
        else:
            y0, y1 = max(0, ys.start - 1), min(H, ys.stop + 1); x0, x1 = max(0, xs.start - 1), min(W, xs.stop + 1)
            mm = lab[y0:y1, x0:x1] == i; ring = ndi.binary_dilation(mm) & ~mm
            border = ys.start == 0 or xs.start == 0 or ys.stop == H or xs.stop == W
            if border or ((~sea[y0:y1, x0:x1]) & ring).any(): reason = 'touch_mask_buffer_vv_nodata_or_edge'
        in_vv = bool(A['gvv'][ys, xs][m].any()); in_vh = bool(A['gvh'][ys, xs][m].any())
        margin = float(10 * np.log10(max(A['rvv'][ys, xs][m].max(), A['rvh'][ys, xs][m].max(), 1e-6)))
        if reason is None and peak_db < MIN_PEAK_DB: reason = 'peak_below_minus10dB'
        if reason is None and margin < MIN_MARGIN_DB: reason = 'margin_below_6dB'
        if reason is None and peak_db < BOTH_POL_BELOW_DB and not (in_vv and in_vh): reason = 'faint_not_in_both_pols'
        raw[-1]['reason'] = reason
        if reason is None:
            cands.append(dict(pr=pr, pc=pc, peak_db=peak_db, peak_lin=float(pv[k]), npx=npx, margin=margin, in_vv=in_vv, in_vh=in_vh,
                              z_vv=float(A['zvv'][ys, xs][m].max()), z_vh=float(A['zvh'][ys, xs][m].max()),
                              peak_vh_db=db(float(vh_peakmap[ys, xs][m].max())), bg_db=db(float(A['muvv'][pr, pc])), mu=float(A['muvv'][pr, pc]),
                              ridx=len(raw) - 1))
        else: stats['drop_' + reason] += 1
    # region growing, brightest first; fragments of one grown region are merged
    cands.sort(key=lambda c: -c['peak_lin']); claimed = np.zeros((H, W), bool); objs = []
    Rr = GROW_HALF_PX
    for c in cands:
        pr, pc = c['pr'], c['pc']
        if claimed[pr, pc]: stats['drop_merged_fragment_same_region'] += 1; raw[c['ridx']]['reason'] = 'merged_fragment'; continue
        thr = max(c['mu'] * 10 ** (GROW_BG_DB / 10), c['peak_lin'] * 10 ** (-GROW_BELOW_PEAK_DB / 10))
        r0, r1, c0, c1 = max(0, pr - Rr), min(H, pr + Rr + 1), max(0, pc - Rr), min(W, pc + Rr + 1)
        win = (vv0[r0:r1, c0:c1] >= thr) & sea[r0:r1, c0:c1]
        l2, _ = ndi.label(win, structure=np.ones((3, 3), bool)); reg = l2 == l2[pr - r0, pc - c0]
        claimed[r0:r1, c0:c1] |= ndi.binary_dilation(reg)
        rr, cc = np.nonzero(reg); rr = rr + r0; cc = cc + c0; w = vv0[rr, cc]
        Ek, Nk = tr * (cc + 0.5, rr + 0.5); ec, nc = float(np.average(Ek, weights=w)), float(np.average(Nk, weights=w))
        if len(Ek) >= 2:
            C = np.cov(np.vstack([Ek - ec, Nk - nc])); vals, vecs = np.linalg.eigh(C); mj = vecs[:, 1]
            pa = (Ek - ec) * mj[0] + (Nk - nc) * mj[1]; pb = (Ek - ec) * (-mj[1]) + (Nk - nc) * mj[0]
            length = float(pa.max() - pa.min() + PIX); width = float(pb.max() - pb.min() + PIX); heading = math.degrees(math.atan2(mj[0], mj[1])) % 180.0
        else: length = width = PIX; heading = None
        lon, lat = D.to_wgs.transform(ec, nc)
        o = dict(c); o.update(E=ec, N=nc, lon=float(lon), lat=float(lat), length=length, width=width, heading=heading, region_px=int(reg.sum()),
                 touches_grow_window=bool(r0 == 0 or c0 == 0 or (reg[0, :].any() or reg[-1, :].any() or reg[:, 0].any() or reg[:, -1].any())), tile=tname,
                 det=("VV+VH" if c['in_vv'] and c['in_vh'] else ("VV" if c['in_vv'] else "VH")), raw_i=c['ridx'])
        objs.append(o)
    return objs, raw

def ang_diff(a, b):
    d = abs(a - b) % 180.0; return min(d, 180.0 - d)

def scene_filters(objs, raw, direction, stats):
    # E: duplicates only across tile seams (objects from different tiles within 100 m)
    objs.sort(key=lambda o: -o['peak_lin']); drop = {}
    if objs:
        t = cKDTree(np.array([[o['E'], o['N']] for o in objs]))
        for i, o in enumerate(objs):
            if i in drop: continue
            for j in t.query_ball_point([o['E'], o['N']], SEAM_DEDUPE_M):
                if j > i and j not in drop and objs[j]['tile'] != o['tile']: drop[j] = 'tile_seam_duplicate'
    kept = [o for i, o in enumerate(objs) if i not in drop]
    for r in drop.values(): stats['drop_' + r] += 1
    objs = kept
    az = HEADING[direction] % 180.0; rg = (az + 90.0) % 180.0; ua = (math.sin(math.radians(az)), math.cos(math.radians(az)))
    dmin, dmax = AMB_WIN[direction]
    PXY = np.array([[r['E'], r['N']] for r in raw]); pdb = np.array([r['peak_db'] for r in raw]); pt = cKDTree(PXY)
    reasons = {}
    for i, o in enumerate(objs):
        p = np.array([o['E'], o['N']]); pk = o['peak_db']; why = None
        cand = [j for j in pt.query_ball_point(p, max(dmax + AMB_LAT, 1000.0)) if pdb[j] >= pk + min(AMB_DB, SL_DB, WAKE_DIFF_DB)]
        for j in cand:                                   # azimuth ambiguity
            if pdb[j] < pk + AMB_DB: continue
            dx, dy = p - PXY[j]; along = dx * ua[0] + dy * ua[1]; lat_ = abs(-dx * ua[1] + dy * ua[0])
            if dmin <= abs(along) <= dmax and lat_ <= AMB_LAT: why = ('drop_azimuth_ambiguity', j); break
        if why is None:                                  # side-lobe cross
            for j in cand:
                if pdb[j] < SL_BRIGHT_DB or pdb[j] < pk + SL_DB: continue
                dx, dy = p - PXY[j]; d = math.hypot(dx, dy)
                if 0 < d <= SL_RADIUS:
                    a = math.degrees(math.atan2(dx, dy)) % 180.0
                    if ang_diff(a, az) <= SL_ANGLE or ang_diff(a, rg) <= SL_ANGLE: why = ('drop_sidelobe_cross', j); break
        if why is None and pk < WAKE_CHILD_MAX_DB and o['heading'] is not None and o['length'] / max(o['width'], PIX) >= WAKE_ASPECT:   # wake / streak
            for j in cand:
                if pdb[j] < WAKE_PARENT_DB or pdb[j] < pk + WAKE_DIFF_DB: continue
                dx, dy = p - PXY[j]; d = math.hypot(dx, dy)
                if 0 < d <= WAKE_R and ang_diff(math.degrees(math.atan2(dx, dy)) % 180.0, o['heading']) <= WAKE_ALIGN: why = ('drop_wake_streak', j); break
        if why:
            reasons[i] = why[0]; o['parent_peak_db'] = float(pdb[why[1]]); o['parent_lon'] = raw[why[1]]['lon']; o['parent_lat'] = raw[why[1]]['lat']
            o['parent_dist_m'] = float(math.hypot(*(p - PXY[why[1]])))
    for r in reasons.values(): stats[r] += 1
    return [o for i, o in enumerate(objs) if i not in reasons], [dict(o, reason=reasons[i]) for i, o in enumerate(objs) if i in reasons]
