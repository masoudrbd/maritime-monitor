"""Maritime Environmental Monitor - low-backscatter slick detection v2 (S2 ancillary grids + S3 detection).

S2 (per pass, 400 m grid): incidence angle and NESZ from the Sentinel-1 annotation / noise / calibration XMLs,
a CMOD5.n wind proxy (direction assumed, see README), land mask + 200 m buffer, and an 'assessable' mask
(wind within [wind_min, wind_max] and background >= NESZ + margin). Outside it the sea is 'not assessable'.
S3 (40 m): incidence normalisation, multiscale adaptive thresholding against a two-pass trimmed annulus
background (guard window excludes the candidate), hysteresis growth, region features and rule filters.
Local only. No network.
Vendored from slicks_v2/code/v2/v2_core.py; the algorithm is unchanged, only file locations come from settings."""
from __future__ import annotations
import glob, json, math, os, re, time
import numpy as np, rasterio
from lxml import etree
from pyproj import Transformer
from scipy import ndimage
from scipy.interpolate import RegularGridInterpolator, griddata
from .cmod5n import cmod5n_forward, cmod5n_inverse
from .settings import mask_path, paths as _paths

to_utm = Transformer.from_crs(4326, 32640, always_xy=True).transform

# ---------------------------------------------------------------- S2: annotation-derived grids
def _floats(el):
    return np.array(el.text.split(), dtype=np.float64)

def _vec_interp(vectors, lines_q, pix_q):
    """vectors: list of (line, pixel_array, value_array). Bilinear: along pixel per vector, linear in line."""
    vl = np.array([v[0] for v in vectors])
    out = np.empty((len(lines_q), len(pix_q)))
    rows = [np.interp(pix_q, v[1], v[2]) for v in vectors]
    for i, L in enumerate(lines_q):
        j = np.searchsorted(vl, L) - 1
        j = min(max(j, 0), len(vl) - 2)
        t = np.clip((L - vl[j]) / max(vl[j + 1] - vl[j], 1), 0, 1)
        out[i] = (1 - t) * rows[j] + t * rows[j + 1]
    return out

def slice_points(prod_xml, noise_xml, cal_xml, n_lines_q=60, pix_step=40):
    p = etree.parse(prod_xml)
    nl = int(p.findtext(".//imageInformation/numberOfLines")); ns = int(p.findtext(".//imageInformation/numberOfSamples"))
    g = [(int(e.findtext("line")), int(e.findtext("pixel")), float(e.findtext("latitude")), float(e.findtext("longitude")),
          float(e.findtext("incidenceAngle"))) for e in p.iter("geolocationGridPoint")]
    g = np.array(g)
    ul, up = np.unique(g[:, 0]), np.unique(g[:, 1])
    grids = {}
    for k, col in (("lat", 2), ("lon", 3), ("inc", 4)):
        arr = np.full((len(ul), len(up)), np.nan)
        arr[np.searchsorted(ul, g[:, 0]), np.searchsorted(up, g[:, 1])] = g[:, col]
        grids[k] = RegularGridInterpolator((ul, up), arr, bounds_error=False, fill_value=None)
    n = etree.parse(noise_xml)
    rng = [(int(v.findtext("line")), _floats(v.find("pixel")), _floats(v.find("noiseRangeLut"))) for v in n.iter("noiseRangeVector")]
    az = [(int(v.findtext("firstAzimuthLine")), int(v.findtext("lastAzimuthLine")), int(v.findtext("firstRangeSample")),
           int(v.findtext("lastRangeSample")), _floats(v.find("line")), _floats(v.find("noiseAzimuthLut"))) for v in n.iter("noiseAzimuthVector")]
    c = etree.parse(cal_xml)
    cal = [(int(v.findtext("line")), _floats(v.find("pixel")), _floats(v.find("sigmaNought"))) for v in c.iter("calibrationVector")]
    lq = np.linspace(0, nl - 1, n_lines_q); pq = np.arange(0, ns, pix_step, dtype=float)
    nr = _vec_interp(rng, lq, pq); sg = _vec_interp(cal, lq, pq)
    na = np.ones_like(nr)
    for fl, ll, fr, lr, lines, lut in az:
        rsel = (pq >= fr) & (pq <= lr); lsel = (lq >= fl) & (lq <= ll)
        if rsel.any() and lsel.any():
            vals = np.interp(lq[lsel], lines, lut)
            na[np.ix_(lsel, rsel)] = vals[:, None]
    nesz = nr * na / np.maximum(sg, 1e-6) ** 2
    LL, PP = np.meshgrid(lq, pq, indexing="ij")
    pts = np.column_stack([LL.ravel(), PP.ravel()])
    lat = grids["lat"](pts); lon = grids["lon"](pts); inc = grids["inc"](pts)
    x, y = to_utm(lon, lat)
    return np.column_stack([x, y, 10 * np.log10(np.maximum(nesz.ravel(), 1e-12)), inc])

