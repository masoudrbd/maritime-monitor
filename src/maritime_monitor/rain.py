"""Convective rain-cell filtering via GPM IMERG (NASA Earthdata) + SAR gust-front shape heuristic."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

# One IMERG granule fetch is reused for every slick in the same half-hour.
# Without this cache, a busy scene can issue hundreds of identical NASA
# HTTP requests and stall the pipeline for many minutes.
_IMERG_CACHE: dict[tuple, tuple[str, str | None, float | None]] = {}

CMR_GRANULES_URL = "https://cmr.earthdata.nasa.gov/search/granules.json"


@dataclass
class RainAssessment:
    imerg_status: str  # ok | skipped | no_granule | error
    imerg_product: str | None
    precip_mm_hr: float | None
    sar_rain_heuristic: bool
    bright_rim_excess_db: float
    rain_cell_suspect: bool
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "imerg_status": self.imerg_status,
            "imerg_product": self.imerg_product,
            "precip_mm_hr": round(self.precip_mm_hr, 2) if self.precip_mm_hr is not None else None,
            "sar_rain_heuristic": self.sar_rain_heuristic,
            "bright_rim_excess_db": round(self.bright_rim_excess_db, 2),
            "rain_cell_suspect": self.rain_cell_suspect,
            "note": self.note,
        }


def _earthdata_session() -> requests.Session | None:
    token = (os.getenv("EARTHDATA_TOKEN") or "").strip()
    user = (os.getenv("EARTHDATA_USER") or "").strip()
    pw = (os.getenv("EARTHDATA_PASS") or "").strip()
    s = requests.Session()
    s.headers.update({"User-Agent": "maritime-environmental-monitor/0.1"})
    if token:
        s.headers["Authorization"] = f"Bearer {token}"
        return s
    if user and pw:
        s.auth = (user, pw)
        return s
    return None


def _imerg_grid_indices(bbox: tuple[float, float, float, float]) -> tuple[int, int, int, int]:
    """Convert WGS84 bbox to 0.1-deg GPM IMERG V07 (lon, lat) grid indices."""
    west, south, east, north = bbox
    lon0 = max(0, min(3599, int(round((west + 179.95) / 0.1))))
    lon1 = max(lon0, min(3599, int(round((east + 179.95) / 0.1))))
    lat0 = max(0, min(1799, int(round((south + 89.95) / 0.1))))
    lat1 = max(lat0, min(1799, int(round((north + 89.95) / 0.1))))
    return lon0, lon1, lat0, lat1


def _parse_opendap_ascii_values(text: str) -> list[float]:
    """Extract numeric precipitation values from an OPeNDAP .ascii response."""
    vals: list[float] = []
    in_data = False
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("---------------------------------------------"):
            in_data = True
            continue
        if not in_data:
            continue
        if s.startswith("Grid.precipitation") or "[" in s:
            parts = s.split(",", 1)
            payload = parts[1] if len(parts) > 1 else ""
        else:
            payload = s
        for tok in re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", payload):
            v = float(tok)
            if v >= 0.0 and v < 500.0:
                vals.append(v)
    return vals


def _imerg_half_hour(acq_time_utc: datetime) -> datetime:
    dt = acq_time_utc.astimezone(timezone.utc).replace(second=0, microsecond=0)
    return dt.replace(minute=0 if dt.minute < 30 else 30)


def fetch_gpm_imerg_precip(
    bbox: tuple[float, float, float, float],
    acq_time_utc: datetime,
) -> tuple[str, str | None, float | None]:
    """Fetch max GPM IMERG precipitation rate (mm/hr) over bbox near acq_time_utc."""
    # Pad and snap to 0.1 deg so every slick in one pass shares a single granule request.
    pad = 1.5
    wide = (
        float(bbox[0]) - pad,
        float(bbox[1]) - pad,
        float(bbox[2]) + pad,
        float(bbox[3]) + pad,
    )
    half = _imerg_half_hour(acq_time_utc)
    cache_key = (half.isoformat(),)
    if cache_key in _IMERG_CACHE:
        return _IMERG_CACHE[cache_key]
    lon0, lon1, lat0, lat1 = _imerg_grid_indices(wide)

    sess = _earthdata_session()
    if sess is None:
        result = ("skipped", None, None)
        _IMERG_CACHE[cache_key] = result
        return result

    t0 = (acq_time_utc - timedelta(minutes=25)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    t1 = (acq_time_utc + timedelta(minutes=25)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    constraint = f"Grid/precipitation[0:0][{lon0}:{lon1}][{lat0}:{lat1}]"

    for short_name in ("GPM_3IMERGHHE", "GPM_3IMERGHHL", "GPM_3IMERGHH"):
        try:
            r = requests.get(
                CMR_GRANULES_URL,
                params={"short_name": short_name, "temporal": f"{t0},{t1}", "page_size": "2"},
                timeout=20,
            )
            r.raise_for_status()
            entries = (r.json().get("feed") or {}).get("entry") or []
            if not entries:
                continue
            opendap_url = next(
                (lk.get("href") for lk in (entries[0].get("links") or []) if "opendap" in (lk.get("href") or "")),
                None,
            )
            if not opendap_url:
                continue
            dap_req = f"{opendap_url}.ascii?{constraint}"
            rd = sess.get(dap_req, timeout=30)
            if rd.status_code in {401, 403}:
                result = ("error", short_name, None)
                _IMERG_CACHE[cache_key] = result
                return result
            rd.raise_for_status()
            vals = _parse_opendap_ascii_values(rd.text)
            if vals:
                result = ("ok", short_name, float(max(vals)))
            else:
                result = ("ok", short_name, 0.0)
            _IMERG_CACHE[cache_key] = result
            return result
        except Exception:
            continue

    result = ("no_granule", None, None)
    _IMERG_CACHE[cache_key] = result
    return result


def assess_rain_cell(
    bbox: tuple[float, float, float, float],
    acq_time_utc: datetime,
    elongation: float,
    compactness: float,
    bright_rim_excess_db: float,
    enable_imerg: bool = True,
    rain_threshold_mm_hr: float = 1.0,
) -> RainAssessment:
    """Evaluate convective rain-cell likelihood from GPM IMERG + SAR gust-front morphology."""
    # Roundish/lobed dark core (elong < 2.2 or compactness > 0.35) + bright gust-front rim (> +1.3 dB)
    sar_heuristic = (bright_rim_excess_db >= 1.3) and (elongation < 2.4 or compactness >= 0.35)

    if enable_imerg:
        status, prod, precip = fetch_gpm_imerg_precip(bbox, acq_time_utc)
    else:
        status, prod, precip = "skipped", None, None

    imerg_rain = (precip is not None) and (precip >= rain_threshold_mm_hr)
    suspect = imerg_rain or sar_heuristic

    parts = []
    if status == "ok" and precip is not None:
        parts.append(f"GPM IMERG ({prod}): {precip:.2f} mm/hr")
    elif status == "skipped":
        parts.append("GPM IMERG skipped (no EARTHDATA_TOKEN/credentials)")
    else:
        parts.append(f"GPM IMERG {status}")

    if sar_heuristic:
        parts.append(
            f"SAR gust-front heuristic triggered (rim +{bright_rim_excess_db:.1f} dB, elong {elongation:.1f})"
        )
    else:
        parts.append(f"SAR rim {bright_rim_excess_db:+.1f} dB")

    return RainAssessment(
        imerg_status=status,
        imerg_product=prod,
        precip_mm_hr=precip,
        sar_rain_heuristic=sar_heuristic,
        bright_rim_excess_db=bright_rim_excess_db,
        rain_cell_suspect=suspect,
        note="; ".join(parts),
    )
