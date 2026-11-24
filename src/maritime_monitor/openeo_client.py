"""openEO client for CDSE Sentinel-1 GRD (sigma0) and targeted S3 OLCI / S2 L2A checks."""

from __future__ import annotations

import math
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from pyproj import Geod
from shapely.geometry import box
from shapely.geometry.base import BaseGeometry

from .catalog import SatellitePass
from .config import CDSE_TOKEN_URL, OPENEO_URL, utm_epsg_from_lon_lat

GEOD = Geod(ellps="WGS84")

# CDSE SENTINEL1_GRD only supports coefficient="sigma0-ellipsoid".
# ellipsoid_incidence_angle=True is advertised in the process description and
# passes validate_process_graph (0 credits), but the batch job then fails at
# runtime with FeatureUnsupported and often leaves job.logs() empty.
# See: https://forum.dataspace.copernicus.eu/t/error-in-sar-backscatter-when-ellipsoid-incidence-angle-true/5247
# Incidence is estimated locally instead (wind.estimate_iw_incidence_grid).
CDSE_SAR_BACKSCATTER_KWARGS: dict[str, Any] = {
    "coefficient": "sigma0-ellipsoid",
    "noise_removal": True,
    "ellipsoid_incidence_angle": False,
}

# CDSE defaults are executor-memory=2G and executor-memoryOverhead=1800m;
# python-memory is derived from that overhead unless set explicitly.
# sar_backscatter (Orfeo) runs in the Python worker, so under-sizing
# python-memory can stall the job with no further logs. Request 3G Python
# memory (official guidance for S1 backscatter) and leave other Spark
# defaults alone so we do not shrink the overhead budget.
DEFAULT_JOB_OPTIONS: dict[str, str] = {
    "python-memory": "3G",
}

# CDSE returns HTTP 429 when two batch jobs are created together. Retry the
# same create/start/status call; do not submit a second job for a start that
# was only rate-limited.
_RATE_LIMIT_ATTEMPTS = 5
_RATE_LIMIT_BACKOFF_CAP_S = 30.0
_TILE_START_GAP_S = 1.0

OPENEO_WEB_EDITOR = "https://open.dataspace.copernicus.eu/"


@dataclass
class TileSpec:
    tile_id: str
    bbox: tuple[float, float, float, float]
    utm_epsg: str


def connect_openeo(url: str = OPENEO_URL, authenticate: bool = True):
    """Connect and authenticate to CDSE openEO (headless when credentials are set)."""
    import openeo

    conn = openeo.connect(url)
    if not authenticate:
        return conn

    client_id = (os.getenv("OPENEO_CLIENT_ID") or "").strip()
    client_secret = (os.getenv("OPENEO_CLIENT_SECRET") or "").strip()
    refresh_token = (os.getenv("OPENEO_REFRESH_TOKEN") or "").strip()

    if client_id and client_secret:
        conn.authenticate_oidc_client_credentials(
            client_id=client_id,
            client_secret=client_secret,
        )
        return conn

    if refresh_token:
        conn.authenticate_oidc_refresh_token(
            client_id=client_id or None,
            refresh_token=refresh_token,
        )
        return conn

    if _authenticate_with_cdse_password(conn):
        return conn

    conn.authenticate_oidc()
    return conn


def _authenticate_with_cdse_password(conn) -> bool:
    """Headless auth via CDSE_USER/CDSE_PASSWORD (password grant + refresh token).

    The public openEO client does not accept a direct ROPC grant, but a CDSE
    identity-token password grant yields a refresh token that openEO accepts.
    Never logs token or password values.
    """
    import requests

    user = (os.getenv("CDSE_USER") or "").strip()
    password = (os.getenv("CDSE_PASSWORD") or "").strip()
    if not user or not password:
        return False

    resp = requests.post(
        CDSE_TOKEN_URL,
        data={
            "client_id": "cdse-public",
            "username": user,
            "password": password,
            "grant_type": "password",
        },
        timeout=30,
    )
    resp.raise_for_status()
    payload = resp.json()
    refresh = (payload.get("refresh_token") or "").strip()
    access = (payload.get("access_token") or "").strip()
    if refresh:
        try:
            conn.authenticate_oidc_refresh_token(
                client_id="cdse-public",
                refresh_token=refresh,
            )
            return True
        except Exception:
            pass
    if access:
        conn.authenticate_oidc_access_token(access)
        return True
    raise RuntimeError("CDSE password grant returned no usable token.")


