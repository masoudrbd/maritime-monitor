#!/usr/bin/env python3
"""Build slim web data under web/data/ from pipeline output/.

The public map only needs high/medium slicks, ships, a compact summary,
and a georeferenced radar PNG (EPSG:4326 bounds recorded in index.json).

This script is for local preview and schema prototyping. The pipeline
worker may emit the same layout directly into output/.
"""

from __future__ import annotations

import json
import math
import re
import shutil
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.patches import Polygon as MplPolygon
import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]  # maritime_monitor/
OUTPUT = ROOT / "output"
WEB_DATA = ROOT / "web" / "data"
ZONES_SRC = ROOT / "data" / "aoi_zones.geojson"
LAND_SRC = ROOT / "data" / "persian_gulf_land_ne10m.geojson"

# Keep vertices that move more than ~25 m (web-friendly polygons).
SIMPLIFY_DEG = 0.00025


def parse_wind_ms(text: str | None) -> float | None:
    if not text:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)\s*m/s", text)
    return float(m.group(1)) if m else None


def ring_bbox(coords):
    xs = [c[0] for c in coords]
    ys = [c[1] for c in coords]
    return min(xs), min(ys), max(xs), max(ys)


def simplify_ring(coords, eps=SIMPLIFY_DEG):
    if len(coords) <= 16:
        return coords

    def perp(a, b, p):
        dx, dy = b[0] - a[0], b[1] - a[1]
        if dx == 0 and dy == 0:
            return math.hypot(p[0] - a[0], p[1] - a[1])
        t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy)))
        return math.hypot(p[0] - (a[0] + t * dx), p[1] - (a[1] + t * dy))

    def dp(pts):
        if len(pts) <= 2:
            return pts
        a, b = pts[0], pts[-1]
        idx, dmax = 0, -1.0
        for i in range(1, len(pts) - 1):
            d = perp(a, b, pts[i])
            if d > dmax:
                idx, dmax = i, d
        if dmax > eps:
            left = dp(pts[: idx + 1])
            right = dp(pts[idx:])
            return left[:-1] + right
        return [a, b]

    closed = coords[0] == coords[-1]
    body = coords[:-1] if closed else coords
    out = dp(body)
    if closed:
        if out[0] != out[-1]:
            out = out + [out[0]]
    return out if len(out) >= 4 else coords


def simplify_geom(geom):
    t = geom["type"]
    if t == "Polygon":
        return {"type": "Polygon", "coordinates": [simplify_ring(r) for r in geom["coordinates"]]}
    if t == "MultiPolygon":
        return {
            "type": "MultiPolygon",
            "coordinates": [[simplify_ring(r) for r in poly] for poly in geom["coordinates"]],
        }
    return geom


def geom_bounds(geom, acc=None):
    acc = acc or [180.0, 90.0, -180.0, -90.0]

    def walk(c):
        if not c:
            return
        if isinstance(c[0], (int, float)):
            acc[0] = min(acc[0], c[0])
            acc[1] = min(acc[1], c[1])
            acc[2] = max(acc[2], c[0])
            acc[3] = max(acc[3], c[1])
        else:
            for x in c:
                walk(x)

    walk(geom.get("coordinates"))
    return acc


def extract_wind(props: dict) -> float | None:
    if isinstance(props.get("wind"), (int, float)):
        return float(props["wind"])
    lf = props.get("lookalike_factors") or {}
    w = lf.get("wind") if isinstance(lf, dict) else None
    if isinstance(w, dict):
        for k in ("wind_speed_ms", "ocn_wind_ms", "cmod5n_wind_ms"):
            if isinstance(w.get(k), (int, float)):
                return float(w[k])
    return None


def normalize_ais(status: str | None) -> str | None:
    if not status:
        return None
    s = str(status).strip().lower()
    aliases = {
        "ais_matched": "ais_matched",
        "matched": "ais_matched",
        "no_ais_broadcast_observed": "no_ais_broadcast_observed",
        "ais_unmatched_vessel": "no_ais_broadcast_observed",
        "ais_unmatched_vessel": "no_ais_broadcast_observed",
        "ais_only": "ais_only",
        "unverified_no_ais_traffic": "unverified",
        "unverified": "unverified",
        "ais_unverified": "unverified",
        "not_checked": "unverified",
    }
    return aliases.get(s, s)


