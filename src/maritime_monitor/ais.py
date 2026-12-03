"""Pluggable AIS cross-check: recorded pass windows, AISStream.io, local files, and GFW v3."""

from __future__ import annotations

import asyncio
import csv
import json
import math
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from shapely.geometry import mapping
from shapely.geometry.base import BaseGeometry

from .detectors.ship_cfar import ShipDetection

AISSTREAM_WS_URL = "wss://stream.aisstream.io/v0/stream"
GFW_REPORT_URL = "https://gateway.api.globalfishingwatch.org/v3/4wings/report"


@dataclass
class AISPosition:
    mmsi: str
    lon: float
    lat: float
    timestamp_utc: datetime
    ship_name: str | None = None
    sog_kn: float | None = None
    cog_deg: float | None = None
    heading_deg: float | None = None
    navigational_status: int | None = None
    ship_type: int | None = None
    length_m: float | None = None
    width_m: float | None = None
    imo: str | None = None
    call_sign: str | None = None
    source: str = "ais"
    interpolated: bool = False


@dataclass
class AISMatchReport:
    provider: str
    status: str  # ok | skipped | lagged_snapshot | error
    ais_records_loaded: int
    matched_count: int
    ais_unmatched_count: int  # CFAR targets with no AIS broadcast observed (timely window)
    unverified_count: int
    max_time_offset_min: float | None
    note: str
    ais_only_count: int = 0
    ais_only: list[AISPosition] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "status": self.status,
            "ais_records_loaded": self.ais_records_loaded,
            "matched_count": self.matched_count,
            "ais_unmatched_vessels": self.ais_unmatched_count,
            "no_ais_broadcast_observed": self.ais_unmatched_count,
            "ais_only_count": self.ais_only_count,
            "unverified_count": self.unverified_count,
            "max_time_offset_min": round(self.max_time_offset_min, 1) if self.max_time_offset_min is not None else None,
            "note": self.note,
        }


def haversine_m(lon1: float, lat1: float, lon2: float, lat2: float) -> float:
    r = 6_371_000.0
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(0.0, 1.0 - a)))


def parse_aisstream_message(msg: dict[str, Any], fallback_time: datetime | None = None) -> AISPosition | None:
    mtype = msg.get("MessageType")
    if not mtype or mtype == "SubscriptionConfirmation":
        return None
    meta = msg.get("MetaData") or {}
    body = (msg.get("Message") or {}).get(mtype) or {}

    mmsi = meta.get("MMSI") or body.get("UserID")
    lat = meta.get("latitude") or meta.get("Latitude") or body.get("Latitude")
    lon = meta.get("longitude") or meta.get("Longitude") or body.get("Longitude")
    if mmsi is None or lat is None or lon is None:
        return None
    try:
        lat_f = float(lat)
        lon_f = float(lon)
    except (TypeError, ValueError):
        return None
    if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
        return None
    if abs(lat_f) > 89.9 or (lat_f == 0.0 and lon_f == 0.0):
        return None

    ts = fallback_time or datetime.now(timezone.utc)
    raw_ts = meta.get("time_utc")
    if isinstance(raw_ts, str):
        try:
            # AISStream time_utc often looks like "2026-11-21 14:16:05.123456 +0000 UTC"
            cleaned = raw_ts.replace(" +0000 UTC", "+00:00").replace(" UTC", "+00:00").strip()
            ts = datetime.fromisoformat(cleaned)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
        except ValueError:
            pass

    name = (meta.get("ShipName") or "").strip() or None
    sog = body.get("Sog")
    cog = body.get("Cog")
    heading = body.get("TrueHeading")
    if heading is None:
        heading = body.get("Heading")
    nav = body.get("NavigationalStatus")
    heading_f = float(heading) if isinstance(heading, (int, float)) and 0.0 <= float(heading) < 360.0 else None
    nav_i = int(nav) if isinstance(nav, (int, float)) and int(nav) != 15 else (int(nav) if isinstance(nav, (int, float)) else None)
    if isinstance(nav, (int, float)) and int(nav) == 15:
        nav_i = None
    return AISPosition(
        mmsi=str(mmsi),
        lon=lon_f,
        lat=lat_f,
        timestamp_utc=ts.astimezone(timezone.utc),
        ship_name=name,
        sog_kn=float(sog) if isinstance(sog, (int, float)) and 0.0 <= sog < 102.0 else None,
        cog_deg=float(cog) if isinstance(cog, (int, float)) and 0.0 <= cog < 360.0 else None,
        heading_deg=heading_f,
        navigational_status=nav_i,
        source="aisstream",
    )


