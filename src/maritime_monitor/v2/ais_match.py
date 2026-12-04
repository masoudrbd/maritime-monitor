"""AIS matching for radar vessel detections (provider-agnostic, OFF by default).

When AIS is off (pipeline.json ais.enabled = false, the default) or no provider is
configured, every vessel keeps an empty "ais" object and the label
"AIS not yet checked". Nothing is claimed about broadcasting.

When on, positions from the selected provider around the acquisition time are
interpolated to the acquisition time per MMSI (linear between fixes, or dead
reckoning with SOG/COG within max_gap_min), then matched one-to-one to radar
detections, nearest first, within dist_gate_m. Statuses:
  ais_matched                 a broadcast position matches the detection
  no_ais_broadcast_observed   coverage was adequate, but no position matched
                              (label: "not broadcasting AIS in the received data")
  unverified                  AIS coverage too sparse to check (label "AIS coverage too sparse to check")

Providers (adapters):
  recorded_aisstream  reference adapter: pass-window recordings in data/ais/<id>/ made by
                      the AISStream recorder (AISStream has no history replay)
  vesselfinder        stub for a historical-positions API (key: AIS_API_KEY)
  marinetraffic       stub for a Kpler/MarineTraffic-style API (key: AIS_API_KEY)
"""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Protocol

from .settings import REPO, parse_utc, pipeline_cfg

LABELS = {
    "not_yet_checked": "AIS not yet checked",
    "ais_matched": "AIS matched",
    "no_ais_broadcast_observed": "not broadcasting AIS in the received data",
    "unverified": "AIS coverage too sparse to check",
}
DEFAULTS = {"enabled": False, "provider": "recorded_aisstream", "dist_gate_m": 1000.0, "max_gap_min": 10.0,
            "time_window_min": 30.0, "min_positions": 20, "recordings_dir": "data/ais"}


@dataclass
class Fix:
    mmsi: str
    lon: float
    lat: float
    t: datetime
    sog_kn: float | None = None
    cog_deg: float | None = None
    name: str | None = None
    ship_type: int | None = None
    length_m: float | None = None


class AISProvider(Protocol):
    name: str

    def positions(self, t_utc: datetime, bbox: tuple[float, float, float, float], window_min: float) -> list[Fix]:
        ...


def cfg() -> dict:
    return {**DEFAULTS, **(pipeline_cfg().get("ais") or {})}


# ------------------------------------------------------------------ providers
class RecordedAISStream:
    """Reads recordings whose window covers the acquisition time (any recording folder name)."""
    name = "recorded_aisstream"

    def __init__(self, root: Path | None = None):
        self.root = root or (REPO / cfg()["recordings_dir"])

    def positions(self, t_utc, bbox, window_min):
        from ..ais import load_recorded_ais

        out: list[Fix] = []
        for man in sorted(self.root.glob("*/manifest.json")):
            try:
                m = json.loads(man.read_text())
                w0, w1 = parse_utc(m["window_start_utc"]), parse_utc(m["window_end_utc"])
            except Exception:
                continue
            if not (w0 <= t_utc <= w1):
                continue
            pos, _ = load_recorded_ais(man.parent.name, ais_root=self.root)
            for p in pos:
                out.append(Fix(p.mmsi, p.lon, p.lat, p.timestamp_utc, p.sog_kn, p.cog_deg, p.ship_name, p.ship_type, p.length_m))
        return _clip(out, t_utc, bbox, window_min)


class _KeyedStub:
    name = "stub"
    doc = ""

    def __init__(self):
        self.key = os.environ.get("AIS_API_KEY", "")

    def positions(self, t_utc, bbox, window_min):
        if not self.key:
            raise RuntimeError(f"{self.name}: AIS_API_KEY is not set")
        raise NotImplementedError(f"{self.name} adapter is a stub: {self.doc}")


class VesselFinderStub(_KeyedStub):
    name = "vesselfinder"
    doc = "implement a historical positions-in-area query for [t - window, t + window] and map rows to Fix"


class MarineTrafficStub(_KeyedStub):
    name = "marinetraffic"
    doc = "implement a Kpler/MarineTraffic-style historical area/track query and map rows to Fix"


PROVIDERS = {c.name: c for c in (RecordedAISStream, VesselFinderStub, MarineTrafficStub)}


def _clip(fixes: Iterable[Fix], t_utc, bbox, window_min) -> list[Fix]:
    w, s, e, n = bbox
    dt = timedelta(minutes=window_min)
    return [f for f in fixes if w <= f.lon <= e and s <= f.lat <= n and abs(f.t - t_utc) <= dt]


