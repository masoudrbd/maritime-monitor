"""Predict upcoming Sentinel-1 IW acquisitions over a named AOI.

Preferred source: ESA published acquisition-plan KML files listed at
https://sentinels.copernicus.eu/copernicus/sentinel-1/acquisition-plans
(SentiWiki's document library points at the same Sentinel Online page).

Fallback: extrapolate the 12-day repeat cycle from recent CDSE STAC/OData
catalog passes over the same AOI (0 openEO credits).
"""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin

import requests
from shapely.geometry import Polygon
from shapely.geometry.base import BaseGeometry
from shapely.ops import unary_union

from .catalog import geodesic_area_km2, group_scenes_into_passes, search_scenes
from .config import USER_TZ, load_zone_geometry

ACQUISITION_PLANS_PAGE = (
    "https://sentinels.copernicus.eu/copernicus/sentinel-1/acquisition-plans"
)
S1_REPEAT_DAYS = 12
_KML_NS = "http://www.opengis.net/kml/2.2"
_PLAN_HREF_RE = re.compile(
    r'href="((?:https://sentinels\.copernicus\.eu)?/documents/d/sentinel/(s1[acd]_mp_user_\d{8}t\d{6}_\d{8}t\d{6}))"',
    re.IGNORECASE,
)
_PLAN_NAME_RE = re.compile(
    r"s1([acd])_mp_user_(\d{8}t\d{6})_(\d{8}t\d{6})",
    re.IGNORECASE,
)
_USER_AGENT = "gulfwatch-maritime/0.1 (environmental monitoring; acquisition-plan parse)"


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def _parse_iso(value: str) -> datetime:
    text = (value or "").strip().replace("Z", "+00:00")
    if not text:
        raise ValueError("empty timestamp")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _fmt_rome(dt: datetime) -> str:
    return dt.astimezone(USER_TZ).strftime("%Y-%m-%d %H:%M %Z")


def _fmt_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def infer_orbit_direction(coords: list[tuple[float, float]]) -> str:
    """Infer ASCENDING/DESCENDING from the along-track sides of a datatake footprint.

    ESA acquisition-plan KML rings start at the beginning of the datatake, so the
    first long (along-track) edge follows the flight direction. The two long
    sides of a closed parallelogram have opposite dlat and nearly equal length,
    so picking "the longest edge" alone is unstable.
    """
    pts = list(coords)
    if len(pts) >= 2 and pts[0] == pts[-1]:
        pts = pts[:-1]
    if len(pts) < 3:
        return "UNKNOWN"
    edges: list[tuple[float, float]] = []
    for i, a in enumerate(pts):
        b = pts[(i + 1) % len(pts)]
        dlat = b[1] - a[1]
        mean_lat = 0.5 * (a[1] + b[1])
        dlon = (b[0] - a[0]) * max(0.05, abs(math.cos(math.radians(mean_lat))))
        length = (dlat * dlat + dlon * dlon) ** 0.5
        edges.append((length, dlat))
    max_len = max(e[0] for e in edges)
    if max_len <= 0:
        return "UNKNOWN"
    # First along-track side in ring order (skip the short range sides).
    for length, dlat in edges:
        if length >= 0.75 * max_len and abs(dlat) > 1e-6:
            return "DESCENDING" if dlat < 0 else "ASCENDING"
    return "UNKNOWN"


def _parse_coordinates(text: str) -> list[tuple[float, float]]:
    pts: list[tuple[float, float]] = []
    for tok in (text or "").replace(",", " ").split():
        # After replacing commas, tokens are lon lat alt lon lat alt...
        pass
    # Prefer comma-separated triples
    triples = re.findall(
        r"([+-]?\d+(?:\.\d+)?),([+-]?\d+(?:\.\d+)?)(?:,[+-]?\d+(?:\.\d+)?)?",
        text or "",
    )
    for lon_s, lat_s in triples:
        pts.append((float(lon_s), float(lat_s)))
    return pts