def parse_aisstream_static(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Extract static/voyage data (name, type, dimensions) from an AISStream message."""
    mtype = msg.get("MessageType")
    if mtype not in {"ShipStaticData", "StaticDataReport"}:
        return None
    meta = msg.get("MetaData") or {}
    body = (msg.get("Message") or {}).get(mtype) or {}
    # StaticDataReport may nest ReportA / ReportB
    if not body and isinstance((msg.get("Message") or {}).get(mtype), dict):
        body = (msg.get("Message") or {}).get(mtype) or {}
    report_a = body.get("ReportA") or body.get("PartA") or {}
    report_b = body.get("ReportB") or body.get("PartB") or {}
    merged = {**report_a, **report_b, **body}
    mmsi = meta.get("MMSI") or merged.get("UserID") or body.get("UserID")
    if mmsi is None:
        return None
    name = (
        (merged.get("Name") or meta.get("ShipName") or report_a.get("Name") or "")
        .strip()
        or None
    )
    dim = merged.get("Dimension") or merged.get("Dimensions") or {}
    length = width = None
    try:
        a = float(dim.get("A")) if dim.get("A") is not None else None
        b = float(dim.get("B")) if dim.get("B") is not None else None
        c = float(dim.get("C")) if dim.get("C") is not None else None
        d = float(dim.get("D")) if dim.get("D") is not None else None
        if a is not None and b is not None:
            length = a + b
        if c is not None and d is not None:
            width = c + d
    except (TypeError, ValueError):
        length = width = None
    ship_type = merged.get("Type") or merged.get("ShipType") or report_b.get("ShipType")
    try:
        ship_type_i = int(ship_type) if ship_type is not None else None
    except (TypeError, ValueError):
        ship_type_i = None
    imo = merged.get("Imo") or merged.get("IMO")
    ts = datetime.now(timezone.utc)
    raw_ts = meta.get("time_utc")
    if isinstance(raw_ts, str):
        try:
            cleaned = raw_ts.replace(" +0000 UTC", "+00:00").replace(" UTC", "+00:00").strip()
            ts = datetime.fromisoformat(cleaned)
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return {
        "mmsi": str(mmsi),
        "timestamp_utc": ts.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "ship_name": name,
        "ship_type": ship_type_i,
        "length_m": length,
        "width_m": width,
        "imo": str(imo) if imo not in (None, 0, "0") else None,
        "call_sign": (merged.get("CallSign") or "").strip() or None,
        "destination": (merged.get("Destination") or "").strip() or None,
        "source": "aisstream_static",
        "message_type": mtype,
    }


def destination_point(lon: float, lat: float, distance_m: float, bearing_deg: float) -> tuple[float, float]:
    """Forward geodesic approximation on a spherical Earth."""
    radius = 6_371_000.0
    ang = distance_m / radius
    br = math.radians(bearing_deg)
    lat1 = math.radians(lat)
    lon1 = math.radians(lon)
    lat2 = math.asin(math.sin(lat1) * math.cos(ang) + math.cos(lat1) * math.sin(ang) * math.cos(br))
    lon2 = lon1 + math.atan2(
        math.sin(br) * math.sin(ang) * math.cos(lat1),
        math.cos(ang) - math.sin(lat1) * math.sin(lat2),
    )
    return ((math.degrees(lon2) + 180.0) % 360.0) - 180.0, math.degrees(lat2)


def interpolate_track(
    positions: list[AISPosition],
    at_time: datetime,
    max_gap_min: float = 10.0,
) -> AISPosition | None:
    """Interpolate one MMSI to at_time. Linear if bracketed; else dead-reckon with SOG/COG (gap ≤ max_gap_min)."""
    if not positions:
        return None
    at_time = at_time.astimezone(timezone.utc)
    pts = sorted(positions, key=lambda p: p.timestamp_utc)
    max_gap = timedelta(minutes=max_gap_min)

    before = [p for p in pts if p.timestamp_utc <= at_time]
    after = [p for p in pts if p.timestamp_utc >= at_time]
    prev = before[-1] if before else None
    nxt = after[0] if after else None

    if prev is not None and nxt is not None and prev is not nxt:
        span = nxt.timestamp_utc - prev.timestamp_utc
        if timedelta(0) <= span <= max_gap:
            if span.total_seconds() <= 0:
                frac = 0.0
            else:
                frac = (at_time - prev.timestamp_utc).total_seconds() / span.total_seconds()
            lon = prev.lon + frac * (nxt.lon - prev.lon)
            lat = prev.lat + frac * (nxt.lat - prev.lat)
            sog = prev.sog_kn if prev.sog_kn is not None else nxt.sog_kn
            cog = prev.cog_deg if prev.cog_deg is not None else nxt.cog_deg
            return AISPosition(
                mmsi=prev.mmsi,
                lon=lon,
                lat=lat,
                timestamp_utc=at_time,
                ship_name=prev.ship_name or nxt.ship_name,
                sog_kn=sog,
                cog_deg=cog,
                heading_deg=prev.heading_deg or nxt.heading_deg,
                navigational_status=prev.navigational_status,
                ship_type=prev.ship_type or nxt.ship_type,
                length_m=prev.length_m or nxt.length_m,
                width_m=prev.width_m or nxt.width_m,
                imo=prev.imo or nxt.imo,
                call_sign=prev.call_sign or nxt.call_sign,
                source=prev.source,
                interpolated=True,
            )

    nearest = min(pts, key=lambda p: abs((p.timestamp_utc - at_time).total_seconds()))
    gap = abs(at_time - nearest.timestamp_utc)
    if gap > max_gap:
        return None
    if nearest.sog_kn is not None and nearest.cog_deg is not None:
        dt_hours = (at_time - nearest.timestamp_utc).total_seconds() / 3600.0
        dist_m = nearest.sog_kn * dt_hours * 1852.0
        lon, lat = destination_point(nearest.lon, nearest.lat, dist_m, nearest.cog_deg)
        return AISPosition(
            mmsi=nearest.mmsi,
            lon=lon,
            lat=lat,
            timestamp_utc=at_time,
            ship_name=nearest.ship_name,
            sog_kn=nearest.sog_kn,
            cog_deg=nearest.cog_deg,
            heading_deg=nearest.heading_deg,
            navigational_status=nearest.navigational_status,
            ship_type=nearest.ship_type,
            length_m=nearest.length_m,
            width_m=nearest.width_m,
            imo=nearest.imo,
            call_sign=nearest.call_sign,
            source=nearest.source,
            interpolated=True,
        )
    # No kinematics: use the nearest fix if it is still inside the gap
    out = AISPosition(**{**nearest.__dict__, "timestamp_utc": at_time, "interpolated": True})
    return out


def interpolate_positions(
    positions: list[AISPosition],
    at_time: datetime,
    max_gap_min: float = 10.0,
) -> list[AISPosition]:
    """One interpolated (or dead-reckoned) position per MMSI at at_time."""
    by_mmsi: dict[str, list[AISPosition]] = {}
    for p in positions:
        by_mmsi.setdefault(p.mmsi, []).append(p)
    out: list[AISPosition] = []
    for pts in by_mmsi.values():
        est = interpolate_track(pts, at_time, max_gap_min=max_gap_min)
        if est is not None:
            out.append(est)
    return out


def _apply_static_to_positions(positions: list[AISPosition], static_rows: list[dict[str, Any]]) -> None:
    latest: dict[str, dict[str, Any]] = {}
    for row in static_rows:
        mmsi = str(row.get("mmsi") or "")
        if mmsi:
            latest[mmsi] = row
    for pos in positions:
        row = latest.get(pos.mmsi)
        if not row:
            continue
        if not pos.ship_name:
            pos.ship_name = row.get("ship_name")
        if pos.ship_type is None:
            pos.ship_type = row.get("ship_type")
        if pos.length_m is None:
            pos.length_m = row.get("length_m")
        if pos.width_m is None:
            pos.width_m = row.get("width_m")
        if not pos.imo:
            pos.imo = row.get("imo")
        if not pos.call_sign:
            pos.call_sign = row.get("call_sign")


def _read_jsonl_maybe_gz(path: Path) -> list[dict[str, Any]]:
    import gzip

    if not path.exists():
        return []
    opener = gzip.open if path.suffix == ".gz" or path.name.endswith(".jsonl.gz") else open
    rows: list[dict[str, Any]] = []
    with opener(path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return rows


def _row_to_position(obj: dict[str, Any], default_source: str = "recorded") -> AISPosition | None:
    if "MessageType" in obj:
        return parse_aisstream_message(obj)
    if "mmsi" not in obj or "lat" not in obj or "lon" not in obj:
        return None
    try:
        raw_ts = str(obj.get("timestamp_utc") or "")
        ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        return AISPosition(
            mmsi=str(obj["mmsi"]),
            lon=float(obj["lon"]),
            lat=float(obj["lat"]),
            timestamp_utc=ts.astimezone(timezone.utc),
            ship_name=(obj.get("ship_name") or None),
            sog_kn=float(obj["sog_kn"]) if obj.get("sog_kn") not in (None, "") else None,
            cog_deg=float(obj["cog_deg"]) if obj.get("cog_deg") not in (None, "") else None,
            heading_deg=float(obj["heading_deg"]) if obj.get("heading_deg") not in (None, "") else None,
            ship_type=int(obj["ship_type"]) if obj.get("ship_type") not in (None, "") else None,
            length_m=float(obj["length_m"]) if obj.get("length_m") not in (None, "") else None,
            width_m=float(obj["width_m"]) if obj.get("width_m") not in (None, "") else None,
            imo=obj.get("imo"),
            call_sign=obj.get("call_sign"),
            source=str(obj.get("source") or default_source),
        )
    except (TypeError, ValueError, KeyError):
        return None


def load_recorded_ais(
    pass_id: str,
    ais_root: Path | None = None,
) -> tuple[list[AISPosition], dict[str, Any] | None]:
    """Load a pass-timed recording from data/ais/<pass_id>/ (positions + static)."""
    from .config import DATA_DIR

    root = ais_root or (DATA_DIR / "ais")
    folder = root / pass_id
    if not folder.is_dir():
        return [], None
    pos_path = folder / "positions.jsonl.gz"
    if not pos_path.exists():
        pos_path = folder / "positions.jsonl"
    static_path = folder / "static.jsonl.gz"
    if not static_path.exists():
        static_path = folder / "static.jsonl"
    manifest_path = folder / "manifest.json"
    manifest = None
    if manifest_path.exists():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            manifest = None
    positions: list[AISPosition] = []
    for obj in _read_jsonl_maybe_gz(pos_path):
        pos = _row_to_position(obj, default_source="recorded")
        if pos is not None:
            positions.append(pos)
    static_rows = _read_jsonl_maybe_gz(static_path)
    _apply_static_to_positions(positions, static_rows)
    return positions, manifest


def size_compatible(
    cfar_length_m: float | None,
    ais_length_m: float | None,
    max_ratio: float = 3.5,
    max_abs_diff_m: float = 80.0,
) -> bool:
    """Reject a pairing only when both lengths are known and clearly inconsistent."""
    if cfar_length_m is None or ais_length_m is None:
        return True
    if cfar_length_m <= 0 or ais_length_m <= 0:
        return True
    if abs(cfar_length_m - ais_length_m) <= max_abs_diff_m:
        return True
    ratio = max(cfar_length_m, ais_length_m) / max(1.0, min(cfar_length_m, ais_length_m))
    return ratio <= max_ratio


def ais_only_feature(pos: AISPosition) -> dict[str, Any]:
    return {
        "type": "Feature",
        "geometry": {"type": "Point", "coordinates": [round(pos.lon, 6), round(pos.lat, 6)]},
        "properties": {
            "feature_type": "ais_only",
            "ais_status": "ais_only",
            "mmsi": pos.mmsi,
            "ship_name": pos.ship_name,
            "ship_type": pos.ship_type,
            "sog_kn": pos.sog_kn,
            "cog_deg": pos.cog_deg,
            "length_m": pos.length_m,
            "width_m": pos.width_m,
            "lon": round(pos.lon, 6),
            "lat": round(pos.lat, 6),
            "note": "AIS broadcast observed at acquisition time with no corresponding CFAR radar detection.",
        },
    }


async def _collect_aisstream_async(
    api_key: str,
    bbox: tuple[float, float, float, float],
    listen_seconds: int = 25,
) -> list[AISPosition]:
    import websockets

    west, south, east, north = bbox
    sub = {
        "APIKey": api_key,
        "BoundingBoxes": [[[south, west], [north, east]]],
        "FilterMessageTypes": [
            "PositionReport",
            "StandardClassBPositionReport",
            "ExtendedClassBPositionReport",
        ],
    }
    latest_by_mmsi: dict[str, AISPosition] = {}
    deadline = asyncio.get_event_loop().time() + max(3, int(listen_seconds))

    async with websockets.connect(AISSTREAM_WS_URL, open_timeout=15) as ws:
        await ws.send(json.dumps(sub))
        while True:
            rem = deadline - asyncio.get_event_loop().time()
            if rem <= 0:
                break
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=min(rem, 5.0))
            except asyncio.TimeoutError:
                continue
            except websockets.ConnectionClosed:
                break
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue
            pos = parse_aisstream_message(msg)
            if pos is not None:
                latest_by_mmsi[pos.mmsi] = pos
    return list(latest_by_mmsi.values())


def fetch_aisstream_snapshot(
    api_key: str,
    bbox: tuple[float, float, float, float],
    listen_seconds: int = 25,
) -> list[AISPosition]:
    return asyncio.run(_collect_aisstream_async(api_key, bbox, listen_seconds))


def load_ais_cache_file(
    path: Path,
    pass_time_utc: datetime,
    window_minutes: int = 30,
) -> list[AISPosition]:
    """Load AIS records near pass_time_utc from JSONL or CSV."""
    if not path.exists():
        return []
    t0 = pass_time_utc - timedelta(minutes=window_minutes)
    t1 = pass_time_utc + timedelta(minutes=window_minutes)
    best_by_mmsi: dict[str, tuple[float, AISPosition]] = {}

    if path.suffix.lower() == ".csv":
        with open(path, encoding="utf-8") as f:
            for row in csv.DictReader(f):
                try:
                    ts = datetime.fromisoformat(row["timestamp_utc"].replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    if not (t0 <= ts <= t1):
                        continue
                    pos = AISPosition(
                        mmsi=str(row["mmsi"]),
                        lon=float(row["lon"]),
                        lat=float(row["lat"]),
                        timestamp_utc=ts,
                        ship_name=(row.get("ship_name") or "").strip() or None,
                        sog_kn=float(row["sog_kn"]) if row.get("sog_kn") else None,
                        cog_deg=float(row["cog_deg"]) if row.get("cog_deg") else None,
                        source="local_csv",
                    )
                    dt = abs((ts - pass_time_utc).total_seconds())
                    prev = best_by_mmsi.get(pos.mmsi)
                    if prev is None or dt < prev[0]:
                        best_by_mmsi[pos.mmsi] = (dt, pos)
                except Exception:
                    continue
        return [v[1] for v in best_by_mmsi.values()]

    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            pos = None
            if "MessageType" in obj:
                pos = parse_aisstream_message(obj)
            elif "mmsi" in obj and "lat" in obj and "lon" in obj:
                try:
                    ts = datetime.fromisoformat(str(obj["timestamp_utc"]).replace("Z", "+00:00"))
                    if ts.tzinfo is None:
                        ts = ts.replace(tzinfo=timezone.utc)
                    pos = AISPosition(
                        mmsi=str(obj["mmsi"]),
                        lon=float(obj["lon"]),
                        lat=float(obj["lat"]),
                        timestamp_utc=ts,
                        ship_name=obj.get("ship_name"),
                        sog_kn=obj.get("sog_kn"),
                        cog_deg=obj.get("cog_deg"),
                        source="local_jsonl",
                    )
                except Exception:
                    pos = None
            if pos is None or not (t0 <= pos.timestamp_utc <= t1):
                continue
            dt = abs((pos.timestamp_utc - pass_time_utc).total_seconds())
            prev = best_by_mmsi.get(pos.mmsi)
            if prev is None or dt < prev[0]:
                best_by_mmsi[pos.mmsi] = (dt, pos)

    return [v[1] for v in best_by_mmsi.values()]


def query_gfw_sar_presence(
    token: str,
    aoi_geom: BaseGeometry,
    pass_time_utc: datetime,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Query Global Fishing Watch v3 4Wings SAR vessel detections (matched vs unmatched).

    GFW SAR presence has ~5-day latency; suitable for historical passes and claim checks.
    """
    d0 = (pass_time_utc - timedelta(days=1)).strftime("%Y-%m-%d")
    d1 = (pass_time_utc + timedelta(days=1)).strftime("%Y-%m-%d")
    geojson_body = {"geojson": mapping(aoi_geom)}
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }

    def _fetch(matched_flag: str) -> list[dict[str, Any]]:
        params = {
            "spatial-resolution": "HIGH",
            "temporal-resolution": "HOURLY",
            "datasets[0]": "public-global-sar-presence:latest",
            "date-range": f"{d0},{d1}",
            "format": "JSON",
            "filters[0]": f"matched='{matched_flag}'",
        }
        resp = requests.post(GFW_REPORT_URL, params=params, headers=headers, json=geojson_body, timeout=45)
        resp.raise_for_status()
        data = resp.json()
        rows: list[dict[str, Any]] = []
        for entry in data.get("entries") or []:
            rows.extend(entry.get("public-global-sar-presence:latest") or [])
        target_hour = pass_time_utc.strftime("%Y-%m-%d %H")
        filtered = [r for r in rows if str(r.get("date", "")).startswith(target_hour)]
        return filtered or rows

    return _fetch("true"), _fetch("false")