def pass_points(pid):
    meta = str(_paths().meta_dir(pid))
    pts = []
    for pv in sorted(glob.glob(f"{meta}/*__schema-product-vv.xml")):
        base = pv.replace("__schema-product-vv.xml", "")
        pts.append(slice_points(pv, base + "__schema-noise-vv.xml", base + "__schema-calibration-vv.xml"))
    return np.vstack(pts)

def grid_from_points(pts, col, xc, yc):
    X, Y = np.meshgrid(xc, yc)
    v = griddata(pts[:, :2], pts[:, col], (X, Y), method="linear")
    miss = ~np.isfinite(v)
    if miss.any():
        v[miss] = griddata(pts[:, :2], pts[:, col], (X[miss], Y[miss]), method="nearest")
    return v.astype(np.float32)

# ---------------------------------------------------------------- helpers
def block_mean(img, valid, f):
    H, W = img.shape; H2, W2 = H // f * f, W // f * f
    s = np.where(valid[:H2, :W2], img[:H2, :W2], 0).reshape(H2 // f, f, W2 // f, f).sum(axis=(1, 3), dtype=np.float64)
    c = valid[:H2, :W2].reshape(H2 // f, f, W2 // f, f).sum(axis=(1, 3))
    out = np.full(s.shape, np.nan, np.float32); ok = c > 0
    out[ok] = (s[ok] / c[ok]).astype(np.float32)
    return out, c

def up(a, f, shape):
    r = np.repeat(np.repeat(a, f, axis=0), f, axis=1)
    out = np.full(shape, np.nan if r.dtype.kind == "f" else 0, dtype=r.dtype)
    h, w = min(shape[0], r.shape[0]), min(shape[1], r.shape[1])
    out[:h, :w] = r[:h, :w]
    return out

def annulus_mean(img, w, O, G):
    x = np.where(w, img, 0).astype(np.float32); m = w.astype(np.float32)
    so = ndimage.uniform_filter(x, O, mode="constant") * (O * O); co = ndimage.uniform_filter(m, O, mode="constant") * (O * O)
    sg = ndimage.uniform_filter(x, G, mode="constant") * (G * G); cg = ndimage.uniform_filter(m, G, mode="constant") * (G * G)
    cnt = co - cg
    bg = np.full(img.shape, np.nan, np.float32)
    ok = cnt > 0.25 * (O * O - G * G)
    bg[ok] = (so[ok] - sg[ok]) / cnt[ok]
    return bg

def nanmean3(img, valid):
    x = np.where(valid, img, 0).astype(np.float32); m = valid.astype(np.float32)
    s = ndimage.uniform_filter(x, 3, mode="constant"); c = ndimage.uniform_filter(m, 3, mode="constant")
    out = np.full(img.shape, np.nan, np.float32); ok = c > 0.3
    out[ok] = s[ok] / c[ok]
    return out

def fill_nearest(a):
    bad = ~np.isfinite(a)
    if not bad.any() or bad.all(): return a
    idx = ndimage.distance_transform_edt(bad, return_distances=False, return_indices=True)
    return a[tuple(idx)]

# ---------------------------------------------------------------- S2 + S3 per pass
def load_pass(pid, P):
    t0 = time.time()
    with rasterio.open(_paths().sigma0_tif(pid)) as ds:
        vv = ds.read(1); T = ds.transform; bounds = ds.bounds
    with rasterio.open(mask_path("landmask_buffer200_20m_tif")) as ms:
        win = rasterio.windows.from_bounds(*bounds, transform=ms.transform).round_offsets().round_lengths()
        land = ms.read(1, window=win, boundless=True, fill_value=1)
    f20 = P["aux_px_m"] // 20
    H, W = vv.shape[0] // f20 * f20, vv.shape[1] // f20 * f20
    vv = vv[:H, :W]; land = land[:H, :W]
    sea20 = np.isfinite(vv) & (vv > 0) & (land == 0)
    del land
    fb = P["base_px_m"] // 20
    I40, c40 = block_mean(vv, sea20, fb)
    valid40 = c40 >= max(1, int(0.75 * fb * fb))
    del vv, sea20
    I40[~valid40] = np.nan
    fa = P["aux_px_m"] // P["base_px_m"]
    I400, c400 = block_mean(I40, valid40, fa)
    valid400 = c400 >= 0.5 * fa * fa
    T40 = T * rasterio.Affine.scale(fb); T400 = T * rasterio.Affine.scale(f20)
    h4, w4 = I400.shape
    xc = T400.c + (np.arange(w4) + 0.5) * T400.a; yc = T400.f + (np.arange(h4) + 0.5) * T400.e
    pts = pass_points(pid)
    inc400 = grid_from_points(pts, 3, xc, yc); nesz400 = grid_from_points(pts, 2, xc, yc)
    # wind proxy from a robust local background (percentile over a window reduces the bias from slicks themselves)
    bgw = np.where(valid400, I400, np.nan); bgw = fill_nearest(bgw)
    bgw = ndimage.percentile_filter(np.nan_to_num(bgw, nan=1e-6), P["wind_bg_percentile"], size=P["wind_bg_window_cells"])
    wind400 = cmod5n_inverse(np.maximum(bgw, 1e-7), P["wind_phi_deg"], inc400).astype(np.float32)
    wind_lo = cmod5n_inverse(np.maximum(bgw, 1e-7), 0.0, inc400).astype(np.float32)
    wind_hi = cmod5n_inverse(np.maximum(bgw, 1e-7), 90.0, inc400).astype(np.float32)
    margin400 = (10 * np.log10(np.maximum(bgw, 1e-12)) - nesz400).astype(np.float32)
    assess400 = valid400 & (wind400 >= P["wind_min_ms"]) & (wind400 <= P["wind_max_ms"]) & (margin400 >= P["nesz_margin_db"])
    # incidence normalisation to incidence_ref using CMOD5.n at the local wind (standard GMF-based normalisation)
    wref = np.clip(np.nan_to_num(wind400, nan=5.0), 1.0, 20.0)
    norm400 = (cmod5n_forward(wref, P["wind_phi_deg"], P["incidence_ref_deg"]) /
               np.maximum(cmod5n_forward(wref, P["wind_phi_deg"], inc400), 1e-9)).astype(np.float32)
    aux = dict(T40=T40, T400=T400, I400=I400, valid400=valid400, inc400=inc400, nesz400=nesz400, wind400=wind400,
               wind_lo=wind_lo, wind_hi=wind_hi, margin400=margin400, assess400=assess400, norm400=norm400,
               t_s2=time.time() - t0)
    return I40, valid40, aux

def segment(I40, valid40, aux, P):
    """Multiscale adaptive thresholding (Solberg et al. 2007 style) + hysteresis. Returns region labels and table."""
    t0 = time.time()
    fa = P["aux_px_m"] // P["base_px_m"]; shp = I40.shape
    In = I40 * up(aux["norm400"], fa, shp)
    O, G = P["annulus_outer_px"], P["annulus_guard_px"]
    tseed = 10 ** (-P["k_seed_db"] / 10); tgrow = 10 ** (-P["k_grow_db"] / 10); tbr = 10 ** (P["bright_exclude_db"] / 10)
    seed = np.zeros(shp, bool); bgref = np.full(shp, np.nan, np.float32)
    for s in P["levels"]:
        if s == 1: Is, vs = In, valid40
        else:
            Is, cs = block_mean(In, valid40, s); vs = cs >= 0.5 * s * s
        bg1 = annulus_mean(Is, vs, O, G)
        excl = ndimage.binary_dilation(vs & (Is < bg1 * tseed), iterations=1) | (Is > bg1 * tbr)
        bg2 = annulus_mean(Is, vs & ~excl, O, G)
        dk = vs & (Is < bg2 * tseed)
        if s == 1:
            seed |= dk; bgref = np.fmax(bgref, bg2)
        else:
            seed |= up(dk.astype(np.uint8), s, shp).astype(bool); bgref = np.fmax(bgref, up(bg2, s, shp))
        del bg1, bg2, excl, dk
    Ism = nanmean3(In, valid40)
    grow = valid40 & (Ism < bgref * tgrow)
    grow = ndimage.binary_opening(grow, iterations=1)
    lab, n = ndimage.label(grow, structure=np.ones((3, 3), int))
    keep = np.zeros(n + 1, bool); keep[np.unique(lab[seed & grow])] = True; keep[0] = False
    px_km2 = (P["base_px_m"] / 1000.0) ** 2
    npx = np.bincount(lab.ravel(), minlength=n + 1)
    keep &= npx * px_km2 >= P["sweep_min_area_km2"] if "sweep_min_area_km2" in P else npx * px_km2 >= P["min_area_km2"]
    keep &= npx * px_km2 <= P["max_area_km2"]
    assess40 = up(aux["assess400"].astype(np.uint8), fa, shp).astype(bool)
    afrac = np.bincount(lab.ravel(), weights=assess40.ravel(), minlength=n + 1) / np.maximum(npx, 1)
    keep_all_area = keep.copy()
    keep &= afrac >= P["min_assessable_frac"]
    remap = np.zeros(n + 1, np.int32); ids = np.nonzero(keep)[0]; remap[ids] = np.arange(1, len(ids) + 1)
    lab2 = remap[lab]
    n_not_assessable = int(keep_all_area.sum() - keep.sum())
    del lab, seed, grow
    m = len(ids)
    L = lab2.ravel()
    npx2 = np.bincount(L, minlength=m + 1)
    Iv = np.nan_to_num(In, nan=0.0).ravel()
    mean_lin = np.bincount(L, weights=Iv, minlength=m + 1) / np.maximum(npx2, 1)
    # ring background: 0..ring_radius px outside each region, excluding other dark/grow pixels and invalid
    ring_lab = ndimage.grey_dilation(lab2, size=2 * P["ring_radius_px"] + 1)
    ring = (lab2 == 0) & (ring_lab > 0) & valid40 & ~(Ism < bgref * tgrow)
    RL = np.where(ring, ring_lab, 0).ravel()
    rc = np.bincount(RL, minlength=m + 1); rs = np.bincount(RL, weights=Iv, minlength=m + 1)
    ring_lin = rs / np.maximum(rc, 1)
    nesz40 = up(aux["nesz400"], fa, shp).ravel(); w40 = up(aux["wind400"], fa, shp).ravel(); inc40 = up(aux["inc400"], fa, shp).ravel()
    a40 = assess40.ravel()
    sel = L > 0
    nesz_m = np.bincount(L[sel], weights=np.nan_to_num(nesz40[sel], nan=-30), minlength=m + 1) / np.maximum(npx2, 1)
    wind_m = np.bincount(L[sel], weights=np.nan_to_num(w40[sel], nan=0), minlength=m + 1) / np.maximum(npx2, 1)
    inc_m = np.bincount(L[sel], weights=np.nan_to_num(inc40[sel], nan=0), minlength=m + 1) / np.maximum(npx2, 1)
    af_m = np.bincount(L[sel], weights=a40[sel], minlength=m + 1) / np.maximum(npx2, 1)
    boundary = (lab2 > 0) & ~ndimage.binary_erosion(lab2 > 0)
    perim = np.bincount(lab2[boundary], minlength=m + 1)
    objs = ndimage.find_objects(lab2)
    rows = []
    for i in range(1, m + 1):
        sl = objs[i - 1]
        ys, xs = np.nonzero(lab2[sl] == i)
        if len(xs) >= 3:
            cov = np.cov(np.vstack([xs, ys]).astype(float)); ev = np.sort(np.linalg.eigvalsh(cov))
            maj = 4 * math.sqrt(max(ev[1], 0)) * P["base_px_m"] / 1000; mnr = max(4 * math.sqrt(max(ev[0], 0)), 1) * P["base_px_m"] / 1000
        else:
            maj = mnr = P["base_px_m"] / 1000
        area = npx2[i] * px_km2
        per_km = perim[i] * P["base_px_m"] / 1000 * 1.12
        reg_db = 10 * math.log10(max(mean_lin[i], 1e-12)); ring_db = 10 * math.log10(max(ring_lin[i], 1e-12)) if rc[i] > 0 else float("nan")
        cy = (sl[0].start + ys.mean()); cx = (sl[1].start + xs.mean())
        rows.append(dict(rid=i, area_km2=area, perimeter_km=per_km, major_km=maj, minor_km=mnr, elongation=maj / max(mnr, 1e-3),
                         compactness=4 * math.pi * area / max(per_km ** 2, 1e-9), region_db=reg_db, ring_db=ring_db,
                         contrast_db=ring_db - reg_db, nesz_db=float(nesz_m[i]), nesz_margin_db=ring_db - float(nesz_m[i]),
                         wind_ms=float(wind_m[i]), inc_deg=float(inc_m[i]), assess_frac=float(af_m[i]),
                         row40=float(cy), col40=float(cx), bbox=[sl[0].start, sl[0].stop, sl[1].start, sl[1].stop]))
    stats = dict(n_regions_seeded=int(keep_all_area.sum()), n_dropped_not_assessable=n_not_assessable, t_s3=time.time() - t0)
    return lab2, rows, stats

def filter_rows(rows, P):
    return [r for r in rows if r["area_km2"] >= P["min_area_km2"] and r["area_km2"] <= P["max_area_km2"]
            and np.isfinite(r["contrast_db"]) and r["contrast_db"] >= P["min_contrast_db"]
            and r["nesz_margin_db"] >= P["nesz_margin_db"] and r["assess_frac"] >= P["min_assessable_frac"]]