@dataclass
class PlannedSegment:
    platform: str
    relative_orbit: int
    orbit_direction: str
    start_utc: datetime
    end_utc: datetime
    mode: str
    polarisation: str
    geometry: BaseGeometry
    datatake_id: str = ""
    orbit_absolute: int | None = None


@dataclass
class PredictedPass:
    pass_id: str
    platform: str
    relative_orbit: int
    orbit_direction: str
    start_utc: datetime
    end_utc: datetime
    overlap_km2: float
    mode: str = "IW"
    source: str = "esa_kml"
    slices: int = 1
    plan_url: str | None = None

    @property
    def start_rome(self) -> str:
        return _fmt_rome(self.start_utc)

    @property
    def end_rome(self) -> str:
        return _fmt_rome(self.end_utc)

    def to_dict(self) -> dict[str, Any]:
        return {
            "pass_id": self.pass_id,
            "platform": self.platform,
            "relative_orbit": self.relative_orbit,
            "orbit_direction": self.orbit_direction,
            "start_utc": _fmt_utc(self.start_utc),
            "end_utc": _fmt_utc(self.end_utc),
            "start_rome": self.start_rome,
            "end_rome": self.end_rome,
            "start_iso": _fmt_iso(self.start_utc),
            "end_iso": _fmt_iso(self.end_utc),
            "overlap_km2": round(self.overlap_km2, 1),
            "mode": self.mode,
            "slices": self.slices,
            "source": self.source,
            "plan_url": self.plan_url,
        }


def discover_plan_urls(
    page_url: str = ACQUISITION_PLANS_PAGE,
    timeout: int = 45,
) -> dict[str, list[dict[str, Any]]]:
    """Scrape Sentinel Online for S1A/S1C/S1D user-plan document URLs, newest first."""
    resp = requests.get(
        page_url,
        timeout=timeout,
        headers={"User-Agent": _USER_AGENT, "Accept": "text/html"},
    )
    resp.raise_for_status()
    found: dict[str, list[dict[str, Any]]] = {"S1A": [], "S1C": [], "S1D": []}
    seen: set[str] = set()
    for match in _PLAN_HREF_RE.finditer(resp.text):
        href = match.group(1)
        url = href if href.startswith("http") else urljoin("https://sentinels.copernicus.eu", href)
        name_m = _PLAN_NAME_RE.search(url)
        if not name_m or url in seen:
            continue
        seen.add(url)
        sat = f"S1{name_m.group(1).upper()}"
        start = datetime.strptime(name_m.group(2), "%Y%m%dt%H%M%S").replace(tzinfo=timezone.utc)
        end = datetime.strptime(name_m.group(3), "%Y%m%dt%H%M%S").replace(tzinfo=timezone.utc)
        found[sat].append({"url": url, "start": start, "end": end, "platform": sat})
    for sat in found:
        found[sat].sort(key=lambda r: r["end"], reverse=True)
    return found


def select_latest_plans(
    catalogs: dict[str, list[dict[str, Any]]],
    window_start: datetime,
    window_end: datetime,
    platforms: tuple[str, ...] = ("S1C", "S1D", "S1A"),
) -> list[dict[str, Any]]:
    """Pick, per platform, the newest KML whose coverage overlaps the forecast window."""
    selected: list[dict[str, Any]] = []
    for sat in platforms:
        for rec in catalogs.get(sat) or []:
            if rec["end"] < window_start or rec["start"] > window_end:
                continue
            selected.append(rec)
            break
    return selected


def fetch_plan_kml(url: str, timeout: int = 90) -> bytes:
    resp = requests.get(
        url,
        timeout=timeout,
        headers={"User-Agent": _USER_AGENT, "Accept": "application/vnd.google-earth.kml+xml,application/xml,*/*"},
    )
    resp.raise_for_status()
    return resp.content


