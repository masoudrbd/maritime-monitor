#!/usr/bin/env python3
"""Pick and pre-render a Sentinel-2 true-colour mosaic for each radar pass.

Source: Element84 Earth Search STAC collection sentinel-2-l2a (public AWS COGs).
No openEO, no credits. Search ±7 days, keep scene cloud cover ≤ 20%, then
(if cheap) estimate cloud over the AOI from the SCL band at a coarse overview.
Prefer the date closest to the radar mid-time. Write a downsampled WebP and a
sidecar JSON. Resume from existing files.

Credit on the page: "Contains modified Copernicus Sentinel data".

Vendored from slicks/simple_pipeline/fetch_s2_optical.py (selection rule and EPSG:3857 mosaic unchanged);
the batch main() with box paths was removed and the mosaic cache moved to the work directory.
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

os.environ.setdefault("AWS_NO_SIGN_REQUEST", "YES")
os.environ.setdefault("GDAL_DISABLE_READDIR_ON_OPEN", "EMPTY_DIR")
os.environ.setdefault("GDAL_HTTP_MERGE_CONSECUTIVE_RANGES", "YES")
os.environ.setdefault("CPL_VSIL_CURL_ALLOWED_EXTENSIONS", ".tif")
os.environ.setdefault("GDAL_HTTP_MAX_RETRY", "3")
os.environ.setdefault("GDAL_HTTP_RETRY_DELAY", "2")

import rasterio
from rasterio.enums import Resampling
from rasterio.warp import reproject, transform_bounds
from rasterio.transform import from_bounds
from shapely.geometry import box, shape
from PIL import Image

STAC = "https://earth-search.aws.element84.com/v1/search"
COLLECTION = "sentinel-2-l2a"
AOI = [54.2, 25.0, 58.5, 27.6]  # legacy processing bbox (west,south,east,north)
# Optional per-pass footprints JSON (list of {pass_id, valid_wgs:{west,south,east,north}})
FOOTPRINT_PAD_DEG = 0.02
SCENE_CLOUD_MAX = 20.0
AOI_CLOUD_MAX = 20.0
MIN_AOI_COVERAGE = 0.40
WINDOW_DAYS = 7
MAX_SIDE = 2560
SCL_CLOUD = {8, 9, 10}  # medium cloud, high cloud, thin cirrus
UA = "MaritimeEnvironmentalMonitor/1.0 (research; Copernicus Sentinel-2)"


def rome_label(iso: str) -> str:
    from zoneinfo import ZoneInfo
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(ZoneInfo("Europe/Rome"))
    return dt.strftime("%d %b %Y")


def parse_utc(iso: str) -> datetime:
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone(timezone.utc)


def gap_phrase(radar: datetime, s2: datetime) -> str:
    # Compare calendar dates in UTC
    d = (s2.date() - radar.date()).days
    if d == 0:
        return "same day as radar"
    n = abs(d)
    unit = "day" if n == 1 else "days"
    return f"{n} {unit} {'after' if d > 0 else 'before'} radar"


def optical_label(s2_iso: str, radar: datetime, s2: datetime) -> str:
    return f"Optical: Sentinel-2, {rome_label(s2_iso)} ({gap_phrase(radar, s2)})"


def stac_search(bbox, start, end, cloud_max):
    body = {
        "collections": [COLLECTION],
        "bbox": bbox,
        "datetime": f"{start.strftime('%Y-%m-%dT%H:%M:%SZ')}/{end.strftime('%Y-%m-%dT%H:%M:%SZ')}",
        "query": {"eo:cloud_cover": {"lte": cloud_max}},
        "limit": 100,
    }
    items = []
    url = STAC
    payload = body
    seen = 0
    while url:
        data = json.dumps(payload).encode() if payload is not None else None
        method = "POST" if data is not None else "GET"
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json", "User-Agent": UA},
            method=method,
        )
        with urllib.request.urlopen(req, timeout=60) as r:
            fc = json.loads(r.read().decode())
        batch = fc.get("features") or []
        items.extend(batch)
        seen += 1
        if seen > 20:
            break
        nxt = None
        nxt_body = None
        for link in fc.get("links") or []:
            if link.get("rel") == "next":
                nxt = link.get("href")
                if link.get("body"):
                    nxt_body = link["body"]
                break
        if not nxt or not batch:
            break
        url, payload = nxt, nxt_body
    return items


def vsicurl(href: str) -> str:
    if href.startswith("/vsicurl/"):
        return href
    return "/vsicurl/" + href


def aoi_coverage(items, aoi_bbox) -> float:
    aoi = box(*aoi_bbox)
    u = None
    for it in items:
        g = shape(it["geometry"])
        u = g if u is None else u.union(g)
    if u is None:
        return 0.0
    inter = u.intersection(aoi)
    return float(inter.area / aoi.area) if aoi.area else 0.0


def aoi_cloud_from_scl(items, aoi_bbox) -> float | None:
    """Coarse SCL sample over the AOI. Returns % cloud or None if unreadable."""
    west, south, east, north = aoi_bbox
    w, h = 200, 140
    dest = np.zeros((h, w), dtype=np.uint8)
    filled = np.zeros((h, w), dtype=bool)
    transform = from_bounds(west, south, east, north, w, h)
    dst_crs = "EPSG:4326"
    ok = False
    for it in items:
        href = (it.get("assets") or {}).get("scl", {}).get("href")
        if not href:
            continue
        try:
            with rasterio.Env(AWS_NO_SIGN_REQUEST="YES", GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
                with rasterio.open(vsicurl(href)) as src:
                    src_b = transform_bounds(src.crs, dst_crs, *src.bounds)
                    if src_b[2] < west or src_b[0] > east or src_b[3] < south or src_b[1] > north:
                        continue
                    tmp = np.zeros((h, w), dtype=np.uint8)
                    reproject(
                        source=rasterio.band(src, 1),
                        destination=tmp,
                        src_transform=src.transform,
                        src_crs=src.crs,
                        dst_transform=transform,
                        dst_crs=dst_crs,
                        resampling=Resampling.mode,
                    )
                    mask = (tmp > 0) & ~filled
                    dest[mask] = tmp[mask]
                    filled |= mask
                    ok = True
        except Exception as e:
            print(f"    scl read failed {it.get('id')}: {e}", flush=True)
            continue
    if not ok or filled.sum() < 50:
        return None
    cloudy = np.isin(dest, list(SCL_CLOUD)) & filled
    return float(100.0 * cloudy.sum() / filled.sum())


def mosaic_visual(items, aoi_bbox, max_side=MAX_SIDE) -> tuple[np.ndarray, dict]:
    west, south, east, north = aoi_bbox
    aspect = (east - west) / max(north - south, 1e-6)
    if aspect >= 1:
        width, height = max_side, max(32, int(round(max_side / aspect)))
    else:
        height, width = max_side, max(32, int(round(max_side * aspect)))
    dest = np.zeros((3, height, width), dtype=np.uint8)
    filled = np.zeros((height, width), dtype=bool)
    transform = from_bounds(west, south, east, north, width, height)
    dst_crs = "EPSG:4326"
    used = []
    for it in items:
        href = (it.get("assets") or {}).get("visual", {}).get("href")
        if not href:
            continue
        try:
            with rasterio.Env(AWS_NO_SIGN_REQUEST="YES", GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
                with rasterio.open(vsicurl(href)) as src:
                    tmp = np.zeros((3, height, width), dtype=np.uint8)
                    for b in range(1, 4):
                        reproject(
                            source=rasterio.band(src, b),
                            destination=tmp[b - 1],
                            src_transform=src.transform,
                            src_crs=src.crs,
                            dst_transform=transform,
                            dst_crs=dst_crs,
                            resampling=Resampling.bilinear,
                        )
                    pix = tmp.max(axis=0) > 0
                    mask = pix & ~filled
                    dest[:, mask] = tmp[:, mask]
                    filled |= mask
                    used.append(it["id"])
                    print(f"    mosaic {it['id']} +{int(mask.sum())} px", flush=True)
        except Exception as e:
            print(f"    visual failed {it.get('id')}: {e}", flush=True)
            continue
    coverage = float(filled.mean())
    meta = {
        "width": width,
        "height": height,
        "bounds": {"west": west, "south": south, "east": east, "north": north, "crs": "EPSG:4326"},
        "tiles_used": used,
        "pixel_coverage": round(coverage, 3),
    }
    return dest, meta


def mosaic_visual_3857(items, aoi_bbox, max_side=MAX_SIDE) -> tuple:
    """True-colour mosaic in EPSG:3857 so OpenLayers ImageStatic is georeferenced correctly."""
    from pyproj import Transformer
    to3857 = Transformer.from_crs(4326, 3857, always_xy=True)
    west, south, east, north = aoi_bbox
    x0, y0 = to3857.transform(west, south)
    x1, y1 = to3857.transform(east, north)
    width_m, height_m = x1 - x0, y1 - y0
    if width_m >= height_m:
        width, height = max_side, max(32, int(round(max_side * height_m / width_m)))
    else:
        height, width = max_side, max(32, int(round(max_side * width_m / height_m)))
    dest = np.zeros((3, height, width), dtype=np.uint8)
    filled = np.zeros((height, width), dtype=bool)
    transform = from_bounds(x0, y0, x1, y1, width, height)
    dst_crs = "EPSG:3857"
    used = []
    for it in items:
        href = (it.get("assets") or {}).get("visual", {}).get("href")
        if not href:
            continue
        try:
            with rasterio.Env(AWS_NO_SIGN_REQUEST="YES", GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
                with rasterio.open(vsicurl(href)) as src:
                    tmp = np.zeros((3, height, width), dtype=np.uint8)
                    for b in range(1, 4):
                        reproject(
                            source=rasterio.band(src, b),
                            destination=tmp[b - 1],
                            src_transform=src.transform,
                            src_crs=src.crs,
                            dst_transform=transform,
                            dst_crs=dst_crs,
                            resampling=Resampling.bilinear,
                        )
                    pix = tmp.max(axis=0) > 0
                    mask = pix & ~filled
                    dest[:, mask] = tmp[:, mask]
                    filled |= mask
                    used.append(it["id"])
                    print(f"    mosaic {it['id']} +{int(mask.sum())} px", flush=True)
        except Exception as e:
            print(f"    visual failed {it.get('id')}: {e}", flush=True)
            continue
    coverage = float(filled.mean())
    meta = {
        "width": width,
        "height": height,
        "crs": "EPSG:3857",
        "bounds": {"west": west, "south": south, "east": east, "north": north, "crs": "EPSG:4326"},
        "bounds_3857": [x0, y0, x1, y1],
        "tiles_used": used,
        "pixel_coverage": round(coverage, 3),
    }
    return dest, meta


def choose_date(items, radar_dt, aoi_bbox):
    by_date = {}
    for it in items:
        dt = parse_utc(it["properties"]["datetime"])
        key = dt.date().isoformat()
        by_date.setdefault(key, []).append(it)
    ranked = sorted(by_date.items(), key=lambda kv: abs((parse_utc(kv[1][0]["properties"]["datetime"]) - radar_dt).total_seconds()))
    attempts = []
    for day, group in ranked:
        cov = aoi_coverage(group, aoi_bbox)
        scene_cloud = float(np.median([it["properties"].get("eo:cloud_cover") or 0 for it in group]))
        rec = {
            "date": day,
            "n_tiles": len(group),
            "aoi_coverage": round(cov, 3),
            "scene_cloud_pct": round(scene_cloud, 2),
            "aoi_cloud_pct": None,
            "accepted": False,
            "reason": "",
        }
        if cov < MIN_AOI_COVERAGE:
            rec["reason"] = f"aoi_coverage {cov:.2f} < {MIN_AOI_COVERAGE}"
            attempts.append(rec)
            continue
        aoi_cloud = aoi_cloud_from_scl(group, aoi_bbox)
        rec["aoi_cloud_pct"] = None if aoi_cloud is None else round(aoi_cloud, 2)
        if aoi_cloud is not None and aoi_cloud > AOI_CLOUD_MAX:
            rec["reason"] = f"aoi_cloud {aoi_cloud:.1f}% > {AOI_CLOUD_MAX}%"
            attempts.append(rec)
            continue
        rec["accepted"] = True
        rec["reason"] = "ok"
        attempts.append(rec)
        return group, rec, attempts
    return None, None, attempts



def load_footprints(path: Path | None) -> dict:
    """pass_id -> [west,south,east,north] padded valid footprint, else legacy AOI."""
    out = {}
    if path is None or not path.exists():
        return out
    data = json.loads(path.read_text())
    rows = data if isinstance(data, list) else data.get("passes") or data
    if isinstance(rows, dict):
        rows = [{"pass_id": k, **v} for k, v in rows.items()]
    for r in rows:
        pid = r.get("pass_id")
        v = r.get("valid_wgs") or r.get("raster_wgs") or r.get("bounds")
        if not pid or not v:
            continue
        west, south = float(v["west"]) - FOOTPRINT_PAD_DEG, float(v["south"]) - FOOTPRINT_PAD_DEG
        east, north = float(v["east"]) + FOOTPRINT_PAD_DEG, float(v["north"]) + FOOTPRINT_PAD_DEG
        out[pid] = [west, south, east, north]
    return out


def process_pass(pid: str, t_mid: str, out_dir: Path, overwrite=False, aoi=None) -> dict:
    aoi = list(aoi or AOI)
    dest_img = out_dir / pid / "optical_s2.webp"
    dest_js = out_dir / pid / "optical_s2.json"
    if dest_img.exists() and dest_js.exists() and not overwrite:
        meta = json.loads(dest_js.read_text())
        crs = (meta.get("bounds") or {}).get("crs") or meta.get("crs")
        b = meta.get("bounds") or {}
        same = (
            crs == "EPSG:3857" or meta.get("crs") == "EPSG:3857"
        ) and b and all(
            abs(float(b[k]) - float(v)) < 0.03
            for k, v in zip(("west", "south", "east", "north"), aoi)
            if k in b
        )
        if same:
            meta["status"] = meta.get("status") or "exists"
            print(f"{pid}: existing 3857 mosaic, skip", flush=True)
            return meta
        print(f"{pid}: existing mosaic is outdated (crs={crs}), remaking", flush=True)
    radar = parse_utc(t_mid)
    start, end = radar - timedelta(days=WINDOW_DAYS), radar + timedelta(days=WINDOW_DAYS)
    print(f"{pid}: search {start.date()} .. {end.date()} bbox={['%.3f'%x for x in aoi]}", flush=True)
    items = stac_search(aoi, start, end, SCENE_CLOUD_MAX)
    print(f"  {len(items)} items with scene cloud ≤ {SCENE_CLOUD_MAX}%", flush=True)
    if not items:
        meta = {
            "pass_id": pid,
            "status": "fallback_esri",
            "reason": "no_s2_items_within_7d_cloud20",
            "radar_utc": t_mid,
        }
        dest_js.parent.mkdir(parents=True, exist_ok=True)
        dest_js.write_text(json.dumps(meta, indent=2))
        return meta
    group, chosen, attempts = choose_date(items, radar, aoi)
    if group is None:
        meta = {
            "pass_id": pid,
            "status": "fallback_esri",
            "reason": "no_date_passed_coverage_or_aoi_cloud",
            "radar_utc": t_mid,
            "attempts": attempts,
        }
        dest_js.parent.mkdir(parents=True, exist_ok=True)
        dest_js.write_text(json.dumps(meta, indent=2))
        return meta
    print(f"  chosen {chosen['date']} coverage={chosen['aoi_coverage']} scene_cloud={chosen['scene_cloud_pct']} aoi_cloud={chosen['aoi_cloud_pct']}", flush=True)
    from .settings import paths as _paths
    cache_dir = _paths().work / "s2_mosaic_cache_3857"  # scratch, never uploaded
    cache_key = "{}_{:.3f}_{:.3f}_{:.3f}_{:.3f}".format(chosen["date"], *aoi)
    cache_img = cache_dir / f"{cache_key}.webp"
    cache_js = cache_dir / f"{cache_key}.json"
    if cache_img.exists() and cache_js.exists():
        print(f"  reuse cached 3857 mosaic {cache_key}", flush=True)
        mmeta = json.loads(cache_js.read_text())
        dest_img.parent.mkdir(parents=True, exist_ok=True)
        dest_img.write_bytes(cache_img.read_bytes())
        arr = None
    else:
        arr, mmeta = mosaic_visual_3857(group, aoi)
    if mmeta["pixel_coverage"] < 0.15:
        meta = {
            "pass_id": pid,
            "status": "fallback_esri",
            "reason": "mosaic_pixel_coverage_too_low",
            "radar_utc": t_mid,
            "chosen": chosen,
            "mosaic": mmeta,
            "attempts": attempts,
        }
        dest_js.parent.mkdir(parents=True, exist_ok=True)
        dest_js.write_text(json.dumps(meta, indent=2))
        return meta
    dest_img.parent.mkdir(parents=True, exist_ok=True)
    if arr is not None:
        rgb = np.transpose(arr, (1, 2, 0))
        alpha = np.where(rgb.max(axis=2) > 0, 255, 0).astype(np.uint8)
        Image.fromarray(np.dstack([rgb, alpha]), mode="RGBA").save(dest_img, "WEBP", quality=82, method=4)
        cache_dir.mkdir(parents=True, exist_ok=True)
        cache_img.write_bytes(dest_img.read_bytes())
        cache_js.write_text(json.dumps(mmeta, indent=2))
    elif not dest_img.exists():
        raise RuntimeError("cache reuse failed: missing image")
    s2_dt = parse_utc(group[0]["properties"]["datetime"])
    # use the median acquisition time of the group
    times = sorted(parse_utc(it["properties"]["datetime"]) for it in group)
    s2_dt = times[len(times) // 2]
    s2_iso = s2_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    gap_days = (s2_dt.date() - radar.date()).days
    meta = {
        "pass_id": pid,
        "status": "ok",
        "radar_utc": t_mid if t_mid.endswith("Z") else t_mid + "Z",
        "s2_utc": s2_iso,
        "s2_date": chosen["date"],
        "s2_date_rome": rome_label(s2_iso),
        "gap_days": gap_days,
        "gap_phrase": gap_phrase(radar, s2_dt),
        "label": optical_label(s2_iso, radar, s2_dt),
        "scene_cloud_pct": chosen["scene_cloud_pct"],
        "aoi_cloud_pct": chosen["aoi_cloud_pct"],
        "aoi_coverage": chosen["aoi_coverage"],
        "file": f"{pid}/optical_s2.webp",
        "crs": mmeta.get("crs", "EPSG:3857"),
        "bounds": mmeta["bounds"],
        "bounds_3857": mmeta.get("bounds_3857"),
        "width": mmeta["width"],
        "height": mmeta["height"],
        "bytes": dest_img.stat().st_size,
        "tiles": mmeta["tiles_used"],
        "pixel_coverage": mmeta["pixel_coverage"],
        "collection": COLLECTION,
        "stac": "https://earth-search.aws.element84.com/v1",
        "credit": "Contains modified Copernicus Sentinel data",
        "attempts": attempts,
    }
    dest_js.write_text(json.dumps(meta, indent=2))
    print(f"  wrote {dest_img} ({dest_img.stat().st_size} bytes)", flush=True)
    return meta
