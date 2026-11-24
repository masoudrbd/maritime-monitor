"""Stable public data layout under output/ for a companion map viewer.

See docs/data_schema.md for the schema. This module does not touch the
companion viewer under web/.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from shapely.geometry import mapping, shape
from shapely.geometry.base import BaseGeometry

from .config import DEFAULT_LAND_MASK_PATH, OUTPUT_DIR, PRODUCT_NAME, USER_TZ
from .land_mask import load_land_union
from .visualize import render_quicklook, render_radar_overlay

WEB_SIMPLIFY_DEG = 0.0003  # ~30 m
COASTAL_BUFFER_M = 1000.0


def _now_utc() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def simplify_geometry(geom_obj: dict[str, Any] | None, tolerance: float = WEB_SIMPLIFY_DEG) -> dict[str, Any] | None:
    if not geom_obj:
        return geom_obj
    try:
        g = shape(geom_obj)
        if g.is_empty:
            return geom_obj
        simple = g.simplify(tolerance, preserve_topology=True)
        if simple.is_empty:
            return geom_obj
        return mapping(simple)
    except Exception:
        return geom_obj


def slim_feature(feat: dict[str, Any]) -> dict[str, Any] | None:
    """Return a public-layer feature, or None if it should be omitted."""
    props = feat.get("properties") or {}
    ftype = props.get("feature_type") or props.get("type") or ""
    geom = feat.get("geometry")
    if ftype == "oil_spill_candidate":
        conf = props.get("confidence") or "low"
        if conf not in {"high", "medium"}:
            return None
        wind_ms = props.get("local_wind_ms")
        if wind_ms is None:
            wind_ms = ((props.get("lookalike_factors") or {}).get("wind") or {}).get("wind_speed_ms")
        out_props = {
            "id": props.get("detection_id") or props.get("id"),
            "type": "slick",
            "confidence": conf,
            "area_km2": props.get("area_km2"),
            "wind": round(float(wind_ms), 2) if wind_ms is not None else None,
            "ais_status": None,
            "mmsi": None,
            "low_wind_unreliable": bool(props.get("low_wind_unreliable")),
            "nearest_ship_km": props.get("nearest_ship_km")
            if props.get("nearest_ship_km") is not None
            else ((props.get("lookalike_factors") or {}).get("context") or {}).get("nearest_ship_km"),
        }
        return {"type": "Feature", "geometry": simplify_geometry(geom), "properties": out_props}

    if ftype in {"vessel_detection", "ais_only"}:
        kind = "ship" if ftype == "vessel_detection" else "ais_only"
        mmsi = props.get("matched_mmsi") or props.get("mmsi")
        out_props = {
            "id": props.get("detection_id") or props.get("mmsi") or props.get("id"),
            "type": kind,
            "confidence": None,
            "area_km2": None,
            "wind": None,
            "ais_status": props.get("ais_status"),
            "mmsi": str(mmsi) if mmsi not in (None, "", "None") else None,
        }
        return {"type": "Feature", "geometry": geom, "properties": out_props}
    return None


def parse_scene_wind_ms(summary: dict[str, Any]) -> float | None:
    if summary.get("scene_wind_ms") is not None:
        try:
            return float(summary["scene_wind_ms"])
        except (TypeError, ValueError):
            pass
    text = str(summary.get("wind_summary") or "")
    m = re.search(r"(-?\d+(?:\.\d+)?)\s*m/s", text)
    if m:
        return float(m.group(1))
    return None


def apply_web_flags(
    features: list[dict[str, Any]],
    scene_wind_ms: float | None,
    land: BaseGeometry | None,
    buffer_m: float = COASTAL_BUFFER_M,
    drop_coastal: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Flag low wind, optionally drop slicks that touch the buffered coastline."""
    from .land_mask import buffered_land
    from shapely.geometry import shape as _shape

    stats = {"coastal_dropped": 0, "low_wind_flagged": 0}
    bounds = None
    shore = None
    if land is not None and not land.is_empty:
        bounds = land.bounds
        if drop_coastal:
            shore = buffered_land(land, buffer_m=buffer_m, bounds_wgs84=bounds)
    kept: list[dict[str, Any]] = []
    for feat in features:
        props = feat.get("properties") or {}
        ftype = props.get("feature_type") or ""
        if ftype == "oil_spill_candidate" and drop_coastal and shore is not None:
            try:
                geom = _shape(feat.get("geometry"))
            except Exception:
                geom = None
            if geom is not None and not geom.is_empty and geom.intersects(shore):
                stats["coastal_dropped"] += 1
                continue
        if ftype == "oil_spill_candidate":
            local = props.get("local_wind_ms")
            if local is None:
                local = ((props.get("lookalike_factors") or {}).get("wind") or {}).get("wind_speed_ms")
            values = [v for v in (local, scene_wind_ms) if v is not None]
            if any(float(v) < 3.0 for v in values):
                props = dict(props)
                props["low_wind_unreliable"] = True
                feat = {**feat, "properties": props}
                stats["low_wind_flagged"] += 1
        kept.append(feat)
    return kept, stats


