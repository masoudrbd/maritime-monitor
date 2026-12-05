"""index.json entries for the viewer, merge into the published index, and the per-release cache tag.

The entry schema matches the 40 passes already on the site (data/index.json, "passes" list).
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

from .settings import PRODUCT, parse_pass_id, parse_utc, rome_labels, study_area, utc_now_iso

WIND_NOTE_NOT_RELEASED = "ERA5 not yet released for this pass; slicks use the radar-only wind gate and are re-processed when ERA5 arrives."
WIND_NOTE_QUEUE_FULL = "ERA5 could not be requested yet (the Copernicus request queue is full); slicks use the radar-only wind gate and will be retried automatically."
WIND_NOTE_QUEUE_TIMEOUT = "ERA5 download was still queued after the wait limit; slicks use the radar-only wind gate and will be retried on the next scheduled run."


def build_entry(pid: str, t_mid_utc: str, pass_dir: Path, model_src: str, era5_reason: str | None = None) -> dict:
    info = parse_pass_id(pid)
    t = parse_utc(t_mid_utc)
    rome_long, rome_short = rome_labels(t)
    sa = study_area()
    slicks = json.loads((pass_dir / "slicks_attributed.geojson").read_text())["features"]
    vessels = json.loads((pass_dir / "vessels_v3b.geojson").read_text())["features"]
    n_src = sum(1 for f in slicks if ((f["properties"].get("likely_source") or {}).get("level") or "none") != "none")
    e = {
        "pass_id": pid,
        # revision of this pass's files; the viewer adds it to their URLs so a re-processed pass
        # (e.g. the ERA5 re-run) is not served from the host's edge cache
        "rev": utc_now_iso().replace("-", "").replace(":", "")[:15],
        "date_utc": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "date_rome": rome_long,
        "date_rome_short": rome_short,
        "platform": info["platform"],
        "relative_orbit": info["orbit"],
        "orbit_direction": info["direction"],
        "zone_id": sa["aoi_zone"]["zone_id"],
        "aoi_name": sa["aoi_zone"]["name"],
        "bbox": list(sa["legacy_bbox"]),
        "data_status": "gate_c",
        "expected_c_candidates": len(slicks),
        "counts": {"slicks": len(slicks), "slicks_with_source": n_src, "ships": len(vessels)},
        "model_src": "ERA5" if model_src == "ERA5" else model_src,
        "files": {
            "slicks": f"{pid}/slicks_attributed.geojson",
            "vessels": f"{pid}/vessels_v3b.geojson",
            "radar_overlay": f"{pid}/radar_overlay_3857.webp",
            "wind": f"{pid}/wind_era5.json",
            "radar_footprint": f"{pid}/radar_footprint.geojson",
        },
        "radar_available": (pass_dir / "radar_overlay_3857.webp").exists(),
        "wind_available": model_src == "ERA5",
    }
    if model_src != "ERA5":
        e["wind_note"] = {"queue_timeout": WIND_NOTE_QUEUE_TIMEOUT, "queue_full": WIND_NOTE_QUEUE_FULL}.get(era5_reason, WIND_NOTE_NOT_RELEASED)
    ro = pass_dir / "radar_overlay_3857.json"
    if ro.exists():
        m = json.loads(ro.read_text())
        e["radar_overlay_bounds"] = m["bounds"]
        e["radar_bounds_3857"] = m["bounds_3857"]
    oj = pass_dir / "optical_s2.json"
    if oj.exists():
        meta = json.loads(oj.read_text())
        if meta.get("status") == "ok" or meta.get("file"):
            meta["available"] = True
            e["files"]["optical"] = meta["file"]
            e["files"]["optical_overlay"] = meta["file"]
            e["optical_overlay_bounds"] = meta.get("bounds")
            e["optical_bounds_3857"] = meta.get("bounds_3857")
        e["optical"] = meta
    return e


def merge_index(index: dict | None, entries: list[dict], default_pass: str | None = None) -> dict:
    """Insert or replace entries by pass_id; passes stay sorted by acquisition time (oldest first)."""
    sa = study_area()
    idx = dict(index or {})
    idx.setdefault("product", PRODUCT)
    idx.setdefault("data_status", "gate_c")
    idx.setdefault("data_note", "AIS is not yet checked.")
    idx.setdefault("aoi", {"zone_id": sa["aoi_zone"]["zone_id"], "name": sa["aoi_zone"]["name"], "bbox": sa["aoi_bbox"]})
    idx.setdefault("processing_bbox", list(sa["legacy_bbox"]))
    idx.setdefault("credit_optical", "Contains modified Copernicus Sentinel data")
    by = {p["pass_id"]: p for p in idx.get("passes", [])}
    for e in entries:
        by[e["pass_id"]] = e
    idx["passes"] = sorted(by.values(), key=lambda p: (p.get("date_utc") or "", p["pass_id"]))
    if default_pass:
        idx["default_pass"] = default_pass
    elif not idx.get("default_pass") and idx["passes"]:
        idx["default_pass"] = idx["passes"][-1]["pass_id"]
    idx["generated_utc"] = utc_now_iso()
    return idx


def release_tag(now: datetime | None = None) -> str:
    """Short, URL-safe tag used for ?v= on every asset of one release (avoids stale cached files)."""
    t = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return "p" + t.strftime("%y%m%d%H%M")


_TAG_RE = re.compile(r'(window\.MEM_CACHE\s*=\s*")[^"]*(")')
_ASSET_RE = re.compile(r'((?:href|src)="(?:css|js)/[^"?]+\.(?:css|js))(?:\?v=[^"]*)?(")')


def render_index_html(html: str, tag: str) -> str:
    if _TAG_RE.search(html):
        html = _TAG_RE.sub(lambda m: m.group(1) + tag + m.group(2), html)
    else:
        html = html.replace("</head>", f'  <script>window.MEM_CACHE = "{tag}";</script>\n</head>', 1)
    return _ASSET_RE.sub(lambda m: m.group(1) + "?v=" + tag + m.group(2), html)