def slim_feature(feat: dict) -> dict | None:
    props = feat.get("properties") or {}
    ftype = props.get("type") or props.get("feature_type") or ""
    geom = feat.get("geometry") or {}
    gtype = geom.get("type")

    kind = None
    if ftype in ("slick", "oil_spill_candidate", "spill", "slick_candidate") or (
        gtype in ("Polygon", "MultiPolygon") and props.get("confidence")
    ):
        kind = "slick"
    elif ftype in ("ship", "vessel_detection", "vessel") or gtype == "Point":
        kind = "ship"
    elif ftype in ("ais_track", "ais") or gtype in ("LineString", "MultiLineString"):
        kind = "ais_track"
    else:
        return None

    if kind == "slick" and props.get("confidence") not in ("high", "medium"):
        return None

    slim = {
        "id": props.get("id") or props.get("detection_id"),
        "type": kind,
        "confidence": props.get("confidence"),
        "area_km2": props.get("area_km2"),
        "wind": extract_wind(props),
        "ais_status": normalize_ais(props.get("ais_status")),
        "mmsi": props.get("mmsi") or props.get("matched_mmsi"),
    }
    # Useful extras for the popup; safe to drop if the pipeline omits them.
    extras = {
        "name": props.get("name") or props.get("matched_ship_name"),
        "length_m": props.get("length_m") or props.get("estimated_length_m"),
        "width_m": props.get("width_m") or props.get("estimated_width_m"),
        "heading_deg": props.get("heading_deg") or props.get("heading_deg_180"),
        "lon": props.get("lon"),
        "lat": props.get("lat"),
        "note": props.get("note") or props.get("caveat_note"),
        "score": props.get("confidence_score"),
    }
    for k, v in extras.items():
        if v not in (None, ""):
            slim[k] = v

    return {
        "type": "Feature",
        "geometry": simplify_geom(geom) if kind == "slick" else geom,
        "properties": slim,
    }


def compact_summary(summary: dict) -> dict:
    keep = [
        "pass_id",
        "platform",
        "relative_orbit",
        "orbit_direction",
        "acq_utc",
        "acq_rome",
        "zone_id",
        "aoi_name",
        "resolution_m",
        "spill_count",
        "high_conf_spills",
        "med_conf_spills",
        "low_conf_spills",
        "total_spill_area_km2",
        "ship_count",
        "ais_matched",
        "ais_unmatched_vessels",
        "no_ais_broadcast_observed",
        "ais_only_count",
        "ais_unverified",
        "wind_summary",
        "credits_used_or_est",
    ]
    out = {k: summary.get(k) for k in keep if k in summary}
    ais = summary.get("ais") or {}
    if ais:
        out["ais"] = {
            k: ais.get(k)
            for k in (
                "provider",
                "status",
                "ais_records_loaded",
                "matched_count",
                "ais_unmatched_vessels",
                "no_ais_broadcast_observed",
                "ais_only_count",
                "unverified_count",
                "note",
            )
            if k in ais
        }
    return out


def load_land():
    if not LAND_SRC.exists():
        return []
    data = json.loads(LAND_SRC.read_text(encoding="utf-8"))
    return [f["geometry"] for f in data.get("features") or [] if f.get("geometry")]


def geom_overlaps(geom, bounds) -> bool:
    w, s, e, n = bounds
    b = geom_bounds(geom)
    return not (b[2] < w or b[0] > e or b[3] < s or b[1] > n)