def plan_tiles(
    pass_obj: SatellitePass,
    max_tile_km: float = 150.0,
    min_tile_overlap_km2: float = 50.0,
) -> list[TileSpec]:
    """Split a pass's AOI intersection into <= max_tile_km tiles that intersect the swath."""
    inter: BaseGeometry | None = pass_obj.aoi_intersection
    if inter is None or inter.is_empty:
        return []

    west, south, east, north = inter.bounds
    mid_lat = 0.5 * (south + north)
    km_per_deg_lat = 111.32
    km_per_deg_lon = max(1e-3, 111.32 * math.cos(math.radians(mid_lat)))

    width_km = (east - west) * km_per_deg_lon
    height_km = (north - south) * km_per_deg_lat

    nx = max(1, math.ceil(width_km / max_tile_km))
    ny = max(1, math.ceil(height_km / max_tile_km))

    dx = (east - west) / nx
    dy = (north - south) / ny

    tiles: list[TileSpec] = []
    idx = 0
    for iy in range(ny):
        for ix in range(nx):
            tx0 = west + ix * dx
            tx1 = west + (ix + 1) * dx
            ty0 = south + iy * dy
            ty1 = south + (iy + 1) * dy
            tbox = box(tx0, ty0, tx1, ty1)
            sub = inter.intersection(tbox)
            if sub.is_empty:
                continue
            area_m2, _ = GEOD.geometry_area_perimeter(sub)
            if abs(area_m2) / 1e6 < min_tile_overlap_km2:
                continue
            sb = sub.bounds
            c_lon = 0.5 * (sb[0] + sb[2])
            c_lat = 0.5 * (sb[1] + sb[3])
            idx += 1
            tiles.append(
                TileSpec(
                    tile_id=f"tile_{idx:02d}",
                    bbox=sb,
                    utm_epsg=utm_epsg_from_lon_lat(c_lon, c_lat),
                )
            )
    return tiles


def build_grd_backscatter_cube(
    connection,
    tile: TileSpec,
    temporal_window: tuple[str, str],
    orbit_direction: str | None = None,
    resolution_m: int = 20,
    bands: list[str] | None = None,
    include_incidence_angle: bool = False,
):
    """Build a SENTINEL1_GRD sigma0-ellipsoid datacube saved as GeoTIFF.

    ``include_incidence_angle`` is accepted for backward compatibility but is
    always forced off: CDSE does not support the ellipsoid incidence band on
    SENTINEL1_GRD (FeatureUnsupported at batch runtime; validation still passes).
    """
    if include_incidence_angle:
        print(
            "  Warning: ellipsoid_incidence_angle is not supported on CDSE "
            "SENTINEL1_GRD; requesting sigma0-ellipsoid only. Incidence will "
            "be estimated locally from IW geometry.",
            file=sys.stderr,
        )

    selected_bands = bands or ["VV", "VH"]
    props: dict[str, Any] = {
        "sar:instrument_mode": lambda mode: mode == "IW",
    }
    if orbit_direction and orbit_direction.upper() in {"ASCENDING", "DESCENDING"}:
        target_dir = orbit_direction.upper()
        props["sat:orbit_state"] = lambda state, d=target_dir: state == d

    west, south, east, north = tile.bbox
    cube = connection.load_collection(
        "SENTINEL1_GRD",
        spatial_extent={
            "west": float(west),
            "south": float(south),
            "east": float(east),
            "north": float(north),
            "crs": "EPSG:4326",
        },
        temporal_extent=list(temporal_window),
        bands=selected_bands,
        properties=props,
    )
    cube = cube.sar_backscatter(**CDSE_SAR_BACKSCATTER_KWARGS)
    cube = cube.resample_spatial(resolution=int(resolution_m), projection=tile.utm_epsg)
    cube = cube.reduce_dimension(dimension="t", reducer="mean")
    return cube.save_result(format="GTiff")


def validate_tile_graph(
    connection,
    pass_obj: SatellitePass,
    tile: TileSpec,
    resolution_m: int = 20,
) -> list[dict[str, Any]]:
    """Validate process graph against CDSE openEO backend (no credits consumed)."""
    cube = build_grd_backscatter_cube(
        connection=connection,
        tile=tile,
        temporal_window=pass_obj.temporal_window,
        orbit_direction=pass_obj.orbit_direction,
        resolution_m=resolution_m,
    )
    res = connection.validate_process_graph(cube)
    return list(res or [])


