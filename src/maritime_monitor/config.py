"""Configuration dataclasses and defaults for the Maritime Environmental Monitor."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from shapely.geometry import box, shape
from shapely.geometry.base import BaseGeometry

PACKAGE_ROOT = Path(__file__).resolve().parent
PROJECT_ROOT = PACKAGE_ROOT.parent.parent
DATA_DIR = PROJECT_ROOT / "data"
STATE_DIR = PROJECT_ROOT / "state"
OUTPUT_DIR = PROJECT_ROOT / "output"

USER_TZ = ZoneInfo("Europe/Rome")
UTC = ZoneInfo("UTC")

OPENEO_URL = "https://openeo.dataspace.copernicus.eu"
CDSE_STAC_URL = "https://stac.dataspace.copernicus.eu/v1/search"
CDSE_ODATA_URL = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products"
CDSE_ZIPPER_URL = "https://zipper.dataspace.copernicus.eu/odata/v1/Products"
CDSE_TOKEN_URL = "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"

PRODUCT_NAME = "Maritime Environmental Monitor"
USER_AGENT = "maritime-environmental-monitor/0.1"

DEFAULT_ZONES_PATH = DATA_DIR / "aoi_zones.geojson"
DEFAULT_LAND_MASK_PATH = DATA_DIR / "persian_gulf_land_hres.geojson"
FALLBACK_LAND_MASK_PATH = DATA_DIR / "persian_gulf_land_ne10m.geojson"
DEFAULT_CONTEXT_PATH = DATA_DIR / "persian_gulf_maritime_context.geojson"
DEFAULT_STATE_PATH = STATE_DIR / "last_seen.json"
DEFAULT_AIS_DIR = DATA_DIR / "ais"


def load_zone_geometry(zone_id: str = "hormuz", zones_path: Path = DEFAULT_ZONES_PATH) -> tuple[str, BaseGeometry, tuple[float, float, float, float]]:
    """Return (zone_name, shapely_geom, bbox_tuple) for a named zone in aoi_zones.geojson."""
    with open(zones_path, encoding="utf-8") as f:
        gj = json.load(f)
    for feat in gj.get("features", []):
        props = feat.get("properties") or {}
        if props.get("zone_id") == zone_id:
            geom = shape(feat["geometry"])
            return props.get("name", zone_id), geom, geom.bounds
    available = [
        (f.get("properties") or {}).get("zone_id")
        for f in gj.get("features", [])
    ]
    raise ValueError(f"Unknown zone_id {zone_id!r}. Available: {available}")


def load_custom_aoi(aoi_path: Path) -> tuple[str, BaseGeometry, tuple[float, float, float, float]]:
    """Load an AOI Polygon/MultiPolygon from a GeoJSON Feature, FeatureCollection, or Geometry."""
    from shapely.ops import unary_union

    with open(aoi_path, encoding="utf-8") as f:
        data = json.load(f)
    gtype = data.get("type")
    if gtype == "FeatureCollection":
        geoms = [shape(feat["geometry"]) for feat in data.get("features", []) if feat.get("geometry")]
        geom = unary_union(geoms)
    elif gtype == "Feature":
        geom = shape(data["geometry"])
    else:
        geom = shape(data)
    return aoi_path.stem, geom, geom.bounds


def parse_bbox(bbox_str: str) -> tuple[str, BaseGeometry, tuple[float, float, float, float]]:
    """Parse 'west,south,east,north' string into an AOI tuple."""
    parts = [float(x.strip()) for x in bbox_str.split(",")]
    if len(parts) != 4:
        raise ValueError("bbox must have 4 comma-separated floats: west,south,east,north")
    west, south, east, north = parts
    if not (west < east and south < north):
        raise ValueError(f"Invalid bbox coordinates: {parts}")
    geom = box(west, south, east, north)
    return f"bbox({west:.2f},{south:.2f},{east:.2f},{north:.2f})", geom, (west, south, east, north)


def utm_epsg_from_lon_lat(lon: float, lat: float) -> str:
    """Return EPSG code for WGS84 UTM zone containing (lon, lat)."""
    zone = int((lon + 180.0) // 6.0) + 1
    base = 32600 if lat >= 0 else 32700
    return f"EPSG:{base + zone}"


@dataclass
class OilSpillConfig:
    """Parameters for SAR dark-slick detection."""

    downsample_factor: int = 2  # 2x on 20 m raster -> 40 m effective spacing for slick morphology
    bg_window_km: float = 5.0
    delta_db: float = 3.5
    max_abs_vv_db: float = -19.0
    min_abs_vv_db: float = -38.0
    min_area_km2: float = 0.15
    max_area_km2: float = 400.0
    morph_close_px: int = 2
    morph_open_px: int = 1
    low_wind_ocean_dark_frac: float = 0.35


@dataclass
class ShipCFARConfig:
    """Parameters for 2D annulus CFAR vessel detection."""

    guard_radius_m: float = 120.0
    bg_outer_radius_m: float = 420.0
    k_vh: float = 5.5
    k_vv: float = 6.5
    min_vh_db: float = -16.5
    min_vv_db: float = -6.0
    min_pixels: int = 2
    max_pixels: int = 350
    min_length_m: float = 25.0
    max_length_m: float = 480.0


@dataclass
class LookalikeConfig:
    """Controls for optional wind, rain, chlorophyll/optical, and maritime context scoring."""

    enable_ocn_wind: bool = True
    enable_cmod5n_wind: bool = True
    enable_era5_wind: bool = True
    enable_cmems_wind: bool = True
    enable_imerg_rain: bool = True
    enable_olci_chl: bool = False
    enable_s2_optical: bool = True
    enable_context_boosts: bool = True

    # Credit guards: only query openEO optical/chl over top candidate slick bboxes
    max_optical_checks_per_run: int = 3
    min_area_for_optical_km2: float = 0.30
    olci_chl_bloom_threshold_mg_m3: float = 3.0
    imerg_rain_threshold_mm_hr: float = 1.0
    low_wind_threshold_ms: float = 3.0
    high_wind_threshold_ms: float = 10.5
    ship_proximity_km: float = 3.5
    platform_proximity_km: float = 4.0
    lane_proximity_km: float = 5.0


@dataclass
class PipelineConfig:
    """End-to-end pipeline configuration."""

    zone_id: str = "hormuz"
    aoi_name: str = "Strait of Hormuz Bottleneck"
    aoi_bbox: tuple[float, float, float, float] = (55.10, 25.75, 57.15, 27.05)
    aoi_geojson_path: Path | None = None
    land_mask_path: Path = DEFAULT_LAND_MASK_PATH
    context_geojson_path: Path = DEFAULT_CONTEXT_PATH
    coastal_buffer_m: float = 1000.0

    # Catalog & pass filtering
    lookback_hours: int = 72
    min_overlap_km2: float = 250.0

    # openEO & free-tier controls
    openeo_url: str = OPENEO_URL
    resolution_m: int = 20
    max_tile_km: float = 150.0
    max_concurrent_jobs: int = 2
    max_jobs_per_run: int = 4
    monthly_credit_budget: float = 8500.0
    estimated_credits_per_job: float = 15.0

    # Detectors & look-alike filters
    oil_spill: OilSpillConfig = field(default_factory=OilSpillConfig)
    ship_cfar: ShipCFARConfig = field(default_factory=ShipCFARConfig)
    lookalike: LookalikeConfig = field(default_factory=LookalikeConfig)

    # AIS cross-check
    ais_provider: str = "auto"
    ais_match_radius_m: float = 500.0
    ais_live_listen_sec: int = 25
    ais_cache_file: Path | None = field(default_factory=lambda: STATE_DIR / "ais_cache.jsonl")

    # Paths
    state_path: Path = DEFAULT_STATE_PATH
    output_dir: Path = OUTPUT_DIR

    # Publishing / Alerts toggles
    enable_alerts: bool = True
    enable_publish_remote: bool = True
    min_spill_confidence_to_alert: str = "medium"

    def resolved_aoi(self) -> tuple[str, BaseGeometry, tuple[float, float, float, float]]:
        if self.aoi_geojson_path is not None:
            return load_custom_aoi(self.aoi_geojson_path)
        if self.zone_id and self.zone_id != "custom":
            return load_zone_geometry(self.zone_id)
        geom = box(*self.aoi_bbox)
        return self.aoi_name, geom, self.aoi_bbox

    def to_dict(self) -> dict[str, Any]:
        return {
            "zone_id": self.zone_id,
            "aoi_name": self.aoi_name,
            "aoi_bbox": list(self.aoi_bbox),
            "resolution_m": self.resolution_m,
            "max_tile_km": self.max_tile_km,
            "max_jobs_per_run": self.max_jobs_per_run,
            "coastal_buffer_m": self.coastal_buffer_m,
            "ais_provider": self.ais_provider,
            "ais_match_radius_m": self.ais_match_radius_m,
        }


def env_flag(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}
