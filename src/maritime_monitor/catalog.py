"""CDSE catalog search (STAC primary, OData fallback) for Sentinel-1 IW GRD passes."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

import requests
from pyproj import Geod
from shapely.geometry import shape
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from .config import CDSE_ODATA_URL, CDSE_STAC_URL, USER_TZ

GEOD = Geod(ellps="WGS84")


@dataclass
class CatalogScene:
    product_id: str
    name: str
    acq_start: datetime
    acq_end: datetime
    platform: str
    relative_orbit: int
    orbit_direction: str
    polarizations: list[str]
    geometry: BaseGeometry
    stac_url: str | None = None


@dataclass
class SatellitePass:
    pass_id: str
    platform: str
    relative_orbit: int
    orbit_direction: str
    acq_start: datetime
    acq_end: datetime
    scenes: list[CatalogScene] = field(default_factory=list)
    aoi_intersection: BaseGeometry | None = None
    overlap_km2: float = 0.0

    @property
    def acq_mid(self) -> datetime:
        return self.acq_start + (self.acq_end - self.acq_start) / 2

    @property
    def acq_rome_str(self) -> str:
        dt = self.acq_mid.astimezone(USER_TZ)
        return dt.strftime("%Y-%m-%d %H:%M %Z")

    @property
    def acq_utc_str(self) -> str:
        return self.acq_mid.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    @property
    def temporal_window(self) -> tuple[str, str]:
        # Pad by +-30 minutes so openEO loads all slices in this exact pass without catching another orbit
        t0 = (self.acq_start - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        t1 = (self.acq_end + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        return (t0, t1)

    @property
    def swath_lon_range(self) -> tuple[float, float] | None:
        """West/east longitude of the full GRD footprints (not just the AOI overlap)."""
        geoms = [s.geometry for s in self.scenes if s.geometry is not None and not s.geometry.is_empty]
        if not geoms:
            return None
        b = unary_union(geoms).bounds
        return (float(b[0]), float(b[2]))


def _parse_dt(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def geodesic_area_km2(geom: BaseGeometry) -> float:
    if geom.is_empty:
        return 0.0
    area_m2, _ = GEOD.geometry_area_perimeter(geom)
    return abs(area_m2) / 1e6


def _normalize_platform(raw: str | None, product_name: str) -> str:
    if raw:
        up = raw.upper().replace("SENTINEL-", "S").replace("_", "")
        if up.startswith("S1"):
            return up[:3]
    if product_name and product_name[:3].upper().startswith("S1"):
        return product_name[:3].upper()
    return "S1"


def search_stac(
    bbox: tuple[float, float, float, float],
    start_utc: datetime,
    end_utc: datetime,
    timeout: int = 30,
) -> list[CatalogScene]:
    """Query CDSE STAC v1 API for Sentinel-1 IW GRD scenes."""
    scenes: list[CatalogScene] = []
    dt_range = f"{start_utc.strftime('%Y-%m-%dT%H:%M:%SZ')}/{end_utc.strftime('%Y-%m-%dT%H:%M:%SZ')}"
    payload: dict[str, Any] = {
        "collections": ["sentinel-1-grd"],
        "bbox": list(bbox),
        "datetime": dt_range,
        "limit": 100,
    }
    url: str | None = CDSE_STAC_URL
    method = "POST"
    session = requests.Session()
    session.headers.update({"Accept": "application/json", "User-Agent": "maritime-environmental-monitor/0.1"})

    while url:
        if method == "POST":
            resp = session.post(url, json=payload, timeout=timeout)
        else:
            resp = session.get(url, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()

        for feat in data.get("features") or []:
            props = feat.get("properties") or {}
            mode = (props.get("sar:instrument_mode") or "").upper()
            ptype = (props.get("product:type") or "").upper()
            if mode and mode != "IW":
                continue
            if ptype and "GRD" not in ptype:
                continue
            pols = [p.upper() for p in (props.get("sar:polarizations") or [])]
            if "VV" not in pols:
                continue

            geom_raw = feat.get("geometry")
            if not geom_raw:
                continue
            geom = shape(geom_raw)

            dt_start = _parse_dt(props.get("start_datetime") or props.get("datetime"))
            dt_end = _parse_dt(props.get("end_datetime") or props.get("datetime"))
            pid = str(feat.get("id", ""))
            platform = _normalize_platform(props.get("platform"), pid)
            rel_orbit = int(props.get("sat:relative_orbit") or 0)
            orbit_dir = str(props.get("sat:orbit_state") or "UNKNOWN").upper()

            self_link = next(
                (lk.get("href") for lk in (feat.get("links") or []) if lk.get("rel") == "self"),
                None,
            )
            scenes.append(
                CatalogScene(
                    product_id=pid,
                    name=pid,
                    acq_start=dt_start,
                    acq_end=dt_end,
                    platform=platform,
                    relative_orbit=rel_orbit,
                    orbit_direction=orbit_dir,
                    polarizations=pols,
                    geometry=geom,
                    stac_url=self_link,
                )
            )

        next_link = next(
            (lk for lk in (data.get("links") or []) if lk.get("rel") == "next"),
            None,
        )
        if next_link and next_link.get("href"):
            url = next_link["href"]
            method = (next_link.get("method") or "GET").upper()
            if method == "POST" and "body" in next_link:
                payload = next_link["body"]
        else:
            url = None

    return scenes


def search_odata(
    bbox: tuple[float, float, float, float],
    start_utc: datetime,
    end_utc: datetime,
    timeout: int = 45,
) -> list[CatalogScene]:
    """Fallback query via CDSE OData v1 API."""
    minx, miny, maxx, maxy = bbox
    poly = f"POLYGON(({minx} {miny}, {maxx} {miny}, {maxx} {maxy}, {minx} {maxy}, {minx} {miny}))"
    flt = (
        "Collection/Name eq 'SENTINEL-1' "
        "and Attributes/OData.CSC.StringAttribute/any(att:att/Name eq 'productType' and att/Value eq 'GRD') "
        "and Attributes/OData.CSC.StringAttribute/any(att:att/Name eq 'operationalMode' and att/Value eq 'IW') "
        f"and ContentDate/Start ge {start_utc.strftime('%Y-%m-%dT%H:%M:%S.000Z')} "
        f"and ContentDate/Start le {end_utc.strftime('%Y-%m-%dT%H:%M:%S.999Z')} "
        f"and OData.CSC.Intersects(area=geography'SRID=4326;{poly}')"
    )
    params: dict[str, str] = {
        "$filter": flt,
        "$top": "100",
        "$orderby": "ContentDate/Start asc",
        "$expand": "Attributes",
    }
    url: str | None = CDSE_ODATA_URL
    scenes: list[CatalogScene] = []
    session = requests.Session()
    session.headers.update({"Accept": "application/json", "User-Agent": "maritime-environmental-monitor/0.1"})

    while url:
        resp = session.get(url, params=params if url == CDSE_ODATA_URL else None, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        for item in data.get("value") or []:
            attrs = {a["Name"]: a.get("Value") for a in (item.get("Attributes") or [])}
            pol_raw = str(attrs.get("polarisationChannels") or "")
            pols = [p.strip().upper() for p in pol_raw.replace("&", ",").split(",") if p.strip()]
            if "VV" not in pols:
                continue
            footprint = item.get("GeoFootprint")
            if not footprint:
                continue
            geom = shape(footprint)
            name = str(item.get("Name") or item.get("Id"))
            plat_str = f"{attrs.get('platformShortName', '')}{attrs.get('platformSerialIdentifier', '')}"
            scenes.append(
                CatalogScene(
                    product_id=str(item.get("Id") or name),
                    name=name,
                    acq_start=_parse_dt(item["ContentDate"]["Start"]),
                    acq_end=_parse_dt(item["ContentDate"]["End"]),
                    platform=_normalize_platform(plat_str, name),
                    relative_orbit=int(attrs.get("relativeOrbitNumber") or 0),
                    orbit_direction=str(attrs.get("orbitDirection") or "UNKNOWN").upper(),
                    polarizations=pols,
                    geometry=geom,
                )
            )
        url = data.get("@odata.nextLink")
    return scenes


def search_scenes(
    bbox: tuple[float, float, float, float],
    start_utc: datetime,
    end_utc: datetime,
) -> list[CatalogScene]:
    """Search CDSE STAC first, falling back to OData if STAC errors."""
    try:
        return search_stac(bbox, start_utc, end_utc)
    except Exception:
        return search_odata(bbox, start_utc, end_utc)


def group_scenes_into_passes(
    scenes: list[CatalogScene],
    aoi_geom: BaseGeometry,
    min_overlap_km2: float = 250.0,
) -> list[SatellitePass]:
    """Group consecutive GRD slices from the same orbit pass and compute AOI overlap."""
    buckets: dict[tuple[str, str, int, str], list[CatalogScene]] = defaultdict(list)
    for sc in scenes:
        # Passes over a regional AOI span < 5 minutes; date + platform + rel_orbit + direction is unique
        # except around 00:00 UTC midnight: use start time bucketed within 1 hour if needed,
        # or UTC date + AM/PM. Over Persian Gulf passes are ~02:00 UTC and ~14:30 UTC, never midnight.
        day_half = f"{sc.acq_start.strftime('%Y%m%d')}_{'AM' if sc.acq_start.hour < 12 else 'PM'}"
        key = (day_half, sc.platform, sc.relative_orbit, sc.orbit_direction)
        buckets[key].append(sc)

    passes: list[SatellitePass] = []
    for (day_half, platform, rel_orbit, orbit_dir), group in buckets.items():
        group.sort(key=lambda s: s.acq_start)
        union_geom = unary_union([s.geometry for s in group])
        inter = union_geom.intersection(aoi_geom)
        if inter.is_empty:
            continue
        overlap_km2 = geodesic_area_km2(inter)
        if overlap_km2 < min_overlap_km2:
            continue

        date_part = day_half.split("_")[0]
        pass_id = f"{date_part}_{platform}_R{rel_orbit:03d}_{orbit_dir[:3]}"
        passes.append(
            SatellitePass(
                pass_id=pass_id,
                platform=platform,
                relative_orbit=rel_orbit,
                orbit_direction=orbit_dir,
                acq_start=min(s.acq_start for s in group),
                acq_end=max(s.acq_end for s in group),
                scenes=group,
                aoi_intersection=inter,
                overlap_km2=round(overlap_km2, 1),
            )
        )

    passes.sort(key=lambda p: p.acq_start)
    return passes