def _extract_credits(job) -> float | None:
    try:
        meta = job.describe()
        costs = meta.get("costs")
        if costs is not None:
            return float(costs)
        usage = meta.get("usage") or {}
        credits = usage.get("credits")
        if isinstance(credits, dict):
            val = credits.get("value")
            return float(val) if val is not None else None
        if credits is not None:
            return float(credits)
    except Exception:
        pass
    return None


def format_failed_job_report(job, label: str) -> str:
    """Human-readable failure report: logs if present, otherwise job id + hint."""
    job_id = getattr(job, "job_id", None) or getattr(job, "id", None) or "unknown"
    lines = [f"openEO batch job {job_id} failed ({label})."]
    try:
        meta = job.describe() or {}
        lines.append(
            "  status={status} costs={costs} usage={usage}".format(
                status=meta.get("status"),
                costs=meta.get("costs"),
                usage=meta.get("usage"),
            )
        )
        for key in ("error", "message", "status_message"):
            val = meta.get(key)
            if val:
                lines.append(f"  {key}: {val}")
    except Exception as exc:
        lines.append(f"  describe() failed: {type(exc).__name__}: {exc}")

    logs: list[Any] = []
    try:
        for level in ("error", "warning", "info", "debug"):
            try:
                entries = list(job.logs(level=level) or [])
            except TypeError:
                entries = list(job.logs() or [])
            if entries:
                logs = entries
                break
        if not logs:
            logs = list(job.logs() or [])
    except Exception as exc:
        lines.append(f"  logs() failed: {type(exc).__name__}: {exc}")

    if logs:
        for entry in logs[:50]:
            lines.append(f"  log: {entry}")
    else:
        lines.append("  job.logs() returned no entries at any level.")
        lines.append(f"  Job id: {job_id}")
        lines.append(
            f"  Inspect it in the openEO Web Editor: {OPENEO_WEB_EDITOR} "
            "(look up the job id)."
        )
        lines.append(
            "  Hint: empty logs and a short runtime often mean a backend "
            "FeatureUnsupported error that is not written to the log stream. "
            "On CDSE SENTINEL1_GRD, sar_backscatter(ellipsoid_incidence_angle=True) "
            "is not supported even when validate_process_graph returns no errors "
            "(forum thread 5247)."
        )
    return "\n".join(lines)


