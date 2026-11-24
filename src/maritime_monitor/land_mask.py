"""Higher-resolution land masking (GSHHG full + OSM tidal flats) with a metric coastal buffer."""

from __future__ import annotations

import json
import urllib.request
from functools import lru_cache
from pathlib import Path

import numpy as np
from affine import Affine
from pyproj import CRS, Transformer
from rasterio.features import rasterize
from shapely.geometry import box, mapping, shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import transform as shapely_transform
from shapely.ops import unary_union
from shapely.validation import make_valid

from .config import (
    DEFAULT_LAND_MASK_PATH,
    FALLBACK_LAND_MASK_PATH,
    USER_AGENT,
    utm_epsg_from_lon_lat,
)
from .detectors.oil_spill import OilSpillCandidate

NE_10M_URL = "https://raw.githubusercontent.com/nvkelso/natural-earth-vector/master/geojson/ne_10m_land.geojson"
PERSIAN_GULF_MASK_BOUNDS = (46.0, 22.0, 61.0, 32.0)


def _ensure_land_geojson(land_mask_path: Path, bounds_wgs84: tuple[float, float, float, float]) -> Path:
    """Prefer the bundled high-res Gulf mask; fall back to NE 10m; cache global NE 10m outside the Gulf."""
    minx, miny, maxx, maxy = bounds_wgs84
    g0, g1, g2, g3 = PERSIAN_GULF_MASK_BOUNDS
    inside_gulf = minx >= g0 and miny >= g1 and maxx <= g2 and maxy <= g3

    if land_mask_path.exists():
        return land_mask_path
    if inside_gulf and FALLBACK_LAND_MASK_PATH.exists():
        return FALLBACK_LAND_MASK_PATH
    if land_mask_path != DEFAULT_LAND_MASK_PATH and not land_mask_path.exists():
        raise FileNotFoundError(f"Land mask GeoJSON not found: {land_mask_path}")

    global_cache = (land_mask_path.parent if land_mask_path else FALLBACK_LAND_MASK_PATH.parent) / "ne_10m_land_cache.geojson"
    if not global_cache.exists():
        req = urllib.request.Request(NE_10M_URL, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=60) as resp:
            global_cache.write_bytes(resp.read())
    return global_cache


def buffer_in_meters(geom: BaseGeometry, buffer_m: float, lon_ref: float, lat_ref: float) -> BaseGeometry:
    """Buffer a WGS84 geometry by a distance in metres using a local UTM zone."""
    if buffer_m <= 0 or geom is None or geom.is_empty:
        return geom
    epsg = utm_epsg_from_lon_lat(lon_ref, lat_ref)
    to_utm = Transformer.from_crs("EPSG:4326", epsg, always_xy=True)
    to_wgs = Transformer.from_crs(epsg, "EPSG:4326", always_xy=True)
    projected = shapely_transform(to_utm.transform, geom)
    buffered = projected.buffer(buffer_m)
    out = shapely_transform(to_wgs.transform, buffered)
    if not out.is_valid:
        out = make_valid(out)
    return out


@lru_cache(maxsize=8)
def _load_land_features(path_str: str) -> tuple[tuple[float, float, float, float], str]:
    """Cache raw GeoJSON text keyed by path (mtime is checked by the caller via path_str)."""
    raw = Path(path_str).read_text(encoding="utf-8")
    return (0.0, 0.0, 0.0, 0.0), raw  # dummy; see load_land_union


def load_land_union(
    land_mask_path: Path | None = None,
    bounds_wgs84: tuple[float, float, float, float] | None = None,
) -> BaseGeometry:
    """Load land polygons (clipped to bounds when given) and return their union in WGS84."""
    path = land_mask_path or DEFAULT_LAND_MASK_PATH
    if bounds_wgs84 is None:
        bounds_wgs84 = PERSIAN_GULF_MASK_BOUNDS
    path = _ensure_land_geojson(path, bounds_wgs84)
    with open(path, encoding="utf-8") as f:
        gj = json.load(f)
    query = box(*bounds_wgs84)
    geoms: list[BaseGeometry] = []
    for feat in gj.get("features", []):
        raw = feat.get("geometry")
        if not raw:
            continue
        geom = shape(raw)
        if geom.is_empty or not geom.intersects(query):
            continue
        clipped = geom.intersection(query)
        if clipped.is_empty:
            continue
        if not clipped.is_valid:
            clipped = make_valid(clipped)
        geoms.append(clipped)
    if not geoms:
        return box(0, 0, 0, 0)  # empty-ish
    union = unary_union(geoms)
    if not union.is_valid:
        union = make_valid(union)
    return union


def buffered_land(
    land: BaseGeometry,
    buffer_m: float = 1000.0,
    bounds_wgs84: tuple[float, float, float, float] | None = None,
) -> BaseGeometry:
    if land is None or land.is_empty or buffer_m <= 0:
        return land
    if bounds_wgs84 is not None:
        lon_ref = 0.5 * (bounds_wgs84[0] + bounds_wgs84[2])
        lat_ref = 0.5 * (bounds_wgs84[1] + bounds_wgs84[3])
    else:
        c = land.centroid
        lon_ref, lat_ref = float(c.x), float(c.y)
    return buffer_in_meters(land, buffer_m, lon_ref, lat_ref)


def filter_coastal_slicks(
    spills: list[OilSpillCandidate],
    land: BaseGeometry,
    buffer_m: float = 1000.0,
    bounds_wgs84: tuple[float, float, float, float] | None = None,
) -> tuple[list[OilSpillCandidate], list[OilSpillCandidate]]:
    """Split slicks into (kept, dropped) where dropped ones touch buffered land or shallow mudflats."""
    if not spills:
        return [], []
    if land is None or land.is_empty:
        return list(spills), []
    shore = buffered_land(land, buffer_m=buffer_m, bounds_wgs84=bounds_wgs84)
    kept: list[OilSpillCandidate] = []
    dropped: list[OilSpillCandidate] = []
    for sp in spills:
        try:
            geom = shape(sp.geometry_wgs84)
        except Exception:
            kept.append(sp)
            continue
        if geom.is_empty:
            kept.append(sp)
            continue
        if geom.intersects(shore):
            dropped.append(sp)
        else:
            kept.append(sp)
    return kept, dropped


def feature_touches_buffered_land(
    geom_wgs84: dict | BaseGeometry,
    land: BaseGeometry,
    buffer_m: float = 1000.0,
    bounds_wgs84: tuple[float, float, float, float] | None = None,
) -> bool:
    geom = geom_wgs84 if isinstance(geom_wgs84, BaseGeometry) else shape(geom_wgs84)
    if geom.is_empty or land is None or land.is_empty:
        return False
    shore = buffered_land(land, buffer_m=buffer_m, bounds_wgs84=bounds_wgs84)
    return bool(geom.intersects(shore))


def build_ocean_mask(
    width: int,
    height: int,
    transform: Affine,
    crs: CRS | str,
    land_mask_path: Path = DEFAULT_LAND_MASK_PATH,
    coastal_buffer_m: float = 1000.0,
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
    lon_ref = 0.5 * (bounds_wgs[0] + bounds_wgs[2])
    lat_ref = 0.5 * (bounds_wgs[1] + bounds_wgs[3])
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
        if coastal_buffer_m > 0:
            clipped = buffer_in_meters(clipped, coastal_buffer_m, lon_ref, lat_ref)
        proj = shapely_transform(to_grid.transform, clipped)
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