def write_detections_web(out_path: Path, features: list[dict[str, Any]]) -> Path:
    slim = []
    for feat in features:
        s = slim_feature(feat)
        if s is not None:
            slim.append(s)
    fc = {
        "type": "FeatureCollection",
        "name": "detections_web",
        "features": slim,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(fc, indent=2) + "\n", encoding="utf-8")
    return out_path


def _feature_bbox(features: list[dict[str, Any]]) -> list[float] | None:
    xs: list[float] = []
    ys: list[float] = []
    for feat in features:
        geom = feat.get("geometry")
        if not geom:
            continue
        try:
            b = shape(geom).bounds
        except Exception:
            continue
        xs.extend([b[0], b[2]])
        ys.extend([b[1], b[3]])
    if not xs:
        return None
    return [round(min(xs), 5), round(min(ys), 5), round(max(xs), 5), round(max(ys), 5)]


def _pass_record(
    summary: dict[str, Any],
    pass_dir_name: str,
    bbox: list[float] | None,
    overlay_bounds: dict[str, Any] | None,
    overlay_source: str,
    extras: dict[str, Any] | None = None,
) -> dict[str, Any]:
    rec = {
        "pass_id": summary.get("pass_id") or pass_dir_name,
        "date_utc": summary.get("acq_utc"),
        "date_rome": summary.get("acq_rome"),
        "platform": summary.get("platform"),
        "relative_orbit": summary.get("relative_orbit"),
        "orbit_direction": summary.get("orbit_direction"),
        "zone_id": summary.get("zone_id"),
        "aoi_name": summary.get("aoi_name"),
        "bbox": bbox,
        "counts": {
            "slicks_total": summary.get("spill_count"),
            "slicks_high": summary.get("high_conf_spills"),
            "slicks_medium": summary.get("med_conf_spills"),
            "slicks_low": summary.get("low_conf_spills"),
            "slicks_low_wind_unreliable": summary.get("low_wind_unreliable_count"),
            "ships": summary.get("ship_count"),
            "ais_matched": summary.get("ais_matched"),
            "no_ais_broadcast_observed": summary.get("no_ais_broadcast_observed")
            or summary.get("dark_vessel_candidates"),
        },
        "wind_ms": parse_scene_wind_ms(summary),
        "wind_summary": summary.get("wind_summary"),
        "low_wind": bool((parse_scene_wind_ms(summary) or 99) < 3.0) or bool(summary.get("alerts_suppressed_low_wind")),
        "files": {
            "summary": f"{pass_dir_name}/summary.json",
            "detections": f"{pass_dir_name}/detections.geojson",
            "detections_web": f"{pass_dir_name}/detections_web.geojson",
            "quicklook": f"{pass_dir_name}/quicklook.png",
            "radar_overlay": f"{pass_dir_name}/radar_overlay.png",
        },
        "radar_overlay_bounds": overlay_bounds,
        "radar_overlay_source": overlay_source,
        "radar_overlay_crs": "EPSG:4326",
    }
    if extras:
        rec.update(extras)
    return rec


def update_index(output_root: Path, record: dict[str, Any]) -> Path:
    index_path = output_root / "index.json"
    data: dict[str, Any] = {"product": PRODUCT_NAME, "generated_utc": _now_utc(), "passes": []}
    if index_path.exists():
        try:
            loaded = json.loads(index_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("passes") or loaded.get("runs"), list):
                data["passes"] = loaded.get("passes") or loaded.get("runs") or []
        except json.JSONDecodeError:
            pass
    pid = record.get("pass_id")
    others = [p for p in data["passes"] if p.get("pass_id") != pid]
    others.append(record)
    others.sort(key=lambda r: str(r.get("date_utc") or r.get("acq_utc") or ""), reverse=True)
    data["passes"] = others[:100]
    data["generated_utc"] = _now_utc()
    data["product"] = PRODUCT_NAME
    index_path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    return index_path