def _coerce_http_status(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _exception_chain(exc: BaseException):
    seen: set[int] = set()
    current: BaseException | None = exc
    while isinstance(current, BaseException) and id(current) not in seen:
        seen.add(id(current))
        yield current
        cause = getattr(current, "__cause__", None)
        current = cause if isinstance(cause, BaseException) else None


def _exception_http_status(exc: BaseException) -> int | None:
    """Status from OpenEoApiError, OpenEoApiPlainError, or requests.HTTPError."""
    for attr in ("http_status_code", "status_code", "status"):
        code = _coerce_http_status(getattr(exc, attr, None))
        if code is not None:
            return code
    response = getattr(exc, "response", None)
    if response is not None:
        code = _coerce_http_status(getattr(response, "status_code", None))
        if code is not None:
            return code
    return None


def _exception_text(exc: BaseException) -> str:
    parts = [str(exc)]
    message = getattr(exc, "message", None)
    if isinstance(message, str):
        parts.append(message)
    for arg in getattr(exc, "args", ()):
        if isinstance(arg, str):
            parts.append(arg)
    return "\n".join(parts)


def _is_too_many_requests(exc: BaseException) -> bool:
    """True for HTTP 429 / 'Too Many Requests'.

    Matches openeo ``OpenEoApiError`` / ``OpenEoApiPlainError`` (status 429),
    ``requests.HTTPError`` (status 429), or any message containing
    ``Too Many Requests``.
    """
    for current in _exception_chain(exc):
        if _exception_http_status(current) == 429:
            return True
        if "Too Many Requests" in _exception_text(current):
            return True
    return False


def _header_value(headers: Any, name: str) -> Any:
    if headers is None:
        return None
    getter = getattr(headers, "get", None)
    if callable(getter):
        direct = getter(name)
        if direct is not None:
            return direct
    if hasattr(headers, "items"):
        wanted = name.lower()
        for key, value in headers.items():
            if str(key).lower() == wanted:
                return value
    return None


def _parse_retry_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        seconds = float(value)
        return seconds if seconds >= 0 else None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    else:
        return seconds if seconds >= 0 else None
    try:
        from email.utils import parsedate_to_datetime

        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _retry_after_seconds(exc: BaseException) -> float | None:
    """Seconds from a Retry-After or X-Retry-In header, when the error carries one."""
    for current in _exception_chain(exc):
        sources = []
        response = getattr(current, "response", None)
        if response is not None:
            sources.append(getattr(response, "headers", None))
        sources.append(getattr(current, "headers", None))
        for headers in sources:
            for name in ("Retry-After", "X-Retry-In"):
                parsed = _parse_retry_seconds(_header_value(headers, name))
                if parsed is not None:
                    return parsed
        text = _exception_text(current)
        lowered = text.lower()
        for name in ("Retry-After", "X-Retry-In"):
            idx = lowered.find(name.lower())
            if idx < 0:
                continue
            tail = text[idx + len(name) :].lstrip(" \t:=\"'")
            token: list[str] = []
            for ch in tail:
                if ch.isdigit() or (ch == "." and token):
                    token.append(ch)
                else:
                    break
            parsed = _parse_retry_seconds("".join(token))
            if parsed is not None:
                return parsed
    return None


def _rate_limit_backoff_seconds(failed_attempt: int) -> float:
    """5s, 10s, 20s, ... capped at 30s. ``failed_attempt`` is 1-based."""
    delay = 5.0 * (2 ** (failed_attempt - 1))
    return min(_RATE_LIMIT_BACKOFF_CAP_S, delay)


def _format_delay_seconds(delay: float) -> str:
    if abs(delay - round(delay)) < 1e-9:
        return str(int(round(delay)))
    return f"{delay:g}"


def _call_with_rate_limit_retry(phase: str, fn: Callable[[], Any], *, label: str) -> Any:
    """Run ``fn`` up to 5 times. Only HTTP 429 is retried."""
    for attempt in range(1, _RATE_LIMIT_ATTEMPTS + 1):
        try:
            return fn()
        except Exception as exc:
            if not _is_too_many_requests(exc) or attempt >= _RATE_LIMIT_ATTEMPTS:
                raise
            delay = _retry_after_seconds(exc)
            if delay is None:
                delay = _rate_limit_backoff_seconds(attempt)
            print(
                f"  [{label}] rate-limited on {phase} ... retrying in {_format_delay_seconds(delay)}s",
                file=sys.stderr,
            )
            time.sleep(delay)
    raise RuntimeError(f"rate-limit retry loop exited without a result ({phase})")


def start_job_and_wait(cube, *, title: str, label: str, job_options: dict | None = None):
    """Create a batch job, wait for it, and print logs (or a hint) on failure.

    Create, start, and status polls are retried on HTTP 429. A failed start is
    retried on the same job object. A 429 is not reported as a failed batch job
    and does not print the FeatureUnsupported hint.
    """
    opts = DEFAULT_JOB_OPTIONS if job_options is None else job_options
    job = _call_with_rate_limit_retry(
        "create",
        lambda: cube.create_job(title=title, job_options=opts),
        label=label,
    )
    original_start = job.start
    original_describe = job.describe
    started = False

    def start_same_job():
        nonlocal started
        if started:
            return job
        result = _call_with_rate_limit_retry("start", original_start, label=label)
        started = True
        return result

    def describe_with_retry():
        return _call_with_rate_limit_retry("status", original_describe, label=label)

    try:
        job.start = start_same_job
        job.describe = describe_with_retry
        try:
            job.start_and_wait(print=lambda msg: print(f"  [{label}] {msg}"))
        except Exception as exc:
            if _is_too_many_requests(exc):
                raise
            try:
                print(format_failed_job_report(job, label), file=sys.stderr)
            except Exception as report_exc:
                print(
                    f"  Failed to collect logs for openEO job {getattr(job, 'job_id', '?')}: "
                    f"{type(report_exc).__name__}: {report_exc}",
                    file=sys.stderr,
                )
            raise
    finally:
        job.start = original_start
        job.describe = original_describe
    return job


def _run_single_tile_job(
    connection,
    pass_obj: SatellitePass,
    tile: TileSpec,
    out_dir: Path,
    resolution_m: int,
) -> tuple[Path, float | None]:
    cube = build_grd_backscatter_cube(
        connection=connection,
        tile=tile,
        temporal_window=pass_obj.temporal_window,
        orbit_direction=pass_obj.orbit_direction,
        resolution_m=resolution_m,
    )
    job_title = f"maritime_monitor_{pass_obj.pass_id}_{tile.tile_id}_{resolution_m}m"
    job = start_job_and_wait(cube, title=job_title, label=tile.tile_id)

    tile_dir = out_dir / tile.tile_id
    tile_dir.mkdir(parents=True, exist_ok=True)
    results = job.get_results()
    results.download_files(tile_dir)

    tiffs = sorted(tile_dir.glob("*.tif")) + sorted(tile_dir.glob("*.tiff"))
    if not tiffs:
        raise RuntimeError(f"openEO job {job.job_id} produced no GeoTIFF in {tile_dir}")

    credits = _extract_credits(job)
    return tiffs[0], credits


def fetch_pass_tiles(
    connection,
    pass_obj: SatellitePass,
    tiles: list[TileSpec],
    out_dir: Path,
    resolution_m: int = 20,
    max_concurrent_jobs: int = 2,
) -> list[tuple[TileSpec, Path, float | None]]:
    """Run openEO batch jobs for a pass's tiles, one after another.

    ``max_concurrent_jobs`` is kept for compatibility. Tiles are always started
    sequentially, with a 1 second gap, so a 429 on one tile cannot abort a
    sibling that was launched in parallel.
    """
    _ = max_concurrent_jobs
    out: list[tuple[TileSpec, Path, float | None]] = []
    for index, tile in enumerate(tiles):
        if index > 0:
            time.sleep(_TILE_START_GAP_S)
        tif_path, credits = _run_single_tile_job(
            connection, pass_obj, tile, out_dir, resolution_m
        )
        out.append((tile, tif_path, credits))
    return out


def fetch_olci_l2_subset(
    connection,
    bbox: tuple[float, float, float, float],
    acq_time_utc: datetime,
    out_dir: Path,
    tag: str = "olci",
) -> tuple[Path | None, float | None]:
    """Fetch a small Sentinel-3 OLCI L2 Water (CHL_NN, CHL_OC4ME, FLAGS) GeoTIFF around a slick bbox."""
    t0 = (acq_time_utc - timedelta(hours=36)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    t1 = (acq_time_utc + timedelta(hours=36)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    west, south, east, north = bbox
    cube = connection.load_collection(
        "SENTINEL3_OLCI_L2_WATER",
        spatial_extent={"west": west, "south": south, "east": east, "north": north, "crs": "EPSG:4326"},
        temporal_extent=[t0, t1],
        bands=["CHL_NN", "CHL_OC4ME", "FLAGS"],
    )
    cube = cube.reduce_dimension(dimension="t", reducer="first").save_result(format="GTiff")
    job = start_job_and_wait(cube, title=f"maritime_monitor_olci_{tag}", label=f"OLCI:{tag}")
    dest = out_dir / "optical" / f"olci_{tag}"
    dest.mkdir(parents=True, exist_ok=True)
    job.get_results().download_files(dest)
    tiffs = sorted(dest.glob("*.tif")) + sorted(dest.glob("*.tiff"))
    return (tiffs[0] if tiffs else None), _extract_credits(job)


def fetch_s2_l2a_subset(
    connection,
    bbox: tuple[float, float, float, float],
    acq_time_utc: datetime,
    out_dir: Path,
    tag: str = "s2",
) -> tuple[Path | None, float | None]:
    """Fetch a small Sentinel-2 L2A (SCL, B02, B03, B04, B08, B11) GeoTIFF within +-1 day of pass."""
    t0 = (acq_time_utc - timedelta(hours=28)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    t1 = (acq_time_utc + timedelta(hours=28)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    west, south, east, north = bbox
    c_lon = 0.5 * (west + east)
    c_lat = 0.5 * (south + north)
    utm = utm_epsg_from_lon_lat(c_lon, c_lat)
    cube = connection.load_collection(
        "SENTINEL2_L2A",
        spatial_extent={"west": west, "south": south, "east": east, "north": north, "crs": "EPSG:4326"},
        temporal_extent=[t0, t1],
        bands=["SCL", "B02", "B03", "B04", "B08", "B11"],
    )
    cube = cube.resample_spatial(resolution=20, projection=utm)
    cube = cube.reduce_dimension(dimension="t", reducer="first").save_result(format="GTiff")
    job = start_job_and_wait(cube, title=f"maritime_monitor_s2_{tag}", label=f"S2:{tag}")
    dest = out_dir / "optical" / f"s2_{tag}"
    dest.mkdir(parents=True, exist_ok=True)
    job.get_results().download_files(dest)
    tiffs = sorted(dest.glob("*.tif")) + sorted(dest.glob("*.tiff"))
    return (tiffs[0] if tiffs else None), _extract_credits(job)