def cross_check_ships(
    ships: list[ShipDetection],
    aoi_geom: BaseGeometry,
    bbox: tuple[float, float, float, float],
    pass_time_utc: datetime,
    provider: str = "auto",
    match_radius_m: float = 500.0,
    ais_cache_file: Path | None = None,
    live_listen_sec: int = 25,
    pass_id: str | None = None,
    ais_root: Path | None = None,
) -> AISMatchReport:
    """Cross-check CFAR ship targets against recorded pass AIS, a local file, or GFW."""
    if not ships:
        return AISMatchReport(
            provider="none",
            status="ok",
            ais_records_loaded=0,
            matched_count=0,
            ais_unmatched_count=0,
            unverified_count=0,
            max_time_offset_min=None,
            note="No CFAR vessel detections to cross-check.",
        )

    prov = provider.lower().strip()
    aisstream_key = (os.getenv("AISSTREAM_API_KEY") or "").strip()
    gfw_token = (os.getenv("GFW_API_TOKEN") or "").strip()
    age_days = (datetime.now(timezone.utc) - pass_time_utc).total_seconds() / 86400.0

    # 1. Pass-timed AIS recording (preferred): interpolate each MMSI to acquisition time
    if prov in {"auto", "file", "recorded"} and pass_id:
        recorded, manifest = load_recorded_ais(pass_id, ais_root=ais_root)
        if recorded:
            interpolated = interpolate_positions(recorded, pass_time_utc, max_gap_min=10.0)
            source_label = f"recorded:{pass_id}"
            if not interpolated:
                # Fall back to nearest-in-window raw positions if interpolation dropped everything
                interpolated = recorded
                source_label += "+raw"
            return _match_positions(
                ships=ships,
                positions=interpolated,
                pass_time_utc=pass_time_utc,
                match_radius_m=match_radius_m,
                provider_label=source_label,
                timely_threshold_min=30.0,
                apply_size_check=True,
            )

    # 2. Try local cache / explicit AIS file first when present and timely
    if prov in {"auto", "file"} and ais_cache_file and ais_cache_file.exists():
        cached = load_ais_cache_file(ais_cache_file, pass_time_utc, window_minutes=30)
        if cached:
            return _match_positions(
                ships=ships,
                positions=cached,
                pass_time_utc=pass_time_utc,
                match_radius_m=match_radius_m,
                provider_label=f"file:{ais_cache_file.name}",
                timely_threshold_min=30.0,
            )
        if prov == "file":
            return AISMatchReport(
                provider=f"file:{ais_cache_file.name}",
                status="skipped",
                ais_records_loaded=0,
                matched_count=0,
                ais_unmatched_count=0,
                unverified_count=len(ships),
                max_time_offset_min=None,
                note=f"No AIS records within +/-30 min of pass time in {ais_cache_file}.",
            )

    # 2. Global Fishing Watch (best for passes >= 5 days old)
    if prov == "gfw" or (prov == "auto" and age_days >= 5.0 and gfw_token):
        if not gfw_token:
            return AISMatchReport(
                provider="gfw",
                status="skipped",
                ais_records_loaded=0,
                matched_count=0,
                ais_unmatched_count=0,
                unverified_count=len(ships),
                max_time_offset_min=None,
                note="GFW_API_TOKEN not set.",
            )
        try:
            gfw_matched, gfw_unmatched = query_gfw_sar_presence(gfw_token, aoi_geom, pass_time_utc)
            return _match_gfw_cells(ships, gfw_matched, gfw_unmatched)
        except Exception as exc:
            return AISMatchReport(
                provider="gfw",
                status="error",
                ais_records_loaded=0,
                matched_count=0,
                ais_unmatched_count=0,
                unverified_count=len(ships),
                max_time_offset_min=None,
                note=f"GFW query failed: {type(exc).__name__}: {exc}",
            )

    # 3. AISStream.io live snapshot
    if prov == "aisstream" or (prov == "auto" and aisstream_key):
        if not aisstream_key:
            return AISMatchReport(
                provider="aisstream",
                status="skipped",
                ais_records_loaded=0,
                matched_count=0,
                ais_unmatched_count=0,
                unverified_count=len(ships),
                max_time_offset_min=None,
                note="AISSTREAM_API_KEY not set.",
            )
        try:
            positions = fetch_aisstream_snapshot(aisstream_key, bbox, listen_seconds=live_listen_sec)
            return _match_positions(
                ships=ships,
                positions=positions,
                pass_time_utc=pass_time_utc,
                match_radius_m=match_radius_m,
                provider_label="aisstream.io",
                timely_threshold_min=30.0,
            )
        except Exception as exc:
            return AISMatchReport(
                provider="aisstream.io",
                status="error",
                ais_records_loaded=0,
                matched_count=0,
                ais_unmatched_count=0,
                unverified_count=len(ships),
                max_time_offset_min=None,
                note=f"AISStream snapshot failed: {type(exc).__name__}: {exc}",
            )

    return AISMatchReport(
        provider="none",
        status="skipped",
        ais_records_loaded=0,
        matched_count=0,
        ais_unmatched_count=0,
        unverified_count=len(ships),
        max_time_offset_min=None,
        note="No timely AIS source configured (set AISSTREAM_API_KEY, GFW_API_TOKEN, or --ais-file).",
    )


