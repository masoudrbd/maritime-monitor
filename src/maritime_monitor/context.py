"""Maritime context boosts: ship proximity, trail alignment, offshore platforms, and shipping lanes."""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import requests
from shapely.geometry import Point, shape

from .ais import haversine_m
from .config import DEFAULT_CONTEXT_PATH
from .detectors.oil_spill import OilSpillCandidate
from .detectors.ship_cfar import ShipDetection

PERSIAN_GULF_BOUNDS = (47.5, 23.5, 58.0, 30.5)


@dataclass
class ContextFeature:
    kind: str  # offshore_platform | harbour_terminal | shipping_lane
    name: str
    lon: float
    lat: float


@dataclass
class SlickContext:
    nearest_ship_km: float | None
    nearest_ship_id: str | None
    vessel_trail_aligned: bool
    trail_alignment_deg: float | None
    nearest_platform_km: float | None
    nearest_platform_name: str | None
    in_shipping_lane: bool
    nearest_lane_km: float | None
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "nearest_ship_km": round(self.nearest_ship_km, 2) if self.nearest_ship_km is not None else None,
            "nearest_ship_id": self.nearest_ship_id,
            "vessel_trail_aligned": self.vessel_trail_aligned,
            "trail_alignment_deg": round(self.trail_alignment_deg, 1) if self.trail_alignment_deg is not None else None,
            "nearest_platform_km": round(self.nearest_platform_km, 2) if self.nearest_platform_km is not None else None,
            "nearest_platform_name": self.nearest_platform_name,
            "in_shipping_lane": self.in_shipping_lane,
            "nearest_lane_km": round(self.nearest_lane_km, 2) if self.nearest_lane_km is not None else None,
            "note": self.note,
        }


def load_maritime_context(
    bbox: tuple[float, float, float, float],
    context_path: Path = DEFAULT_CONTEXT_PATH,
) -> list[ContextFeature]:
    """Load bundled Persian Gulf OSM platforms/lanes, or optionally query Overpass for custom AOIs."""
    west, south, east, north = bbox
    g0, g1, g2, g3 = PERSIAN_GULF_BOUNDS
    inside_gulf = (west >= g0 and south >= g1 and east <= g2 and north <= g3)

    features: list[ContextFeature] = []
    if inside_gulf and context_path.exists():
        gj = json.loads(context_path.read_text(encoding="utf-8"))
        for feat in gj.get("features") or []:
            props = feat.get("properties") or {}
            geom = feat.get("geometry") or {}
            coords = geom.get("coordinates")
            if geom.get("type") == "Point" and isinstance(coords, list) and len(coords) >= 2:
                features.append(
                    ContextFeature(
                        kind=str(props.get("kind") or "offshore_platform"),
                        name=str(props.get("name") or ""),
                        lon=float(coords[0]),
                        lat=float(coords[1]),
                    )
                )
        return features

    # Optional live Overpass query for custom regions outside the Persian Gulf
    overpass_url = (os.getenv("OVERPASS_URL") or "").strip()
    if not overpass_url:
        return features
    try:
        q = (
            f'[out:json][timeout:20];('
            f'node["man_made"="offshore_platform"]({south},{west},{north},{east});'
            f'way["man_made"="offshore_platform"]({south},{west},{north},{east});'
            f'way["seamark:type"~"separation_lane|recommended_track|fairway"]({south},{west},{north},{east});'
            f');out center;'
        )
        r = requests.post(overpass_url, data={"data": q}, timeout=25)
        r.raise_for_status()
        for el in r.json().get("elements") or []:
            tags = el.get("tags") or {}
            lon = el.get("lon") or (el.get("center") or {}).get("lon")
            lat = el.get("lat") or (el.get("center") or {}).get("lat")
            if lon is None or lat is None:
                continue
            kind = "shipping_lane" if tags.get("seamark:type") else "offshore_platform"
            features.append(ContextFeature(kind=kind, name=str(tags.get("name") or ""), lon=float(lon), lat=float(lat)))
    except Exception:
        pass
    return features