def export_pass_products(
    pass_dir: Path,
    summary: dict[str, Any],
    geojson_fc: dict[str, Any],
    *,
    output_root: Path | None = None,
    land_geom: BaseGeometry | None = None,
    coastal_buffer_m: float = COASTAL_BUFFER_M,
    vv_db=None,
    ocean_mask=None,
    transform=None,
    crs=None,
    bounds_wgs84: tuple[float, float, float, float] | None = None,
    acq_utc: datetime | None = None,
    write_quicklook: bool = True,
) -> dict[str, Path]:
    """Write detections_web.geojson, radar_overlay.png, optional quicklook, and update index.json."""
    pass_dir = Path(pass_dir)
    output_root = output_root or pass_dir.parent
    if land_geom is None:
        bbox = bounds_wgs84
        if bbox is None:
            fb = _feature_bbox(geojson_fc.get("features") or [])
            bbox = tuple(fb) if fb else None
        land_geom = load_land_union(DEFAULT_LAND_MASK_PATH, bbox or (55.0, 25.5, 57.3, 27.2))

    scene_wind = parse_scene_wind_ms(summary)
    flagged, stats = apply_web_flags(
        list(geojson_fc.get("features") or []),
        scene_wind_ms=scene_wind,
        land=land_geom,
        buffer_m=coastal_buffer_m,
        drop_coastal=True,
    )
    web_path = write_detections_web(pass_dir / "detections_web.geojson", flagged)

    if bounds_wgs84 is None:
        # Prefer the full detection extent (before coastal drop) so the map is not cropped.
        fb = _feature_bbox(geojson_fc.get("features") or []) or _feature_bbox(flagged)
        bounds_wgs84 = tuple(fb) if fb else (55.10, 25.75, 57.15, 27.05)

    overlay_path = pass_dir / "radar_overlay.png"
    _, overlay_bounds = render_radar_overlay(
        overlay_path,
        bounds_wgs84=bounds_wgs84,
        vv_db=vv_db,
        ocean_mask=ocean_mask,
        transform=transform,
        crs=crs,
        land_geom=land_geom,
    )
    overlay_source = "sentinel1_sigma0_vv" if vv_db is not None else "land_ocean_fallback"

    ql_path = pass_dir / "quicklook.png"
    if write_quicklook:
        if acq_utc is None and summary.get("acq_utc"):
            try:
                acq_utc = datetime.fromisoformat(str(summary["acq_utc"]).replace("Z", "+00:00"))
            except ValueError:
                acq_utc = None
        from .wind import WindAssessment

        wind_obj = None
        if scene_wind is not None:
            wind_obj = WindAssessment(
                source="summary",
                wind_speed_ms=scene_wind,
                low_wind_risk=scene_wind < 3.0,
                note=str(summary.get("wind_summary") or ""),
            )
        render_quicklook(
            ql_path,
            spills=[f for f in flagged if (f.get("properties") or {}).get("feature_type") == "oil_spill_candidate"],
            ships=[
                f
                for f in flagged
                if (f.get("properties") or {}).get("feature_type") in {"vessel_detection", "ais_only"}
            ],
            acq_utc=acq_utc,
            pass_id=str(summary.get("pass_id") or pass_dir.name),
            aoi_name=str(summary.get("aoi_name") or ""),
            vv_db=vv_db,
            ocean_mask=ocean_mask,
            transform=transform,
            crs=crs,
            bounds_wgs84=bounds_wgs84,
            land_geom=land_geom,
            wind=wind_obj,
        )

    if summary.get("low_wind_unreliable_count") is None:
        summary = dict(summary)
        summary["low_wind_unreliable_count"] = stats["low_wind_flagged"]
    record = _pass_record(
        summary,
        pass_dir.name,
        list(bounds_wgs84),
        overlay_bounds,
        overlay_source,
        extras={"coastal_dropped": stats["coastal_dropped"], "low_wind_flagged": stats["low_wind_flagged"]},
    )
    index_path = update_index(output_root, record)
    return {"detections_web": web_path, "radar_overlay": overlay_path, "quicklook": ql_path, "index": index_path}


def export_existing_pass(
    pass_dir: Path,
    *,
    tif_path: Path | None = None,
    output_root: Path | None = None,
    coastal_buffer_m: float = COASTAL_BUFFER_M,
    write_quicklook: bool = True,
) -> dict[str, Path]:
    """Rebuild public web products from an already-written summary + detections.geojson."""
    import numpy as np
    import rasterio
    from affine import Affine

    from .pipeline import _read_geotiff_bands
    from .land_mask import build_ocean_mask

    pass_dir = Path(pass_dir)
    summary = json.loads((pass_dir / "summary.json").read_text(encoding="utf-8"))
    fc = json.loads((pass_dir / "detections.geojson").read_text(encoding="utf-8"))
    vv_db = ocean_mask = transform = crs = None
    if tif_path and Path(tif_path).exists():
        vv_db, _, _, transform, crs, _ = _read_geotiff_bands(Path(tif_path), units="auto")
        ocean_mask = build_ocean_mask(
            width=vv_db.shape[1],
            height=vv_db.shape[0],
            transform=transform,
            crs=crs,
            coastal_buffer_m=coastal_buffer_m,
        )
    return export_pass_products(
        pass_dir,
        summary,
        fc,
        output_root=output_root or pass_dir.parent,
        coastal_buffer_m=coastal_buffer_m,
        vv_db=vv_db,
        ocean_mask=ocean_mask,
        transform=transform,
        crs=crs,
        write_quicklook=write_quicklook,
    )


def main(argv: list[str] | None = None) -> int:
    import argparse

    p = argparse.ArgumentParser(description="Rebuild public web products for a stored pass")
    p.add_argument("pass_dir", type=Path, help="Path to output/<pass_id>/")
    p.add_argument("--tif", type=Path, default=None, help="Optional Sentinel-1 GeoTIFF for the radar overlay")
    p.add_argument("--no-quicklook", action="store_true")
    args = p.parse_args(argv)
    export_existing_pass(args.pass_dir, tif_path=args.tif, write_quicklook=not args.no_quicklook)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