def _match_positions(
    ships: list[ShipDetection],
    positions: list[AISPosition],
    pass_time_utc: datetime,
    match_radius_m: float,
    provider_label: str,
    timely_threshold_min: float,
    apply_size_check: bool = True,
) -> AISMatchReport:
    if not positions:
        for s in ships:
            s.ais_status = "unverified_no_ais_traffic"
        return AISMatchReport(
            provider=provider_label,
            status="skipped",
            ais_records_loaded=0,
            matched_count=0,
            ais_unmatched_count=0,
            unverified_count=len(ships),
            max_time_offset_min=None,
            note="AIS source returned 0 vessel positions in AOI/window.",
        )

    offsets = [abs((p.timestamp_utc - pass_time_utc).total_seconds()) / 60.0 for p in positions]
    median_offset = sorted(offsets)[len(offsets) // 2]
    max_offset = max(offsets)
    timely = median_offset <= timely_threshold_min

    # Scale effective search radius gently if lagged, capped at 5 km
    eff_radius = min(5000.0, match_radius_m + (median_offset * 300.0 if not timely else 0.0))

    used_mmsi: set[str] = set()
    matched = 0
    unmatched = 0
    unverified = 0

    for ship in ships:
        candidates: list[tuple[float, AISPosition]] = []
        for pos in positions:
            if pos.mmsi in used_mmsi:
                continue
            d = haversine_m(ship.lon, ship.lat, pos.lon, pos.lat)
            if d <= eff_radius:
                candidates.append((d, pos))
        candidates.sort(key=lambda t: t[0])
        best_pos: AISPosition | None = None
        best_dist = float("inf")
        for d, pos in candidates:
            if apply_size_check and not size_compatible(ship.estimated_length_m, pos.length_m):
                continue
            best_pos = pos
            best_dist = d
            break

        if best_pos is not None:
            used_mmsi.add(best_pos.mmsi)
            ship.ais_status = "ais_matched" if timely else "matched_ais_lagged"
            ship.matched_mmsi = best_pos.mmsi
            ship.matched_ship_name = best_pos.ship_name
            ship.matched_sog_kn = best_pos.sog_kn
            ship.matched_dist_m = best_dist
            matched += 1
        elif timely:
            # Neutral phrasing: a possible unbroadcast vessel, not an accusation.
            ship.ais_status = "no_ais_broadcast_observed"
            unmatched += 1
        else:
            ship.ais_status = "unverified_ais_lag"
            unverified += 1

    ais_only = [p for p in positions if p.mmsi not in used_mmsi]
    if timely:
        status = "ok"
        note = (
            f"Matched {matched}/{len(ships)} CFAR targets against {len(positions)} AIS vessels "
            f"within {match_radius_m:.0f} m (median time offset {median_offset:.1f} min). "
            f"{unmatched} CFAR target(s) had no AIS broadcast observed. "
            f"{len(ais_only)} AIS contact(s) had no corresponding radar detection."
        )
    else:
        status = "lagged_snapshot"
        note = (
            f"AIS snapshot median offset is {median_offset:.0f} min from SAR pass (AISStream has no history replay); "
            f"{matched} matched within {eff_radius:.0f} m, {unverified} left unverified due to time lag. "
            "Use scripts/ais_collector.py --record-next-pass for exact-time matching."
        )

    return AISMatchReport(
        provider=provider_label,
        status=status,
        ais_records_loaded=len(positions),
        matched_count=matched,
        ais_unmatched_count=unmatched,
        unverified_count=unverified,
        max_time_offset_min=max_offset,
        note=note,
        ais_only_count=len(ais_only),
        ais_only=ais_only,
    )


def _match_gfw_cells(
    ships: list[ShipDetection],
    gfw_matched: list[dict[str, Any]],
    gfw_unmatched: list[dict[str, Any]],
    cell_radius_m: float = 2500.0,
) -> AISMatchReport:
    matched = 0
    unmatched = 0
    unverified = 0

    for ship in ships:
        near_unmatched = any(
            haversine_m(ship.lon, ship.lat, float(r["lon"]), float(r["lat"])) <= cell_radius_m
            for r in gfw_unmatched
            if "lon" in r and "lat" in r
        )
        near_matched = any(
            haversine_m(ship.lon, ship.lat, float(r["lon"]), float(r["lat"])) <= cell_radius_m
            for r in gfw_matched
            if "lon" in r and "lat" in r
        )
        if near_matched and not near_unmatched:
            ship.ais_status = "matched_gfw_ais"
            matched += 1
        elif near_unmatched:
            ship.ais_status = "ais_unmatched_vessel"
            unmatched += 1
        else:
            ship.ais_status = "unverified_gfw_gap"
            unverified += 1

    return AISMatchReport(
        provider="gfw_sar_presence",
        status="ok",
        ais_records_loaded=len(gfw_matched) + len(gfw_unmatched),
        matched_count=matched,
        ais_unmatched_count=unmatched,
        unverified_count=unverified,
        max_time_offset_min=60.0,
        note=(
            f"Cross-checked against Global Fishing Watch SAR presence "
            f"({len(gfw_matched)} AIS-matched cells, {len(gfw_unmatched)} unmatched cells). "
            "GFW SAR presence typically lags about five days behind acquisition."
        ),
    )
