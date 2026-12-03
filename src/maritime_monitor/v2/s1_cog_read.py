#!/usr/bin/env python3
"""Reusable partial sea-only Sentinel-1 IW GRDH COG reader, calibrator, and 20 m geocoder.

Maritime Environmental Monitor. Vendored from the static-structure first-run stage
(s1_partial_read_pass.py) that produced all 40 published passes; the method is unchanged.
Driven by config/v2/study_area.json (no hardcoded bbox/grid). Outputs go to MM_WORK_DIR.
Uses CDSE STAC + HTTP Range requests on the COG GRD assets (no full product download,
no openEO credits). Needs CDSE_USER / CDSE_PASSWORD in the environment; never printed.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import gc
import json
import math
import os
import threading
import time
import warnings
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote

import lxml.etree as ET
import numpy as np
import pyproj
import rasterio
import requests
import shapely
from affine import Affine
from dotenv import load_dotenv
from PIL import Image, ImageDraw
from pyproj import Transformer
from rasterio.control import GroundControlPoint
from rasterio.enums import Resampling
from rasterio.errors import NotGeoreferencedWarning
from rasterio.features import rasterize
from rasterio.io import MemoryFile
from rasterio.warp import reproject
from rasterio.windows import Window
from scipy.interpolate import RegularGridInterpolator
from shapely.geometry import box, shape
from shapely.ops import unary_union

warnings.filterwarnings("ignore", category=NotGeoreferencedWarning)

from .settings import REPO, mask_path, paths as _paths, study_area

load_dotenv(REPO / ".env")  # local runs only; .env is git-ignored. Actions use encrypted secrets.

TOKEN_URL = "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
STAC_URL = "https://stac.dataspace.copernicus.eu/v1/search"
ROME_TZ = timezone(timedelta(hours=1), name="CET")
GEOID_STATUS: dict = {"applied": None}
LOWMEM_DIR: str | None = None  # set by main() unless MM_LOWMEM=0


def rome_now() -> str:
    return datetime.now(ROME_TZ).strftime("%Y-%m-%d %H:%M:%S CET (Europe/Rome)")


def transform_geom(geom, transformer: Transformer):
    if geom is None or geom.is_empty:
        return geom
    return shapely.transform(geom, lambda coords: np.column_stack(transformer.transform(coords[:, 0], coords[:, 1])))


class TokenManager:
    def __init__(self) -> None:
        self.user = os.getenv("CDSE_USER", "").strip()
        self.pw = os.getenv("CDSE_PASSWORD", "").strip()
        if not self.user or not self.pw:
            raise RuntimeError("CDSE_USER / CDSE_PASSWORD are not set")
        self._lock = threading.Lock()
        self._token: str | None = None
        self._exp = 0.0

    def get(self, force: bool = False) -> str:
        with self._lock:
            now = time.time()
            if not force and self._token and now < self._exp - 60:
                return self._token
            r = requests.post(
                TOKEN_URL,
                data={"client_id": "cdse-public", "username": self.user, "password": self.pw, "grant_type": "password"},
                timeout=30,
            )
            r.raise_for_status()
            d = r.json()
            self._token = d["access_token"]
            self._exp = now + float(d.get("expires_in", 600))
            return self._token


class RangeCountingProxy:
    """Localhost HTTP Range proxy with Bearer token injection and per-asset byte counters."""

    def __init__(self, tok_mgr: TokenManager) -> None:
        self.tok_mgr = tok_mgr
        self._local = threading.local()
        self.lock = threading.Lock()
        self.bytes_by_key: dict[str, int] = {}
        self.reqs_by_key: dict[str, int] = {}
        self.url_map: dict[str, str] = {}
        self.size_cache: dict[str, int] = {}
        proxy = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format, *args):
                return

            def _key(self):
                return unquote(self.path.lstrip("/").split("?")[0])

            def do_HEAD(self):
                key = self._key()
                target = proxy.url_map.get(key)
                if not target:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                total = proxy.size_cache.get(target)
                if total is None:
                    r = proxy._upstream_get(key, target, "bytes=0-0")
                    cr = r.headers.get("Content-Range", "")
                    if "/" in cr:
                        total = int(cr.split("/")[-1])
                        proxy.size_cache[target] = total
                    r.close()
                self.send_response(200)
                self.send_header("Accept-Ranges", "bytes")
                if total is not None:
                    self.send_header("Content-Length", str(total))
                self.send_header("Content-Type", "image/tiff")
                self.end_headers()

            def do_GET(self):
                key = self._key()
                target = proxy.url_map.get(key)
                if not target:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                rng = self.headers.get("Range")
                r = proxy._upstream_get(key, target, rng)
                data = r.content
                status = r.status_code
                cr = r.headers.get("Content-Range")
                ct = r.headers.get("Content-Type", "application/octet-stream")
                r.close()
                self.send_response(status)
                if cr:
                    self.send_header("Content-Range", cr)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Type", ct)
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def _session(self) -> requests.Session:
        sess = getattr(self._local, "sess", None)
        if sess is None:
            sess = requests.Session()
            self._local.sess = sess
        return sess

    def _upstream_get(self, key: str, url: str, rng: str | None) -> requests.Response:
        sess = self._session()
        last_err = None
        for attempt in range(5):
            headers = {"Authorization": f"Bearer {self.tok_mgr.get(force=(attempt > 0))}"}
            if rng:
                headers["Range"] = rng
            r = sess.get(url, headers=headers, timeout=90)
            if r.status_code == 401 and attempt < 4:
                r.close()
                continue
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 4:
                wait = float(r.headers.get("Retry-After") or (2 ** attempt))
                r.close()
                time.sleep(wait)
                continue
            try:
                r.raise_for_status()
            except Exception as e:
                last_err = e
                r.close()
                if attempt < 4:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                raise
            with self.lock:
                self.bytes_by_key[key] = self.bytes_by_key.get(key, 0) + len(r.content)
                self.reqs_by_key[key] = self.reqs_by_key.get(key, 0) + 1
            return r
        raise RuntimeError(f"Upstream range GET failed: {last_err}")

    def register(self, key: str, upstream_url: str) -> str:
        self.url_map[key] = upstream_url
        self.bytes_by_key.setdefault(key, 0)
        self.reqs_by_key.setdefault(key, 0)
        return f"http://127.0.0.1:{self.port}/{key}"

    def start(self):
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def parse_geolocation_grid(prod_xml_path: Path):
    tree = ET.parse(str(prod_xml_path))
    n_lines = int(tree.findtext(".//imageAnnotation/imageInformation/numberOfLines"))
    n_samples = int(tree.findtext(".//imageAnnotation/imageInformation/numberOfSamples"))
    pts = []
    for pt in tree.findall(".//geolocationGrid/geolocationGridPointList/geolocationGridPoint"):
        pts.append((
            int(pt.findtext("line")),
            int(pt.findtext("pixel")),
            float(pt.findtext("longitude")),
            float(pt.findtext("latitude")),
            float(pt.findtext("height")),
            float(pt.findtext("incidenceAngle")),
        ))
    lines = np.array(sorted({p[0] for p in pts}), dtype=np.float64)
    pixels = np.array(sorted({p[1] for p in pts}), dtype=np.float64)
    lidx = {int(v): i for i, v in enumerate(lines)}
    pidx = {int(v): i for i, v in enumerate(pixels)}
    nl, npix = len(lines), len(pixels)
    lon_grid = np.zeros((nl, npix), dtype=np.float64)
    lat_grid = np.zeros((nl, npix), dtype=np.float64)
    h_grid = np.zeros((nl, npix), dtype=np.float64)
    inc_grid = np.zeros((nl, npix), dtype=np.float64)
    for ln, px, lon, lat, h, inc in pts:
        i, j = lidx[ln], pidx[px]
        lon_grid[i, j] = lon
        lat_grid[i, j] = lat
        h_grid[i, j] = h
        inc_grid[i, j] = inc
    return n_lines, n_samples, lines, pixels, lon_grid, lat_grid, h_grid, inc_grid


def build_sigma0_lut_interp(cal_xml_path: Path) -> RegularGridInterpolator:
    tree = ET.parse(str(cal_xml_path))
    vecs = tree.findall(".//calibrationVectorList/calibrationVector")
    lines = []
    pixels_ref = None
    vals = []
    for v in vecs:
        ln = float(v.findtext("line"))
        px = np.fromstring(v.findtext("pixel"), sep=" ", dtype=np.float64)
        s0 = np.fromstring(v.findtext("sigmaNought"), sep=" ", dtype=np.float64)
        if pixels_ref is None:
            pixels_ref = px
        elif len(px) != len(pixels_ref) or not np.allclose(px, pixels_ref):
            s0 = np.interp(pixels_ref, px, s0)
        lines.append(ln)
        vals.append(s0)
    return RegularGridInterpolator(
        (np.array(lines, dtype=np.float64), pixels_ref),
        np.vstack(vals),
        bounds_error=False,
        fill_value=None,
    )


def build_noise_interps(noise_xml_path: Path):
    tree = ET.parse(str(noise_xml_path))
    r_vecs = tree.findall(".//noiseRangeVectorList/noiseRangeVector")
    r_lines, r_vals = [], []
    r_px_ref = None
    for v in r_vecs:
        ln = float(v.findtext("line"))
        px = np.fromstring(v.findtext("pixel"), sep=" ", dtype=np.float64)
        nr = np.fromstring(v.findtext("noiseRangeLut"), sep=" ", dtype=np.float64)
        if r_px_ref is None:
            r_px_ref = px
        elif len(px) != len(r_px_ref) or not np.allclose(px, r_px_ref):
            nr = np.interp(r_px_ref, px, nr)
        r_lines.append(ln)
        r_vals.append(nr)
    range_interp = RegularGridInterpolator(
        (np.array(r_lines, dtype=np.float64), r_px_ref),
        np.vstack(r_vals),
        bounds_error=False,
        fill_value=None,
    )
    az_strips = []
    for av in tree.findall(".//noiseAzimuthVectorList/noiseAzimuthVector"):
        r0 = int(av.findtext("firstRangeSample"))
        r1 = int(av.findtext("lastRangeSample"))
        l0 = int(av.findtext("firstAzimuthLine"))
        l1 = int(av.findtext("lastAzimuthLine"))
        lns = np.fromstring(av.findtext("line"), sep=" ", dtype=np.float64)
        naz = np.fromstring(av.findtext("noiseAzimuthLut"), sep=" ", dtype=np.float64)
        az_strips.append((l0, l1, r0, r1, lns, naz))
    return range_interp, az_strips


def eval_lut_chunk(interp: RegularGridInterpolator, r0: int, r1: int, c0: int, c1: int, step: int = 8) -> np.ndarray:
    h = r1 - r0
    w = c1 - c0
    rs = np.unique(np.append(np.arange(r0, r1, step, dtype=np.float64), r1 - 1))
    cs = np.unique(np.append(np.arange(c0, c1, step, dtype=np.float64), c1 - 1))
    rr, cc = np.meshgrid(rs, cs, indexing="ij")
    coarse = interp(np.column_stack([rr.ravel(), cc.ravel()])).reshape(len(rs), len(cs))
    r_full = np.arange(r0, r1, dtype=np.float64)
    c_full = np.arange(c0, c1, dtype=np.float64)
    tmp = np.empty((h, len(cs)), dtype=np.float32)
    for j in range(len(cs)):
        tmp[:, j] = np.interp(r_full, rs, coarse[:, j])
    out = np.empty((h, w), dtype=np.float32)
    idx = np.clip(np.searchsorted(cs, c_full, side="right") - 1, 0, len(cs) - 2)
    denom = np.maximum(cs[idx + 1] - cs[idx], 1e-9)
    alpha = ((c_full - cs[idx]) / denom).astype(np.float32)[None, :]
    out[:] = tmp[:, idx] * (1.0 - alpha) + tmp[:, idx + 1] * alpha
    return out


def eval_noise_az(az_strips, r0: int, r1: int, c0: int, c1: int) -> np.ndarray:
    h = r1 - r0
    w = c1 - c0
    out = np.ones((h, w), dtype=np.float32)
    r_full = np.arange(r0, r1, dtype=np.float64)
    for l0, l1, s0, s1, lns, naz in az_strips:
        oc0 = max(c0, s0)
        oc1 = min(c1, s1 + 1)
        if oc0 >= oc1:
            continue
        or0 = max(r0, l0)
        or1 = min(r1, l1 + 1)
        if or0 >= or1:
            continue
        az_vec = np.interp(r_full[or0 - r0 : or1 - r0], lns, naz).astype(np.float32)[:, None]
        out[or0 - r0 : or1 - r0, oc0 - c0 : oc1 - c0] = az_vec
    return out


def build_sea_grid_200m(core_tif: Path, proc_bbox: tuple[float, float, float, float], grid_epsg: str):
    to_utm = Transformer.from_crs("EPSG:4326", grid_epsg, always_xy=True)
    with rasterio.open(core_tif) as src:
        f_agg = 10
        ch = src.height // f_agg
        cw = src.width // f_agg
        full = src.read(1)
        coarse = full[: ch * f_agg, : cw * f_agg].reshape(ch, f_agg, cw, f_agg).min(axis=(1, 3))
        del full
        tr = Affine(src.transform.a * f_agg, 0.0, src.transform.c, 0.0, src.transform.e * f_agg, src.transform.f)
    proc_utm = transform_geom(shapely.segmentize(box(*proc_bbox), 0.02), to_utm)
    in_proc = rasterize([(proc_utm, 1)], out_shape=(ch, cw), transform=tr, fill=0, dtype=np.uint8, all_touched=True)
    sea_200m = (coarse == 0) & (in_proc == 1)
    return sea_200m, tr, ch, cw


def compute_sea_blocks_fast(
    width: int,
    height: int,
    bh: int,
    bw: int,
    grid_lines: np.ndarray,
    grid_pix: np.ndarray,
    lon_grid: np.ndarray,
    lat_grid: np.ndarray,
    sea_200m: np.ndarray,
    sea_tr: Affine,
    to_utm: Transformer,
) -> np.ndarray:
    ilon = RegularGridInterpolator((grid_lines, grid_pix), lon_grid, bounds_error=False, fill_value=None)
    ilat = RegularGridInterpolator((grid_lines, grid_pix), lat_grid, bounds_error=False, fill_value=None)
    n_by = (height + bh - 1) // bh
    n_bx = (width + bw - 1) // bw
    ch, cw = sea_200m.shape

    pts_rc = []
    for by in range(n_by):
        r0 = by * bh
        r1 = min(height - 1, (by + 1) * bh - 1)
        rm = 0.5 * (r0 + r1)
        for bx in range(n_bx):
            c0 = bx * bw
            c1 = min(width - 1, (bx + 1) * bw - 1)
            cm = 0.5 * (c0 + c1)
            pts_rc.extend([(r0, c0), (r0, c1), (r1, c1), (r1, c0), (rm, cm)])
    arr_rc = np.array(pts_rc, dtype=np.float64)
    xs, ys = to_utm.transform(ilon(arr_rc), ilat(arr_rc))
    xs = xs.reshape(n_by, n_bx, 5)
    ys = ys.reshape(n_by, n_bx, 5)

    mask = np.zeros((n_by, n_bx), dtype=bool)
    for by in range(n_by):
        for bx in range(n_bx):
            x0, x1 = float(xs[by, bx].min()), float(xs[by, bx].max())
            y0, y1 = float(ys[by, bx].min()), float(ys[by, bx].max())
            col0 = int(math.floor((x0 - sea_tr.c) / sea_tr.a)) - 1
            col1 = int(math.ceil((x1 - sea_tr.c) / sea_tr.a)) + 1
            row0 = int(math.floor((y1 - sea_tr.f) / sea_tr.e)) - 1
            row1 = int(math.ceil((y0 - sea_tr.f) / sea_tr.e)) + 1
            if col1 <= 0 or col0 >= cw or row1 <= 0 or row0 >= ch:
                continue
            if np.any(sea_200m[max(0, row0):min(ch, row1), max(0, col0):min(cw, col1)]):
                mask[by, bx] = True
    return mask


def read_and_calibrate_sea_crop(
    vurl: str,
    block_mask: np.ndarray,
    bh: int,
    bw: int,
    cal_interp: RegularGridInterpolator,
    noise_range_interp: RegularGridInterpolator,
    noise_az_strips,
):
    by_idx, bx_idx = np.where(block_mask)
    min_by, max_by = int(by_idx.min()), int(by_idx.max())
    min_bx, max_bx = int(bx_idx.min()), int(bx_idx.max())

    runs = []
    with rasterio.Env(
        CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tiff,.tif",
        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
        GDAL_HTTP_MERGE_CONSECUTIVE_RANGES="YES",
        VSI_CACHE="TRUE",
        VSI_CACHE_SIZE="40000000",
    ):
        with rasterio.open(vurl) as src:
            img_w, img_h = src.width, src.height
            c_off = min_bx * bw
            r_off = min_by * bh
            c_end = min(img_w, (max_bx + 1) * bw)
            r_end = min(img_h, (max_by + 1) * bh)
            crop_h = r_end - r_off
            crop_w = c_end - c_off

            for by in range(min_by, max_by + 1):
                bx = min_bx
                while bx <= max_bx:
                    if not block_mask[by, bx]:
                        bx += 1
                        continue
                    bx0 = bx
                    while bx <= max_bx and block_mask[by, bx]:
                        bx += 1
                    runs.append((by, bx0, bx - 1))

    out = np.full((crop_h, crop_w), np.nan, dtype=np.float32)

    def _worker(run_slice):
        with rasterio.Env(
            CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tiff,.tif",
            GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
            GDAL_HTTP_MERGE_CONSECUTIVE_RANGES="YES",
            VSI_CACHE="FALSE",
        ):
            with rasterio.open(vurl) as src:
                for by, bx0, bx1 in run_slice:
                    wr0 = by * bh
                    wr1 = min(src.height, (by + 1) * bh)
                    wc0 = bx0 * bw
                    wc1 = min(src.width, (bx1 + 1) * bw)
                    win = Window(wc0, wr0, wc1 - wc0, wr1 - wr0)
                    dn = src.read(1, window=win).astype(np.float32)
                    valid = dn > 0
                    if not np.any(valid):
                        continue
                    lut = eval_lut_chunk(cal_interp, wr0, wr1, wc0, wc1, step=8)
                    nr = eval_lut_chunk(noise_range_interp, wr0, wr1, wc0, wc1, step=8)
                    na = eval_noise_az(noise_az_strips, wr0, wr1, wc0, wc1)
                    lut2 = np.maximum(lut * lut, 1e-12)
                    s0_raw = (dn * dn) / lut2
                    noise_s0 = (nr * na) / lut2
                    s0 = np.where(valid, np.maximum(s0_raw - noise_s0, 1e-6), np.nan).astype(np.float32)
                    out[wr0 - r_off : wr1 - r_off, wc0 - c_off : wc1 - c_off] = s0

    n_workers = min(int(os.environ.get("MM_READ_WORKERS", "4") or 4), max(1, len(runs)))  # 2 on 7 GB runners
    buckets = [runs[i::n_workers] for i in range(n_workers)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=n_workers) as pool:
        for fut in [pool.submit(_worker, b) for b in buckets if b]:
            fut.result()

    return out, r_off, c_off, len(runs)


def build_geoid_corrected_gcps(
    r_off: int,
    c_off: int,
    grid_lines: np.ndarray,
    grid_pix: np.ndarray,
    lon_grid: np.ndarray,
    lat_grid: np.ndarray,
    h_grid: np.ndarray,
    inc_grid: np.ndarray,
    dst_crs: str,
) -> list[GroundControlPoint]:
    to_utm = Transformer.from_crs("EPSG:4326", dst_crs, always_xy=True)
    es, ns = to_utm.transform(lon_grid, lat_grid)

    geoid_h = np.zeros_like(lon_grid, dtype=np.float64)
    try:
        pyproj.network.set_network_enabled(True)
        t_geoid = Transformer.from_crs("EPSG:4326+3855", "EPSG:4979", always_xy=True)
        _, _, gh = t_geoid.transform(lon_grid, lat_grid, np.zeros_like(lon_grid))
        if np.all(np.isfinite(gh)) and np.any(np.abs(gh) > 0.1):
            geoid_h = gh
    except Exception:
        pass
    GEOID_STATUS["applied"] = bool(np.any(np.abs(geoid_h) > 0.1))
    if not GEOID_STATUS["applied"]:
        print("  WARNING: EGM geoid grid not available (PROJ network); GCP heights not geoid-corrected", flush=True)

    gcps = []
    for i, ln in enumerate(grid_lines):
        de_row = es[i, -1] - es[i, 0]
        dn_row = ns[i, -1] - ns[i, 0]
        norm = math.hypot(de_row, dn_row)
        ur_e, ur_n = de_row / norm, dn_row / norm
        for j, px in enumerate(grid_pix):
            dh = float(geoid_h[i, j] - h_grid[i, j])
            tan_inc = math.tan(math.radians(float(inc_grid[i, j])))
            dr = dh / max(tan_inc, 1e-6)
            e = float(es[i, j]) + dr * ur_e
            n = float(ns[i, j]) + dr * ur_n
            gcps.append(GroundControlPoint(row=float(ln - r_off), col=float(px - c_off), x=e, y=n, z=0.0))
    return gcps


def geocode_single_band_into(
    crop: np.ndarray,
    gcps: list[GroundControlPoint],
    dst_buf: np.ndarray,
    dst_transform: Affine,
    dst_crs: str,
) -> None:
    h, w = crop.shape
    dst_buf.fill(np.nan)
    if LOWMEM_DIR is not None:
        # Low-memory mode (GitHub runners): stage the crop on disk instead of an in-RAM GTiff copy.
        # Same GDAL warp (GCP_TPS, average), so the result is identical.
        tmp = Path(LOWMEM_DIR) / "_geocode_src.tif"
        with rasterio.open(tmp, "w", driver="GTiff", height=h, width=w, count=1, dtype="float32", nodata=np.nan,
                           tiled=True, blockxsize=512, blockysize=512) as ds:
            ds.write(crop, 1)
            ds.gcps = (gcps, dst_crs)
        with rasterio.open(tmp) as ds:
            reproject(source=rasterio.band(ds, 1), destination=dst_buf, dst_transform=dst_transform, dst_crs=dst_crs,
                      src_nodata=np.nan, dst_nodata=np.nan, resampling=Resampling.average,
                      SRC_METHOD="GCP_TPS", NUM_THREADS="ALL_CPUS")
        tmp.unlink(missing_ok=True)
        return
    with MemoryFile() as mem:
        with mem.open(driver="GTiff", height=h, width=w, count=1, dtype="float32", nodata=np.nan) as ds:
            ds.write(crop, 1)
            ds.gcps = (gcps, dst_crs)
            reproject(
                source=rasterio.band(ds, 1),
                destination=dst_buf,
                dst_transform=dst_transform,
                dst_crs=dst_crs,
                src_nodata=np.nan,
                dst_nodata=np.nan,
                resampling=Resampling.average,
                SRC_METHOD="GCP_TPS",
                NUM_THREADS="ALL_CPUS",
            )


def merge_into_mosaic(mosaic: np.ndarray, dst_buf: np.ndarray, rows: int = 1024) -> None:
    """Average where both are valid, else take the new value (row chunks keep temporaries small)."""
    for r0 in range(0, mosaic.shape[0], rows):
        _merge_chunk(mosaic[r0:r0 + rows], dst_buf[r0:r0 + rows])


def _merge_chunk(mosaic: np.ndarray, dst_buf: np.ndarray) -> None:
    fin_new = np.isfinite(dst_buf)
    if not np.any(fin_new):
        return
    fin_old = np.isfinite(mosaic)
    both = fin_old & fin_new
    only_new = (~fin_old) & fin_new
    mosaic[both] = 0.5 * (mosaic[both] + dst_buf[both])
    mosaic[only_new] = dst_buf[only_new]


def _render_patch_rgb(crop_vv: np.ndarray, crop_land: np.ndarray) -> Image.Image:
    c_valid = np.isfinite(crop_vv) & (crop_vv > 0)
    c_db = np.full(crop_vv.shape, -30.0, dtype=np.float32)
    c_db[c_valid] = 10.0 * np.log10(np.maximum(crop_vv[c_valid], 1e-7))
    c_norm = np.clip((c_db - (-30.0)) / 20.0, 0.0, 1.0)
    c_gray = (c_norm * 255.0).astype(np.uint8)
    ch, cw = crop_vv.shape
    c_rgb = np.zeros((ch, cw, 3), dtype=np.uint8)
    c_rgb[:, :] = (12, 18, 28)
    c_rgb[c_valid, 0] = c_gray[c_valid]
    c_rgb[c_valid, 1] = c_gray[c_valid]
    c_rgb[c_valid, 2] = np.clip(c_gray[c_valid].astype(np.int16) + 10, 0, 255).astype(np.uint8)
    c_rgb[c_valid & (c_db > -8.0)] = (255, 240, 180)
    c_rgb[crop_land] = (42, 52, 60)
    return Image.fromarray(c_rgb, mode="RGB")


def make_quicklook_png(
    vv: np.ndarray,
    dst_transform: Affine,
    dst_crs: str,
    land_core_mask: np.ndarray,
    out_png: Path,
    title: str,
    stats_text: str,
    custom_insets: list[tuple[str, tuple[float, float, float, float]]] | None = None,
) -> None:
    h, w = vv.shape
    step = 10
    sub = vv[::step, ::step]
    sub_land = land_core_mask[::step, ::step]
    sh, sw = sub.shape

    rgb = np.zeros((sh, sw, 3), dtype=np.uint8)
    rgb[:, :] = (12, 18, 28)
    valid = np.isfinite(sub) & (sub > 0)
    db = np.full(sub.shape, -32.0, dtype=np.float32)
    db[valid] = 10.0 * np.log10(np.maximum(sub[valid], 1e-7))
    norm = np.clip((db - (-32.0)) / 22.0, 0.0, 1.0)
    gray = (norm * 255.0).astype(np.uint8)
    bright = valid & (db > -10.0)
    rgb[valid, 0] = gray[valid]
    rgb[valid, 1] = gray[valid]
    rgb[valid, 2] = np.clip(gray[valid].astype(np.int16) + 8, 0, 255).astype(np.uint8)
    rgb[bright] = (255, 245, 200)
    rgb[sub_land] = (38, 46, 54)
    img = Image.fromarray(rgb, mode="RGB")

    inv_t = ~dst_transform
    to_utm = Transformer.from_crs("EPSG:4326", dst_crs, always_xy=True)

    inset_specs = []
    palette = [(0, 230, 255), (255, 195, 60), (140, 255, 140)]

    if custom_insets:
        for idx_i, (label, (west, south, east, north)) in enumerate(custom_insets):
            es, ns = to_utm.transform([west, east, east, west], [south, south, north, north])
            cols, rows = [], []
            for e, n in zip(es, ns):
                c_f, r_f = inv_t * (e, n)
                cols.append(c_f)
                rows.append(r_f)
            ic0 = max(0, int(math.floor(min(cols))))
            ic1 = min(w, int(math.ceil(max(cols))))
            ir0 = max(0, int(math.floor(min(rows))))
            ir1 = min(h, int(math.ceil(max(rows))))
            if ic1 > ic0 + 20 and ir1 > ir0 + 20:
                inset_specs.append((label, ir0, ic0, ir1, ic1, palette[idx_i % len(palette)]))

    if not inset_specs:
        hz_e, hz_n = to_utm.transform(56.45, 26.40)
        hz_c, hz_r = inv_t * (hz_e, hz_n)
        hz_r, hz_c = int(round(hz_r)), int(round(hz_c))
        half = 300
        ir0 = max(0, min(h - 2 * half, hz_r - half))
        ic0 = max(0, min(w - 2 * half, hz_c - half))
        inset_specs.append(("12x12 km zoom — Strait of Hormuz", ir0, ic0, ir0 + 2 * half, ic0 + 2 * half, palette[0]))

    pad = 24
    hdr_h = 54
    inset_col_w = 600
    gap = 32
    rendered_insets = []
    total_inset_h = 0
    for label, ir0, ic0, ir1, ic1, color in inset_specs:
        crop_img = _render_patch_rgb(vv[ir0:ir1, ic0:ic1], land_core_mask[ir0:ir1, ic0:ic1])
        cw, ch = crop_img.size
        max_h_each = max(280, (max(sh, 700) - gap * max(0, len(inset_specs) - 1)) // len(inset_specs))
        scale = min(inset_col_w / cw, max_h_each / ch)
        tw, th = max(1, int(round(cw * scale))), max(1, int(round(ch * scale)))
        crop_rs = crop_img.resize((tw, th), Image.Resampling.BILINEAR if scale < 1 else Image.Resampling.NEAREST)
        rendered_insets.append((label, ir0, ic0, ir1, ic1, color, crop_rs, tw, th))
        total_inset_h += th

    total_inset_h += gap * max(0, len(rendered_insets) - 1)
    canvas_w = sw + inset_col_w + pad * 3
    canvas_h = max(sh, total_inset_h) + hdr_h + pad * 2
    canvas = Image.new("RGB", (canvas_w, canvas_h), (16, 20, 26))
    canvas.paste(img, (pad, hdr_h + pad))
    draw = ImageDraw.Draw(canvas)
    draw.text((pad, 14), title, fill=(235, 242, 250))
    draw.text((pad, 34), stats_text, fill=(170, 205, 230))

    y_cur = hdr_h + pad
    for label, ir0, ic0, ir1, ic1, color, crop_rs, tw, th in rendered_insets:
        x_in = sw + pad * 2
        canvas.paste(crop_rs, (x_in, y_cur))
        draw.rectangle((x_in, y_cur, x_in + tw, y_cur + th), outline=color, width=2)
        draw.text((x_in, y_cur - 16), label, fill=color)
        bx0, by0 = pad + ic0 // step, hdr_h + pad + ir0 // step
        bx1, by1 = pad + ic1 // step, hdr_h + pad + ir1 // step
        draw.rectangle((bx0, by0, bx1, by1), outline=color, width=2)
        y_cur += th + gap

    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png)


def stac_fetch_pass_features(proc_bbox, date_str: str, orbit: int, direction: str) -> list[dict]:
    d0 = datetime.strptime(date_str, "%Y-%m-%d").replace(tzinfo=ROME_TZ)
    t_utc0 = (d0 - timedelta(hours=3)).astimezone(timezone.utc)
    t_utc1 = (d0 + timedelta(days=1, hours=3)).astimezone(timezone.utc)
    payload = {
        "collections": ["sentinel-1-grd"],
        "bbox": list(proc_bbox),
        "datetime": f"{t_utc0.strftime('%Y-%m-%dT%H:%M:%SZ')}/{t_utc1.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "limit": 100,
    }
    for attempt in range(6):
        r = requests.post(STAC_URL, json=payload, timeout=60)
        if r.status_code in (429, 500, 502, 503, 504) and attempt < 5:
            wait = float(r.headers.get("Retry-After") or (2.0 * (attempt + 1)))
            time.sleep(wait)
            continue
        r.raise_for_status()
        break
    cand = []
    proc_geom = box(*proc_bbox)
    for f in r.json().get("features", []):
        props = f.get("properties") or {}
        if str(props.get("sar:instrument_mode") or "").upper() != "IW":
            continue
        if int(props.get("sat:relative_orbit") or 0) != orbit:
            continue
        if str(props.get("sat:orbit_state") or "").upper() != direction:
            continue
        dt_s = datetime.fromisoformat((props.get("start_datetime") or props["datetime"]).replace("Z", "+00:00")).astimezone(ROME_TZ)
        if dt_s.strftime("%Y-%m-%d") != date_str:
            continue
        if shape(f["geometry"]).intersects(proc_geom):
            cand.append(f)
    return cand


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="", help="Study area config JSON (default config/v2/study_area.json)")
    ap.add_argument("--date", required=True, help="Calendar date in Europe/Rome, e.g. 2026-11-20")
    ap.add_argument("--orbit", type=int, required=True, help="Relative orbit number, e.g. 57 or 166")
    ap.add_argument("--direction", required=True, choices=["ASCENDING", "DESCENDING"])
    ap.add_argument("--pass-id", default=None, help="Optional pass_id override")
    ap.add_argument("--skip-quicklook", action="store_true")
    ap.add_argument(
        "--inset",
        action="append",
        default=[],
        help="Optional quicklook inset as 'Label:west,south,east,north' (repeatable)",
    )
    args = ap.parse_args(argv)

    P = _paths().ensure()
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8")) if args.config else study_area()
    proc_bbox = tuple(cfg["processing_bbox"])
    aoi_bbox = tuple(cfg["aoi_bbox"])
    dst_crs = cfg["crs"]
    res_m = float(cfg["resolution_m"])
    paths = cfg["paths"]
    core_tif = mask_path("landmask_core_20m_tif")

    custom_insets = []
    for raw_in in args.inset:
        lbl, coords = raw_in.split(":", 1)
        w_s, s_s, e_s, n_s = [float(x.strip()) for x in coords.split(",")]
        custom_insets.append((lbl.strip(), (w_s, s_s, e_s, n_s)))

    t_start = time.time()
    print(f"Partial-read run started: {rome_now()} for date={args.date} R{args.orbit} {args.direction} box={proc_bbox}", flush=True)

    to_utm = Transformer.from_crs("EPSG:4326", dst_crs, always_xy=True)
    to_wgs = Transformer.from_crs(dst_crs, "EPSG:4326", always_xy=True)
    sea_200m, sea_tr, sea_h, sea_w = build_sea_grid_200m(core_tif, proc_bbox, dst_crs)

    cand_feats = stac_fetch_pass_features(proc_bbox, args.date, args.orbit, args.direction)
    if not cand_feats:
        raise RuntimeError(f"No STAC COG features found for {args.date} R{args.orbit} {args.direction}")

    aoi_box = box(*aoi_bbox)
    proc_geom_4326 = box(*proc_bbox)
    uniq = {f["id"]: f for f in cand_feats}
    ordered = sorted(uniq.values(), key=lambda f: (0 if shape(f["geometry"]).intersects(aoi_box) else 1, f["id"]))

    feats = []
    covered = np.zeros((sea_h, sea_w), dtype=bool)
    for f in ordered:
        g_utm = transform_geom(shape(f["geometry"]).intersection(proc_geom_4326), to_utm)
        if g_utm.is_empty:
            continue
        sl_r = rasterize([(g_utm, 1)], out_shape=(sea_h, sea_w), transform=sea_tr, fill=0, dtype=np.uint8, all_touched=True) == 1
        new_cells = int((sl_r & sea_200m & (~covered)).sum())
        if new_cells >= 125:
            feats.append(f)
            covered |= (sl_r & sea_200m)
            print(f"  Keeping slice {f['id']} (adds ~{new_cells * 0.04:.1f} km2 sea)", flush=True)
        else:
            print(f"  Skipping slice {f['id']} (no additional sea >=5 km2 inside proc_bbox)", flush=True)

    feats.sort(key=lambda f: f["id"])
    if not feats:
        raise RuntimeError(f"No sea-contributing slices for {args.date} R{args.orbit} {args.direction}")

    plat = feats[0]["id"][:3].upper()
    dir_code = "ASC" if args.direction == "ASCENDING" else "DES"
    orb_code = f"R{args.orbit:03d}_{dir_code}"
    pass_id = args.pass_id or f"{args.date.replace('-', '')}_{plat}_{orb_code}"
    print(f"Pass ID: {pass_id} | {len(feats)} sea-contributing COG slice(s)", flush=True)

    orbit_grids = cfg.get("orbit_grids") or {}
    if orb_code in orbit_grids:
        og = orbit_grids[orb_code]
        dst_w = int(og["width"])
        dst_h = int(og["height"])
        tr = og["transform"]
        dst_transform = Affine(tr[0], tr[1], tr[2], tr[3], tr[4], tr[5])
        x_min, y_min, x_max, y_max = og["bbox_utm"]
        print(f"Using common orbit grid {orb_code}: {dst_w}x{dst_h}, origin=({x_min:.0f}, {y_max:.0f})", flush=True)
    else:
        swath_union = unary_union([shape(f["geometry"]) for f in feats]).intersection(proc_geom_4326)
        sw_utm = transform_geom(swath_union, to_utm)
        ux0, uy0, ux1, uy1 = sw_utm.bounds
        x_min = math.floor(ux0 / res_m) * res_m
        x_max = math.ceil(ux1 / res_m) * res_m
        y_min = math.floor(uy0 / res_m) * res_m
        y_max = math.ceil(uy1 / res_m) * res_m
        dst_w = int(round((x_max - x_min) / res_m))
        dst_h = int(round((y_max - y_min) / res_m))
        dst_transform = Affine(res_m, 0.0, x_min, 0.0, -res_m, y_max)
        print(f"Target grid {dst_crs} {res_m}m: {dst_w}x{dst_h}, origin=({x_min:.0f}, {y_max:.0f})", flush=True)

    tok = TokenManager()
    meta_dir = P.meta_dir(pass_id)
    meta_dir.mkdir(parents=True, exist_ok=True)

    proxy = RangeCountingProxy(tok)
    proxy.start()

    global LOWMEM_DIR
    if os.environ.get("MM_LOWMEM", "1") != "0":
        # Disk-backed working grids: ~4 GB of float32 grids live in page cache instead of anonymous RAM,
        # so a 7 GB GitHub runner can process a full pass. Values are identical to the in-RAM path.
        LOWMEM_DIR = str(P.processed / f"_tmp_{pass_id}")
        Path(LOWMEM_DIR).mkdir(parents=True, exist_ok=True)
        def _grid(name):
            a = np.memmap(Path(LOWMEM_DIR) / f"{name}.f32", dtype=np.float32, mode="w+", shape=(dst_h, dst_w))
            for r0 in range(0, dst_h, 2048):
                a[r0:r0 + 2048] = np.nan
            return a
        mosaic_vv, mosaic_vh, dst_buf = _grid("vv"), _grid("vh"), _grid("buf")
    else:
        mosaic_vv = np.full((dst_h, dst_w), np.nan, dtype=np.float32)
        mosaic_vh = np.full((dst_h, dst_w), np.nan, dtype=np.float32)
        dst_buf = np.full((dst_h, dst_w), np.nan, dtype=np.float32)
    slice_reports = []
    xml_bytes_total = 0
    full_tiff_bytes_total = 0
    full_zip_bytes_total = 0

    try:
        for feat in feats:
            pid = feat["id"]
            t_sl = time.time()
            assets = feat["assets"]
            zip_sz = int(assets.get("Product", {}).get("file:size") or 0)
            full_zip_bytes_total += zip_sz

            sl_xml_bytes = 0
            for akey in (
                "schema-product-vv", "schema-calibration-vv", "schema-noise-vv",
                "schema-product-vh", "schema-calibration-vh", "schema-noise-vh",
            ):
                href = assets[akey]["alternate"]["https"]["href"]
                out_xml = meta_dir / f"{pid}__{akey}.xml"
                if not out_xml.exists() or out_xml.stat().st_size < 500:
                    for attempt in range(4):
                        resp = requests.get(href, headers={"Authorization": f"Bearer {tok.get(force=(attempt > 0))}"}, timeout=60)
                        if resp.status_code in (401, 429, 500, 502, 503, 504) and attempt < 3:
                            time.sleep(1.5 * (attempt + 1))
                            continue
                        resp.raise_for_status()
                        out_xml.write_bytes(resp.content)
                        break
                sl_xml_bytes += out_xml.stat().st_size
            xml_bytes_total += sl_xml_bytes

            n_lines, n_samples, grid_lines, grid_pix, lon_grid, lat_grid, h_grid, inc_grid = parse_geolocation_grid(
                meta_dir / f"{pid}__schema-product-vv.xml"
            )
            cal_vv = build_sigma0_lut_interp(meta_dir / f"{pid}__schema-calibration-vv.xml")
            cal_vh = build_sigma0_lut_interp(meta_dir / f"{pid}__schema-calibration-vh.xml")
            nr_vv, na_vv = build_noise_interps(meta_dir / f"{pid}__schema-noise-vv.xml")
            nr_vh, na_vh = build_noise_interps(meta_dir / f"{pid}__schema-noise-vh.xml")

            vv_url = proxy.register(f"{pid}_vv.tiff", assets["vv"]["alternate"]["https"]["href"])
            vh_url = proxy.register(f"{pid}_vh.tiff", assets["vh"]["alternate"]["https"]["href"])

            with rasterio.Env(CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tiff,.tif", GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
                with rasterio.open(vv_url) as s_vv:
                    bh, bw = s_vv.block_shapes[0]
                    w, h = s_vv.width, s_vv.height
                with rasterio.open(vh_url) as s_vh:
                    assert s_vh.width == w and s_vh.height == h

            full_vv = proxy.size_cache.get(assets["vv"]["alternate"]["https"]["href"], 0)
            full_vh = proxy.size_cache.get(assets["vh"]["alternate"]["https"]["href"], 0)
            full_tiff_bytes_total += full_vv + full_vh

            block_mask = compute_sea_blocks_fast(
                w, h, bh, bw, grid_lines, grid_pix, lon_grid, lat_grid, sea_200m, sea_tr, to_utm
            )
            n_sea = int(block_mask.sum())
            n_tot = int(block_mask.size)
            print(f"\nSlice {pid}: {n_sea}/{n_tot} blocks ({100*n_sea/n_tot:.1f}%) sea-intersecting", flush=True)
            if n_sea == 0:
                continue

            t_rd = time.time()
            vv_crop, r_off, c_off, n_runs = read_and_calibrate_sea_crop(
                vv_url, block_mask, bh, bw, cal_vv, nr_vv, na_vv
            )
            dt_rd = time.time() - t_rd
            # Geocode VV before reading VH, so only one polarisation crop is in memory at a time.
            t_geo = time.time()
            gcps = build_geoid_corrected_gcps(
                r_off, c_off, grid_lines, grid_pix, lon_grid, lat_grid, h_grid, inc_grid, dst_crs
            )
            geocode_single_band_into(vv_crop, gcps, dst_buf, dst_transform, dst_crs)
            del vv_crop
            merge_into_mosaic(mosaic_vv, dst_buf)
            gc.collect()
            dt_geo = time.time() - t_geo
            t_rd = time.time()
            vh_crop, r_off2, c_off2, _ = read_and_calibrate_sea_crop(
                vh_url, block_mask, bh, bw, cal_vh, nr_vh, na_vh
            )
            assert r_off == r_off2 and c_off == c_off2
            dt_rd += time.time() - t_rd

            rx_vv = proxy.bytes_by_key[f"{pid}_vv.tiff"]
            rx_vh = proxy.bytes_by_key[f"{pid}_vh.tiff"]
            print(
                f"  Read+cal in {dt_rd:.1f}s ({n_runs} runs): VV {rx_vv/1e6:.1f}/{full_vv/1e6:.1f} MB "
                f"({100*rx_vv/max(full_vv,1):.1f}%), VH {rx_vh/1e6:.1f}/{full_vh/1e6:.1f} MB ({100*rx_vh/max(full_vh,1):.1f}%)",
                flush=True,
            )

            t_geo = time.time()
            geocode_single_band_into(vh_crop, gcps, dst_buf, dst_transform, dst_crs)
            del vh_crop
            merge_into_mosaic(mosaic_vh, dst_buf)
            gc.collect()
            dt_geo += time.time() - t_geo
            print(f"  Geocoded in {dt_geo:.1f}s", flush=True)

            slice_reports.append({
                "product_id": pid,
                "blocks_sea": n_sea,
                "blocks_total": n_tot,
                "runs": n_runs,
                "full_zip_bytes": zip_sz,
                "full_vv_bytes": full_vv,
                "full_vh_bytes": full_vh,
                "rx_vv_bytes": rx_vv,
                "rx_vh_bytes": rx_vh,
                "reqs_vv": proxy.reqs_by_key[f"{pid}_vv.tiff"],
                "reqs_vh": proxy.reqs_by_key[f"{pid}_vh.tiff"],
                "xml_bytes": sl_xml_bytes,
                "read_cal_sec": round(dt_rd, 2),
                "geocode_sec": round(dt_geo, 2),
                "total_slice_sec": round(time.time() - t_sl, 2),
            })
    finally:
        proxy.stop()

    del dst_buf
    gc.collect()

    t_msk = time.time()
    # Read matching window from pre-rasterized 20m core mask (boundless=True handles curved edges safely)
    with rasterio.open(core_tif) as msrc:
        c_off_m = int(round((dst_transform.c - msrc.transform.c) / msrc.transform.a))
        r_off_m = int(round((dst_transform.f - msrc.transform.f) / msrc.transform.e))
        win_m = Window(c_off_m, r_off_m, dst_w, dst_h)
        land_core_mask = (msrc.read(1, window=win_m, boundless=True, fill_value=0) == 1)

    mosaic_vv[land_core_mask] = np.nan
    mosaic_vh[land_core_mask] = np.nan

    proc_utm = transform_geom(shapely.segmentize(proc_geom_4326, 0.02), to_utm)
    outside_proc = ~rasterize(
        [(proc_utm, 1)],
        out_shape=(dst_h, dst_w),
        transform=dst_transform,
        fill=0,
        dtype=np.uint8,
        all_touched=True,
    ).astype(bool)
    mosaic_vv[outside_proc] = np.nan
    mosaic_vh[outside_proc] = np.nan
    print(f"Land mask applied in {time.time() - t_msk:.1f}s", flush=True)

    out_dir = P.processed
    out_dir.mkdir(parents=True, exist_ok=True)
    out_cog = out_dir / f"{pass_id}_sea_sigma0_20m.tif"
    tmp_cog = out_dir / f"{pass_id}_sea_sigma0_20m.tif.part"
    if tmp_cog.exists():
        tmp_cog.unlink()

    t_wr = time.time()
    profile = {
        "driver": "GTiff",
        "height": dst_h,
        "width": dst_w,
        "count": 2,
        "dtype": "float32",
        "crs": dst_crs,
        "transform": dst_transform,
        "nodata": np.nan,
        "tiled": True,
        "blockxsize": 512,
        "blockysize": 512,
        "compress": "ZSTD",
        "predictor": 2,
        "BIGTIFF": "IF_SAFER",
    }
    with rasterio.open(tmp_cog, "w", **profile) as dst:
        dst.write(mosaic_vv, 1)
        dst.write(mosaic_vh, 2)
        dst.set_band_description(1, "VV_sigma0_linear")
        dst.set_band_description(2, "VH_sigma0_linear")
        dst.update_tags(
            PRODUCT="Maritime Environmental Monitor",
            PASS_ID=pass_id,
            STUDY_NAME=cfg["study_name"],
            PROCESSING_BBOX=",".join(str(v) for v in proc_bbox),
            CALIBRATION="sigma0-ellipsoid_noise-removed_geoid-corrected" if GEOID_STATUS["applied"] else "sigma0-ellipsoid_noise-removed_NO-geoid",
            LAND_MASK="mask_v2_core_expanded",
            CREATED_ROME=rome_now(),
        )
        dst.build_overviews([2, 4, 8, 16], Resampling.average)
        dst.update_tags(ns="rio_overview", resampling="average")
    tmp_cog.replace(out_cog)
    print(f"Wrote COG {out_cog} ({out_cog.stat().st_size/1e6:.1f} MB) in {time.time() - t_wr:.1f}s", flush=True)

    grid_lons, grid_lats = to_wgs.transform(
        [x_min, x_max, x_max, x_min],
        [y_min, y_min, y_max, y_max],
    )
    # Report statistics in row chunks (same every-10th / every-16th global subsampling as before, low memory)
    vr_l, vc_l, sv_l = [], [], []
    n_fin = n_pos = 0
    n_valid_px = 0
    for r0 in range(0, dst_h, 1024):
        blk = np.asarray(mosaic_vv[r0:r0 + 1024])
        rr, cc = np.where(np.isfinite(blk))
        k0 = (-n_fin) % 10
        vr_l.append(rr[k0::10] + r0); vc_l.append(cc[k0::10]); n_fin += rr.size
        pos = blk[np.isfinite(blk) & (blk > 0)]
        k1 = (-n_pos) % 16
        sv_l.append(pos[k1::16]); n_pos += pos.size
    n_valid_px = n_pos
    vr = np.concatenate(vr_l); vc = np.concatenate(vc_l)
    ve, vn = dst_transform * (vc + 0.5, vr + 0.5)
    vlons, vlats = to_wgs.transform(ve, vn)
    sea_db = 10.0 * np.log10(np.concatenate(sv_l))
    p2, p50, p99 = [round(float(x), 2) for x in np.percentile(sea_db, [2, 50, 99])]

    rx_tiff_total = sum(s["rx_vv_bytes"] + s["rx_vh_bytes"] for s in slice_reports)
    rx_all_total = rx_tiff_total + xml_bytes_total
    saved_vs_tiffs = 1.0 - (rx_all_total / max(full_tiff_bytes_total, 1))
    saved_vs_zip = 1.0 - (rx_all_total / max(full_zip_bytes_total, 1))
    total_sec = time.time() - t_start

    stats_str = (
        f"Transferred {rx_all_total/1e6:.0f} MB vs {full_tiff_bytes_total/1e6:.0f} MB COG TIFFs "
        f"({100*saved_vs_tiffs:.1f}% saved) | {total_sec:.0f}s | sea VV p2/p50/p99 = {p2}/{p50}/{p99} dB"
    )
    print("\n" + stats_str, flush=True)

    ql_path = P.logs / f"quicklook_{pass_id}_step2a.png"
    if not args.skip_quicklook:
        make_quicklook_png(
            mosaic_vv, dst_transform, dst_crs, land_core_mask, ql_path,
            f"Maritime Environmental Monitor — {pass_id} (sea-only COG partial read, 20 m {dst_crs})",
            stats_str,
            custom_insets=custom_insets or None,
        )
        print(f"Quicklook saved: {ql_path}", flush=True)

    report = {
        "pass_id": pass_id,
        "study_name": cfg["study_name"],
        "processing_bbox": list(proc_bbox),
        "common_orbit_grid": orb_code in orbit_grids,
        "date_rome": args.date,
        "relative_orbit": args.orbit,
        "orbit_direction": args.direction,
        "platform": plat,
        "finished_rome": rome_now(),
        "elapsed_sec": round(total_sec, 1),
        "output_cog": str(out_cog),
        "output_cog_bytes": out_cog.stat().st_size,
        "grid": {
            "crs": dst_crs,
            "resolution_m": res_m,
            "width": dst_w,
            "height": dst_h,
            "transform": list(dst_transform)[:6],
            "grid_bbox_wgs84": [round(float(min(grid_lons)), 4), round(float(min(grid_lats)), 4), round(float(max(grid_lons)), 4), round(float(max(grid_lats)), 4)],
            "valid_sea_bbox_wgs84": [round(float(vlons.min()), 4), round(float(vlats.min()), 4), round(float(vlons.max()), 4), round(float(vlats.max()), 4)],
            "sea_valid_px": int(n_valid_px),
            "sea_area_km2": round(n_valid_px * (res_m * res_m) / 1e6, 1),
            "sea_vv_db_p2_p50_p99": [p2, p50, p99],
        },
        "transfer": {
            "full_cog_zip_bytes": full_zip_bytes_total,
            "full_cog_tiffs_bytes": full_tiff_bytes_total,
            "rx_tiff_bytes": rx_tiff_total,
            "xml_bytes": xml_bytes_total,
            "rx_total_bytes": rx_all_total,
            "saved_pct_vs_tiffs": round(100.0 * saved_vs_tiffs, 1),
            "saved_pct_vs_zip": round(100.0 * saved_vs_zip, 1),
            "slices": slice_reports,
        },
        "quicklook_png": str(ql_path) if not args.skip_quicklook else None,
        "geoid_corrected": GEOID_STATUS["applied"],
    }
    if LOWMEM_DIR is not None:
        del mosaic_vv, mosaic_vh
        import shutil
        shutil.rmtree(LOWMEM_DIR, ignore_errors=True)
    rep_path = P.logs / f"step2a_report_{pass_id}.json"
    rep_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