def render_radar(path: Path, bounds, land_geoms, features, seed: int = 1) -> None:
    """Write a georeferenced-looking SAR greyscale PNG, no margin, exact bounds."""
    west, south, east, north = bounds
    width_px = 1800
    height_px = max(200, int(round(width_px * (north - south) / (east - west))))

    rng = np.random.default_rng(seed)
    # Rayleigh speckle, slightly darker far-range feel
    img = rng.rayleigh(0.22, size=(height_px, width_px)).astype(np.float32)
    yy = np.linspace(0, 1, height_px)[:, None]
    xx = np.linspace(0, 1, width_px)[None, :]
    # gentle range falloff + faint scan banding
    img *= 0.85 + 0.25 * (1.0 - 0.4 * xx)
    bands = 0.04 * np.sin((yy * height_px) * (2 * math.pi / 18.0))
    img = np.clip(img + bands, 0, 2)

    fig = plt.figure(figsize=(width_px / 100.0, height_px / 100.0), dpi=100)
    ax = fig.add_axes([0, 0, 1, 1])
    ax.imshow(
        img,
        cmap="gray",
        vmin=0.0,
        vmax=0.9,
        extent=(west, east, south, north),
        origin="upper",
        interpolation="bilinear",
        aspect="auto",
    )

    # Land in mid-grey (not water-dark)
    for geom in land_geoms:
        if not geom_overlaps(geom, bounds):
            continue
        polys = []
        if geom["type"] == "Polygon":
            polys = [geom["coordinates"]]
        elif geom["type"] == "MultiPolygon":
            polys = geom["coordinates"]
        for poly in polys:
            if not poly or len(poly[0]) < 3:
                continue
            ring = [(c[0], c[1]) for c in poly[0]]
            ax.add_patch(
                MplPolygon(
                    ring,
                    closed=True,
                    facecolor="#8a8f93",
                    edgecolor="#6e7378",
                    linewidth=0.3,
                    alpha=1.0,
                    zorder=2,
                )
            )

    # Darken slick footprints slightly so the radar looks like the detections
    for feat in features:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if props.get("type") != "slick":
            continue
        polys = []
        if geom.get("type") == "Polygon":
            polys = [geom["coordinates"]]
        elif geom.get("type") == "MultiPolygon":
            polys = geom["coordinates"]
        shade = 0.18 if props.get("confidence") == "high" else 0.28
        for poly in polys:
            if not poly:
                continue
            ring = [(c[0], c[1]) for c in poly[0]]
            if len(ring) < 3:
                continue
            ax.add_patch(
                MplPolygon(
                    ring,
                    closed=True,
                    facecolor=str(shade),
                    edgecolor="none",
                    alpha=0.55,
                    zorder=3,
                )
            )

    # Bright ship returns
    for feat in features:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        if props.get("type") != "ship":
            continue
        if geom.get("type") == "Point":
            lon, lat = geom["coordinates"][:2]
            ax.plot(lon, lat, marker="o", markersize=1.4, color="white", linestyle="None", zorder=4, alpha=0.9)

    ax.set_xlim(west, east)
    ax.set_ylim(south, north)
    ax.set_axis_off()
    fig.savefig(path, dpi=100, facecolor="black", pad_inches=0)
    plt.close(fig)

    from PIL import ImageFilter
    im = Image.open(path).convert("L")
    # Downsample + slight blur so the stand-in compresses well
    max_w = 1400
    if im.size[0] > max_w:
        h = int(round(im.size[1] * (max_w / im.size[0])))
        im = im.resize((max_w, h), Image.Resampling.LANCZOS)
    im = im.filter(ImageFilter.GaussianBlur(radius=0.6))
    out = path.with_suffix(".jpg")
    im.convert("RGB").save(out, format="JPEG", quality=80, optimize=True, subsampling=0)
    if out != path and path.exists():
        path.unlink()