def parse_kml_segments(kml_bytes: bytes, iw_only: bool = True) -> list[PlannedSegment]:
    """Parse ESA Sentinel-1 acquisition-plan KML into IW (optionally all-mode) segments."""
    # ESA files are typically ISO-8859-1 and place LinearRing directly under Placemark.
    if isinstance(kml_bytes, bytes):
        text = kml_bytes.decode("iso-8859-1")
    else:
        text = kml_bytes
    root = ET.fromstring(text)
    segments: list[PlannedSegment] = []
    for el in root.iter():
        if _local_tag(el.tag) != "Placemark":
            continue
        data: dict[str, str] = {}
        coords: list[tuple[float, float]] = []
        begin = end = None
        for child in el.iter():
            name = _local_tag(child.tag)
            if name == "Data":
                key = child.attrib.get("name") or ""
                val_el = None
                for sub in child:
                    if _local_tag(sub.tag) == "value":
                        val_el = sub
                        break
                if key:
                    data[key] = (val_el.text or "").strip() if val_el is not None else ""
            elif name == "coordinates" and not coords:
                coords = _parse_coordinates(child.text or "")
            elif name == "begin" and begin is None:
                try:
                    begin = _parse_iso(child.text or "")
                except ValueError:
                    begin = None
            elif name == "end" and end is None:
                try:
                    end = _parse_iso(child.text or "")
                except ValueError:
                    end = None
        mode = (data.get("Mode") or "").upper()
        if iw_only and mode not in {"IW", ""}:
            continue
        if mode == "WV":
            continue
        start = begin
        stop = end
        if data.get("ObservationTimeStart"):
            try:
                start = _parse_iso(data["ObservationTimeStart"])
            except ValueError:
                pass
        if data.get("ObservationTimeStop"):
            try:
                stop = _parse_iso(data["ObservationTimeStop"])
            except ValueError:
                pass
        if start is None or stop is None or len(coords) < 3:
            continue
        try:
            geom = Polygon(coords)
            if not geom.is_valid:
                geom = geom.buffer(0)
        except Exception:
            continue
        if geom.is_empty:
            continue
        platform = (data.get("SatelliteId") or "S1?").upper()
        try:
            rel_orbit = int(data.get("OrbitRelative") or 0)
        except ValueError:
            rel_orbit = 0
        try:
            abs_orbit = int(data["OrbitAbsolute"]) if data.get("OrbitAbsolute") else None
        except ValueError:
            abs_orbit = None
        segments.append(
            PlannedSegment(
                platform=platform,
                relative_orbit=rel_orbit,
                orbit_direction=infer_orbit_direction(coords),
                start_utc=start,
                end_utc=stop,
                mode=mode or "IW",
                polarisation=(data.get("Polarisation") or "").upper(),
                geometry=geom,
                datatake_id=data.get("DatatakeId") or "",
                orbit_absolute=abs_orbit,
            )
        )
    return segments


