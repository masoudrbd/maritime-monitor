"""Land masking using Natural Earth 10m polygons + coastal dilation buffer."""

from __future__ import annotations

import json
import urllib.request
from pathlib import Path

import numpy as np
from affine import Affine
from pyproj import CRS, Transformer
from rasterio.features import rasterize
from shapely.geometry import box, shape
from shapely.ops import transform as shapely_transform

from .config import DEFAULT_LAND_MASK_PATH

NE_10M_URL = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_land.geojson"
PERSIAN_GULF_MASK_BOUNDS = (46.0, 22.0, 61.0, 32.0)


def _ensure_land_geojson(land_mask_path: Path, bounds_wgs84: tuple[float, float, float, float]) -> Path:
    """Use bundled Persian Gulf NE 10m mask if inside bounds; otherwise cache full NE 10m land."""
    minx, miny, maxx, maxy = bounds_wgs84
    g0, g1, g2, g3 = PERSIAN_GULF_MASK_BOUNDS
    inside_gulf = (minx >= g0 and miny >= g1 and maxx <= g2 and maxy <= g3)
    if inside_gulf or land_mask_path != DEFAULT_LAND_MASK_PATH:
        if not land_mask_path.exists():
            raise FileNotFoundError(f"Land mask GeoJSON not found: {land_mask_path}")
        return land_mask_path

    # Custom AOI outside Persian Gulf: check/download global Natural Earth 10m land once
    global_cache = land_mask_path.parent / "ne_10m_land_cache.geojson"
    if not global_cache.exists():
        req = urllib.request.Request(NE_10M_URL, headers={"User-Agent": "gulfwatch-maritime/0.1"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            global_cache.write_bytes(resp.read())
    return global_cache


def build_ocean_mask(
    width: int,
    height: int,
    transform: Affine,
    crs: CRS | str,
    land_mask_path: Path = DEFAULT_LAND_MASK_PATH,
    coastal_buffer_m: float = 350.0,
) -> np.ndarray:
    """Return boolean mask (height, width) where True = open ocean, False = buffered land."""
    crs_obj = CRS.from_user_input(crs)
    xs = [transform.c, transform.c + width * transform.a]
    ys = [transform.f, transform.f + height * transform.e]
    min_x, max_x = min(xs), max(xs)
    min_y, max_y = min(ys), max(ys)

    to_wgs = Transformer.from_crs(crs_obj, CRS.from_epsg(4326), always_xy=True)
    to_grid = Transformer.from_crs(CRS.from_epsg(4326), crs_obj, always_xy=True)

    corners_lon, corners_lat = to_wgs.transform(
        [min_x, max_x, max_x, min_x],
        [min_y, min_y, max_y, max_y],
    )
    pad_deg = 0.25
    bounds_wgs = (
        min(corners_lon) - pad_deg,
        min(corners_lat) - pad_deg,
        max(corners_lon) + pad_deg,
        max(corners_lat) + pad_deg,
    )
    mask_file = _ensure_land_geojson(land_mask_path, bounds_wgs)

    with open(mask_file, encoding="utf-8") as f:
        gj = json.load(f)

    query_box = box(*bounds_wgs)
    projected_geoms = []
    for feat in gj.get("features", []):
        geom_raw = feat.get("geometry")
        if not geom_raw:
            continue
        geom = shape(geom_raw)
        if not geom.intersects(query_box):
            continue
        clipped = geom.intersection(query_box)
        if clipped.is_empty:
            continue
        proj = shapely_transform(to_grid.transform, clipped)
        if coastal_buffer_m > 0:
            if crs_obj.is_geographic:
                buf_deg = coastal_buffer_m / 111_320.0
                proj = proj.buffer(buf_deg)
            else:
                proj = proj.buffer(coastal_buffer_m)
        if not proj.is_empty:
            projected_geoms.append((proj, 1))

    if not projected_geoms:
        return np.ones((height, width), dtype=bool)

    land_raster = rasterize(
        projected_geoms,
        out_shape=(height, width),
        transform=transform,
        fill=0,
        dtype=np.uint8,
        all_touched=True,
    )
    return land_raster == 0