def process_pass(pass_dir: Path) -> dict | None:
    summary_path = pass_dir / "summary.json"
    geo_path = pass_dir / "detections.geojson"
    if not geo_path.exists():
        return None
    summary = {}
    if summary_path.exists():
        summary = json.loads(summary_path.read_text(encoding="utf-8"))

    raw = json.loads(geo_path.read_text(encoding="utf-8"))
    slim_feats = []
    bounds = [180.0, 90.0, -180.0, -90.0]
    counts = {"high": 0, "medium": 0, "ship": 0, "ais_track": 0}
    for feat in raw.get("features") or []:
        s = slim_feature(feat)
        if not s:
            continue
        slim_feats.append(s)
        kind = s["properties"]["type"]
        if kind == "slick":
            counts[s["properties"].get("confidence") or "medium"] += 1
        else:
            counts[kind] = counts.get(kind, 0) + 1
        bounds = geom_bounds(s["geometry"], bounds)

    # Pad bounds a touch so the overlay covers the scene edge
    if bounds[0] < bounds[2]:
        pad_x = max(0.02, 0.02 * (bounds[2] - bounds[0]))
        pad_y = max(0.02, 0.02 * (bounds[3] - bounds[1]))
        bounds = [
            round(bounds[0] - pad_x, 5),
            round(bounds[1] - pad_y, 5),
            round(bounds[2] + pad_x, 5),
            round(bounds[3] + pad_y, 5),
        ]
    else:
        bounds = [55.10, 25.75, 57.15, 27.05]

    dest = WEB_DATA / pass_dir.name
    dest.mkdir(parents=True, exist_ok=True)
    slim_fc = {
        "type": "FeatureCollection",
        "name": pass_dir.name,
        "features": slim_feats,
    }
    (dest / "detections.geojson").write_text(json.dumps(slim_fc, separators=(",", ":")) + "\n", encoding="utf-8")

    compact = compact_summary(summary) if summary else {"pass_id": pass_dir.name}
    (dest / "summary.json").write_text(json.dumps(compact, indent=2) + "\n", encoding="utf-8")

    land = load_land()
    seed = abs(hash(pass_dir.name)) % 10_000
    render_radar(dest / "radar.jpg", bounds, land, slim_feats, seed=seed)

    wind_summary = compact.get("wind_summary") or ""
    wind_ms = parse_wind_ms(wind_summary)
    low_wind = bool(wind_ms is not None and wind_ms < 3.0) or ("LOW WIND" in wind_summary)

    return {
        "pass_id": compact.get("pass_id") or pass_dir.name,
        "acq_utc": compact.get("acq_utc"),
        "acq_rome": compact.get("acq_rome"),
        "platform": compact.get("platform"),
        "relative_orbit": compact.get("relative_orbit"),
        "orbit_direction": compact.get("orbit_direction"),
        "zone_id": compact.get("zone_id") or "hormuz",
        "aoi_name": compact.get("aoi_name"),
        "resolution_m": compact.get("resolution_m", 20),
        "dir": pass_dir.name,
        "detections": "detections.geojson",
        "summary": "summary.json",
        "radar_png": "radar.jpg",
        "radar": "radar.jpg",
        "radar_bounds": bounds,
        "radar_crs": "EPSG:4326",
        "wind_ms": wind_ms,
        "low_wind": low_wind,
        "wind_summary": wind_summary,
        "spill_count": compact.get("spill_count"),
        "high_conf_spills": compact.get("high_conf_spills", counts["high"]),
        "med_conf_spills": compact.get("med_conf_spills", counts["medium"]),
        "low_conf_spills": compact.get("low_conf_spills"),
        "total_spill_area_km2": compact.get("total_spill_area_km2"),
        "ship_count": compact.get("ship_count", counts["ship"]),
        "ais_matched": compact.get("ais_matched", 0),
        "ais_unmatched_vessels": compact.get("ais_unmatched_vessels", 0),
        "no_ais_broadcast_observed": compact.get("no_ais_broadcast_observed") or 0,
        "ais_only_count": compact.get("ais_only_count") or 0,
        "ais_unverified": compact.get("ais_unverified"),
        "features_in_map": {
            "slicks_high": counts["high"],
            "slicks_medium": counts["medium"],
            "ships": counts["ship"],
            "ais_tracks": counts.get("ais_track", 0),
        },
    }


def main():
    WEB_DATA.mkdir(parents=True, exist_ok=True)
    if ZONES_SRC.exists():
        shutil.copyfile(ZONES_SRC, WEB_DATA / "zones.geojson")

    runs = []
    for p in sorted(OUTPUT.iterdir()):
        if not p.is_dir() or p.name.startswith("."):
            continue
        if not (p / "detections.geojson").exists():
            continue
        print(f"Processing {p.name} ...")
        rec = process_pass(p)
        if rec:
            runs.append(rec)
            print(
                f"  slicks H/M={rec['features_in_map']['slicks_high']}/{rec['features_in_map']['slicks_medium']} "
                f"ships={rec['features_in_map']['ships']} bounds={rec['radar_bounds']}"
            )

    runs.sort(key=lambda r: str(r.get("acq_utc") or ""), reverse=True)
    index = {
        "title": "Maritime Environmental Monitor",
        "crs": "EPSG:4326",
        "zones": "zones.geojson",
        "runs": runs,
    }
    (WEB_DATA / "index.json").write_text(json.dumps(index, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {len(runs)} runs to {WEB_DATA / 'index.json'}")


if __name__ == "__main__":
    main()