def _bearing_deg_180(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    dx = (lon2 - lon1) * math.cos(math.radians(0.5 * (lat1 + lat2)))
    dy = lat2 - lat1
    ang = math.degrees(math.atan2(dx, dy)) % 180.0
    return ang


def _angle_diff_180(a: float, b: float) -> float:
    d = abs(a - b) % 180.0
    return min(d, 180.0 - d)


def assess_slick_context(
    slick: OilSpillCandidate,
    ships: list[ShipDetection],
    infra_features: list[ContextFeature],
    ship_proximity_km: float = 3.5,
    platform_proximity_km: float = 4.0,
    lane_proximity_km: float = 5.0,
) -> SlickContext:
    """Evaluate vessel trail alignment, ship proximity, platform/terminal proximity, and shipping lanes."""
    geom = shape(slick.geometry_wgs84)

    nearest_ship_km: float | None = None
    nearest_ship_id: str | None = None
    trail_aligned = False
    best_align_deg: float | None = None

    for sh in ships:
        # Distance in degrees approx + exact Haversine to centroid; check polygon boundary distance too
        dist_centroid_km = haversine_m(slick.lon, slick.lat, sh.lon, sh.lat) / 1000.0
        dist_edge_km = geom.distance(Point(sh.lon, sh.lat)) * 111.32
        dist_km = min(dist_centroid_km, dist_edge_km)

        if nearest_ship_km is None or dist_km < nearest_ship_km:
            nearest_ship_km = dist_km
            nearest_ship_id = sh.detection_id

        # Check straight trail behind vessel: ship near slick (<= 2.5 km from edge, within major_axis + 2 km of centroid)
        # AND slick major-axis orientation matches bearing from slick centroid to ship within <= 25 deg
        if dist_edge_km <= 2.5 and slick.elongation >= 2.0 and dist_centroid_km <= max(1.5, slick.major_axis_km * 0.8 + 2.5):
            brg = _bearing_deg_180(slick.lon, slick.lat, sh.lon, sh.lat)
            diff = _angle_diff_180(slick.major_axis_deg_180, brg)
            if diff <= 25.0:
                trail_aligned = True
                if best_align_deg is None or diff < best_align_deg:
                    best_align_deg = diff

    nearest_plat_km: float | None = None
    nearest_plat_name: str | None = None
    nearest_lane_km: float | None = None

    for feat in infra_features:
        d_km = haversine_m(slick.lon, slick.lat, feat.lon, feat.lat) / 1000.0
        if feat.kind in {"offshore_platform", "harbour_terminal"}:
            if nearest_plat_km is None or d_km < nearest_plat_km:
                nearest_plat_km = d_km
                nearest_plat_name = feat.name or feat.kind
        elif feat.kind == "shipping_lane":
            if nearest_lane_km is None or d_km < nearest_lane_km:
                nearest_lane_km = d_km

    in_lane = (nearest_lane_km is not None) and (nearest_lane_km <= lane_proximity_km)

    notes = []
    if trail_aligned:
        notes.append(f"aligned with vessel {nearest_ship_id} (Δ{best_align_deg:.0f}°)")
    elif nearest_ship_km is not None and nearest_ship_km <= ship_proximity_km:
        notes.append(f"ship within {nearest_ship_km:.1f} km")
    if nearest_plat_km is not None and nearest_plat_km <= platform_proximity_km:
        notes.append(f"near platform/terminal ({nearest_plat_km:.1f} km)")
    if in_lane:
        notes.append(f"inside shipping lane ({nearest_lane_km:.1f} km)")

    return SlickContext(
        nearest_ship_km=nearest_ship_km,
        nearest_ship_id=nearest_ship_id,
        vessel_trail_aligned=trail_aligned,
        trail_alignment_deg=best_align_deg,
        nearest_platform_km=nearest_plat_km,
        nearest_platform_name=nearest_plat_name,
        in_shipping_lane=in_lane,
        nearest_lane_km=nearest_lane_km,
        note="; ".join(notes) if notes else "no nearby vessel/platform/lane boost",
    )