def group_segments_into_passes(
    segments: list[PlannedSegment],
    aoi_geom: BaseGeometry,
    min_overlap_km2: float = 250.0,
    source: str = "esa_kml",
    plan_url: str | None = None,
) -> list[PredictedPass]:
    """Group consecutive IW slices of one orbit over the AOI into PredictedPass objects."""
    overlapping: list[tuple[PlannedSegment, BaseGeometry, float]] = []
    for seg in segments:
        try:
            inter = aoi_geom.intersection(seg.geometry)
        except Exception:
            continue
        if inter.is_empty:
            continue
        area = geodesic_area_km2(inter)
        if area < min_overlap_km2:
            continue
        overlapping.append((seg, inter, area))
    overlapping.sort(key=lambda t: t[0].start_utc)

    passes: list[PredictedPass] = []
    bucket: list[tuple[PlannedSegment, BaseGeometry, float]] = []

    def _flush() -> None:
        if not bucket:
            return
        segs = [t[0] for t in bucket]
        geoms = [t[1] for t in bucket]
        union = unary_union(geoms)
        first, last = segs[0], segs[-1]
        date_part = first.start_utc.strftime("%Y%m%d")
        direction = first.orbit_direction if first.orbit_direction != "UNKNOWN" else "UNK"
        pass_id = f"{date_part}_{first.platform}_R{first.relative_orbit:03d}_{direction[:3]}"
        passes.append(
            PredictedPass(
                pass_id=pass_id,
                platform=first.platform,
                relative_orbit=first.relative_orbit,
                orbit_direction=first.orbit_direction,
                start_utc=first.start_utc,
                end_utc=last.end_utc,
                overlap_km2=geodesic_area_km2(union),
                mode=first.mode or "IW",
                source=source,
                slices=len(segs),
                plan_url=plan_url,
            )
        )

    for item in overlapping:
        seg = item[0]
        if not bucket:
            bucket.append(item)
            continue
        prev = bucket[-1][0]
        same = (
            seg.platform == prev.platform
            and seg.relative_orbit == prev.relative_orbit
            and seg.orbit_direction == prev.orbit_direction
            and (seg.start_utc - prev.end_utc) <= timedelta(minutes=8)
        )
        if same:
            bucket.append(item)
        else:
            _flush()
            bucket = [item]
    _flush()
    return passes


def predict_from_kml(
    aoi_geom: BaseGeometry,
    window_start: datetime,
    window_end: datetime,
    min_overlap_km2: float = 250.0,
) -> tuple[list[PredictedPass], list[str]]:
    """Download the latest overlapping ESA plans and return AOI-overlapping IW passes."""
    catalogs = discover_plan_urls()
    plans = select_latest_plans(catalogs, window_start, window_end)
    if not plans:
        raise RuntimeError("No ESA acquisition-plan KML found that covers the forecast window.")
    all_passes: list[PredictedPass] = []
    urls: list[str] = []
    for rec in plans:
        raw = fetch_plan_kml(rec["url"])
        segs = parse_kml_segments(raw, iw_only=True)
        urls.append(rec["url"])
        all_passes.extend(
            group_segments_into_passes(
                segs,
                aoi_geom,
                min_overlap_km2=min_overlap_km2,
                source="esa_kml",
                plan_url=rec["url"],
            )
        )
    # Dedup by pass_id (updated plans may overlap)
    by_id: dict[str, PredictedPass] = {}
    for p in all_passes:
        prev = by_id.get(p.pass_id)
        if prev is None or p.start_utc < prev.start_utc:
            by_id[p.pass_id] = p
    out = [p for p in by_id.values() if p.end_utc >= window_start and p.start_utc <= window_end]
    out.sort(key=lambda p: p.start_utc)
    return out, urls