# ------------------------------------------------------------------ geometry + interpolation
def haversine_m(lon1, lat1, lon2, lat2) -> float:
    r = 6371008.8
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = math.sin((p2 - p1) / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _dest(lon, lat, dist_m, brg_deg):
    r = 6371008.8
    d = dist_m / r; b = math.radians(brg_deg); p1 = math.radians(lat); l1 = math.radians(lon)
    p2 = math.asin(math.sin(p1) * math.cos(d) + math.cos(p1) * math.sin(d) * math.cos(b))
    l2 = l1 + math.atan2(math.sin(b) * math.sin(d) * math.cos(p1), math.cos(d) - math.sin(p1) * math.sin(p2))
    return math.degrees(l2), math.degrees(p2)


def interpolate(track: list[Fix], t: datetime, max_gap_min: float) -> tuple[Fix, float, bool] | None:
    """Position of one MMSI at t: (fix, time offset in min to the nearest real fix, interpolated?)."""
    pts = sorted(track, key=lambda f: f.t)
    gap = timedelta(minutes=max_gap_min)
    prev = next((f for f in reversed(pts) if f.t <= t), None)
    nxt = next((f for f in pts if f.t >= t), None)
    if prev and nxt and prev is not nxt and (nxt.t - prev.t) <= gap:
        span = (nxt.t - prev.t).total_seconds()
        k = (t - prev.t).total_seconds() / span if span > 0 else 0.0
        off = min(abs((t - prev.t).total_seconds()), abs((nxt.t - t).total_seconds())) / 60
        return Fix(prev.mmsi, prev.lon + k * (nxt.lon - prev.lon), prev.lat + k * (nxt.lat - prev.lat), t,
                   prev.sog_kn, prev.cog_deg, prev.name or nxt.name, prev.ship_type or nxt.ship_type,
                   prev.length_m or nxt.length_m), off, True
    near = min(pts, key=lambda f: abs((f.t - t).total_seconds()))
    off_s = (t - near.t).total_seconds()
    if abs(off_s) > gap.total_seconds():
        return None
    if near.sog_kn is not None and near.cog_deg is not None and off_s != 0:
        dist = near.sog_kn * 1852.0 * off_s / 3600.0
        lon, lat = _dest(near.lon, near.lat, dist, near.cog_deg)
        return Fix(near.mmsi, lon, lat, t, near.sog_kn, near.cog_deg, near.name, near.ship_type, near.length_m), abs(off_s) / 60, True
    return Fix(**{**near.__dict__, "t": t}), abs(off_s) / 60, off_s != 0


# ------------------------------------------------------------------ matching
def _set(p: dict, status: str, ais: dict | None = None) -> None:
    p["ais"] = ais or {}
    p["ais_status"] = status
    p["ais_status_label"] = LABELS[status]


def mark_not_checked(fc: dict) -> dict:
    for f in fc.get("features") or []:
        _set(f.setdefault("properties", {}), "not_yet_checked")
    return fc


def match(fc: dict, fixes: list[Fix], t_acq: datetime, dist_gate_m: float, max_gap_min: float,
          min_positions: int) -> dict:
    """Annotate vessel features in place; returns a small report."""
    feats = fc.get("features") or []
    if len(fixes) < min_positions:
        for f in feats:
            _set(f.setdefault("properties", {}), "unverified")
        return {"status": "sparse", "positions": len(fixes), "matched": 0}
    tracks: dict[str, list[Fix]] = {}
    for x in fixes:
        tracks.setdefault(x.mmsi, []).append(x)
    at_t = []
    for mmsi, tr in tracks.items():
        r = interpolate(tr, t_acq, max_gap_min)
        if r:
            at_t.append(r)
    pairs = []
    for i, f in enumerate(feats):
        lon, lat = f["geometry"]["coordinates"][:2]
        for j, (fx, off, interp) in enumerate(at_t):
            d = haversine_m(lon, lat, fx.lon, fx.lat)
            if d <= dist_gate_m:
                pairs.append((d, i, j))
    pairs.sort()
    used_i, used_j, matched = set(), set(), {}
    for d, i, j in pairs:
        if i in used_i or j in used_j:
            continue
        used_i.add(i); used_j.add(j); matched[i] = (d, j)
    for i, f in enumerate(feats):
        p = f.setdefault("properties", {})
        if i in matched:
            d, j = matched[i]; fx, off, interp = at_t[j]
            _set(p, "ais_matched", {"mmsi": fx.mmsi, "name": fx.name, "distance_m": round(d, 1),
                                    "time_offset_min": round(off, 2), "interpolated": interp,
                                    "sog_kn": fx.sog_kn, "ship_type": fx.ship_type})
        else:
            _set(p, "no_ais_broadcast_observed")
    return {"status": "ok", "positions": len(fixes), "tracks_at_time": len(at_t), "matched": len(matched),
            "ais_only": len(at_t) - len(used_j), "unmatched": len(feats) - len(matched)}


def annotate_pass(vessels_path: Path, t_mid_utc: str, bbox: tuple[float, float, float, float]) -> dict:
    """Entry point used by run.py. Writes the vessels file back; never raises for provider problems."""
    c = cfg()
    fc = json.loads(vessels_path.read_text())
    report = {"enabled": bool(c["enabled"]), "provider": c["provider"]}
    if not c["enabled"] or os.environ.get("MM_AIS") == "0":
        mark_not_checked(fc)
        report["status"] = "off"
    else:
        t = parse_utc(t_mid_utc)
        try:
            prov = PROVIDERS[c["provider"]]()
            fixes = prov.positions(t, bbox, c["time_window_min"])
            report.update(match(fc, fixes, t, c["dist_gate_m"], c["max_gap_min"], c["min_positions"]))
        except Exception as e:
            mark_not_checked(fc)
            report["status"] = f"provider_error: {type(e).__name__}: {str(e)[:120]}"
    vessels_path.write_text(json.dumps(fc))
    return report
