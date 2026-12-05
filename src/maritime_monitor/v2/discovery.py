"""Find new Sentinel-1 GRD passes over the study area on the free CDSE STAC catalogue.

Only the orbits that have a common 20 m grid (config/v2/study_area.json orbit_grids:
R057_ASC and R166_DES) are processed, over the full processing bbox.
No login is needed for the catalogue search.
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

from shapely.geometry import box, shape

from . import http as cdse_http
from .settings import ROME, pipeline_cfg, study_area

_SLICE_T = re.compile(r"_(\d{8}T\d{6})_(\d{8}T\d{6})_")


def slice_times(product_id: str) -> tuple[datetime, datetime]:
    m = _SLICE_T.search(product_id)
    if not m:
        raise ValueError(f"no start/stop time in {product_id}")
    f = "%Y%m%dT%H%M%S"
    return (datetime.strptime(m.group(1), f).replace(tzinfo=timezone.utc),
            datetime.strptime(m.group(2), f).replace(tzinfo=timezone.utc))


def pass_times(product_ids: list[str]) -> dict:
    """t_start/t_end/t_mid (UTC, seconds) as in slicks/wind/pass_times.json."""
    ts = [slice_times(p) for p in product_ids]
    t0 = min(a for a, _ in ts)
    t1 = max(b for _, b in ts)
    tm = t0 + (t1 - t0) / 2
    tm = tm.replace(microsecond=0)
    f = "%Y-%m-%dT%H:%M:%S"
    return {"t_start_utc": t0.strftime(f), "t_end_utc": t1.strftime(f), "t_mid_utc": tm.strftime(f)}


def search(start: datetime, end: datetime, *, budget: cdse_http.WaitBudget | None = None) -> list[dict]:
    """One bbox + date-range STAC search (not one request per day), then follow pages politely."""
    cfg = pipeline_cfg()["discovery"]
    sa = study_area()
    payload = {
        "collections": [cfg["collection"]],
        "bbox": list(sa["processing_bbox"]),
        "datetime": f"{start.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}/{end.astimezone(timezone.utc):%Y-%m-%dT%H:%M:%SZ}",
        "limit": int(cfg.get("stac_limit") or 200),
    }
    feats: list[dict] = []
    url = cfg["stac_url"]
    budget = budget or cdse_http.WaitBudget(cdse_http.DISCOVERY_MAX_WAIT)
    data = cdse_http.request_json("POST", url, json=payload, timeout=60, budget=budget)
    while True:
        feats.extend(data.get("features") or [])
        nxt = next((l for l in data.get("links", []) if l.get("rel") == "next"), None)
        if not nxt or len(feats) > 2000:
            break
        # A short pause between pages; it counts toward the same 10-minute budget.
        budget.take(cdse_http.PAGE_PAUSE)
        if nxt.get("method", "GET").upper() == "POST":
            data = cdse_http.request_json("POST", nxt["href"], json=nxt.get("body") or payload,
                                         timeout=60, budget=budget)
        else:
            data = cdse_http.request_json("GET", nxt["href"], timeout=60, budget=budget)
    return feats


def group_passes(features: list[dict]) -> list[dict]:
    """Group IW slices into passes keyed like 20261120_S1C_R166_DES (date in Europe/Rome)."""
    sa = study_area()
    grids = set((sa.get("orbit_grids") or {}).keys())
    proc = box(*sa["processing_bbox"])
    out: dict[str, dict] = {}
    for f in features:
        p = f.get("properties") or {}
        if str(p.get("sar:instrument_mode") or "").upper() != "IW":
            continue
        if "_GRD" not in str(f.get("id", "")):
            continue
        orbit = int(p.get("sat:relative_orbit") or 0)
        direction = str(p.get("sat:orbit_state") or "").upper()
        code = f"R{orbit:03d}_{'ASC' if direction == 'ASCENDING' else 'DES'}"
        if code not in grids:
            continue
        if not shape(f["geometry"]).intersects(proc):
            continue
        t0 = datetime.fromisoformat((p.get("start_datetime") or p["datetime"]).replace("Z", "+00:00"))
        date_rome = t0.astimezone(ROME).strftime("%Y-%m-%d")
        plat = f["id"][:3].upper()
        pid = f"{date_rome.replace('-', '')}_{plat}_{code}"
        g = out.setdefault(pid, {"pass_id": pid, "date_rome": date_rome, "orbit": orbit,
                                 "direction": direction, "platform": plat, "slices": []})
        if f["id"] not in g["slices"]:
            g["slices"].append(f["id"])
    for g in out.values():
        g["slices"].sort()
        g.update(pass_times(g["slices"]))
    return sorted(out.values(), key=lambda g: g["t_mid_utc"])


def discover(now: datetime | None = None, lookback_days: int | None = None) -> list[dict]:
    now = now or datetime.now(timezone.utc)
    days = lookback_days or int(pipeline_cfg()["discovery"]["lookback_days"])
    return group_passes(search(now - timedelta(days=days), now))
