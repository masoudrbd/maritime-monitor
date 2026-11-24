"""Timed AISStream.io recorder for predicted Sentinel-1 pass windows.

AISStream has no historical replay, and Sentinel-1 GRD products typically
arrive hours after acquisition. This recorder listens from pass_start-30 min
to pass_end+30 min over the AOI (plus a 0.3° buffer) and writes compressed
JSONL under data/ais/<pass_id>/.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TextIO

from .ais import AISSTREAM_WS_URL, parse_aisstream_message, parse_aisstream_static
from .config import DATA_DIR, USER_TZ, load_zone_geometry
from .pass_predictor import PredictedPass, next_pass_after, predict_passes

DEFAULT_AIS_DIR = DATA_DIR / "ais"
POSITION_MESSAGE_TYPES = (
    "PositionReport",
    "StandardClassBPositionReport",
    "ExtendedClassBPositionReport",
)
STATIC_MESSAGE_TYPES = (
    "ShipStaticData",
    "StaticDataReport",
)
ALL_MESSAGE_TYPES = POSITION_MESSAGE_TYPES + STATIC_MESSAGE_TYPES

BUFFER_DEG = 0.3
PRE_MINUTES = 30
POST_MINUTES = 30
DEFAULT_MAX_WAIT_HOURS = 5.0
RECONNECT_BASE_SEC = 3.0
RECONNECT_MAX_SEC = 30.0


def buffered_bbox(
    bbox: tuple[float, float, float, float],
    buffer_deg: float = BUFFER_DEG,
) -> tuple[float, float, float, float]:
    west, south, east, north = bbox
    return (
        max(-180.0, west - buffer_deg),
        max(-90.0, south - buffer_deg),
        min(180.0, east + buffer_deg),
        min(90.0, north + buffer_deg),
    )


def recording_window(pass_obj: PredictedPass) -> tuple[datetime, datetime]:
    start = pass_obj.start_utc - timedelta(minutes=PRE_MINUTES)
    end = pass_obj.end_utc + timedelta(minutes=POST_MINUTES)
    return start, end


def recording_dir(pass_id: str, root: Path = DEFAULT_AIS_DIR) -> Path:
    return root / pass_id


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _rome(dt: datetime) -> str:
    return dt.astimezone(USER_TZ).strftime("%Y-%m-%d %H:%M %Z")


@dataclass
class RecordStats:
    positions: int = 0
    static: int = 0
    unique_mmsi: set[str] = field(default_factory=set)
    reconnects: int = 0
    raw_messages: int = 0
    message_types: dict[str, int] = field(default_factory=dict)


def _open_gz(path: Path) -> gzip.GzipFile:
    path.parent.mkdir(parents=True, exist_ok=True)
    return gzip.open(path, "at", encoding="utf-8")


async def record_window(
    api_key: str,
    bbox: tuple[float, float, float, float],
    window_start: datetime,
    window_end: datetime,
    out_dir: Path,
    pass_id: str,
    zone_id: str,
    sleep_until_start: bool = True,
) -> dict[str, Any]:
    """Record AISStream traffic over bbox for [window_start, window_end]. Reconnects on errors."""
    import websockets

    now = datetime.now(timezone.utc)
    if sleep_until_start and now < window_start:
        delay = (window_start - now).total_seconds()
        print(
            f"Sleeping {delay/60.0:.1f} min until AIS window starts "
            f"({_iso(window_start)} / {_rome(window_start)}) for {pass_id}",
            flush=True,
        )
        # Sleep in chunks so a cancelled job can exit reasonably quickly
        remaining = delay
        while remaining > 0:
            chunk = min(remaining, 30.0)
            await asyncio.sleep(chunk)
            remaining -= chunk

    west, south, east, north = bbox
    sub = {
        "APIKey": api_key,
        "BoundingBoxes": [[[south, west], [north, east]]],
        "FilterMessageTypes": list(ALL_MESSAGE_TYPES),
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    pos_path = out_dir / "positions.jsonl.gz"
    static_path = out_dir / "static.jsonl.gz"
    stats = RecordStats()
    started = datetime.now(timezone.utc)
    backoff = RECONNECT_BASE_SEC

    while datetime.now(timezone.utc) < window_end:
        remaining = (window_end - datetime.now(timezone.utc)).total_seconds()
        if remaining <= 0:
            break
        try:
            async with websockets.connect(AISSTREAM_WS_URL, open_timeout=20) as ws:
                await ws.send(json.dumps(sub))
                backoff = RECONNECT_BASE_SEC
                with _open_gz(pos_path) as pos_f, _open_gz(static_path) as st_f:
                    while datetime.now(timezone.utc) < window_end:
                        rem = (window_end - datetime.now(timezone.utc)).total_seconds()
                        if rem <= 0:
                            break
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=min(30.0, max(1.0, rem)))
                        except asyncio.TimeoutError:
                            continue
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8", errors="replace")
                        try:
                            msg = json.loads(raw)
                        except json.JSONDecodeError:
                            continue
                        stats.raw_messages += 1
                        mtype = msg.get("MessageType")
                        stats.message_types[str(mtype or "unknown")] = stats.message_types.get(str(mtype or "unknown"), 0) + 1
                        if mtype in STATIC_MESSAGE_TYPES:
                            rec = parse_aisstream_static(msg)
                            if rec is None:
                                continue
                            st_f.write(json.dumps(rec) + "\n")
                            stats.static += 1
                            if rec.get("mmsi"):
                                stats.unique_mmsi.add(str(rec["mmsi"]))
                            if stats.static % 20 == 0:
                                st_f.flush()
                            continue
                        pos = parse_aisstream_message(msg)
                        if pos is None:
                            continue
                        rec = {
                            "mmsi": pos.mmsi,
                            "lon": pos.lon,
                            "lat": pos.lat,
                            "timestamp_utc": pos.timestamp_utc.strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                            "ship_name": pos.ship_name,
                            "sog_kn": pos.sog_kn,
                            "cog_deg": pos.cog_deg,
                            "heading_deg": pos.heading_deg,
                            "navigational_status": pos.navigational_status,
                            "message_type": mtype,
                            "source": "aisstream",
                        }
                        pos_f.write(json.dumps(rec) + "\n")
                        stats.positions += 1
                        stats.unique_mmsi.add(pos.mmsi)
                        if stats.positions % 50 == 0:
                            pos_f.flush()
                            print(
                                f"  [{pass_id}] {stats.positions} positions, "
                                f"{stats.static} static, {len(stats.unique_mmsi)} MMSI",
                                flush=True,
                            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            stats.reconnects += 1
            left = (window_end - datetime.now(timezone.utc)).total_seconds()
            if left <= 1:
                break
            print(
                f"[{_iso(datetime.now(timezone.utc))}] Reconnecting after "
                f"{type(exc).__name__}: {exc} (backoff {backoff:.0f}s)",
                flush=True,
                file=sys.stderr,
            )
            await asyncio.sleep(min(backoff, left))
            backoff = min(RECONNECT_MAX_SEC, backoff * 2)

    finished = datetime.now(timezone.utc)
    manifest = {
        "pass_id": pass_id,
        "zone_id": zone_id,
        "bbox": list(bbox),
        "window_start_utc": _iso(window_start),
        "window_end_utc": _iso(window_end),
        "window_start_rome": _rome(window_start),
        "window_end_rome": _rome(window_end),
        "started_utc": _iso(started),
        "finished_utc": _iso(finished),
        "position_count": stats.positions,
        "static_count": stats.static,
        "unique_mmsi": len(stats.unique_mmsi),
        "raw_messages": stats.raw_messages,
        "message_types": dict(stats.message_types),
        "reconnects": stats.reconnects,
        "positions_file": "positions.jsonl.gz",
        "static_file": "static.jsonl.gz",
    }
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(
        f"Finished {pass_id}: {stats.positions} positions, {stats.static} static, "
        f"{len(stats.unique_mmsi)} MMSI, {stats.reconnects} reconnects -> {out_dir}",
        flush=True,
    )
    return manifest


def record_pass(
    pass_obj: PredictedPass,
    zone_id: str,
    api_key: str | None = None,
    ais_root: Path = DEFAULT_AIS_DIR,
    buffer_deg: float = BUFFER_DEG,
    sleep_until_start: bool = True,
) -> dict[str, Any]:
    key = (api_key or os.getenv("AISSTREAM_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("AISSTREAM_API_KEY is not set.")
    _, _, bbox = load_zone_geometry(zone_id)
    win0, win1 = recording_window(pass_obj)
    dest = recording_dir(pass_obj.pass_id, ais_root)
    return asyncio.run(
        record_window(
            api_key=key,
            bbox=buffered_bbox(bbox, buffer_deg),
            window_start=win0,
            window_end=win1,
            out_dir=dest,
            pass_id=pass_obj.pass_id,
            zone_id=zone_id,
            sleep_until_start=sleep_until_start,
        )
    )


def record_next_pass(
    zone_id: str = "hormuz",
    max_wait_hours: float = DEFAULT_MAX_WAIT_HOURS,
    ais_root: Path = DEFAULT_AIS_DIR,
    api_key: str | None = None,
    days: int = 14,
) -> dict[str, Any]:
    """If the next pass window starts within max_wait_hours, sleep and record; else exit without recording."""
    now = datetime.now(timezone.utc)
    nxt = next_pass_after(zone_id=zone_id, after_utc=now, days=days)
    if nxt is None:
        return {"status": "no_pass", "note": f"No predicted IW pass over {zone_id} in the next {days} days."}
    win0, win1 = recording_window(nxt)
    hours_until_window = (win0 - now).total_seconds() / 3600.0
    payload = {
        "status": "pending",
        "pass": nxt.to_dict(),
        "window_start_utc": _iso(win0),
        "window_end_utc": _iso(win1),
        "hours_until_window": round(hours_until_window, 2),
        "max_wait_hours": max_wait_hours,
    }
    if hours_until_window > max_wait_hours:
        payload["status"] = "too_far"
        payload["note"] = (
            f"Next pass {nxt.pass_id} window starts in {hours_until_window:.1f} h "
            f"(limit {max_wait_hours:.1f} h). Exiting without recording."
        )
        print(payload["note"], flush=True)
        return payload
    # If the window already ended, skip
    if now > win1:
        payload["status"] = "missed"
        payload["note"] = f"Recording window for {nxt.pass_id} already ended."
        print(payload["note"], flush=True)
        return payload
    print(
        f"Recording {nxt.pass_id} ({nxt.start_rome} – {nxt.end_rome}) "
        f"AIS window {_rome(win0)} – {_rome(win1)}",
        flush=True,
    )
    manifest = record_pass(
        nxt,
        zone_id=zone_id,
        api_key=api_key,
        ais_root=ais_root,
        sleep_until_start=True,
    )
    payload["status"] = "recorded"
    payload["manifest"] = manifest
    return payload


def record_duration(
    zone_id: str,
    duration_sec: int,
    api_key: str | None = None,
    out_dir: Path | None = None,
    buffer_deg: float = BUFFER_DEG,
) -> dict[str, Any]:
    """Record a short live window (for tests / smoke checks), not tied to a predicted pass."""
    key = (api_key or os.getenv("AISSTREAM_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("AISSTREAM_API_KEY is not set.")
    _, _, bbox = load_zone_geometry(zone_id)
    now = datetime.now(timezone.utc)
    end = now + timedelta(seconds=max(5, int(duration_sec)))
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    dest = out_dir or (DEFAULT_AIS_DIR / f"live_capture_{zone_id}_{stamp}")
    return asyncio.run(
        record_window(
            api_key=key,
            bbox=buffered_bbox(bbox, buffer_deg),
            window_start=now,
            window_end=end,
            out_dir=dest,
            pass_id=dest.name,
            zone_id=zone_id,
            sleep_until_start=False,
        )
    )
