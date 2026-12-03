#!/usr/bin/env python3
"""First-cut wind-screen attribution: link each gate-C slick to a nearby
vessel or static structure.

Rule (also in README.md)
------------------------
Wind direction is the meteorological 'from' bearing (ERA5; ECMWF-in-OCN on
24 Nov). Oil is assumed to drift roughly downwind, so a possible source
lies upwind of the slick (along that 'from' bearing).

Vessel sources are restricted to strong, ship-sized v3b targets:
  length 50–400 m (v3b small / long size flags), aspect < 5 (drops
  elongated wave- or wake-like detections), CFAR margin ≥ 10 dB (4 dB
  above the detector floor of 6 dB), and at least 5 pixels (drops
  residual speckle). Vessels inside the slick, or within a 1-pixel
  (40 m) boundary buffer, are excluded. Static structures are kept as
  sources without that size filter.

For each slick, consider:
  1. objects that intersect the slick, or whose centroid / point is within
     1 km of it (any direction) — these rank first, level = high;
     vessels inside the slick or its 40 m buffer are not used;
  2. then vessels and static structures within 10 km whose bearing from the
     slick is within ±40° of the upwind direction — level = medium.

Write likely_source (kind, id, distance_km, bearing_deg, level, label) and
at most one alternate. If nothing qualifies, level is none.

Vessel wording: "radar vessel (AIS not yet checked)".
Never "not broadcasting AIS" until AIS is joined. Never "dark" or military
wording. Static structures: "static structure".

Vendored from slicks/simple_pipeline/attribute_slicks.py (rule unchanged); the batch
main() with box paths was replaced by attribute_pass() for one pass folder.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from pyproj import Transformer
from shapely.geometry import shape
from shapely.ops import transform as stransform

TO_UTM = Transformer.from_crs(4326, 32640, always_xy=True).transform
TO_WGS = Transformer.from_crs(32640, 4326, always_xy=True).transform

NEAR_M = 1000.0
CONE_M = 10000.0
CONE_DEG = 40.0
# Gate-C labels are 40 m; 1-pixel boundary buffer for vessel exclusion.
SLICK_PIXEL_M = 40.0
VESSEL_IN_SLICK_BUFFER_M = SLICK_PIXEL_M
# Stricter than the v3b detector floor (min 3 px, peak ≥ -10 dB, margin ≥ 6 dB).
# Length bounds are the v3b SMALL_LEN_M / LONG_FLAG_M size flags.
VESSEL_MIN_LENGTH_M = 50.0
VESSEL_MAX_LENGTH_M = 400.0
VESSEL_MAX_ASPECT = 5.0
VESSEL_MIN_MARGIN_DB = 10.0
VESSEL_MIN_PIXELS = 5

KIND_VESSEL = "radar_vessel"
KIND_STRUCTURE = "static_structure"
VESSEL_LABEL = "radar vessel (AIS not yet checked)"
STRUCT_LABEL = "static structure"


def bearing_deg(x0, y0, x1, y1) -> float:
    """Azimuth from point 0 to point 1, degrees clockwise from north, UTM metres."""
    return float((math.degrees(math.atan2(x1 - x0, y1 - y0)) + 360.0) % 360.0)


def angle_diff(a, b) -> float:
    return abs((a - b + 180.0) % 360.0 - 180.0)



def vessel_is_ship_sized(props: dict) -> tuple[bool, str]:
    """Keep only strong, ship-sized v3b targets for attribution.

    Returns (ok, reason). reason is 'ok' or a short drop code.
    """
    if not props:
        return False, "no_props"
    if props.get("removed_static") or props.get("static_match_removed"):
        return False, "static_filtered"
    length = props.get("length_m")
    width = props.get("width_m") or 0.0
    margin = props.get("cfar_margin_db")
    npx = props.get("pixel_count")
    try:
        length = float(length) if length is not None else None
        width = float(width) if width is not None else 0.0
        margin = float(margin) if margin is not None else None
        npx = float(npx) if npx is not None else None
    except (TypeError, ValueError):
        return False, "bad_fields"
    if length is None or not (VESSEL_MIN_LENGTH_M <= length <= VESSEL_MAX_LENGTH_M):
        return False, "size"
    aspect = length / max(width, 1.0)
    if aspect >= VESSEL_MAX_ASPECT:
        return False, "wave_like_aspect"
    if margin is None or margin < VESSEL_MIN_MARGIN_DB:
        return False, "low_contrast"
    if npx is None or npx < VESSEL_MIN_PIXELS:
        return False, "speckle_pixels"
    return True, "ok"


def load_objects(static_path: Path, vessels_path: Path | None) -> tuple[list[dict], dict]:
    objs = []
    drop_counts: dict[str, int] = {}
    if static_path and static_path.exists():
        fc = json.loads(static_path.read_text())
        for f in fc.get("features") or []:
            g = shape(f["geometry"])
            if not g.is_valid:
                try:
                    from shapely import make_valid
                    g = make_valid(g)
                except Exception:
                    g = g.buffer(0)
            if g.is_empty:
                continue
            if g.geom_type == "GeometryCollection":
                g = g.buffer(0)
            if g.is_empty:
                continue
            gu = stransform(TO_UTM, g)
            p = f.get("properties") or {}
            oid = p.get("id")
            objs.append({
                "kind": KIND_STRUCTURE,
                "id": f"S{oid}" if oid is not None else str(p.get("detection_id") or "structure"),
                "geom": gu,
                "pt": gu.centroid,
                "excl": bool(p.get("excl")),
            })
    if vessels_path and vessels_path.exists():
        fc = json.loads(vessels_path.read_text())
        for f in fc.get("features") or []:
            p = f.get("properties") or {}
            ok, reason = vessel_is_ship_sized(p)
            if not ok:
                drop_counts[reason] = drop_counts.get(reason, 0) + 1
                continue
            g = shape(f["geometry"])
            if not g.is_valid:
                try:
                    from shapely import make_valid
                    g = make_valid(g)
                except Exception:
                    g = g.buffer(0)
            if g.is_empty:
                continue
            if g.geom_type == "GeometryCollection":
                g = g.buffer(0)
            if g.is_empty:
                continue
            gu = stransform(TO_UTM, g)
            objs.append({
                "kind": KIND_VESSEL,
                "id": str(p.get("id") or p.get("detection_id") or "vessel"),
                "geom": gu,
                "pt": gu.centroid,
                "excl": False,
            })
    return objs, drop_counts


def score_object(slick_utm, wind_from, obj) -> dict | None:
    dist = float(slick_utm.distance(obj["geom"]))
    # Vessels on the dark feature itself (inside, or within 1 slick pixel)
    # are not treated as a separate source.
    if obj["kind"] == KIND_VESSEL and dist <= VESSEL_IN_SLICK_BUFFER_M:
        return None
    c = slick_utm.centroid
    brg = bearing_deg(c.x, c.y, obj["pt"].x, obj["pt"].y)
    intersects = bool(slick_utm.intersects(obj["geom"])) or dist <= 1.0
    near = intersects or dist <= NEAR_M
    in_cone = (
        wind_from is not None
        and dist <= CONE_M
        and angle_diff(brg, wind_from) <= CONE_DEG
    )
    if not near and not in_cone:
        return None
    if near:
        level = "high"
        rank = (0 if intersects else 1, dist)
    else:
        level = "medium"
        rank = (2, dist)
    kind_label = VESSEL_LABEL if obj["kind"] == KIND_VESSEL else STRUCT_LABEL
    upwind = "upwind" if (wind_from is not None and angle_diff(brg, wind_from) <= CONE_DEG) else "nearby"
    slon, slat = TO_WGS(obj["pt"].x, obj["pt"].y)
    return {
        "kind": obj["kind"],
        "id": obj["id"],
        "distance_km": round(dist / 1000.0, 2),
        "bearing_deg": round(brg, 1),
        "level": level,
        "lon": round(float(slon), 5),
        "lat": round(float(slat), 5),
        "label": f"{kind_label}, {dist/1000.0:.1f} km {upwind}",
        "_rank": rank,
    }


def none_source():
    return {
        "kind": None,
        "id": None,
        "distance_km": None,
        "bearing_deg": None,
        "level": "none",
        "label": "No nearby source found",
    }


def attribute_fc(fc: dict, objects: list[dict]) -> dict:
    for f in fc.get("features") or []:
        p = f.setdefault("properties", {})
        try:
            g = stransform(TO_UTM, shape(f["geometry"]).buffer(0))
        except Exception:
            p["likely_source"] = none_source()
            p["alternate_source"] = None
            continue
        wf = p.get("wind_from_deg")
        hits = []
        for obj in objects:
            sc = score_object(g, wf, obj)
            if sc:
                hits.append(sc)
        hits.sort(key=lambda h: h["_rank"])
        if not hits:
            p["likely_source"] = none_source()
            p["alternate_source"] = None
        else:
            a = {k: v for k, v in hits[0].items() if k != "_rank"}
            p["likely_source"] = a
            p["alternate_source"] = (
                {k: v for k, v in hits[1].items() if k != "_rank"} if len(hits) > 1 else None
            )
        p["ais_status"] = "not_yet_checked"
        p["ais_status_label"] = "AIS not yet checked"
    return fc



def _sample_grid(grid: dict, lon: float, lat: float, key: str):
    """Nearest-cell sample from a regularly spaced WGS84 grid in wind_era5.json."""
    if not grid or key not in grid:
        return None
    west, south = grid.get("west"), grid.get("south")
    east, north = grid.get("east"), grid.get("north")
    nx, ny = grid.get("nx"), grid.get("ny")
    vals = grid.get(key)
    if None in (west, south, east, north, nx, ny) or not vals:
        return None
    if nx <= 1 or ny <= 1:
        return None
    if not (west <= lon <= east and south <= lat <= north):
        # still pick nearest edge cell
        pass
    col = int(round((lon - west) / (east - west) * (nx - 1)))
    row = int(round((north - lat) / (north - south) * (ny - 1)))  # row 0 is north
    col = max(0, min(nx - 1, col))
    row = max(0, min(ny - 1, row))
    # vals stored row-major, north to south
    try:
        v = vals[row][col] if isinstance(vals[0], (list, tuple)) else vals[row * nx + col]
    except Exception:
        return None
    if v is None:
        return None
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return None
    if fv != fv:  # NaN
        return None
    return fv


def enrich_wind_from_json(fc: dict, wind_path: Path) -> None:
    """Add ERA5 6 h mean (and keep pass-time speed/dir). Optional radar-derived speed."""
    if not wind_path.exists():
        return
    try:
        w = json.loads(wind_path.read_text())
    except Exception:
        return
    grid = w.get("grid") or w
    flag = w.get("wind_flag")
    src = w.get("model_src")
    for f in fc.get("features") or []:
        p = f.setdefault("properties", {})
        lon = p.get("lon")
        lat = p.get("lat")
        if lon is None or lat is None:
            try:
                c = shape(f["geometry"]).centroid
                lon, lat = c.x, c.y
            except Exception:
                continue
        mean6 = _sample_grid(grid, float(lon), float(lat), "mean6h")
        if mean6 is not None:
            p["wind_mean6h_ms"] = round(mean6, 3)
        # pass-time ERA5 (or model) if missing
        if p.get("wind_ms") is None:
            sp = _sample_grid(grid, float(lon), float(lat), "speed")
            if sp is not None:
                p["wind_ms"] = round(sp, 3)
        if p.get("wind_from_deg") is None:
            u = _sample_grid(grid, float(lon), float(lat), "u")
            v = _sample_grid(grid, float(lon), float(lat), "v")
            if u is not None and v is not None and (u != 0 or v != 0):
                import math as _m
                p["wind_from_deg"] = round((_m.degrees(_m.atan2(-u, -v)) + 360.0) % 360.0, 2)
        if src and not p.get("wind_source"):
            p["wind_source"] = src
        if flag:
            p["wind_flag"] = flag
        radar = _sample_grid(grid, float(lon), float(lat), "radar_speed")
        if radar is not None:
            p["radar_wind_ms"] = round(radar, 3)


def summarise(fc: dict) -> dict:
    feats = fc.get("features") or []
    n = len(feats)
    by = {"radar_vessel": 0, "static_structure": 0, "none": 0}
    levels = {"high": 0, "medium": 0, "none": 0}
    for f in feats:
        ls = (f.get("properties") or {}).get("likely_source") or {}
        kind = ls.get("kind") or "none"
        by[kind] = by.get(kind, 0) + 1
        levels[ls.get("level") or "none"] = levels.get(ls.get("level") or "none", 0) + 1
    with_src = n - by.get("none", 0)
    return {
        "n_candidates": n,
        "n_with_source": with_src,
        "pct_with_source": round(100.0 * with_src / n, 1) if n else 0.0,
        "by_kind": by,
        "by_level": levels,
    }


def attribute_pass(pass_dir: Path, static_path: Path, low_model_wind_fn=None) -> dict:
    """Attribute one pass folder (slicks_gate_c.geojson + vessels_v3b.geojson + wind_era5.json).

    Writes slicks_attributed.geojson next to the inputs and returns the summary (as the batch main() did).
    """
    structures, _ = load_objects(static_path, None)
    objs = list(structures)
    v_stats = {"n_in": 0, "n_kept": 0, "dropped": {}}
    vessels_p = pass_dir / "vessels_v3b.geojson"
    if vessels_p.exists():
        v_objs, dropped = load_objects(None, vessels_p)
        objs.extend(v_objs)
        v_stats = {"n_in": len(v_objs) + sum(dropped.values()), "n_kept": len(v_objs), "dropped": dropped}
    fc = json.loads((pass_dir / "slicks_gate_c.geojson").read_text())
    fc = attribute_fc(fc, objs)
    # as the batch script did: attribution fields also go into slicks_gate_c.geojson (before wind enrichment)
    (pass_dir / "slicks_gate_c.geojson").write_text(json.dumps(fc, ensure_ascii=False))
    enrich_wind_from_json(fc, pass_dir / "wind_era5.json")
    if low_model_wind_fn is not None:
        for f in fc.get("features") or []:
            p = f["properties"]
            p["low_model_wind"] = low_model_wind_fn(p)
    (pass_dir / "slicks_attributed.geojson").write_text(json.dumps(fc, ensure_ascii=False))
    s = summarise(fc)
    s["pass_id"] = pass_dir.name
    s["vessel_filter"] = v_stats
    return s