def predict_from_catalog_cycle(
    aoi_geom: BaseGeometry,
    bbox: tuple[float, float, float, float],
    window_start: datetime,
    window_end: datetime,
    min_overlap_km2: float = 250.0,
    lookback_days: int = 36,
    platforms: tuple[str, ...] = ("S1C", "S1D", "S1A"),
) -> list[PredictedPass]:
    """Extrapolate the 12-day S1 repeat cycle from recent CDSE catalog passes (0 openEO credits)."""
    lookback_start = window_start - timedelta(days=lookback_days)
    scenes = search_scenes(bbox, lookback_start, window_start + timedelta(hours=1))
    history = group_scenes_into_passes(scenes, aoi_geom, min_overlap_km2=min_overlap_km2)
    # Latest occurrence of each (platform, rel_orbit, direction)
    latest: dict[tuple[str, int, str], Any] = {}
    for p in history:
        if p.platform not in platforms:
            continue
        key = (p.platform, p.relative_orbit, p.orbit_direction)
        prev = latest.get(key)
        if prev is None or p.acq_start > prev.acq_start:
            latest[key] = p

    predicted: list[PredictedPass] = []
    for (platform, rel_orbit, direction), past in latest.items():
        # Step forward by 12-day cycles until we leave the window
        k = 1
        while True:
            start = past.acq_start + timedelta(days=S1_REPEAT_DAYS * k)
            end = past.acq_end + timedelta(days=S1_REPEAT_DAYS * k)
            if start > window_end:
                break
            if end >= window_start:
                date_part = start.strftime("%Y%m%d")
                pass_id = f"{date_part}_{platform}_R{rel_orbit:03d}_{direction[:3]}"
                predicted.append(
                    PredictedPass(
                        pass_id=pass_id,
                        platform=platform,
                        relative_orbit=rel_orbit,
                        orbit_direction=direction,
                        start_utc=start,
                        end_utc=end,
                        overlap_km2=float(past.overlap_km2),
                        mode="IW",
                        source="catalog_12day_cycle",
                        slices=len(past.scenes),
                    )
                )
            k += 1
            if k > 8:
                break
    predicted.sort(key=lambda p: p.start_utc)
    return predicted


def predict_passes(
    zone_id: str = "hormuz",
    days: int = 14,
    now_utc: datetime | None = None,
    min_overlap_km2: float = 250.0,
    allow_catalog_fallback: bool = True,
) -> dict[str, Any]:
    """Predict IW passes over a named zone for the next `days` days."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    window_end = now + timedelta(days=max(1, int(days)))
    name, aoi_geom, bbox = load_zone_geometry(zone_id)
    source = "esa_kml"
    notes: list[str] = []
    urls: list[str] = []
    passes: list[PredictedPass] = []
    try:
        passes, urls = predict_from_kml(
            aoi_geom,
            window_start=now,
            window_end=window_end,
            min_overlap_km2=min_overlap_km2,
        )
        if not passes:
            notes.append("ESA acquisition plans were downloaded but no IW datatake overlapped the AOI.")
    except Exception as exc:
        source = "catalog_12day_cycle"
        notes.append(f"ESA acquisition-plan KML unavailable ({type(exc).__name__}: {exc}).")
        if not allow_catalog_fallback:
            raise
        passes = predict_from_catalog_cycle(
            aoi_geom,
            bbox,
            window_start=now,
            window_end=window_end,
            min_overlap_km2=min_overlap_km2,
        )
        notes.append("Fell back to a 12-day repeat-cycle extrapolation from recent CDSE catalog passes.")
    else:
        if not passes and allow_catalog_fallback:
            source = "catalog_12day_cycle"
            passes = predict_from_catalog_cycle(
                aoi_geom,
                bbox,
                window_start=now,
                window_end=window_end,
                min_overlap_km2=min_overlap_km2,
            )
            notes.append("Fell back to a 12-day repeat-cycle extrapolation from recent CDSE catalog passes.")

    return {
        "status": "ok",
        "source": source,
        "zone_id": zone_id,
        "aoi_name": name,
        "aoi_bbox": [round(x, 4) for x in bbox],
        "from_utc": _fmt_utc(now),
        "to_utc": _fmt_utc(window_end),
        "from_rome": _fmt_rome(now),
        "to_rome": _fmt_rome(window_end),
        "plan_urls": urls,
        "notes": notes,
        "pass_count": len(passes),
        "passes": [p.to_dict() for p in passes],
        "_passes": passes,
    }


def next_pass_after(
    zone_id: str = "hormuz",
    after_utc: datetime | None = None,
    days: int = 14,
    min_overlap_km2: float = 250.0,
) -> PredictedPass | None:
    result = predict_passes(zone_id=zone_id, days=days, now_utc=after_utc, min_overlap_km2=min_overlap_km2)
    upcoming: list[PredictedPass] = result.get("_passes") or []
    return upcoming[0] if upcoming else None
